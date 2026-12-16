"""Use Corra from an AI agent: the Corra MCP servers (``pip install "corra[mcp]"``).

- **Warehouse MCP** (machine workloads): :func:`warehouse_client` connects a workload with OAuth
  client credentials (``private_key_jwt``, or a client certificate where offered), discovers the
  token endpoint, caches and renews the access token (:class:`WarehouseAuth`, an ``httpx2.Auth``
  for the official MCP Python SDK) and offers one typed method per tool. Tool, resource and prompt
  names: :mod:`corra.mcp.warehouse_contract`.
- **Capabilities MCP** (an assistant acting as a person, with their consent): no headless flow;
  :func:`capabilities_server_url` and :func:`discover_capabilities` help a host's own OAuth client.

Settings: :mod:`corra.mcp.settings` (``CORRA_MCP_*`` environment variables, ``mcp_*`` profile keys).
"""
from __future__ import annotations

try:
    import httpx2  # noqa: F401
    import mcp  # noqa: F401
except ImportError as exc:  # pragma: no cover - exercised without the extra
    raise ImportError("corra.mcp needs the official MCP Python SDK: pip install \"corra[mcp]\"") from exc

from .assertion import SigningKey, client_assertion
from .auth import WarehouseAuth, WarehouseToken
from .capabilities import adiscover_capabilities, capabilities_server_url, discover_capabilities
from .discovery import AuthorizationServerMetadata, McpEndpoint, adiscover_warehouse, discover_warehouse
from .exceptions import McpDiscoveryError, McpProtocolError
from .settings import WarehouseMcpSettings, resolve_capabilities_url, resolve_warehouse_settings
from .warehouse import WarehouseMcpClient, warehouse_client
from .warehouse_contract import Prompt, Resource, ResourceTemplate, Tool

__all__ = [
    "AuthorizationServerMetadata", "McpDiscoveryError", "McpEndpoint", "McpProtocolError", "Prompt", "Resource",
    "ResourceTemplate", "SigningKey", "Tool", "WarehouseAuth", "WarehouseMcpClient", "WarehouseMcpSettings",
    "WarehouseToken", "adiscover_capabilities", "adiscover_warehouse", "capabilities_server_url", "client_assertion",
    "discover_capabilities", "discover_warehouse", "resolve_capabilities_url", "resolve_warehouse_settings",
    "warehouse_client",
]
