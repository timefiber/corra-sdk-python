"""Corra account access keys and the credential chain.

An access key is an access key ID (``CAK`` + 17 characters) and a secret access key (40
characters), created by an organisation admin in Corra home (Corra account > Organisation >
Access keys). The SDK looks for one in this order and uses the first complete key:

1. arguments in code (``access_key_id=...``, ``secret_access_key=...``);
2. the environment: ``CORRA_ACCESS_KEY_ID`` and ``CORRA_SECRET_ACCESS_KEY``;
3. the shared credentials file ``~/.corra/credentials`` (``CORRA_SHARED_CREDENTIALS_FILE``),
   profile ``CORRA_PROFILE`` or ``default``: ``corra_access_key_id`` and
   ``corra_secret_access_key``. A profile in ``~/.corra/config`` may hold them too, but the
   credentials file is the place for secrets.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import List, Mapping, Optional

from ._logging import get_logger, short_key_id
from .configloader import credentials_file_path, warn_if_exposed
from .exceptions import NoCredentialsError, PartialCredentialsError

logger = get_logger("corra.credentials")

ACCESS_KEY_ID_PATTERN = re.compile(r"^CAK[A-Z2-7]{17}$")


class Credentials:
    """An access key. ``repr()`` and ``str()`` never show the secret.

    Attributes:
        access_key_id: the access key ID.
        method: where it came from: ``explicit``, ``env``, ``shared-credentials-file`` or
            ``config-file``.
    """

    __slots__ = ("access_key_id", "_secret", "method")

    def __init__(self, access_key_id: str, secret_access_key: str, method: str = "explicit") -> None:
        if not access_key_id or not secret_access_key:
            raise PartialCredentialsError(provider=method,
                                          missing="access_key_id" if not access_key_id else "secret_access_key")
        self.access_key_id = str(access_key_id).strip()
        self._secret = str(secret_access_key).strip()
        self.method = method
        if not ACCESS_KEY_ID_PATTERN.match(self.access_key_id):
            # Not fatal: a future key format must not break old SDKs. The token endpoint decides.
            logger.debug("access key ID %s is not in the CAK… format", short_key_id(self.access_key_id))

    @property
    def secret_access_key(self) -> str:
        return self._secret

    @property
    def fingerprint(self) -> str:
        """A stable, non-reversible id for this key pair (token cache key; never logged)."""
        return hashlib.sha256(f"{self.access_key_id}\0{self._secret}".encode()).hexdigest()

    def __repr__(self) -> str:
        return f"Credentials(access_key_id={short_key_id(self.access_key_id)!r}, method={self.method!r})"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Credentials) and other.fingerprint == self.fingerprint

    def __hash__(self) -> int:
        return hash(self.fingerprint)

    def __reduce__(self):  # pragma: no cover - refuse to pickle a secret by accident
        raise TypeError("Credentials cannot be pickled")


def _pair(values: Mapping[str, object], id_key: str, secret_key: str, where: str) -> Optional[Credentials]:
    key_id = values.get(id_key)
    secret = values.get(secret_key)
    if not key_id and not secret:
        return None
    if not key_id or not secret:
        raise PartialCredentialsError(provider=where, missing=id_key if not key_id else secret_key)
    return Credentials(str(key_id), str(secret), where)


def resolve_credentials(
    *,
    access_key_id: Optional[str] = None,
    secret_access_key: Optional[str] = None,
    profile: Optional[str] = None,
    profile_explicit: bool = False,
    credentials_profiles: Optional[Mapping[str, Mapping[str, object]]] = None,
    config_profile: Optional[Mapping[str, object]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Credentials:
    """Walk the chain and return the first complete key, or raise :class:`NoCredentialsError`."""
    env = os.environ if env is None else env
    searched: List[str] = []

    if access_key_id or secret_access_key:
        if not (access_key_id and secret_access_key):
            raise PartialCredentialsError(provider="explicit",
                                          missing="access_key_id" if not access_key_id else "secret_access_key")
        logger.debug("credentials: explicit (%s)", short_key_id(access_key_id))
        return Credentials(access_key_id, secret_access_key, "explicit")
    searched.append("arguments")

    # A profile chosen in code means "use that profile", not the environment's key.
    if not profile_explicit:
        creds = _pair(env, "CORRA_ACCESS_KEY_ID", "CORRA_SECRET_ACCESS_KEY", "env")
        if creds:
            logger.debug("credentials: environment (%s)", short_key_id(creds.access_key_id))
            return creds
        searched.append("environment (CORRA_ACCESS_KEY_ID, CORRA_SECRET_ACCESS_KEY)")

    name = profile or "default"
    path = credentials_file_path(env)
    section = (credentials_profiles or {}).get(name)
    if section:
        creds = _pair(section, "corra_access_key_id", "corra_secret_access_key", "shared-credentials-file")
        if creds:
            warn_if_exposed(path)
            logger.debug("credentials: %s [%s] (%s)", path, name, short_key_id(creds.access_key_id))
            return creds
    searched.append(f"{path} [{name}]")

    if config_profile:
        creds = _pair(config_profile, "corra_access_key_id", "corra_secret_access_key", "config-file")
        if creds:
            logger.debug("credentials: config file profile %s (%s)", name, short_key_id(creds.access_key_id))
            return creds
    searched.append(f"config file profile {name}")
    raise NoCredentialsError(searched="; ".join(searched))
