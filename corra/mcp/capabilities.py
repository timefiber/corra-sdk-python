"""Helpers for the Corra Capabilities MCP (an assistant acting as a person).

The Capabilities MCP lets an approved assistant (an MCP host) use Corra **as a person**, inside one
Corra workspace, with that person's consent: OAuth 2.1 authorization code with PKCE, the person
reviewing the request in Corra Data Warehouse and signing in to Corra on Corra's own pages. There is
no headless sign-in: a program cannot consent for a person, so the SDK has no token helper here.
A host uses its MCP SDK's own OAuth client (for example ``mcp.client.auth.OAuthClientProvider``)
with the documents below; the integrator reference of the Capabilities MCP describes the flow,
client identity (client ID metadata document, pre-registered or registered client), consent,
tools and errors.

What the SDK does offer: the server URL of a workspace and discovery of the endpoint's
authorization server.
"""
from __future__ import annotations

import re
from typing import Optional

import httpx2

from .discovery import McpEndpoint, canonical_url, endpoint_flow, run_async, run_sync
from .exceptions import McpDiscoveryError
from .settings import resolve_capabilities_url

#: The scope the Capabilities MCP issues (tools are granted by consent, not scopes).
SCOPE = "corra.capabilities"
_WORKSPACE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def capabilities_server_url(origin: Optional[str] = None, workspace_id: Optional[str] = None) -> str:
    """The Capabilities MCP server URL: ``{origin}/mcp``, or a workspace's own ``{origin}/mcp/w/{workspace_id}``.

    ``origin`` defaults to ``CORRA_MCP_CAPABILITIES_URL`` (or ``mcp_capabilities_url``); any path on
    it is replaced. A workspace URL fixes the workspace: the consent page shows it and Corra's
    sign-in refuses any other. Corra Data Warehouse's Capabilities MCP page lists each workspace's URL.
    """
    base = canonical_url(resolve_capabilities_url(origin))
    origin_only = re.sub(r"^(https?://[^/]+).*$", r"\1", base)
    if workspace_id is None:
        return f"{origin_only}/mcp"
    if not _WORKSPACE_ID.match(workspace_id):
        raise ValueError(f"{workspace_id!r} is not a Corra workspace ID")
    return f"{origin_only}/mcp/w/{workspace_id}"


def _check(endpoint: McpEndpoint) -> McpEndpoint:
    server = endpoint.authorization_server
    if not server.authorization_endpoint:
        raise McpDiscoveryError(url=endpoint.issuer, reason="no authorization_endpoint")
    if server.code_challenge_methods_supported and "S256" not in server.code_challenge_methods_supported:
        raise McpDiscoveryError(url=endpoint.issuer, reason="PKCE S256 is not offered")
    return endpoint


def discover_capabilities(url: Optional[str] = None, *, http_client: Optional[httpx2.Client] = None) -> McpEndpoint:
    """Discover a Capabilities MCP endpoint's authorization server (authorize, token, registration,
    revocation endpoints; scopes; PKCE methods). ``url`` is a server URL (``/mcp`` or ``/mcp/w/{id}``)."""
    target = resolve_capabilities_url(url)
    if http_client is not None:
        return _check(run_sync(endpoint_flow(target), http_client))
    with httpx2.Client(timeout=30.0) as client:
        return _check(run_sync(endpoint_flow(target), client))


async def adiscover_capabilities(url: Optional[str] = None, *,
                                 http_client: Optional[httpx2.AsyncClient] = None) -> McpEndpoint:
    """:func:`discover_capabilities`, asynchronously."""
    target = resolve_capabilities_url(url)
    if http_client is not None:
        return _check(await run_async(endpoint_flow(target), http_client))
    async with httpx2.AsyncClient(timeout=30.0) as client:
        return _check(await run_async(endpoint_flow(target), client))
