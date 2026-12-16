"""``warehouse_client()``: a workload's connection to the Corra Warehouse MCP in a few lines.

::

    import asyncio
    from corra.mcp import warehouse_client

    async def main():
        async with warehouse_client() as warehouse:        # CORRA_MCP_WAREHOUSE_* or the profile
            datasets = await warehouse.list_datasets()
            result = await warehouse.query_metric(metric_id="loan_disbursements",
                                                  time_range={"start": "2026-01-01", "end": "2026-10-31"},
                                                  grain="month")

    asyncio.run(main())

It opens the official MCP Python SDK's client over Streamable HTTP with :class:`WarehouseAuth`
(``private_key_jwt`` client credentials, token cache and renewal), and adds one typed method per
tool (generated from the server's catalogue, :mod:`corra.mcp.warehouse_contract`) that returns the
tool's structured result and raises the SDK's exceptions when the call is refused or fails. The
MCP client itself is ``warehouse.session`` for anything else (an agent framework that takes an MCP
session, ``list_tools``, ``complete``...).
"""
from __future__ import annotations

import datetime as _dt
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional

import anyio
import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

from .._version import __version__
from ..exceptions import ClientError, CorraError
from .auth import WarehouseAuth
from .exceptions import McpProtocolError, tool_error
from .settings import WarehouseMcpSettings, resolve_warehouse_settings
from .warehouse_contract import JOB_TOOLS, PROMPT_ARGUMENTS, Tool, WarehouseTools

#: JSON-RPC code of the Warehouse MCP's "not accepting calls" answer (HTTP 503 with Retry-After).
NOT_SERVING = -32000


def _jsonable(value: Any) -> Any:
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _protocol_error(error: MCPError) -> CorraError:
    if error.code == NOT_SERVING:
        return tool_error("", "ENDPOINT_NOT_SERVING", error.message, {"jsonrpc_code": error.code})
    return McpProtocolError(message=f"The Warehouse MCP refused the request ({error.code}): {error.message}",
                            code=error.code, data=error.data)


