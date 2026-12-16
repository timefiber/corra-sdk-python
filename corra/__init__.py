"""Corra SDK for Python: clients for Corra Intelligence, Corra Data Warehouse and Corra DBaaS.

::

    import corra

    dw = corra.client("datawarehouse")             # credentials and region from the chain
    upload = dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")

    session = corra.Session(profile_name="uploads", region_name="ng")
    ai = session.client("intelligence")
"""
from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Literal, Optional, overload

from ._logging import set_stream_logger
from ._version import __version__
from .config import Config
from .exceptions import CorraDeprecationWarning
from .objects import JSON_NULL
from .session import Session

if TYPE_CHECKING:  # pragma: no cover
    from .services.datawarehouse.client import DataWarehouseClient
    from .services.dbaas.client import DBaaSClient
    from .services.intelligence.client import IntelligenceClient

__all__ = ["Config", "CorraDeprecationWarning", "JSON_NULL", "Session", "__version__", "client", "set_stream_logger",
           "setup_default_session"]

DEFAULT_SESSION: Optional[Session] = None
_DEFAULT_LOCK = threading.Lock()


def setup_default_session(**kwargs: Any) -> Session:
    """Replace the session ``corra.client`` uses (arguments as for :class:`Session`)."""
    global DEFAULT_SESSION
    with _DEFAULT_LOCK:
        DEFAULT_SESSION = Session(**kwargs)
        return DEFAULT_SESSION


def _get_default_session() -> Session:
    global DEFAULT_SESSION
    with _DEFAULT_LOCK:
        if DEFAULT_SESSION is None:
            DEFAULT_SESSION = Session()
        return DEFAULT_SESSION


@overload
def client(service_name: Literal['datawarehouse'], region_name: Optional[str] = ...,
           *, profile: Optional[str] = ..., **kwargs: Any) -> "DataWarehouseClient": ...

@overload
def client(service_name: Literal['intelligence'], region_name: Optional[str] = ...,
           *, profile: Optional[str] = ..., **kwargs: Any) -> "IntelligenceClient": ...

@overload
def client(service_name: Literal['dbaas'], region_name: Optional[str] = ...,
           *, profile: Optional[str] = ..., **kwargs: Any) -> "DBaaSClient": ...

@overload
def client(service_name: str, region_name: Optional[str] = ...,
           *, profile: Optional[str] = ..., **kwargs: Any) -> Any: ...


def client(service_name: str, region_name: Optional[str] = None, *, profile: Optional[str] = None,
           **kwargs: Any) -> Any:  # type: ignore[misc]
    """A client for ``"intelligence"``, ``"datawarehouse"`` or ``"dbaas"``.

    Uses the default session (credential chain, ``CORRA_PROFILE``, ``CORRA_REGION``), or a
    session for ``profile`` when given. Other arguments as for :meth:`Session.client`
    (``region_name``/``cell``, ``endpoint_url``, ``config``, ``access_key_id``,
    ``secret_access_key``).
    """
    session = Session(profile_name=profile) if profile else _get_default_session()
    return session.client(service_name, region_name, **kwargs)
