"""Client configuration: :class:`Config` and how settings are resolved.

Every setting can come from code, the environment or the config file; the SDK uses the first it
finds in that order, then the default:

==========================  ===================================  =============================  ==================
Setting                     Environment variable                 Config file key                Default
==========================  ===================================  =============================  ==================
region                      ``CORRA_REGION``                    ``region``                     none: required
endpoint URL                ``CORRA_ENDPOINT_URL_<PRODUCT>``,     ``endpoint_url``               the product's
                            ``CORRA_ENDPOINT_URL``                                              endpoint in region
token URL (Corra account)   ``CORRA_ENDPOINT_URL_ACCOUNT``       n/a                            the region's
                                                                                                Corra account
retry mode                  ``CORRA_RETRY_MODE``                 ``retry_mode``                 ``standard``
maximum attempts            ``CORRA_MAX_ATTEMPTS``               ``max_attempts``               5
connect timeout (s)         ``CORRA_CONNECT_TIMEOUT``            ``connect_timeout``            10
read timeout (s)            ``CORRA_READ_TIMEOUT``               ``read_timeout``               60
CA bundle                   ``CORRA_CA_BUNDLE``                  ``ca_bundle``                  system/certifi
organisation (DBaaS)        ``CORRA_ORGANISATION_ID``            ``organisation_id``            the token's ``org``
planned operations          ``CORRA_ENABLE_PLANNED_OPERATIONS``  ``enable_planned_operations``  off
==========================  ===================================  =============================  ==================

``<PRODUCT>`` is ``INTELLIGENCE``, ``DATAWAREHOUSE`` or ``DBAAS``. In code the token URL is
``Config(token_url=...)``.

A product's nested block in the config file (``datawarehouse = ...``) wins over the profile's
own keys for that product's clients.
"""
from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from .exceptions import InvalidConfigError, InvalidRegionError

DEFAULTS: Dict[str, Any] = {
    "retry_mode": "standard",
    "max_attempts": 5,
    "connect_timeout": 10.0,
    "read_timeout": 60.0,
    "max_pool_connections": 10,
    "max_retry_after": 120.0,
    "enable_planned_operations": False,
}

RETRY_MODES = ("standard", "adaptive")
REGION_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$|^[a-z]$")

_UNSET = object()


class Config:
    """Advanced settings for a client, like ``botocore.config.Config``.

    Args:
        region_name: the Corra region (cell), e.g. ``"ng"`` (Nigeria).
        retries: ``{"mode": "standard" | "adaptive", "max_attempts": int}``. ``max_attempts``
            counts the first attempt (default 5).
        connect_timeout: seconds to wait for a connection (default 10).
        read_timeout: seconds to wait for data on an open connection (default 60).
        ca_bundle: a PEM file of certificate authorities to trust (a corporate TLS-inspecting
            proxy's CA). Certificate checks can never be turned off.
        proxies: ``{"https": "http://proxy:3128"}``; by default ``HTTPS_PROXY``/``NO_PROXY``.
        user_agent_extra: text appended to the ``User-Agent`` header.
        max_pool_connections: connections kept open per client (default 10).
        organisation_id: the Corra organisation (Corra DBaaS ``Corra-Organisation`` header).
            Default: the organisation the access key's token names.
        token_url: override the Corra account token endpoint (private connectivity).
        enable_planned_operations: call operations the contracts list as *planned* instead of
            raising :class:`~corra.exceptions.OperationNotAvailableError`.
        max_retry_after: the longest ``Retry-After`` (seconds) the SDK waits out before a
            retry; a longer one raises the throttling error at once (default 120).
    """

    OPTIONS = (
        "region_name", "retries", "connect_timeout", "read_timeout", "ca_bundle", "proxies",
        "user_agent_extra", "max_pool_connections", "organisation_id", "token_url",
        "enable_planned_operations", "max_retry_after",
    )

    def __init__(self, **kwargs: Any) -> None:
        unknown = set(kwargs) - set(self.OPTIONS)
        if unknown:
            raise TypeError(f"Got unexpected keyword argument(s) {', '.join(sorted(unknown))}")
        self._user_provided: Dict[str, Any] = {}
        for name in self.OPTIONS:
            value = kwargs.get(name, None)
            setattr(self, name, value)
            if name in kwargs and value is not None:
                self._user_provided[name] = value
        retries = self._user_provided.get("retries")
        if retries is not None:
            if not isinstance(retries, Mapping):
                raise InvalidConfigError(error_msg="retries must be a dict like {'mode': 'standard', 'max_attempts': 5}")
            bad = set(retries) - {"mode", "max_attempts", "total_max_attempts"}
            if bad:
                raise InvalidConfigError(error_msg=f"Unknown retries setting(s): {', '.join(sorted(bad))}")
            if "mode" in retries and retries["mode"] not in RETRY_MODES:
                raise InvalidConfigError(error_msg=f"retries mode must be one of {RETRY_MODES}")

    def merge(self, other: Optional["Config"]) -> "Config":
        """A new Config: this one's settings, overridden by ``other``'s."""
        merged = dict(self._user_provided)
        if other is not None:
            for key, value in other._user_provided.items():
                if key == "retries" and isinstance(merged.get("retries"), Mapping):
                    merged["retries"] = {**merged["retries"], **value}
                else:
                    merged[key] = copy.copy(value)
        return Config(**merged)

    def __repr__(self) -> str:
        inner = ", ".join(f"{k}={v!r}" for k, v in self._user_provided.items())
        return f"Config({inner})"


