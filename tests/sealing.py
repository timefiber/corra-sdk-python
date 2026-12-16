"""The sending half of Corra's sealed delivery, for tests: what Corra DBaaS does (go-jose,
tf-corra-dbaas-api internal/platform/sealing) written independently with ``cryptography``.

``tests/fixtures/sealed-go-jose.json`` holds a JWE made by go-jose itself, so the SDK's opener is
checked against the real producer, not only against this helper.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import hashes, keywrap
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.concatkdf import ConcatKDFHash


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def public_key(jwk: Dict[str, Any]) -> ec.EllipticCurvePublicKey:
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + b64d(jwk["x"]) + b64d(jwk["y"]))


def seal(jwk: Dict[str, Any], plaintext: bytes, bind: str, *, header_extra: Optional[Dict[str, Any]] = None) -> str:
    """A compact JWE (ECDH-ES+A256KW, A256GCM) of ``plaintext`` to the public JWK ``jwk``."""
    eph = ec.generate_private_key(ec.SECP256R1())
    numbers = eph.public_key().public_numbers()
    header: Dict[str, Any] = {"alg": "ECDH-ES+A256KW", "enc": "A256GCM", "corra_bind": bind,
                              "epk": {"kty": "EC", "crv": "P-256", "x": b64e(numbers.x.to_bytes(32, "big")),
                                      "y": b64e(numbers.y.to_bytes(32, "big"))}}
    if jwk.get("kid"):
        header["kid"] = jwk["kid"]
    header.update(header_extra or {})
    shared = eph.exchange(ec.ECDH(), public_key(jwk))
    alg = b"ECDH-ES+A256KW"
    other = len(alg).to_bytes(4, "big") + alg + (0).to_bytes(4, "big") * 2 + (256).to_bytes(4, "big")
    kek = ConcatKDFHash(algorithm=hashes.SHA256(), length=32, otherinfo=other).derive(shared)
    cek = os.urandom(32)
    iv = os.urandom(12)
    protected = b64e(json.dumps(header, separators=(",", ":")).encode())
    sealed = AESGCM(cek).encrypt(iv, plaintext, protected.encode("ascii"))
    return ".".join([protected, b64e(keywrap.aes_key_wrap(kek, cek)), b64e(iv), b64e(sealed[:-16]),
                     b64e(sealed[-16:])])
