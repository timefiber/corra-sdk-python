"""Settings for Corra's MCP servers, from code, the environment and the active profile.

The Warehouse MCP values come from the workload's **Identity** panel in the Corra Data Warehouse
Corra Data Warehouse (Warehouse MCP > Connect a workload): the Audience (MCP endpoint URL) and the Client ID.
The private key stays with the workload; only its path is configured.

==================================  ======================================  ===================================
Setting                             Environment                             ``~/.corra/config`` key
==================================  ======================================  ===================================
Warehouse MCP endpoint (Audience)   ``CORRA_MCP_WAREHOUSE_URL``             ``mcp_warehouse_url``
Client ID (``wid_...``)             ``CORRA_MCP_WAREHOUSE_CLIENT_ID``       ``mcp_warehouse_client_id``
Private key file (PEM)              ``CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE``  ``mcp_warehouse_private_key_file``
Signing algorithm                   ``CORRA_MCP_WAREHOUSE_SIGNING_ALGORITHM``  ``mcp_warehouse_signing_algorithm``
Scope                               ``CORRA_MCP_WAREHOUSE_SCOPE``           ``mcp_warehouse_scope``
mTLS client certificate (PEM)       ``CORRA_MCP_WAREHOUSE_CLIENT_CERT_FILE``  ``mcp_warehouse_client_cert_file``
mTLS certificate key (PEM)          ``CORRA_MCP_WAREHOUSE_CLIENT_CERT_KEY_FILE``  ``mcp_warehouse_client_cert_key_file``
Capabilities MCP server URL         ``CORRA_MCP_CAPABILITIES_URL``          ``mcp_capabilities_url``
==================================  ======================================  ===================================

Code wins over the environment, the environment over the profile (``CORRA_PROFILE``, else
``default``). The CA bundle and timeouts are the SDK's usual ``CORRA_CA_BUNDLE``,
``CORRA_CONNECT_TIMEOUT`` and ``CORRA_READ_TIMEOUT`` (or ``ca_bundle``, ``connect_timeout``,
``read_timeout``).
"""
from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from ..configloader import load_profiles
from ..exceptions import InvalidConfigError, ProfileNotFoundError

#: Setting -> (environment variable, config key).
WAREHOUSE_SETTINGS: Dict[str, tuple] = {
    "url": ("CORRA_MCP_WAREHOUSE_URL", "mcp_warehouse_url"),
    "client_id": ("CORRA_MCP_WAREHOUSE_CLIENT_ID", "mcp_warehouse_client_id"),
    "private_key_file": ("CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE", "mcp_warehouse_private_key_file"),
    "signing_algorithm": ("CORRA_MCP_WAREHOUSE_SIGNING_ALGORITHM", "mcp_warehouse_signing_algorithm"),
    "scope": ("CORRA_MCP_WAREHOUSE_SCOPE", "mcp_warehouse_scope"),
    "client_cert_file": ("CORRA_MCP_WAREHOUSE_CLIENT_CERT_FILE", "mcp_warehouse_client_cert_file"),
    "client_cert_key_file": ("CORRA_MCP_WAREHOUSE_CLIENT_CERT_KEY_FILE", "mcp_warehouse_client_cert_key_file"),
    "ca_bundle": ("CORRA_CA_BUNDLE", "ca_bundle"),
    "connect_timeout": ("CORRA_CONNECT_TIMEOUT", "connect_timeout"),
    "read_timeout": ("CORRA_READ_TIMEOUT", "read_timeout"),
}
CAPABILITIES_URL = ("CORRA_MCP_CAPABILITIES_URL", "mcp_capabilities_url")

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 60.0


@dataclass(frozen=True)
class WarehouseMcpSettings:
    """Where a workload's Warehouse MCP endpoint is and how it proves who it is."""

    url: str
    client_id: str
    private_key_file: Optional[str] = None
    signing_algorithm: Optional[str] = None
    scope: Optional[str] = None
    client_cert_file: Optional[str] = None
    client_cert_key_file: Optional[str] = None
    ca_bundle: Optional[str] = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT

    @property
    def mtls(self) -> bool:
        """Client-certificate authentication: a certificate is set and no private key."""
        return bool(self.client_cert_file) and not self.private_key_file

    def ssl_context(self) -> Optional[ssl.SSLContext]:
        """TLS settings for the MCP and token requests (CA bundle, client certificate), or None for the defaults."""
        if not self.ca_bundle and not self.client_cert_file:
            return None
        context = ssl.create_default_context(cafile=self.ca_bundle) if self.ca_bundle else ssl.create_default_context()
        if self.client_cert_file:
            try:
                context.load_cert_chain(self.client_cert_file, self.client_cert_key_file)
            except (OSError, ssl.SSLError) as exc:
                raise InvalidConfigError(error_msg=f"Cannot load the Warehouse MCP client certificate "
                                                   f"{self.client_cert_file!r}: {exc}") from None
        return context


