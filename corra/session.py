"""Sessions: credentials and configuration shared by the clients made from them."""
from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Mapping, Optional, overload

from ._logging import get_logger
from .config import Config, resolve
from .configloader import load_profiles
from .credentials import Credentials, resolve_credentials
from .endpoints import service_endpoint, token_endpoint
from .exceptions import ProfileNotFoundError, UnknownServiceError
from .model import available_services, load_service_model

if TYPE_CHECKING:  # pragma: no cover
    from .services.datawarehouse.client import DataWarehouseClient
    from .services.dbaas.client import DBaaSClient
    from .services.intelligence.client import IntelligenceClient

logger = get_logger("corra.session")


class Session:
    """Where clients get their credentials, region and profile settings, like ``boto3.Session``.

    Args:
        access_key_id: an access key ID (prefer the credential chain to keys in code).
        secret_access_key: its secret access key.
        profile_name: the profile in ``~/.corra/credentials`` and ``~/.corra/config``
            (default: ``CORRA_PROFILE``, then ``default``).
        region_name: the Corra region (cell), e.g. ``"ng"``. ``cell`` is accepted as a synonym.
    """

    def __init__(
        self,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        profile_name: Optional[str] = None,
        region_name: Optional[str] = None,
        *,
        cell: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._profile_explicit = profile_name is not None
        self.profile_name = profile_name or self._env.get("CORRA_PROFILE") or "default"
        self.region_name_arg = region_name or cell
        self._profiles = load_profiles(self._env)
        if self._profile_explicit and not self._profile_exists(self.profile_name):
            raise ProfileNotFoundError(profile=self.profile_name)
        if (not self._profile_explicit and self._env.get("CORRA_PROFILE")
                and not self._profile_exists(self.profile_name)):
            raise ProfileNotFoundError(profile=self.profile_name)
        self._credentials: Optional[Credentials] = None

    def _profile_exists(self, name: str) -> bool:
        return name in self._profiles["config"] or name in self._profiles["credentials"]

    @property
    def available_profiles(self) -> List[str]:
        return sorted(set(self._profiles["config"]) | set(self._profiles["credentials"]))

    @property
    def profile_settings(self) -> Dict[str, Any]:
        """The active profile's settings from ``~/.corra/config``."""
        return dict(self._profiles["config"].get(self.profile_name, {}))

    @property
    def region_name(self) -> Optional[str]:
        value = (self.region_name_arg or self._env.get("CORRA_REGION")
                 or self.profile_settings.get("region"))
        return str(value) if value else None

    def get_available_services(self) -> List[str]:
        return list(available_services())

    def get_credentials(self) -> Credentials:
        """The access key the chain finds (raises :class:`~corra.exceptions.NoCredentialsError`)."""
        if self._credentials is None:
            self._credentials = resolve_credentials(
                access_key_id=self._access_key_id,
                secret_access_key=self._secret_access_key,
                profile=self.profile_name,
                profile_explicit=self._profile_explicit,
                credentials_profiles=self._profiles["credentials"],
                config_profile=self._profiles["config"].get(self.profile_name),
                env=self._env,
            )
        return self._credentials

    @overload
    def client(self, service_name: Literal['datawarehouse'], region_name: Optional[str] = ...,
               endpoint_url: Optional[str] = ..., config: Optional[Config] = ...,
               access_key_id: Optional[str] = ..., secret_access_key: Optional[str] = ...,
               api_version: Optional[str] = ..., cell: Optional[str] = ...,
               http_client: Any = ...) -> "DataWarehouseClient": ...

    @overload
    def client(self, service_name: Literal['intelligence'], region_name: Optional[str] = ...,
               endpoint_url: Optional[str] = ..., config: Optional[Config] = ...,
               access_key_id: Optional[str] = ..., secret_access_key: Optional[str] = ...,
               api_version: Optional[str] = ..., cell: Optional[str] = ...,
               http_client: Any = ...) -> "IntelligenceClient": ...

    @overload
    def client(self, service_name: Literal['dbaas'], region_name: Optional[str] = ...,
               endpoint_url: Optional[str] = ..., config: Optional[Config] = ...,
               access_key_id: Optional[str] = ..., secret_access_key: Optional[str] = ...,
               api_version: Optional[str] = ..., cell: Optional[str] = ...,
               http_client: Any = ...) -> "DBaaSClient": ...

    @overload
    def client(self, service_name: str, region_name: Optional[str] = ...,
               endpoint_url: Optional[str] = ..., config: Optional[Config] = ...,
               access_key_id: Optional[str] = ..., secret_access_key: Optional[str] = ...,
               api_version: Optional[str] = ..., cell: Optional[str] = ...,
               http_client: Any = ...) -> Any: ...

    def client(  # type: ignore[misc]
        self,
        service_name: str,
        region_name: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        config: Optional[Config] = None,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        api_version: Optional[str] = None,
        cell: Optional[str] = None,
        http_client: Any = None,
    ) -> Any:
        """A low-level client for one Corra product.

        Args:
            service_name: ``"intelligence"``, ``"datawarehouse"`` or ``"dbaas"``.
            region_name: the Corra region (cell), e.g. ``"ng"``; ``cell`` is a synonym.
            endpoint_url: the product's endpoint, for private connectivity or tests.
            config: a :class:`~corra.config.Config` with advanced settings.
            access_key_id: an access key ID for this client only.
            secret_access_key: its secret.
            api_version: the API version (dated) to use; default the newest the SDK has.
            http_client: an ``httpx.Client`` to share (advanced; the SDK makes one otherwise).
        """
        if service_name not in available_services():
            raise UnknownServiceError(service_name=service_name, known=", ".join(available_services()))
        model = load_service_model(service_name, api_version)
        module = importlib.import_module(f"corra.services.{service_name}")
        resolved = resolve(
            service_name,
            config=config,
            region_name=region_name or cell or self.region_name_arg,
            endpoint_url=endpoint_url,
            profile_settings=self.profile_settings,
            env=self._env,
        )
        if access_key_id or secret_access_key:
            credentials = resolve_credentials(access_key_id=access_key_id, secret_access_key=secret_access_key)
        else:
            credentials = self.get_credentials()
        endpoint = service_endpoint(model.metadata["endpoint_template"], resolved.region, resolved.endpoint_url)
        token_url = token_endpoint(model.metadata.get("token_url_template"), resolved.region, resolved.token_url)
        logger.debug("client %s: region=%s endpoint=%s (%s) credentials=%s", service_name, resolved.region,
                     endpoint, resolved.sources.get("endpoint_url", "template"), credentials)
        return module.Client(service_model=model, config=resolved, credentials=credentials,
                             endpoint_url=endpoint, token_url=token_url, http_client=http_client)

    def __repr__(self) -> str:
        return f"Session(profile_name={self.profile_name!r}, region_name={self.region_name!r})"
