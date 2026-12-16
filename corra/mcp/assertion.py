"""``private_key_jwt`` client assertions (RFC 7523 section 2.2) for the Warehouse MCP.

The workload's private key never leaves it: the SDK signs a short-lived JWT with it for each token
request. ``iss`` and ``sub`` are the workload's client ID, ``aud`` the authorization server's
issuer, ``exp`` two minutes ahead (the server allows five), ``jti`` a fresh random value (single
use). The header names only ``alg`` and ``typ``: never ``kid``, ``jku``, ``jwk`` or ``x5u``.

Keys: Ed25519 (``EdDSA``), P-256 (``ES256``, the signature in JOSE's raw ``R || S`` form) or RSA
of at least 2048 bits (``RS256`` or ``PS256``), as PKCS#8 (or traditional) PEM.
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from typing import Any, Callable, Dict, Optional, Tuple, Union

from ..exceptions import InvalidConfigError

#: How long an assertion lives (seconds); the server refuses more than 300.
ASSERTION_LIFETIME = 120
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

#: Accepted spellings of each algorithm -> the header ``alg``.
_ALGORITHMS = {"EDDSA": "EdDSA", "ED25519": "EdDSA", "ES256": "ES256", "RS256": "RS256", "PS256": "PS256"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _crypto() -> Any:
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, utils
    except ImportError as exc:  # pragma: no cover - the mcp extra installs it
        raise InvalidConfigError(error_msg="Signing a Warehouse MCP client assertion needs the `cryptography` "
                                           "package: pip install 'corra[mcp]'.") from exc
    return hashes, serialization, ec, ed25519, padding, rsa, utils


class SigningKey:
    """A workload's private key and the JWS algorithm it signs with."""

    def __init__(self, key: Any, algorithm: Optional[str] = None) -> None:
        _, _, ec, ed25519, _, rsa, _ = _crypto()
        allowed: Tuple[str, ...]
        if isinstance(key, ed25519.Ed25519PrivateKey):
            allowed, default = ("EdDSA",), "EdDSA"
        elif isinstance(key, ec.EllipticCurvePrivateKey):
            if key.curve.name != "secp256r1":
                raise InvalidConfigError(error_msg=f"The Warehouse MCP takes P-256 EC keys, not {key.curve.name}.")
            allowed, default = ("ES256",), "ES256"
        elif isinstance(key, rsa.RSAPrivateKey):
            if key.key_size < 2048:
                raise InvalidConfigError(error_msg="The Warehouse MCP takes RSA keys of at least 2048 bits.")
            allowed, default = ("RS256", "PS256"), "RS256"
        else:
            raise InvalidConfigError(error_msg="The Warehouse MCP takes Ed25519, P-256 or RSA private keys.")
        alg = default if not algorithm else _ALGORITHMS.get(algorithm.strip().upper(), "")
        if alg not in allowed:
            raise InvalidConfigError(error_msg=f"Signing algorithm {algorithm!r} does not fit this key "
                                               f"(use {' or '.join(allowed)}).")
        self._key = key
        self.algorithm: str = alg

    @classmethod
    def from_pem(cls, pem: Union[str, bytes], algorithm: Optional[str] = None,
                 password: Optional[bytes] = None) -> "SigningKey":
        _, serialization, *_ = _crypto()
        data = pem.encode("ascii") if isinstance(pem, str) else pem
        try:
            key = serialization.load_pem_private_key(data, password=password)
        except (ValueError, TypeError) as exc:
            raise InvalidConfigError(error_msg=f"The Warehouse MCP private key is not a readable PEM private key "
                                               f"({type(exc).__name__}).") from None
        return cls(key, algorithm)

    @classmethod
    def from_file(cls, path: str, algorithm: Optional[str] = None) -> "SigningKey":
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise InvalidConfigError(error_msg=f"Cannot read the Warehouse MCP private key file {path!r}: "
                                               f"{exc.strerror}.") from None
        return cls.from_pem(data, algorithm)

    def sign(self, data: bytes) -> bytes:
        hashes, _, ec, _, padding, _, utils = _crypto()
        if self.algorithm == "EdDSA":
            return bytes(self._key.sign(data))
        if self.algorithm == "ES256":
            r, s = utils.decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")
        if self.algorithm == "PS256":
            return bytes(self._key.sign(data, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                          salt_length=32), hashes.SHA256()))
        return bytes(self._key.sign(data, padding.PKCS1v15(), hashes.SHA256()))

    def __repr__(self) -> str:
        return f"SigningKey(algorithm={self.algorithm!r})"


def client_assertion(key: SigningKey, client_id: str, audience: str, *,
                     lifetime: int = ASSERTION_LIFETIME, clock: Callable[[], float] = time.time) -> str:
    """A signed ``private_key_jwt`` client assertion for one token request."""
    now = int(clock())
    header: Dict[str, Any] = {"alg": key.algorithm, "typ": "JWT"}
    claims: Dict[str, Any] = {"iss": client_id, "sub": client_id, "aud": audience, "iat": now,
                              "exp": now + lifetime, "jti": secrets.token_hex(16)}
    signing_input = (_b64(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + _b64(json.dumps(claims, separators=(",", ":")).encode()))
    return signing_input + "." + _b64(key.sign(signing_input.encode("ascii")))
