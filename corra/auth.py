"""Bearer tokens from the Corra account: OAuth 2.0 client credentials, one token per product.

``POST https://{cell}-id.corra.timefiber.co/oauth2/token`` with
``grant_type=client_credentials&resource=urn:corra:api:<product>`` and HTTP Basic client
authentication (``client_secret_basic``: the key ID and the secret, each form-urlencoded first,
RFC 6749 section 2.3.1). The answer is a bearer token that lives 900 seconds.

Tokens are cached per (token endpoint, product resource, access key) for the whole process, so
every client and thread using the same key shares one token. A token is renewed when fewer
than 60 seconds are left, or after the service refuses it (``401``): the call is then repeated
once with a new token. Renewal is single-flight: one thread fetches, the others wait for it.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import quote

from ._logging import get_logger, kv, short_key_id
from .credentials import Credentials
from .exceptions import (
    ClientError,
    InvalidClientError,
    InvalidTargetError,
    TokenRequestError,
    category_for_status,
)

logger = get_logger("corra.auth")

#: Renew a token this many seconds before it expires.
REFRESH_WINDOW = 60.0
DEFAULT_EXPIRES_IN = 900.0


@dataclass
class AccessToken:
    value: str = field(repr=False)
    expires_at: float  # time.monotonic() deadline
    scope: Optional[str] = None
    _claims: Optional[Dict[str, Any]] = field(default=None, repr=False)

    def remaining(self, clock: Callable[[], float] = time.monotonic) -> float:
        return self.expires_at - clock()

    def claims(self) -> Dict[str, Any]:
        """The token's claims, read WITHOUT verifying it (only to learn e.g. its ``org``).

        The services verify tokens; the SDK treats them as opaque and uses this only for
        conveniences such as the default Corra DBaaS organisation header.
        """
        if self._claims is None:
            claims: Dict[str, Any] = {}
            parts = self.value.split(".")
            if len(parts) == 3:
                try:
                    padded = parts[1] + "=" * (-len(parts[1]) % 4)
                    decoded = json.loads(base64.urlsafe_b64decode(padded.encode()))
                    if isinstance(decoded, dict):
                        claims = decoded
                except (ValueError, TypeError):
                    claims = {}
            self._claims = claims
        return self._claims


CacheKey = Tuple[str, str, str]

_CACHE: Dict[CacheKey, AccessToken] = {}
_LOCKS: Dict[CacheKey, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def clear_token_cache() -> None:
    """Forget every cached token (tests; after revoking a key in-process)."""
    with _LOCKS_GUARD:
        _CACHE.clear()


def _lock_for(key: CacheKey) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


class TokenProvider:
    """Gets, caches and renews the bearer token for one key and one product resource.

    ``fetch`` performs the token request and returns ``(status, headers, body_bytes)``; the
    client supplies it so the request uses the client's own connection pool, TLS settings and
    retry policy.
    """

    def __init__(
        self,
        credentials: Credentials,
        resource: str,
        token_url: str,
        fetch: Callable[[str, Dict[str, str], bytes], Tuple[int, Dict[str, str], bytes]],
        *,
        clock: Callable[[], float] = time.monotonic,
        refresh_window: float = REFRESH_WINDOW,
    ) -> None:
        self.credentials = credentials
        self.resource = resource
        self.token_url = token_url
        self._fetch = fetch
        self._clock = clock
        self._refresh_window = refresh_window
        self._key: CacheKey = (token_url, resource, credentials.fingerprint)

    def get_token(self, force_refresh: bool = False) -> AccessToken:
        token = _CACHE.get(self._key)
        if not force_refresh and token is not None and token.remaining(self._clock) > self._refresh_window:
            return token
        with _lock_for(self._key):
            current = _CACHE.get(self._key)
            # Another thread may have renewed it while this one waited for the lock.
            if current is not None and current is not token and current.remaining(self._clock) > self._refresh_window:
                return current
            if not force_refresh and current is not None and current.remaining(self._clock) > self._refresh_window:
                return current
            fresh = self._request()
            _CACHE[self._key] = fresh
            return fresh

    def invalidate(self, token: AccessToken) -> None:
        """Drop ``token`` from the cache (only if it is still the cached one)."""
        with _lock_for(self._key):
            if _CACHE.get(self._key) is token:
                del _CACHE[self._key]

    def _request(self) -> AccessToken:
        creds = self.credentials
        user = quote(creds.access_key_id, safe="")
        password = quote(creds.secret_access_key, safe="")
        basic = base64.b64encode(f"{user}:{password}".encode()).decode()
        headers = {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        body = f"grant_type=client_credentials&resource={quote(self.resource, safe='')}".encode()
        started = self._clock()
        status, resp_headers, raw = self._fetch(self.token_url, headers, body)
        lower = {k.lower(): v for k, v in resp_headers.items()}
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            payload = {}
        if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
            raise self._error(status, payload if isinstance(payload, dict) else {}, lower)
        expires_in = payload.get("expires_in")
        try:
            lifetime = float(expires_in) if expires_in is not None else DEFAULT_EXPIRES_IN
        except (TypeError, ValueError):
            lifetime = DEFAULT_EXPIRES_IN
        logger.debug("token: %s", kv(resource=self.resource, key=short_key_id(creds.access_key_id),
                                     expires_in=int(lifetime), ms=int((self._clock() - started) * 1000)))
        return AccessToken(value=str(payload["access_token"]), expires_at=started + lifetime,
                           scope=payload.get("scope"))

    def _error(self, status: int, payload: Dict[str, Any], headers: Dict[str, str]) -> ClientError:
        code = str(payload.get("error") or ("http_%d" % status))
        if not isinstance(payload.get("error"), str):
            # A product-style envelope from a proxy or a newer endpoint.
            error_value = payload.get("error")
            inner: Dict[str, Any] = error_value if isinstance(error_value, dict) else {}
            code = str(inner.get("code") or code)
        message = str(payload.get("error_description") or payload.get("message") or "")
        request_id = headers.get("x-request-id") or headers.get("corra-request-id")
        response = {
            "Error": {"Code": code, "Message": message or f"The token endpoint answered HTTP {status}.",
                      "Details": {}},
            "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": request_id,
                                 "HTTPHeaders": headers},
        }
        if code == "invalid_client":
            cls: type = InvalidClientError
        elif code == "invalid_target":
            cls = InvalidTargetError
        else:
            base = category_for_status(status)
            cls = type(f"Token{base.__name__}", (TokenRequestError, base), {})
        return cls(response, "GetToken", service_name="corra-account")
