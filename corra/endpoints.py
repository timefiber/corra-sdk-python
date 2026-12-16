"""Where each product and the Corra account token endpoint live in a region (Corra cell).

=====================  ==============================================================
Corra Intelligence     ``https://{cell}.corra.timefiber.co/v1/analytics``
Corra Data Warehouse   ``https://{cell}-console.corra.timefiber.co/api/public``
Corra DBaaS            ``https://{cell}-dbaas-api.corra.timefiber.co``
Token endpoint         ``https://{cell}-id.corra.timefiber.co/oauth2/token``
=====================  ==============================================================

Cell ``ng`` is Nigeria (production, AWS Lagos). The templates come from each contract's
``servers`` entry. Plain ``http://`` is refused except to a loopback address (local tests).
"""
from __future__ import annotations

import ipaddress
from typing import Optional
from urllib.parse import urlsplit

from .exceptions import InvalidEndpointError, NoRegionError

DEFAULT_TOKEN_URL_TEMPLATE = "https://{cell}-id.corra.timefiber.co/oauth2/token"


def _is_loopback(host: str) -> bool:
    if host in ("localhost",) or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise InvalidEndpointError(url=url, reason="it must be an https:// URL with a host")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise InvalidEndpointError(url=url, reason="plain http is allowed only to localhost; use https")
    if parts.username or parts.password:
        raise InvalidEndpointError(url=url, reason="credentials in the URL are not allowed")
    if parts.query or parts.fragment:
        raise InvalidEndpointError(url=url, reason="it must not have a query or fragment")
    return url.rstrip("/")


def service_endpoint(template: str, region: Optional[str], override: Optional[str]) -> str:
    if override:
        return check_url(override)
    if not region:
        raise NoRegionError()
    return check_url(template.replace("{cell}", region))


def token_endpoint(template: Optional[str], region: Optional[str], override: Optional[str]) -> str:
    if override:
        return check_url(override)
    if not region:
        raise NoRegionError()
    return check_url((template or DEFAULT_TOKEN_URL_TEMPLATE).replace("{cell}", region))
