"""Endpoint discovery for Corra's MCP servers (RFC 9728 protected-resource metadata, then RFC 8414
authorization-server metadata).

Both servers answer a request without a valid token ``401`` with a ``resource_metadata`` pointer;
the SDK reads the same documents up front instead:

1. ``GET {origin}/.well-known/oauth-protected-resource{path}`` (``/mcp`` ->
   ``/.well-known/oauth-protected-resource/mcp``): its ``resource`` must be the endpoint URL and
   its first ``authorization_servers`` entry is the issuer;
2. ``GET {issuer origin}/.well-known/oauth-authorization-server{issuer path}``: its ``issuer`` must
   be exactly that issuer; ``token_endpoint`` is where tokens come from.

The discovery steps are generators that yield ``httpx2`` requests and receive the answers, so the
same code runs synchronously, asynchronously and inside an ``httpx2.Auth`` flow (through the
caller's own client: its TLS settings, client certificate and transport).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Generator, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx2

from .exceptions import McpDiscoveryError

Flow = Generator[httpx2.Request, httpx2.Response, Any]

PRIVATE_KEY_JWT = "private_key_jwt"
SELF_SIGNED_TLS_CLIENT_AUTH = "self_signed_tls_client_auth"


def canonical_url(url: str) -> str:
    """Lower-case scheme and host, no trailing slash, no query or fragment (the servers' RFC 8707 rule)."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise McpDiscoveryError(url=url, reason="not an absolute http(s) URL")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def _origin(url: str) -> Tuple[str, str]:
    parts = urlsplit(canonical_url(url))
    return f"{parts.scheme}://{parts.netloc}", parts.path


def protected_resource_metadata_url(resource_url: str) -> str:
    """The RFC 9728 metadata URL of an MCP endpoint (path insertion)."""
    origin, path = _origin(resource_url)
    return f"{origin}/.well-known/oauth-protected-resource{path}"


def authorization_server_metadata_url(issuer: str) -> str:
    """The RFC 8414 metadata URL of an issuer (path insertion)."""
    origin, path = _origin(issuer)
    return f"{origin}/.well-known/oauth-authorization-server{path}"


@dataclass(frozen=True)
class AuthorizationServerMetadata:
    """The parts of an RFC 8414 document the SDK uses (``raw`` holds all of it)."""

    issuer: str
    token_endpoint: str
    authorization_endpoint: Optional[str] = None
    registration_endpoint: Optional[str] = None
    revocation_endpoint: Optional[str] = None
    scopes_supported: Tuple[str, ...] = ()
    grant_types_supported: Tuple[str, ...] = ()
    token_endpoint_auth_methods_supported: Tuple[str, ...] = ()
    token_endpoint_auth_signing_alg_values_supported: Tuple[str, ...] = ()
    code_challenge_methods_supported: Tuple[str, ...] = ()
    tls_client_certificate_bound_access_tokens: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class McpEndpoint:
    """An MCP endpoint and its authorization server, as discovered."""

    resource: str
    issuer: str
    resource_scopes_supported: Tuple[str, ...]
    authorization_server: AuthorizationServerMetadata

    @property
    def token_endpoint(self) -> str:
        return self.authorization_server.token_endpoint

    @property
    def mtls(self) -> bool:
        """Whether the endpoint offers client-certificate (mTLS) authentication."""
        server = self.authorization_server
        return server.tls_client_certificate_bound_access_tokens or (
            SELF_SIGNED_TLS_CLIENT_AUTH in server.token_endpoint_auth_methods_supported)


def _strings(value: Any) -> Tuple[str, ...]:
    return tuple(str(v) for v in value) if isinstance(value, list) else ()


def _json(url: str, response: httpx2.Response) -> Dict[str, Any]:
    if response.status_code != 200:
        raise McpDiscoveryError(url=url, reason=f"HTTP {response.status_code}")
    try:
        document = json.loads(response.content)
    except ValueError:
        raise McpDiscoveryError(url=url, reason="the answer is not JSON") from None
    if not isinstance(document, dict):
        raise McpDiscoveryError(url=url, reason="the answer is not a JSON object")
    return document


def _get(url: str) -> httpx2.Request:
    return httpx2.Request("GET", url, headers={"Accept": "application/json"})


def endpoint_flow(resource_url: str) -> Flow:
    """Discover an MCP endpoint (a generator; see the module docstring). Returns :class:`McpEndpoint`."""
    resource = canonical_url(resource_url)
    prm_url = protected_resource_metadata_url(resource)
    prm = _json(prm_url, (yield _get(prm_url)))
    advertised = prm.get("resource")
    if not isinstance(advertised, str) or canonical_url(advertised) != resource:
        raise McpDiscoveryError(url=prm_url, reason=f"the metadata is for resource {advertised!r}, not {resource!r}")
    servers: List[str] = list(_strings(prm.get("authorization_servers")))
    if not servers:
        raise McpDiscoveryError(url=prm_url, reason="no authorization_servers")
    issuer = servers[0]
    as_url = authorization_server_metadata_url(issuer)
    doc = _json(as_url, (yield _get(as_url)))
    if not isinstance(doc.get("issuer"), str) or doc["issuer"].rstrip("/") != issuer.rstrip("/"):
        raise McpDiscoveryError(url=as_url, reason=f"issuer {doc.get('issuer')!r} is not {issuer!r}")
    if not isinstance(doc.get("token_endpoint"), str):
        raise McpDiscoveryError(url=as_url, reason="no token_endpoint")
    canonical_url(doc["token_endpoint"])

    def opt(name: str) -> Optional[str]:
        value = doc.get(name)
        return value if isinstance(value, str) else None

    server = AuthorizationServerMetadata(
        issuer=doc["issuer"], token_endpoint=doc["token_endpoint"],
        authorization_endpoint=opt("authorization_endpoint"), registration_endpoint=opt("registration_endpoint"),
        revocation_endpoint=opt("revocation_endpoint"), scopes_supported=_strings(doc.get("scopes_supported")),
        grant_types_supported=_strings(doc.get("grant_types_supported")),
        token_endpoint_auth_methods_supported=_strings(doc.get("token_endpoint_auth_methods_supported")),
        token_endpoint_auth_signing_alg_values_supported=_strings(
            doc.get("token_endpoint_auth_signing_alg_values_supported")),
        code_challenge_methods_supported=_strings(doc.get("code_challenge_methods_supported")),
        tls_client_certificate_bound_access_tokens=doc.get("tls_client_certificate_bound_access_tokens") is True,
        raw=doc)
    return McpEndpoint(resource=resource, issuer=doc["issuer"],
                       resource_scopes_supported=_strings(prm.get("scopes_supported")), authorization_server=server)


def check_warehouse(endpoint: McpEndpoint, *, mtls: bool) -> McpEndpoint:
    """Refuse an authorization server that cannot issue a workload's client-credentials token."""
    server = endpoint.authorization_server
    url = authorization_server_metadata_url(endpoint.issuer)
    if server.grant_types_supported and "client_credentials" not in server.grant_types_supported:
        raise McpDiscoveryError(url=url, reason="the authorization server does not offer client_credentials")
    method = SELF_SIGNED_TLS_CLIENT_AUTH if mtls else PRIVATE_KEY_JWT
    if server.token_endpoint_auth_methods_supported and method not in server.token_endpoint_auth_methods_supported:
        raise McpDiscoveryError(url=url, reason=f"the token endpoint does not take {method} (it takes "
                                                f"{', '.join(server.token_endpoint_auth_methods_supported)})")
    return endpoint


def run_sync(flow: Flow, client: httpx2.Client) -> Any:
    """Drive a discovery or token flow with a synchronous client."""
    try:
        request = next(flow)
        while True:
            request = flow.send(client.send(request, auth=None))
    except StopIteration as done:
        return done.value


async def run_async(flow: Flow, client: httpx2.AsyncClient) -> Any:
    """Drive a discovery or token flow with an asynchronous client."""
    try:
        request = next(flow)
        while True:
            response = await client.send(request, auth=None)
            await response.aread()
            request = flow.send(response)
    except StopIteration as done:
        return done.value


def discover_warehouse(url: str, *, mtls: bool = False, http_client: Optional[httpx2.Client] = None) -> McpEndpoint:
    """Discover a Warehouse MCP endpoint (the workload's Audience, ``https://<host>/mcp``)."""
    if http_client is not None:
        return check_warehouse(run_sync(endpoint_flow(url), http_client), mtls=mtls)
    with httpx2.Client(timeout=30.0) as client:
        return check_warehouse(run_sync(endpoint_flow(url), client), mtls=mtls)


async def adiscover_warehouse(url: str, *, mtls: bool = False,
                              http_client: Optional[httpx2.AsyncClient] = None) -> McpEndpoint:
    """:func:`discover_warehouse`, asynchronously."""
    if http_client is not None:
        return check_warehouse(await run_async(endpoint_flow(url), http_client), mtls=mtls)
    async with httpx2.AsyncClient(timeout=30.0) as client:
        return check_warehouse(await run_async(endpoint_flow(url), client), mtls=mtls)
