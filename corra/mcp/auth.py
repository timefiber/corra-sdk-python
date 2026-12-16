"""``WarehouseAuth``: an ``httpx2.Auth`` that signs in a workload to the Corra Warehouse MCP.

OAuth 2.1 client credentials, the workload proving itself with ``private_key_jwt`` (or, where the
endpoint offers it, a client certificate). On the first request it discovers the endpoint's
authorization server, signs a client assertion, asks the discovered token endpoint for an access
token for exactly this endpoint (``resource``) and adds it as a bearer token. The token is cached
and reused until less than a minute (or half its lifetime) is left, then renewed with a new
assertion; one renewal runs at a time (single-flight). When the endpoint answers ``401`` (a revoked
or expired token) the token is dropped, a new one fetched and the request sent once more.

Token and discovery requests go through the same ``httpx2`` client as the MCP requests, so its TLS
settings (CA bundle, client certificate) and transport apply to them too.

Use it with the official MCP Python SDK's Streamable HTTP transport::

    auth = WarehouseAuth.from_settings(resolve_warehouse_settings())
    async with httpx2.AsyncClient(auth=auth) as http, \\
            mcp.Client(streamable_http_client(auth.url, http_client=http)) as client:
        ...

or simply :func:`corra.mcp.warehouse_client`, which does this for you.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Dict, Generator, Optional
from urllib.parse import urlencode

import anyio
import httpx2

from .._logging import get_logger
from .assertion import CLIENT_ASSERTION_TYPE, SigningKey, client_assertion
from .discovery import Flow, McpEndpoint, canonical_url, check_warehouse, endpoint_flow, run_async, run_sync
from .exceptions import token_error
from .settings import WarehouseMcpSettings

logger = get_logger("corra.mcp")

#: Renew a token when fewer than this many seconds are left (or half its lifetime, if shorter).
REFRESH_MARGIN = 60.0
DEFAULT_EXPIRES_IN = 600.0


@dataclass
class WarehouseToken:
    """A Warehouse MCP access token (opaque to the SDK)."""

    value: str = field(repr=False)
    expires_at: float  # clock() deadline
    lifetime: float
    scope: Optional[str] = None

    def fresh(self, now: float) -> bool:
        return self.expires_at - now > min(REFRESH_MARGIN, self.lifetime / 2)


class WarehouseAuth(httpx2.Auth):
    """Client-credentials sign-in to one Warehouse MCP endpoint (see the module docstring).

    Args:
        url: the MCP endpoint, the workload's Audience (``https://<host>/mcp``).
        client_id: the workload's Client ID (``wid_...``).
        signing_key: its private key (:class:`~corra.mcp.assertion.SigningKey`); None for mTLS.
        scope: the scopes to ask for (default: every scope the workload holds).
        mtls: authenticate with the client certificate of the ``httpx2`` client instead of a key.
    """

    requires_request_body = True

    def __init__(self, url: str, client_id: str, signing_key: Optional[SigningKey] = None, *,
                 scope: Optional[str] = None, mtls: bool = False,
                 clock: Callable[[], float] = time.monotonic, wall_clock: Callable[[], float] = time.time) -> None:
        if signing_key is None and not mtls:
            raise ValueError("WarehouseAuth needs a signing_key, or mtls=True")
        self.url = canonical_url(url)
        self.client_id = client_id
        self.scope = scope
        self.mtls = mtls and signing_key is None
        self._key = signing_key
        self._clock = clock
        self._wall_clock = wall_clock
        self._endpoint: Optional[McpEndpoint] = None
        self._token: Optional[WarehouseToken] = None
        self._lock = threading.Lock()
        self._alock: Optional[anyio.Lock] = None

    @classmethod
    def from_settings(cls, settings: WarehouseMcpSettings, **kwargs: Any) -> "WarehouseAuth":
        key = None if settings.mtls else SigningKey.from_file(str(settings.private_key_file),
                                                              settings.signing_algorithm)
        return cls(settings.url, settings.client_id, key, scope=settings.scope, mtls=settings.mtls, **kwargs)

    @property
    def endpoint(self) -> Optional[McpEndpoint]:
        """The discovered endpoint (None before the first request)."""
        return self._endpoint

    @property
    def token(self) -> Optional[WarehouseToken]:
        """The cached access token, if any."""
        return self._token

    def invalidate(self) -> None:
        """Forget the cached token: the next request gets a new one."""
        self._token = None

    def __repr__(self) -> str:
        return f"WarehouseAuth(url={self.url!r}, client_id={self.client_id!r}, mtls={self.mtls})"

    # ── the token request (a generator of httpx2 requests; see discovery.py) ──────────────────

    def _token_flow(self) -> Flow:
        if self._endpoint is None:
            self._endpoint = check_warehouse((yield from endpoint_flow(self.url)), mtls=self.mtls)
        endpoint = self._endpoint
        form: Dict[str, str] = {"grant_type": "client_credentials"}
        if self.mtls:
            form["client_id"] = self.client_id
        else:
            assert self._key is not None
            form["client_assertion_type"] = CLIENT_ASSERTION_TYPE
            form["client_assertion"] = client_assertion(self._key, self.client_id, endpoint.issuer,
                                                        clock=self._wall_clock)
        form["resource"] = self.url
        if self.scope:
            form["scope"] = self.scope
        started = self._clock()
        response = yield httpx2.Request(
            "POST", endpoint.token_endpoint, content=urlencode(form).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        try:
            payload = json.loads(response.content) if response.content else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if response.status_code != 200 or not isinstance(payload.get("access_token"), str):
            logger.debug("token refused: client=%s status=%s error=%s", self.client_id, response.status_code,
                         payload.get("error"))
            raise token_error(response.status_code, payload, dict(response.headers))
        try:
            lifetime = float(payload.get("expires_in") or DEFAULT_EXPIRES_IN)
        except (TypeError, ValueError):
            lifetime = DEFAULT_EXPIRES_IN
        logger.debug("token: client=%s expires_in=%d scope=%s", self.client_id, int(lifetime), payload.get("scope"))
        return WarehouseToken(value=payload["access_token"], expires_at=started + lifetime, lifetime=lifetime,
                              scope=payload.get("scope"))

    def _current(self) -> Optional[WarehouseToken]:
        token = self._token
        return token if token is not None and token.fresh(self._clock()) else None

    # ── sync ──────────────────────────────────────────────────────────────────────────────────

    def _sync_token(self, stale: Optional[WarehouseToken] = None) -> Generator[httpx2.Request, httpx2.Response,
                                                                                WarehouseToken]:
        with self._lock:
            if stale is not None and self._token is stale:
                self._token = None
            token = self._current()
            if token is None:
                flow = self._token_flow()
                try:
                    request = next(flow)
                    while True:
                        response = yield request
                        response.read()
                        request = flow.send(response)
                except StopIteration as done:
                    token = self._token = done.value
        return token

    def sync_auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        request.read()
        token = yield from self._sync_token()
        request.headers["Authorization"] = f"Bearer {token.value}"
        response = yield request
        if response.status_code == 401:
            token = yield from self._sync_token(stale=token)
            request.headers["Authorization"] = f"Bearer {token.value}"
            yield request

    def get_token(self, http_client: Optional[httpx2.Client] = None) -> WarehouseToken:
        """The access token (cached, or a new one), synchronously."""
        token = self._current()
        if token is not None:
            return token
        if http_client is None:
            with httpx2.Client(timeout=30.0) as client:
                return self.get_token(client)
        with self._lock:
            token = self._current()
            if token is None:
                token = self._token = run_sync(self._token_flow(), http_client)
        return token

    # ── async ─────────────────────────────────────────────────────────────────────────────────

    def _async_lock(self) -> anyio.Lock:
        if self._alock is None:
            self._alock = anyio.Lock()
        return self._alock

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        await request.aread()
        token = self._current()
        stale: Optional[WarehouseToken] = None
        for attempt in range(2):
            if token is None:
                async with self._async_lock():
                    if stale is not None and self._token is stale:
                        self._token = None
                    token = self._current()
                    if token is None:
                        flow = self._token_flow()
                        try:
                            token_request = next(flow)
                            while True:
                                token_response = yield token_request
                                await token_response.aread()
                                token_request = flow.send(token_response)
                        except StopIteration as done:
                            token = self._token = done.value
            assert token is not None
            request.headers["Authorization"] = f"Bearer {token.value}"
            response = yield request
            if response.status_code != 401 or attempt:
                return
            stale, token = token, None

    async def aget_token(self, http_client: Optional[httpx2.AsyncClient] = None) -> WarehouseToken:
        """The access token (cached, or a new one), asynchronously."""
        token = self._current()
        if token is not None:
            return token
        if http_client is None:
            async with httpx2.AsyncClient(timeout=30.0) as client:
                return await self.aget_token(client)
        async with self._async_lock():
            token = self._current()
            if token is None:
                token = self._token = await run_async(self._token_flow(), http_client)
        return token
