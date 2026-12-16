"""Errors of the MCP add-on, in the SDK's own families.

- The Warehouse MCP token endpoint answers RFC 6749 errors; each ``error`` is a
  :class:`~corra.exceptions.TokenRequestError` that also derives from its category
  (``invalid_client`` -> :class:`~corra.exceptions.InvalidClientError`, an
  :class:`~corra.exceptions.AuthenticationError`; ``unauthorized_client`` ->
  :class:`UnauthorizedClientError`, an :class:`~corra.exceptions.AccessDeniedError`; ...).
- A tool call the Warehouse MCP refused (a deny event) or that failed raises a class per code under
  the same eight categories as every Corra product (``BudgetReachedError`` is a
  :class:`~corra.exceptions.ThrottlingError`, ``MetricOutOfScopeError`` an
  :class:`~corra.exceptions.AccessDeniedError`, ``DownstreamUnavailableError`` a
  :class:`~corra.exceptions.ServiceUnavailableError`); ``code`` is the server's ``reason`` or
  ``code`` and ``details`` the rest of its document (``deny_event_id``, ``policy``,
  ``missing_scope``, ``budget_resets_at``, ``call_id``).
- Discovery problems (metadata missing, not JSON, or for another resource or issuer) are
  :class:`McpDiscoveryError`, a :class:`~corra.exceptions.CorraError`: no service refused anything.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Type

from ..exceptions import (
    AccessDeniedError,
    ClientError,
    ClientExceptions,
    CorraError,
    InvalidClientError,
    InvalidTargetError,
    ServiceUnavailableError,
    TokenRequestError,
    ValidationError,
    category_for_status,
)

#: The service name on errors raised for Warehouse MCP calls.
WAREHOUSE_MCP_SERVICE = "warehouse-mcp"


class McpDiscoveryError(CorraError):
    """The MCP endpoint's OAuth metadata could not be read or does not fit the endpoint."""

    fmt = "Warehouse MCP discovery failed at {url}: {reason}"


class McpProtocolError(CorraError):
    """The MCP server answered a JSON-RPC error (an unknown resource, a prompt's arguments)."""

    fmt = "{message}"


class InvalidRequestError(TokenRequestError, ValidationError):
    """``invalid_request``: the token request is malformed."""


class InvalidScopeError(TokenRequestError, ValidationError):
    """``invalid_scope``: ``scope`` was sent without ``warehouse:metrics``."""


class UnsupportedGrantTypeError(TokenRequestError, ValidationError):
    """``unsupported_grant_type``: only ``client_credentials`` is accepted."""


class UnauthorizedClientError(TokenRequestError, AccessDeniedError):
    """``unauthorized_client``: the workload has not passed its bounded test yet."""


class TemporarilyUnavailableError(TokenRequestError, ServiceUnavailableError):
    """``temporarily_unavailable``: the endpoint is draining, drained or paused (see ``retry_after``)."""


TOKEN_ERRORS: Dict[str, Type[ClientError]] = {
    "invalid_client": InvalidClientError,
    "invalid_target": InvalidTargetError,
    "invalid_request": InvalidRequestError,
    "invalid_scope": InvalidScopeError,
    "unsupported_grant_type": UnsupportedGrantTypeError,
    "unauthorized_client": UnauthorizedClientError,
    "temporarily_unavailable": TemporarilyUnavailableError,
}


def token_error(status: int, payload: Mapping[str, Any], headers: Mapping[str, str]) -> ClientError:
    """The exception for a refused token request (never carries the assertion)."""
    lower = {k.lower(): v for k, v in headers.items()}
    code = payload.get("error") if isinstance(payload.get("error"), str) else f"http_{status}"
    message = str(payload.get("error_description") or f"The Warehouse MCP token endpoint answered HTTP {status}.")
    retry_after: Optional[float] = None
    try:
        retry_after = float(lower["retry-after"]) if "retry-after" in lower else None
    except ValueError:
        retry_after = None
    response = {
        "Error": {"Code": code, "Message": message, "Details": {}},
        "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": lower.get("x-request-id"),
                             "HTTPHeaders": dict(lower), "RetryAfter": retry_after},
    }
    cls = TOKEN_ERRORS.get(str(code))
    if cls is None:
        base = category_for_status(status)
        cls = type(f"Token{base.__name__}", (TokenRequestError, base), {})
    return cls(response, "GetToken", service_name=WAREHOUSE_MCP_SERVICE)


#: Each refusal or failure code a tool result can carry, with its category (docs/REFERENCE.md,
#: "Errors and refusals"). A code not listed falls back to :class:`ClientError`.
TOOL_ERROR_CODES: Dict[str, Dict[str, Any]] = {
    # denied: true (a deny event the tenant sees)
    "metric_out_of_scope": {"category": "AccessDenied"},
    "dataset_out_of_scope": {"category": "AccessDenied"},
    "dimension_not_allowed": {"category": "AccessDenied"},
    "dimension_restricted": {"category": "AccessDenied"},
    "column_not_selectable": {"category": "AccessDenied"},
    "small_cohort": {"category": "AccessDenied"},
    "budget_reached": {"category": "Throttling"},
    # failed: true
    "PRINCIPAL_NOT_READY": {"category": "ServiceUnavailable"},
    "DOWNSTREAM_UNAVAILABLE": {"category": "ServiceUnavailable"},
    "CUT_OFF": {"category": "ServiceUnavailable"},
    "ENDPOINT_NOT_SERVING": {"category": "ServiceUnavailable"},
    "NOT_FOUND": {"category": "ResourceNotFound"},
    "VALIDATION_FAILED": {"category": "Validation"},
    "SQL_REJECTED": {"category": "Validation"},
    "INVALID_ARGUMENTS": {"category": "Validation"},
    "QUERY_DENIED": {"category": "AccessDenied"},
    "TOOL_NOT_GRANTED": {"category": "AccessDenied"},
    "INSUFFICIENT_SCOPE": {"category": "AccessDenied"},
    "WORKLOAD_NOT_ACTIVE": {"category": "Authentication"},
    "WORKLOAD_EXPIRED": {"category": "Authentication"},
    "WORKLOAD_REVOKED": {"category": "Authentication"},
    "WORKLOAD_NOT_FOUND": {"category": "Authentication"},
    # a query job that ended without a result
    "QUERY_JOB_FAILED": {"category": "ServiceUnavailable"},
    "QUERY_JOB_CANCELLED": {"category": "Conflict"},
}

#: ``corra.mcp.exceptions.tool_errors.BudgetReachedError`` and the like (one class per code).
tool_errors = ClientExceptions(WAREHOUSE_MCP_SERVICE, TOOL_ERROR_CODES)
for _cls in tool_errors.codes.values():
    _cls.__module__ = __name__


def tool_error(tool: str, code: str, message: str, details: Mapping[str, Any]) -> ClientError:
    """The exception for one refused or failed tool call."""
    cls = tool_errors.from_code(code) if code in TOOL_ERROR_CODES else ClientError
    response = {"Error": {"Code": code, "Message": message, "Details": dict(details)},
                "ResponseMetadata": {"RequestId": details.get("call_id")}}
    return cls(response, tool, service_name=WAREHOUSE_MCP_SERVICE)


__all__ = [
    "InvalidRequestError", "InvalidScopeError", "McpDiscoveryError", "McpProtocolError", "TemporarilyUnavailableError",
    "UnauthorizedClientError", "UnsupportedGrantTypeError", "TOKEN_ERRORS", "TOOL_ERROR_CODES", "WAREHOUSE_MCP_SERVICE",
    "token_error", "tool_error", "tool_errors",
]
