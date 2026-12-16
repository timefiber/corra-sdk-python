"""High-level helpers on the Corra DBaaS client."""
from __future__ import annotations

from typing import Optional

from ..objects import CorraObject
from ..sealed import RecipientKey, SealedSecretError, SecretStr


class DeliveredCredential:
    """The answer of :meth:`DBaaSCustomizations.deliver_database_user_credential_password`.

    Attributes:
        password: the password (:class:`~corra.sealed.SecretStr`; ``None`` while approval is
            required). Read it with ``password.get_secret_value()``.
        approval_required: True when the organisation's ``database.credentials.reveal`` policy
            asked for an approval (HTTP 202); repeat the call once it is approved
            (``get_waiter("approval_decided")``).
        approval_id: the approval request's id (when approval is required).
        username, credential_version, previous_valid_until, delivered_at, audit_event_id:
            from the answer (when delivered).
        response: the operation's full answer (without the sealed value).
    """

    __slots__ = ("password", "approval_required", "approval_id", "username", "credential_version",
                 "previous_valid_until", "delivered_at", "audit_event_id", "response")

    def __init__(self, *, password: Optional[SecretStr], approval_required: bool, approval_id: Optional[str],
                 response: CorraObject) -> None:
        self.password = password
        self.approval_required = approval_required
        self.approval_id = approval_id
        self.response = response
        self.username = response.get("username")
        self.credential_version = response.get("credential_version")
        self.previous_valid_until = response.get("previous_valid_until")
        self.delivered_at = response.get("delivered_at")
        self.audit_event_id = response.get("audit_event_id")

    def __repr__(self) -> str:
        if self.approval_required:
            return f"DeliveredCredential(approval_required=True, approval_id={self.approval_id!r})"
        return (f"DeliveredCredential(username={self.username!r}, credential_version={self.credential_version!r}, "
                f"password={self.password!r})")


class DBaaSCustomizations:
    """``deliver_database_user_credential_password``: sealed password delivery for machines."""

    def deliver_database_user_credential_password(
        self,
        *,
        database_id: str,
        username: str,
        purpose: str,
        organisation_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> DeliveredCredential:
        """Get a database user's current password, sealed to a key pair made for this call.

        Makes a fresh P-256 key pair, sends its public key as ``recipient_key`` to
        ``DeliverDatabaseUserCredential``, opens the compact JWE Corra answers
        (``ECDH-ES+A256KW``, ``A256GCM``), checks its protected header ``corra_bind`` equals the
        answer's ``corra_bind``, discards the private key and returns the password as a
        :class:`~corra.sealed.SecretStr`. Store it in your own secret store at once: each
        credential version is delivered once (``410 secret_already_retrieved`` afterwards, as
        ``client.exceptions.SecretAlreadyRetrievedError``; rotate the credential to get a new one).

        When the organisation's approval policy asks for an approval, Corra answers ``202``: the
        result then has ``approval_required=True`` and ``approval_id`` (no password); repeat the
        call once the request is approved.

        Needs the optional ``cryptography`` package: ``pip install "corra[crypto]"``.

        :param database_id: **Required.** The database.
        :param username: **Required.** The database user.
        :param purpose: **Required.** Why (5-200 characters; recorded in the audit event).
        :param organisation_id: the Corra organisation (default: the access key's).
        :param idempotency_key: as for every change (the SDK makes one per call).
        :raises corra.sealed.SealedSecretError: the answer could not be opened or its binding
            does not match.
        """
        key = RecipientKey()
        try:
            answer = self._make_api_call(  # type: ignore[attr-defined]
                "DeliverDatabaseUserCredential",
                {"database_id": database_id, "username": username, "purpose": purpose,
                 "recipient_key": key.public_jwk, "organisation_id": organisation_id,
                 "idempotency_key": idempotency_key})
            meta = getattr(answer, "response_metadata", None)
            if meta is not None and meta.http_status == 202:
                approval = answer.get("approval_request") or {}
                approval_id = approval.get("id") if hasattr(approval, "get") else None
                return DeliveredCredential(password=None, approval_required=True,
                                           approval_id=str(approval_id) if approval_id else None, response=answer)
            sealed = answer.get("sealed")
            bind = answer.get("corra_bind")
            if not isinstance(sealed, str) or not isinstance(bind, str) or not bind:
                raise SealedSecretError(reason="the answer has no sealed value or corra_bind")
            plaintext, _header = key.open(sealed, expected_bind=bind)
            try:
                password = SecretStr(plaintext.decode("utf-8"))
            except UnicodeDecodeError:
                raise SealedSecretError(reason="the sealed value is not UTF-8 text") from None
            answer["sealed"] = "**********"  # never keep the sealed form around either
            return DeliveredCredential(password=password, approval_required=False, approval_id=None,
                                       response=answer)
        finally:
            key.discard()


__all__ = ["DBaaSCustomizations", "DeliveredCredential"]