class WarehouseMcpClient(WarehouseTools):
    """A connected Warehouse MCP client: typed tool methods plus resources and prompts.

    Made by :func:`warehouse_client`. ``session`` is the official SDK's ``mcp.Client``.
    """

    def __init__(self, session: Client, auth: WarehouseAuth) -> None:
        self.session = session
        self.auth = auth

    async def call_tool(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Call any tool by name: its structured result, or the mapped exception when refused or failed."""
        try:
            result = await self.session.call_tool(name, _jsonable(dict(arguments or {})))
        except MCPError as exc:
            raise _protocol_error(exc) from None
        document = result.structured_content if isinstance(result.structured_content, dict) else None
        if result.is_error:
            if document is None:
                text = " ".join(getattr(block, "text", "") for block in result.content).strip()
                raise tool_error(name, "INVALID_ARGUMENTS", text or "The tool's arguments were refused.", {})
            if document.get("denied"):
                details = {k: v for k, v in document.items() if k not in ("schema", "untrusted_text")}
                raise tool_error(name, str(document.get("reason") or "denied"),
                                 str(document.get("reason_label") or "Refused by policy."), details)
            raise tool_error(name, str(document.get("code") or "FAILED"), str(document.get("message") or ""),
                             {k: v for k, v in document.items() if k not in ("schema", "untrusted_text")})
        if document is None:
            text = "".join(getattr(block, "text", "") for block in result.content)
            try:
                parsed = json.loads(text[text.index("{"):]) if "{" in text else {}
            except ValueError:
                parsed = {}
            document = parsed if isinstance(parsed, dict) else {}
        return document

    async def _call_tool(self, name: str, arguments: Dict[str, Any], *, wait: bool = False,
                         max_wait_seconds: float = 300.0) -> Dict[str, Any]:
        document = await self.call_tool(name, {k: v for k, v in arguments.items() if v is not None})
        if not wait or name not in JOB_TOOLS:
            return document
        return await self.wait_for_query_job(document, max_wait_seconds=max_wait_seconds)

    async def wait_for_query_job(self, document: Dict[str, Any], *, max_wait_seconds: float = 300.0) -> Dict[str, Any]:
        """Poll ``get_query_job`` while ``document`` is a running job (as often as the server asks).

        Answers the finished result; a failed job raises its error code (``QUERY_JOB_FAILED`` if it
        names none), a cancelled one ``QUERY_JOB_CANCELLED``, and still running after
        ``max_wait_seconds`` raises :class:`~corra.exceptions.WaiterError` (the job keeps running:
        collect it later with ``get_query_job``).
        """
        from ..exceptions import WaiterError

        deadline = anyio.current_time() + max_wait_seconds
        while isinstance(document.get("job"), dict) and document["job"].get("status") == "running":
            job = document["job"]
            if anyio.current_time() >= deadline:
                raise WaiterError(name="query_job", reason=f"job {job.get('job_id')} still running after "
                                                           f"{max_wait_seconds:g} s", last_response=document)
            delay = (job.get("poll_after_ms") or 1000) / 1000
            await anyio.sleep(min(delay, max(0.0, deadline - anyio.current_time())))
            document = await self.call_tool(Tool.GET_QUERY_JOB, {"job_id": job["job_id"]})
        job = document.get("job")
        if isinstance(job, dict) and job.get("status") not in (None, "succeeded"):
            error: Dict[str, Any] = job["error"] if isinstance(job.get("error"), dict) else {}
            status = job.get("status")
            code = "QUERY_JOB_CANCELLED" if status == "cancelled" else str(error.get("code") or "QUERY_JOB_FAILED")
            raise tool_error(str(document.get("tool") or Tool.QUERY_METRIC), code,
                             str(error.get("message") or f"Query job {job.get('job_id')} {status}."), {"job": job})
        return document

    async def read_resource(self, uri: str) -> Dict[str, Any]:
        """Read a resource (``warehouse://metrics`` ...) as its JSON document."""
        try:
            result = await self.session.read_resource(uri)
        except MCPError as exc:
            raise _protocol_error(exc) from None
        text = "".join(getattr(item, "text", "") or "" for item in result.contents)
        document = json.loads(text) if text else {}
        return document if isinstance(document, dict) else {"contents": document}

    async def get_prompt(self, name: str, **arguments: Any) -> List[Dict[str, Any]]:
        """Render a prompt (``metric_trend``, ``compare_periods``): its messages as role + text."""
        expected = PROMPT_ARGUMENTS.get(name)
        if expected is not None and set(arguments) != set(expected):
            raise ValueError(f"{name} takes {', '.join(expected)}")
        try:
            result = await self.session.get_prompt(name, {k: str(_jsonable(v)) for k, v in arguments.items()})
        except MCPError as exc:
            raise _protocol_error(exc) from None
        return [{"role": m.role, "text": getattr(m.content, "text", "")} for m in result.messages]

    async def list_tool_names(self) -> List[str]:
        """The tools this workload may call (``tools/list`` is per workload)."""
        try:
            listing = await self.session.list_tools()
        except MCPError as exc:
            raise _protocol_error(exc) from None
        return [tool.name for tool in listing.tools]


def _unwrap(exc: BaseException) -> Optional[BaseException]:
    """The SDK error inside an exception group the MCP transport's task group raised, if any."""
    if isinstance(exc, (ClientError, CorraError)):
        return exc
    for inner in getattr(exc, "exceptions", ()) or ():
        found = _unwrap(inner)
        if found is not None:
            return found
    return None


@asynccontextmanager
async def warehouse_client(
    url: Optional[str] = None,
    *,
    client_id: Optional[str] = None,
    private_key_file: Optional[str] = None,
    signing_algorithm: Optional[str] = None,
    scope: Optional[str] = None,
    client_cert_file: Optional[str] = None,
    client_cert_key_file: Optional[str] = None,
    session: Any = None,
    profile: Optional[str] = None,
    settings: Optional[WarehouseMcpSettings] = None,
    auth: Optional[WarehouseAuth] = None,
    http_client: Optional[httpx2.AsyncClient] = None,
) -> AsyncIterator[WarehouseMcpClient]:
    """Connect to a Warehouse MCP endpoint as a workload (an ``async with`` block).

    Settings not passed come from the environment (``CORRA_MCP_WAREHOUSE_*``) and the profile
    (``session``'s, ``profile``, ``CORRA_PROFILE`` or ``default``): see :mod:`corra.mcp.settings`.
    The token is fetched before the MCP session opens, so credential and discovery problems raise
    here as the SDK's exceptions (:class:`~corra.exceptions.InvalidClientError`,
    :class:`~corra.mcp.exceptions.UnauthorizedClientError`, :class:`~corra.mcp.McpDiscoveryError` ...).

    ``http_client`` (advanced) is an ``httpx2.AsyncClient`` to use; its ``auth`` is replaced.
    """
    if settings is None:
        settings = resolve_warehouse_settings(
            session=session, profile=profile, url=url, client_id=client_id, private_key_file=private_key_file,
            signing_algorithm=signing_algorithm, scope=scope, client_cert_file=client_cert_file,
            client_cert_key_file=client_cert_key_file)
    auth = auth or WarehouseAuth.from_settings(settings)
    owned = http_client is None
    if http_client is None:
        context = settings.ssl_context()
        http_client = httpx2.AsyncClient(
            timeout=httpx2.Timeout(settings.read_timeout, connect=settings.connect_timeout),
            verify=context if context is not None else True)
    http_client.auth = auth
    try:
        await auth.aget_token(http_client)
        info = Implementation(name="corra-sdk-python", version=__version__)
        try:
            async with Client(streamable_http_client(auth.url, http_client=http_client),
                              client_info=info) as mcp_client:
                yield WarehouseMcpClient(mcp_client, auth)
        except BaseException as exc:  # an SDK error raised inside the transport's task group
            inner = _unwrap(exc)
            if inner is not None and inner is not exc:
                raise inner from None
            raise
    finally:
        if owned:
            await http_client.aclose()
