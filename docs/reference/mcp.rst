Corra MCP servers (``corra[mcp]``)
==================================

Use Corra from an AI agent: the Warehouse MCP for machine workloads (OAuth client credentials with
``private_key_jwt``) and helpers for the Capabilities MCP (an assistant acting as a person, with
their consent). Install with ``pip install "corra[mcp]"``.

Warehouse MCP
-------------

.. autofunction:: corra.mcp.warehouse_client

.. autoclass:: corra.mcp.WarehouseMcpClient
   :members:
   :inherited-members:

.. automodule:: corra.mcp.auth
   :members: WarehouseAuth, WarehouseToken

.. automodule:: corra.mcp.settings
   :members: WarehouseMcpSettings, resolve_warehouse_settings, resolve_capabilities_url

.. automodule:: corra.mcp.assertion
   :members: SigningKey, client_assertion

Names (generated from the server's catalogue)
---------------------------------------------

.. automodule:: corra.mcp.warehouse_contract
   :members: Tool, Resource, ResourceTemplate, Prompt, PROTOCOL_VERSION

Discovery
---------

.. automodule:: corra.mcp.discovery
   :members: McpEndpoint, AuthorizationServerMetadata, discover_warehouse, adiscover_warehouse

Capabilities MCP
----------------

.. automodule:: corra.mcp.capabilities
   :members: capabilities_server_url, discover_capabilities, adiscover_capabilities

Errors
------

.. automodule:: corra.mcp.exceptions
   :members: McpDiscoveryError, McpProtocolError, InvalidRequestError, InvalidScopeError,
      UnsupportedGrantTypeError, UnauthorizedClientError, TemporarilyUnavailableError
