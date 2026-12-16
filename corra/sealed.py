"""Sealed secrets: open a compact JWE Corra sealed to a key pair the SDK made for one call.

Corra DBaaS delivers a database password to a machine sealed to a P-256 public key the caller
sends (``DeliverDatabaseUserCredential``): a compact JWE (RFC 7516) with key agreement
``ECDH-ES+A256KW`` (ephemeral-static ECDH on P-256, the Concat KDF of RFC 7518 §4.6, AES key wrap)
and content encryption ``A256GCM``. Its protected header carries ``corra_bind``, which must equal
the answer's ``corra_bind`` before the password is trusted.

This module needs the ``cryptography`` package: ``pip install "corra[crypto]"``. The rest of the
SDK does not.
"""
from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

from .exceptions import CorraError

ALG = "ECDH-ES+A256KW"
ENC = "A256GCM"


class MissingDependencyError(CorraError):
    fmt = ("{feature} needs the 'cryptography' package, which is an optional extra of the Corra SDK: "
           "pip install \"corra[crypto]\"")


class SealedSecretError(CorraError):
    """A sealed secret could not be opened or did not match what Corra said it holds.

    Never trust (or retry with) the secret then: ask Corra support with the request id.
    """

    fmt = "The sealed secret could not be opened: {reason}"


