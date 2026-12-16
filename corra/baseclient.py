"""The client every product's generated client builds on: one HTTP call per operation.

For each call the client checks the parameters against the service model, puts each where the
contract says (path, query, header, JSON body or raw bytes), adds a bearer token, an
``Idempotency-Key`` for changes that take one (generated once per logical call and reused on
every retry), sends it, retries what is safe to retry, and turns the answer into a typed
response object or a :class:`~corra.exceptions.ClientError`.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import importlib
import json
import platform
import threading
import time
import uuid
import warnings
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

import httpx

from ._logging import get_logger, kv, redact
from ._version import __version__
from .auth import AccessToken, TokenProvider
from .config import ResolvedConfig
from .credentials import Credentials
from .exceptions import (
    ClientError,
    ClientExceptions,
    ConnectTimeoutError,
    CorraDeprecationWarning,
    EndpointConnectionError,
    HTTPClientError,
    OperationNotAvailableError,
    ParamValidationError,
    ReadTimeoutError,
    ResponseParserError,
)
from .model import Member, OperationModel, ServiceModel
from .objects import JSON_NULL, BlobResponse, CorraObject, ResponseMetadata, deprecation_of
from .retries import IN_PROGRESS_CODES, THROTTLING_CODES, RetryPolicy, is_retryable_status, parse_retry_after

logger = get_logger("corra.client")
http_logger = get_logger("corra.http")
deprecation_logger = get_logger("corra.deprecation")

_PY_TYPES = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "blob": (bytes, bytearray, memoryview),
    "list": (list, tuple),
    "map": (Mapping, CorraObject),
}


def user_agent(extra: Optional[str] = None) -> str:
    ua = (f"corra-sdk-python/{__version__} Python/{platform.python_version()} "
          f"{platform.system() or 'unknown'}/{platform.release() or 'unknown'}")
    if extra:
        ua += f" {extra}"
    return ua


class ClientMeta:
    """``client.meta``: where and how the client talks to Corra."""

    def __init__(self, service_model: ServiceModel, config: ResolvedConfig, endpoint_url: str,
                 token_url: str) -> None:
        self.service_model = service_model
        self.config = config
        self.endpoint_url = endpoint_url
        self.token_url = token_url

    @property
    def region_name(self) -> Optional[str]:
        return self.config.region

    @property
    def service_name(self) -> str:
        return self.service_model.service_name

    @property
    def api_version(self) -> str:
        return self.service_model.api_version

    def __repr__(self) -> str:
        return f"ClientMeta(service={self.service_name!r}, region={self.region_name!r}, endpoint={self.endpoint_url!r})"


def _json_value(value: Any) -> Any:
    if value is JSON_NULL:
        return None
    if isinstance(value, CorraObject):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=_dt.timezone.utc)
        return value.astimezone(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, _dt.date):
        return value.isoformat()
    return value


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (_dt.datetime, _dt.date)):
        return _json_value(value)
    if isinstance(value, (Mapping, CorraObject)):
        return json.dumps(_json_value(value), separators=(",", ":"))
    return str(value)


class BaseClient:
    """A low-level client for one Corra product. Create it with ``corra.client(...)``.

    Clients are thread-safe: create one per process and share it. Close it (or use it as a
    context manager) to release its connections.
    """

    _service_name = ""

    def __init__(
        self,
        *,
        service_model: ServiceModel,
        config: ResolvedConfig,
        credentials: Credentials,
        endpoint_url: str,
        token_url: str,
        http_client: Optional[httpx.Client] = None,
        sleep: Optional[Callable[[float], None]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        # Looked up at call time, so tests (and frameworks) can patch time.sleep/time.monotonic.
        sleep = sleep or (lambda seconds: time.sleep(seconds))
        clock = clock or (lambda: time.monotonic())
        self.meta = ClientMeta(service_model, config, endpoint_url, token_url)
        try:
            types_module = importlib.import_module(f"corra.services.{service_model.service_name}.types")
            service_model.register_types(types_module.SHAPE_CLASSES)
        except ImportError:  # pragma: no cover - a model without generated types: plain objects
            pass
        self._model = service_model
        self._config = config
        self._credentials = credentials
        self._endpoint = endpoint_url
        self._clock = clock
        self._owns_http = http_client is None
        self._http = http_client or build_http_client(config)
        self._retry = RetryPolicy(config.retry_mode, config.max_attempts, config.max_retry_after,
                                  sleep=sleep, clock=clock)
        self._sleep = sleep
        self._user_agent = user_agent(config.user_agent_extra)
        self._protocol = service_model.protocol
        self._token_provider = TokenProvider(credentials, service_model.metadata["token_resource"], token_url,
                                             self._fetch_token, clock=clock)
        self.exceptions = ClientExceptions(service_model.service_name, service_model.errors)
        self._deprecation_warned: set = set()
        self._deprecation_lock = threading.Lock()

    # ── lifecycle ─────────────────────────────────────────────────────────────────────────
    def close(self) -> None:
        """Close the client's connections (only if the client made its own HTTP client)."""
        if self._owns_http:
            self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} region={self.meta.region_name!r} endpoint={self._endpoint!r}>"

    # ── paginators and waiters ───────────────────────────────────────────────────────────
    def can_paginate(self, operation_name: str) -> bool:
        """Whether ``get_paginator(operation_name)`` works (snake_case name)."""
        return operation_name in self._model.paginators

    def get_paginator(self, operation_name: str):
        """A :class:`~corra.paginate.Paginator` for a list operation (snake_case name)."""
        from .paginate import Paginator

        config = self._model.paginators.get(operation_name)
        if config is None:
            raise ValueError(f"Operation cannot be paginated: {operation_name}. "
                             f"Paginated operations: {', '.join(sorted(self._model.paginators))}")
        return Paginator(self, operation_name, config)

    @property
    def waiter_names(self) -> List[str]:
        """The names ``get_waiter`` accepts."""
        return sorted(self._model.waiters)

    def get_waiter(self, waiter_name: str):
        """A :class:`~corra.waiter.Waiter` that polls until a resource reaches a state."""
        from .waiter import Waiter

        config = self._model.waiters.get(waiter_name)
        if config is None:
            raise ValueError(f"Waiter does not exist: {waiter_name}. Waiters: {', '.join(self.waiter_names)}")
        return Waiter(self, waiter_name, config, sleep=self._sleep, clock=self._clock)

    # ── the call ──────────────────────────────────────────────────────────────────────────
    def _make_api_call(self, operation_name: str, params: Mapping[str, Any]) -> Any:
        op = self._model.operation(operation_name)
        params = {k: v for k, v in params.items() if v is not None}
        self._validate(op, params)
        if op.planned and not self._config.enable_planned_operations:
            raise OperationNotAvailableError(service_name=self._model.service_name, operation_name=op.name,
                                             product_name=self._model.product_name)
        request = self._serialize(op, params)
        return self._send(op, request)

    def _validate(self, op: OperationModel, params: Mapping[str, Any]) -> None:
        problems: List[str] = []
        unknown = [k for k in params if k not in op.by_python_name]
        for name in unknown:
            problems.append(f"Unknown parameter {name!r}; valid parameters: "
                            f"{', '.join(m.python_name for m in op.members)}")
        for member in op.members:
            value = params.get(member.python_name)
            if value is None:
                if member.required and member.auto is None:
                    problems.append(f"Missing required parameter {member.python_name!r}")
                continue
            if value is JSON_NULL:
                continue
            kind = member.ref.get("type")
            if "shape" in member.ref:
                shape = self._model.shapes.get(member.ref["shape"], {})
                kind = "map" if shape.get("type") == "structure" else shape.get("type")
            expected = _PY_TYPES.get(kind or "")
            if expected and not isinstance(value, expected):
                problems.append(f"Invalid type for parameter {member.python_name!r}: "
                                f"{type(value).__name__}, expected {kind}")
            elif kind == "integer" and isinstance(value, bool):
                problems.append(f"Invalid type for parameter {member.python_name!r}: bool, expected integer")
            elif member.location == "path" and str(value) == "":
                problems.append(f"Parameter {member.python_name!r} must not be empty")
        if problems:
            raise ParamValidationError(report="\n".join(problems))

    def _serialize(self, op: OperationModel, params: Mapping[str, Any]) -> Dict[str, Any]:
        path = op.request_uri
        query: List[Tuple[str, str]] = []
        headers: Dict[str, str] = {}
        body: Dict[str, Any] = {}
        payload: Any = None
        content: Optional[bytes] = None
        sha_member: Optional[Member] = None
        for member in op.members:
            value = params.get(member.python_name)
            if member.auto == "content_sha256" and value is None:
                sha_member = member
                continue
            if member.auto == "idempotency_token" and value is None:
                value = str(uuid.uuid4())
            if value is None:
                continue
            loc = member.location
            if loc == "path":
                path = path.replace("{" + member.name + "}", quote(str(value), safe=""))
            elif loc == "query":
                if isinstance(value, (list, tuple)):
                    query.extend((member.name, _query_value(v)) for v in value)
                else:
                    query.append((member.name, _query_value(value)))
            elif loc == "header":
                text = str(value)
                if member.encoding == "percent":
                    text = quote(text, safe="")
                headers[member.name] = text
            elif loc == "body":
                body[member.name] = _json_value(value)
            elif loc == "payload":
                payload = value
        if op.payload:
            kind = op.payload["type"]
            if kind == "binary":
                content = bytes(payload) if payload is not None else b""
                headers["Content-Type"] = op.payload.get("media_type", "application/octet-stream")
                if sha_member is not None:
                    headers[sha_member.name] = hashlib.sha256(content).hexdigest()
            elif kind == "json":
                if body or op.payload.get("required"):
                    content = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    headers["Content-Type"] = "application/json"
            elif kind == "json-value" and payload is not None:
                content = json.dumps(_json_value(payload), separators=(",", ":"), ensure_ascii=False).encode()
                headers["Content-Type"] = "application/json"
        organisation_header = self._protocol.get("organisation_header")
        needs_org = bool(organisation_header) and any(m.auto == "organisation" for m in op.members) \
            and organisation_header not in headers
        if needs_org and self._config.organisation_id:
            headers[str(organisation_header)] = self._config.organisation_id
            needs_org = False
        return {"method": op.http_method, "path": path, "query": query, "headers": headers, "content": content,
                "needs_org": needs_org}

    def _request_id(self, headers: Mapping[str, str], body: Any = None) -> Optional[str]:
        lower = {k.lower(): v for k, v in headers.items()}
        for name in list(self._protocol.get("request_id_headers", [])) + ["x-request-id", "corra-request-id"]:
            value = lower.get(name.lower())
            if value:
                return value
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("correlation_id"):
                return str(err["correlation_id"])
            if body.get("request_id"):
                return str(body["request_id"])
        return None

    def _send(self, op: OperationModel, request: Dict[str, Any]) -> Any:
        url = self._endpoint + request["path"]
        attempts = 0
        refreshed = False
        started = self._clock()
        while True:
            attempts += 1
            token = self._token_provider.get_token()
            headers = {"User-Agent": self._user_agent, "Accept": "application/json", **request["headers"],
                       "Authorization": f"Bearer {token.value}"}
            if request["needs_org"]:
                org = token.claims().get("org")
                if org:
                    headers[self._protocol["organisation_header"]] = str(org)
            self._retry.before_send()
            sent = self._clock()
            http_logger.debug("request: %s", kv(op=op.name, method=request["method"], path=request["path"],
                                                attempt=attempts, bytes=len(request["content"] or b"")))
            try:
                response = self._http.request(request["method"], url, params=request["query"] or None,
                                              headers=headers, content=request["content"])
            except httpx.TransportError as exc:
                not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                timeout = isinstance(exc, httpx.TimeoutException)
                if (op.idempotent or not_sent) and attempts < self._retry.max_attempts \
                        and self._retry.quota.acquire(timeout):
                    wait = self._retry.backoff(attempts)
                    logger.warning("retrying %s after %s (attempt %d of %d, waiting %.2fs)", op.name,
                                   type(exc).__name__, attempts + 1, self._retry.max_attempts, wait)
                    self._sleep(wait)
                    continue
                logger.error("%s failed after %d attempt(s): %s", op.name, attempts, type(exc).__name__)
                raise _transport_error(exc, self._endpoint) from exc
            status = response.status_code
            raw = response.content
            resp_headers = dict(response.headers)
            self._warn_if_deprecated(op, resp_headers)
            elapsed_ms = int((self._clock() - sent) * 1000)
            parsed: Any = None
            if raw and _is_json(resp_headers):
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    parsed = None
            request_id = self._request_id(resp_headers, parsed)
            http_logger.debug("response: %s", kv(op=op.name, status=status, bytes=len(raw), ms=elapsed_ms,
                                                 request_id=request_id, attempt=attempts))
            if 200 <= status < 300:
                self._retry.after_response(False)
                self._retry.quota.release(1)
                result = self._build_result(op, status, resp_headers, raw, parsed, request_id, attempts - 1)
                logger.info("%s", kv(op=op.name, status=status, ms=int((self._clock() - started) * 1000),
                                     request_id=request_id, attempts=attempts))
                return result
            error = self._parse_error(op, status, resp_headers, raw, parsed, request_id, attempts - 1)
            throttled = status == 429 or error.code in THROTTLING_CODES
            self._retry.after_response(throttled)
            if status == 401 and not refreshed:
                # The token may have expired or been rotated: get a new one and try once more.
                refreshed = True
                attempts -= 1
                self._token_provider.invalidate(token)
                logger.debug("%s: 401 %s, renewing the token and retrying once", op.name, error.code)
                continue
            # IDEMPOTENCY_KEY_IN_USE: the first call with this key is still running; the same key
            # (the request is not rebuilt) gets its answer once it is done.
            in_progress = status == 409 and error.code in IN_PROGRESS_CODES and op.has_idempotency_key
            if (in_progress or is_retryable_status(status, idempotent=op.idempotent)) \
                    and attempts < self._retry.max_attempts:
                delay = self._retry.delay(attempts, error.retry_after)
                if delay is not None and self._retry.quota.acquire(False):
                    logger.warning("retrying %s after HTTP %d %s (attempt %d of %d, waiting %.2fs, request_id=%s)",
                                   op.name, status, error.code, attempts + 1, self._retry.max_attempts, delay,
                                   request_id)
                    self._sleep(delay)
                    continue
            logger.error("%s", kv(op=op.name, status=status, code=error.code, request_id=request_id,
                                  attempts=attempts))
            raise error

    def _warn_if_deprecated(self, op: OperationModel, headers: Mapping[str, str]) -> None:
        """One CorraDeprecationWarning (and a WARNING log) per client and operation."""
        info = deprecation_of(headers)
        if info is None:
            return
        with self._deprecation_lock:
            if op.name in self._deprecation_warned:
                return
            self._deprecation_warned.add(op.name)
        text = f"{self._model.product_name} {op.name}: Corra marks this call deprecated"
        if info.sunset:
            text += f" (sunset {info.sunset})"
        if info.link:
            text += f"; see {info.link}"
        text = redact(text)
        deprecation_logger.warning("%s", text)
        warnings.warn(text, CorraDeprecationWarning, stacklevel=5)  # the caller of the client method

    def _fetch_token(self, url: str, headers: Dict[str, str], body: bytes) -> Tuple[int, Dict[str, str], bytes]:
        attempts = 0
        headers = {"User-Agent": self._user_agent, **headers}
        while True:
            attempts += 1
            try:
                response = self._http.post(url, headers=headers, content=body)
            except httpx.TransportError as exc:
                if attempts < self._retry.max_attempts:
                    self._sleep(self._retry.backoff(attempts))
                    continue
                raise _transport_error(exc, url) from exc
            status = response.status_code
            if status in (429, 500, 502, 503, 504) and attempts < self._retry.max_attempts:
                wait = self._retry.delay(attempts, parse_retry_after(response.headers.get("Retry-After")))
                if wait is not None:
                    logger.warning("token endpoint answered HTTP %d; retrying in %.2fs", status, wait)
                    self._sleep(wait)
                    continue
            return status, dict(response.headers), response.content

    def _build_result(self, op: OperationModel, status: int, headers: Dict[str, str], raw: bytes, parsed: Any,
                      request_id: Optional[str], retries: int) -> Any:
        output = op.output or {}
        if output.get("content_type") in ("text", "blob"):
            ctype = headers.get("content-type") or headers.get("Content-Type")
            body: Any = raw
            if output.get("content_type") == "text":
                body = raw.decode("utf-8", errors="replace")
            result: Any = BlobResponse({"body": body, "content_type": ctype})
        elif raw and parsed is None:
            if _is_json(headers, strict=True):
                raise ResponseParserError(http_status=status, operation_name=op.name, reason="invalid JSON")
            result = BlobResponse({"body": raw, "content_type": headers.get("content-type")})
        else:
            result = self._model.build_output(op, parsed if parsed is not None else {})
        result.response_metadata = ResponseMetadata(request_id, status, headers, retries, op.name)
        return result

    def _parse_error(self, op: OperationModel, status: int, headers: Dict[str, str], raw: bytes, parsed: Any,
                     request_id: Optional[str], retries: int) -> ClientError:
        code: Optional[str] = None
        message = ""
        details: Dict[str, Any] = {}
        problem: Dict[str, Any] = {}
        retry_after = parse_retry_after(headers.get("retry-after") or headers.get("Retry-After"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                code = err.get("code")
                message = str(err.get("message") or "")
                details = dict(err.get("details") or {})
            elif isinstance(err, str):
                # Corra Intelligence's per-IP throttle: {"error": "Rate limit exceeded: ..."}.
                code = "RATE_LIMITED" if status == 429 else None
                message = err
            elif "code" in parsed and ("title" in parsed or "type" in parsed or "status" in parsed):
                # RFC 9457 problem details (Corra DBaaS).
                code = parsed.get("code")
                message = str(parsed.get("detail") or parsed.get("title") or "")
                details = {k: v for k, v in parsed.items()
                           if k not in ("code", "detail", "title", "type", "status", "request_id", "instance")}
                problem = {k: parsed.get(k) for k in ("type", "title", "detail", "errors", "retryable",
                                                      "retry_after_seconds", "required_permission")
                           if parsed.get(k) is not None}
            elif isinstance(parsed.get("detail"), list):
                # FastAPI request validation (Corra Intelligence).
                code = "REQUEST_VALIDATION_FAILED"
                message = "The request does not match the operation's parameters or body."
                details = {"errors": parsed["detail"]}
            elif isinstance(parsed.get("detail"), str):
                message = parsed["detail"]
            if retry_after is None:
                for source in (details, parsed):
                    value = source.get("retry_after_seconds") if isinstance(source, dict) else None
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        retry_after = float(value)
                        break
        if not code:
            code = {400: "BAD_REQUEST", 401: "TOKEN_INVALID", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                    409: "CONFLICT", 413: "PAYLOAD_TOO_LARGE", 415: "UNSUPPORTED_MEDIA_TYPE",
                    429: "RATE_LIMITED", 500: "INTERNAL_ERROR", 502: "BAD_GATEWAY",
                    503: "SERVICE_UNAVAILABLE", 504: "GATEWAY_TIMEOUT"}.get(status, f"HTTP_{status}")
            if not message and raw and parsed is None:
                message = redact(raw[:200].decode("utf-8", errors="replace").strip())
        response = {
            "Error": {"Code": code, "Message": message, "Details": details, "Problem": problem},
            "ResponseMetadata": {"RequestId": request_id, "HTTPStatusCode": status, "HTTPHeaders": headers,
                                 "RetryAttempts": retries, "RetryAfter": retry_after},
        }
        if isinstance(parsed, dict):
            response["Body"] = parsed
        cls = self.exceptions.from_code(str(code), status)
        return cls(response, op.name, service_name=self._model.service_name)


def _is_json(headers: Mapping[str, str], strict: bool = False) -> bool:
    """Whether the body is JSON (``strict``: only when the answer says so)."""
    ctype = ""
    for k, v in headers.items():
        if k.lower() == "content-type":
            ctype = v.lower()
    return "json" in ctype or (not ctype and not strict)


def _transport_error(exc: Exception, url: str) -> HTTPClientError:
    if isinstance(exc, httpx.ConnectTimeout):
        return ConnectTimeoutError(endpoint_url=url, error=type(exc).__name__)
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        return ReadTimeoutError(endpoint_url=url, error=type(exc).__name__)
    if isinstance(exc, httpx.ConnectError):
        return EndpointConnectionError(endpoint_url=url, error=redact(str(exc)) or type(exc).__name__)
    return HTTPClientError(error=f"{type(exc).__name__}: {redact(str(exc))}")


def build_http_client(config: ResolvedConfig) -> httpx.Client:
    """The ``httpx.Client`` a client uses: its timeouts, pool, CA bundle and proxy."""
    import ssl

    verify: Any = True
    if config.ca_bundle:
        verify = ssl.create_default_context(cafile=config.ca_bundle)
    timeout = httpx.Timeout(connect=config.connect_timeout, read=config.read_timeout,
                            write=config.read_timeout, pool=config.connect_timeout)
    limits = httpx.Limits(max_connections=config.max_pool_connections,
                          max_keepalive_connections=config.max_pool_connections)
    kwargs: Dict[str, Any] = {"timeout": timeout, "limits": limits, "verify": verify, "follow_redirects": False,
                              "trust_env": True}
    proxy = (config.proxies or {}).get("https") if config.proxies else None
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


__all__ = ["BaseClient", "ClientMeta", "build_http_client", "user_agent", "AccessToken"]