def _bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    raise InvalidConfigError(error_msg=f"{name} must be true or false, not {value!r}")


def _number(value: Any, name: str, kind: type = float, minimum: float = 0) -> Any:
    try:
        number = kind(value)
    except (TypeError, ValueError):
        raise InvalidConfigError(error_msg=f"{name} must be a number, not {value!r}") from None
    if number < minimum:
        raise InvalidConfigError(error_msg=f"{name} must be at least {minimum}")
    return number


def validate_region(region: str) -> str:
    if not isinstance(region, str) or not REGION_PATTERN.match(region):
        raise InvalidRegionError(region=region)
    return region


@dataclass
class ResolvedConfig:
    """The settings one client uses, after code > environment > config file > default."""

    service_name: str
    region: Optional[str]
    endpoint_url: Optional[str]
    token_url: Optional[str]
    retry_mode: str
    max_attempts: int
    connect_timeout: float
    read_timeout: float
    ca_bundle: Optional[str]
    proxies: Optional[Dict[str, str]]
    user_agent_extra: Optional[str]
    max_pool_connections: int
    organisation_id: Optional[str]
    enable_planned_operations: bool
    max_retry_after: float
    sources: Dict[str, str] = field(default_factory=dict)


def resolve(
    service_name: str,
    *,
    config: Optional[Config],
    region_name: Optional[str],
    endpoint_url: Optional[str],
    profile_settings: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
) -> ResolvedConfig:
    """Resolve every setting for one client."""
    env = os.environ if env is None else env
    user = config._user_provided if config is not None else {}
    product_block = profile_settings.get(service_name)
    product: Mapping[str, Any] = product_block if isinstance(product_block, Mapping) else {}
    sources: Dict[str, str] = {}

    def pick(name: str, code_value: Any, env_names: tuple, file_key: Optional[str]) -> Any:
        if code_value is not None:
            sources[name] = "code"
            return code_value
        for env_name in env_names:
            if env.get(env_name):
                sources[name] = f"env:{env_name}"
                return env[env_name]
        if file_key:
            if file_key in product and not isinstance(product[file_key], Mapping):
                sources[name] = f"config:{service_name}.{file_key}"
                return product[file_key]
            if file_key in profile_settings and not isinstance(profile_settings[file_key], Mapping):
                sources[name] = f"config:{file_key}"
                return profile_settings[file_key]
        if name in DEFAULTS:
            sources[name] = "default"
            return DEFAULTS[name]
        return None

    retries = user.get("retries") or {}
    upper = service_name.upper()
    region = pick("region", region_name or user.get("region_name"), ("CORRA_REGION",), "region")
    if region is not None:
        region = validate_region(str(region).strip())
    endpoint = pick("endpoint_url", endpoint_url, (f"CORRA_ENDPOINT_URL_{upper}", "CORRA_ENDPOINT_URL"), "endpoint_url")
    token_url = pick("token_url", user.get("token_url"), ("CORRA_ENDPOINT_URL_ACCOUNT",), None)
    mode = str(pick("retry_mode", retries.get("mode"), ("CORRA_RETRY_MODE",), "retry_mode"))
    if mode not in RETRY_MODES:
        raise InvalidConfigError(error_msg=f"retry_mode must be one of {RETRY_MODES}, not {mode!r}")
    max_attempts = _number(
        pick("max_attempts", retries.get("total_max_attempts") or retries.get("max_attempts"),
             ("CORRA_MAX_ATTEMPTS",), "max_attempts"),
        "max_attempts", int, 1)
    connect_timeout = _number(pick("connect_timeout", user.get("connect_timeout"), ("CORRA_CONNECT_TIMEOUT",),
                                   "connect_timeout"), "connect_timeout")
    read_timeout = _number(pick("read_timeout", user.get("read_timeout"), ("CORRA_READ_TIMEOUT",), "read_timeout"),
                           "read_timeout")
    ca_bundle = pick("ca_bundle", user.get("ca_bundle"), ("CORRA_CA_BUNDLE",), "ca_bundle")
    if ca_bundle is not None:
        ca_bundle = os.path.expanduser(str(ca_bundle))
        if not os.path.isfile(ca_bundle):
            raise InvalidConfigError(error_msg=f"ca_bundle {ca_bundle!r} is not a file")
    organisation = pick("organisation_id", user.get("organisation_id"), ("CORRA_ORGANISATION_ID",), "organisation_id")
    planned = _bool(pick("enable_planned_operations", user.get("enable_planned_operations"),
                         ("CORRA_ENABLE_PLANNED_OPERATIONS",), "enable_planned_operations"),
                    "enable_planned_operations")
    pool = _number(pick("max_pool_connections", user.get("max_pool_connections"), (), "max_pool_connections"),
                   "max_pool_connections", int, 1)
    max_retry_after = _number(pick("max_retry_after", user.get("max_retry_after"), (), "max_retry_after"),
                              "max_retry_after")
    return ResolvedConfig(
        service_name=service_name,
        region=region,
        endpoint_url=str(endpoint) if endpoint else None,
        token_url=str(token_url) if token_url else None,
        retry_mode=mode,
        max_attempts=max_attempts,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        ca_bundle=ca_bundle,
        proxies=user.get("proxies"),
        user_agent_extra=user.get("user_agent_extra"),
        max_pool_connections=pool,
        organisation_id=str(organisation) if organisation else None,
        enable_planned_operations=planned,
        max_retry_after=max_retry_after,
        sources=sources,
    )