class SecretStr:
    """A secret that does not show itself: ``repr``/``str`` print ``'**********'``.

    Read it with :meth:`get_secret_value`, hand it straight to your secret store, and drop the
    object. It cannot be pickled.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    def get_secret_value(self) -> str:
        return str(object.__getattribute__(self, "_value"))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SecretStr is read-only")

    def __repr__(self) -> str:
        return "SecretStr('**********')"

    def __str__(self) -> str:
        return "**********"

    def __format__(self, spec: str) -> str:
        return "**********"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretStr):
            import hmac

            return hmac.compare_digest(self.get_secret_value().encode(), other.get_secret_value().encode())
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __len__(self) -> int:
        return len(self.get_secret_value())

    def __reduce__(self):
        raise TypeError("a SecretStr cannot be pickled")


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    if not isinstance(text, str) or any(c not in _B64URL for c in text):
        raise SealedSecretError(reason="not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


_B64URL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _crypto() -> Any:
    try:
        from cryptography.hazmat.primitives import hashes, keywrap
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.concatkdf import ConcatKDFHash
    except ImportError:
        raise MissingDependencyError(feature="Sealed credential delivery") from None

    return SimpleNamespace(hashes=hashes, keywrap=keywrap, ec=ec, AESGCM=AESGCM, ConcatKDFHash=ConcatKDFHash)


class RecipientKey:
    """A fresh P-256 key pair for one sealed delivery. The private key never leaves the object;
    :meth:`discard` drops it."""

    def __init__(self, kid: Optional[str] = None) -> None:
        c = _crypto()
        self._c = c
        self._private: Any = c.ec.generate_private_key(c.ec.SECP256R1())
        self.kid = kid or f"corra-sdk-python-{uuid.uuid4().hex}"

    @property
    def public_jwk(self) -> Dict[str, str]:
        """The public key as the JWK Corra takes (``kty``, ``crv``, ``x``, ``y``, ``kid``, ``use``, ``alg``)."""
        if self._private is None:
            raise SealedSecretError(reason="the key pair was discarded")
        numbers = self._private.public_key().public_numbers()
        return {"kty": "EC", "crv": "P-256", "x": _b64e(numbers.x.to_bytes(32, "big")),
                "y": _b64e(numbers.y.to_bytes(32, "big")), "kid": self.kid, "use": "enc", "alg": ALG}

    def open(self, compact: str, *, expected_bind: str) -> Tuple[bytes, Dict[str, Any]]:
        """Open a compact JWE sealed to this key; check its ``corra_bind`` (and ``kid``)."""
        if self._private is None:
            raise SealedSecretError(reason="the key pair was discarded")
        return open_compact_jwe(compact, self._private, expected_bind=expected_bind, expected_kid=self.kid)

    def discard(self) -> None:
        self._private = None

    def __repr__(self) -> str:
        return f"RecipientKey(kid={self.kid!r})"

    def __reduce__(self):
        raise TypeError("a RecipientKey cannot be pickled")


def _public_key_from_jwk(c: Any, jwk: Any) -> Any:
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or "d" in jwk:
        raise SealedSecretError(reason="the JWE's epk is not a public P-256 key")
    x, y = _b64d(jwk.get("x", "")), _b64d(jwk.get("y", ""))
    if len(x) != 32 or len(y) != 32:
        raise SealedSecretError(reason="the JWE's epk has bad coordinates")
    try:
        return c.ec.EllipticCurvePublicKey.from_encoded_point(c.ec.SECP256R1(), b"\x04" + x + y)
    except ValueError:
        raise SealedSecretError(reason="the JWE's epk is not on P-256") from None


def concat_kdf(c: Any, shared: bytes, alg: str, apu: bytes, apv: bytes, key_bits: int) -> bytes:
    """RFC 7518 §4.6.2: Concat KDF (NIST SP 800-56A) with SHA-256."""
    def part(data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + data

    other = part(alg.encode("ascii")) + part(apu) + part(apv) + key_bits.to_bytes(4, "big")
    return bytes(c.ConcatKDFHash(algorithm=c.hashes.SHA256(), length=key_bits // 8, otherinfo=other).derive(shared))


def open_compact_jwe(compact: str, private_key: Any, *, expected_bind: str,
                     expected_kid: Optional[str] = None) -> Tuple[bytes, Dict[str, Any]]:
    """The plaintext and protected header of an ``ECDH-ES+A256KW``/``A256GCM`` compact JWE.

    Raises :class:`SealedSecretError` when it is malformed, was not sealed to ``private_key``,
    was changed on the way (the GCM tag), or its ``corra_bind`` is not ``expected_bind``.
    """
    c = _crypto()
    parts = compact.split(".") if isinstance(compact, str) else []
    if len(parts) != 5:
        raise SealedSecretError(reason="not a compact JWE (5 parts)")
    protected_b64, wrapped_b64, iv_b64, ct_b64, tag_b64 = parts
    try:
        header = json.loads(_b64d(protected_b64))
    except ValueError:
        raise SealedSecretError(reason="the protected header is not JSON") from None
    if not isinstance(header, dict):
        raise SealedSecretError(reason="the protected header is not an object")
    if header.get("alg") != ALG or header.get("enc") != ENC:
        raise SealedSecretError(reason=f"unexpected alg/enc {header.get('alg')!r}/{header.get('enc')!r}")
    if header.get("zip") is not None or header.get("crit") is not None:
        raise SealedSecretError(reason="unsupported zip/crit header")
    if expected_kid is not None and header.get("kid") not in (None, expected_kid):
        raise SealedSecretError(reason="sealed to another key (kid)")
    epk = _public_key_from_jwk(c, header.get("epk"))
    shared = private_key.exchange(c.ec.ECDH(), epk)
    kek = concat_kdf(c, shared, ALG, _b64d(header.get("apu", "")), _b64d(header.get("apv", "")), 256)
    try:
        cek = c.keywrap.aes_key_unwrap(kek, _b64d(wrapped_b64))
    except Exception:  # InvalidUnwrap, ValueError: sealed to another key, or changed
        raise SealedSecretError(reason="the content key does not unwrap (another key, or changed)") from None
    iv, tag = _b64d(iv_b64), _b64d(tag_b64)
    if len(cek) != 32 or len(iv) != 12 or len(tag) != 16:
        raise SealedSecretError(reason="bad key, IV or tag length")
    try:
        plaintext = c.AESGCM(cek).decrypt(iv, _b64d(ct_b64) + tag, protected_b64.encode("ascii"))
    except Exception:  # InvalidTag
        raise SealedSecretError(reason="the authentication tag does not match (changed on the way)") from None
    # Checked once the header is authenticated (it is the GCM tag's additional data).
    if header.get("corra_bind") != expected_bind:
        raise SealedSecretError(reason="corra_bind does not match the answer's corra_bind")
    return plaintext, header


__all__ = ["RecipientKey", "SecretStr", "SealedSecretError", "MissingDependencyError", "open_compact_jwe"]