def _profile(session: Any, profile: Optional[str], env: Mapping[str, str]) -> Dict[str, Any]:
    if session is not None and profile is None:
        return dict(session.profile_settings)
    name = profile or env.get("CORRA_PROFILE") or "default"
    profiles = load_profiles(env)
    if profile and name not in profiles["config"] and name not in profiles["credentials"]:
        raise ProfileNotFoundError(profile=name)
    return dict(profiles["config"].get(name, {}))


def _environment(session: Any, env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    if env is not None:
        return env
    session_env = getattr(session, "_env", None)
    return session_env if isinstance(session_env, Mapping) else os.environ


def resolve_warehouse_settings(*, session: Any = None, profile: Optional[str] = None,
                               env: Optional[Mapping[str, str]] = None, **overrides: Any) -> WarehouseMcpSettings:
    """The Warehouse MCP settings: ``overrides`` (code), then the environment, then the profile.

    ``session`` is a :class:`corra.Session` whose profile and environment to use.
    """
    unknown = set(overrides) - set(WAREHOUSE_SETTINGS)
    if unknown:
        raise TypeError(f"unknown Warehouse MCP setting(s): {', '.join(sorted(unknown))}")
    environ = _environment(session, env)
    settings = _profile(session, profile, environ)
    values: Dict[str, Any] = {}
    for name, (variable, key) in WAREHOUSE_SETTINGS.items():
        value = overrides.get(name)
        if value is None:
            value = environ.get(variable) or settings.get(key)
        values[name] = value if value not in ("",) else None
    for name in ("url", "client_id"):
        if not values[name]:
            variable = WAREHOUSE_SETTINGS[name][0]
            raise InvalidConfigError(error_msg=f"No Warehouse MCP {name.replace('_', ' ')}: pass {name}=..., set "
                                               f"{variable}, or add {WAREHOUSE_SETTINGS[name][1]} to ~/.corra/config "
                                               "(the workload's Identity panel in Corra Data Warehouse shows it).")
    if not values["private_key_file"] and not values["client_cert_file"]:
        raise InvalidConfigError(error_msg="No Warehouse MCP credential: set CORRA_MCP_WAREHOUSE_PRIVATE_KEY_FILE "
                                           "(the private key whose public JWK the workload registered), or "
                                           "CORRA_MCP_WAREHOUSE_CLIENT_CERT_FILE for a client certificate.")
    for name, default in (("connect_timeout", DEFAULT_CONNECT_TIMEOUT), ("read_timeout", DEFAULT_READ_TIMEOUT)):
        try:
            values[name] = float(values[name]) if values[name] is not None else default
        except (TypeError, ValueError):
            raise InvalidConfigError(error_msg=f"{name} must be a number of seconds, not {values[name]!r}.") from None
    return WarehouseMcpSettings(**values)


def resolve_capabilities_url(url: Optional[str] = None, *, session: Any = None, profile: Optional[str] = None,
                             env: Optional[Mapping[str, str]] = None) -> str:
    """The Capabilities MCP server URL: ``url``, ``CORRA_MCP_CAPABILITIES_URL`` or ``mcp_capabilities_url``."""
    if url:
        return url
    environ = _environment(session, env)
    value = environ.get(CAPABILITIES_URL[0]) or _profile(session, profile, environ).get(CAPABILITIES_URL[1])
    if not value:
        raise InvalidConfigError(error_msg="No Capabilities MCP server URL: pass it, set CORRA_MCP_CAPABILITIES_URL, "
                                           "or add mcp_capabilities_url to ~/.corra/config (Corra Data Warehouse's "
                                           "Capabilities MCP page lists the Server URLs).")
    return str(value)
