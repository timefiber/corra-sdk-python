"""Waiters: poll an operation until a resource reaches a state.

::

    upload = dw.get_waiter("upload_loaded").wait(upload_id=upload.upload_id, max_wait_seconds=1800)

``wait`` returns the last answer once a *success* state is reached and raises
:class:`~corra.exceptions.WaiterError` on a *failure* state, on an error that is not
retryable, or when the time or attempts run out. Checks back off from ``delay`` up to
``max_delay`` seconds.

Each waiter is defined in the service's ``waiters-1.json``: the operation to poll and its
acceptors, each a matcher (``path``: a dotted field equals ``expected``, or is one of a
list; ``error``: the error code; ``error_status``: the HTTP status of an error; ``status``:
the HTTP status of an answer) and the state it means (``success``, ``failure`` or ``retry``).
Corra DBaaS's waiters are generated from its contract's ``x-corra-waiters`` (their poll
interval and longest wait come from the contract); the others are written by hand.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Optional

from ._logging import get_logger
from .exceptions import ClientError, WaiterError
from .paginate import _get_path

logger = get_logger("corra.waiter")


class Waiter:
    def __init__(self, client: Any, name: str, config: Mapping[str, Any], *,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self.name = name
        self.config = dict(config)
        self.operation_name: str = config["operation"]
        self.description: str = config.get("description", "")
        self._sleep = sleep
        self._clock = clock

    def __repr__(self) -> str:
        return f"Waiter({self.name!r})"

    def _match(self, acceptor: Mapping[str, Any], response: Any, error: Optional[ClientError]) -> bool:
        matcher = acceptor["matcher"]
        expected = acceptor["expected"]
        if matcher == "error":
            return error is not None and (expected is True or error.code == expected
                                          or (isinstance(expected, list) and error.code in expected))
        if matcher == "error_status":
            return error is not None and error.http_status == expected
        if error is not None:
            return False
        if matcher == "status":
            meta = getattr(response, "response_metadata", None)
            return meta is not None and meta.http_status == expected
        if matcher == "path":
            value = _get_path(response, acceptor["argument"])
            return value in expected if isinstance(expected, list) else value == expected
        raise ValueError(f"unknown waiter matcher {matcher!r}")

    def wait(self, *, max_wait_seconds: Optional[float] = None, delay: Optional[float] = None,
             max_attempts: Optional[int] = None, waiter_config: Optional[Mapping[str, Any]] = None,
             WaiterConfig: Optional[Mapping[str, Any]] = None,  # noqa: N803 (boto3 spelling)
             **params: Any) -> Any:
        """Poll until success; returns the last answer.

        Args:
            max_wait_seconds: give up after this long (default: the waiter's own longest wait,
                else ``max_attempts`` checks).
            delay: seconds before the first re-check (the waiter's default otherwise).
            max_attempts: give up after this many checks.
            waiter_config: ``{"delay": s, "max_attempts": n, "max_wait_seconds": s}``
                (boto3's ``WaiterConfig={"Delay", "MaxAttempts"}`` works too).
            **params: the polled operation's parameters.
        """
        cfg = {k.lower().replace("maxattempts", "max_attempts"): v for k, v in (WaiterConfig or {}).items()}
        cfg.update(waiter_config or {})
        delay = float(delay if delay is not None else cfg.get("delay", self.config.get("delay", 5)))
        attempts_given = max_attempts is not None or "max_attempts" in cfg
        max_attempts = int(max_attempts if max_attempts is not None
                           else cfg.get("max_attempts", self.config.get("max_attempts", 60)))
        max_wait = max_wait_seconds if max_wait_seconds is not None else cfg.get("max_wait_seconds")
        if max_wait is None and not attempts_given and "max_attempts" not in self.config:
            max_wait = self.config.get("max_wait_seconds")
        max_delay = float(self.config.get("max_delay", max(delay, 30.0)))
        deadline = self._clock() + float(max_wait) if max_wait is not None else None
        attempt = 0
        last: Any = None
        wait = delay
        while True:
            attempt += 1
            error: Optional[ClientError] = None
            try:
                last = self._client._make_api_call(self.operation_name, params)
            except ClientError as exc:
                error = exc
            state = None
            for acceptor in self.config["acceptors"]:
                if self._match(acceptor, last if error is None else None, error):
                    state = acceptor["state"]
                    break
            if state == "success":
                logger.debug("waiter %s: success after %d check(s)", self.name, attempt)
                return last if error is None else None
            if state == "failure":
                reason = (f"error {error.code}" if error is not None
                          else f"reached a failure state ({self._describe(last)})")
                raise WaiterError(name=self.name, reason=reason, last_response=last if error is None else error)
            if error is not None and state is None:
                raise WaiterError(name=self.name, reason=f"unexpected error {error.code}: {error.message}",
                                  last_response=error) from error
            if max_wait is None and attempt >= max_attempts:
                raise WaiterError(name=self.name, reason=f"Max attempts exceeded ({max_attempts})",
                                  last_response=last)
            if deadline is not None:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise WaiterError(name=self.name, reason=f"timed out after {max_wait} seconds",
                                      last_response=last)
                wait = min(wait, remaining)
            logger.debug("waiter %s: check %d, %s; next check in %.1fs", self.name, attempt,
                         self._describe(last), wait)
            self._sleep(wait)
            wait = min(max_delay, wait * 1.5)

    def _describe(self, response: Any) -> str:
        args = {a.get("argument") for a in self.config["acceptors"] if a["matcher"] == "path"}
        parts = [f"{arg}={_get_path(response, arg)!r}" for arg in sorted(a for a in args if a)]
        return ", ".join(parts) or "no state"
