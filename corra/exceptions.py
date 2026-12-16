"""Errors the Corra SDK raises.

Two kinds, as in the AWS SDKs:

- :class:`ClientError`: Corra received the request and refused it. It has a stable ``code``,
  a ``message`` for people, ``details``, the HTTP status and the **request id** to quote to
  Timefiber support. Each client exposes a class per known code
  (``client.exceptions.FolderNotPermittedError``), and every code class also derives from a
  category (:class:`ResourceNotFoundError`, :class:`ThrottlingError`, ...), so you can catch by
  kind across products.
- Every other :class:`CorraError`: no usable answer arrived: no credentials, no region, a
  network failure after every retry, a local check (a file that is not CSV), a waiter that gave
  up, or an operation that is not yet available to access keys.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Type


class CorraDeprecationWarning(FutureWarning):
    """Corra marked a call deprecated (``Deprecation``/``Sunset`` answer headers).

    A :class:`FutureWarning`, so Python shows it by default. The SDK warns once per client and
    operation; the same text goes to the ``corra.deprecation`` logger at WARNING.
    """


class CorraError(Exception):
    """The base of every error the SDK raises."""

    fmt = "An unspecified error occurred"

    def __init__(self, message: Optional[str] = None, **kwargs: Any) -> None:
        self.kwargs = kwargs
        if message is None:
            try:
                message = self.fmt.format(**kwargs)
            except (KeyError, IndexError):  # pragma: no cover - a format bug must not hide the error
                message = self.fmt
        super().__init__(message)
        for key, value in kwargs.items():
            setattr(self, key, value)


# ── Configuration and credentials ──────────────────────────────────────────────────────────

class NoCredentialsError(CorraError):
    fmt = (
        "Unable to locate Corra credentials. Looked in: {searched}. Create an access key in your "
        "Corra account (Organisation > Access keys), then run `corra configure` or set "
        "CORRA_ACCESS_KEY_ID and CORRA_SECRET_ACCESS_KEY."
    )


class PartialCredentialsError(CorraError):
    fmt = "Partial credentials found in {provider}: missing {missing}."


class ProfileNotFoundError(CorraError):
    fmt = "The config profile ({profile}) could not be found."


class NoRegionError(CorraError):
    fmt = (
        "No region (Corra cell) is set. Pass region_name='ng' (Nigeria), set CORRA_REGION, or add "
        "`region = ng` to ~/.corra/config."
    )


class InvalidRegionError(CorraError):
    fmt = "Region {region!r} is not a valid Corra cell name (lower-case letters, digits and '-')."


class InvalidConfigError(CorraError):
    fmt = "{error_msg}"


class InvalidEndpointError(CorraError):
    fmt = "Invalid endpoint URL {url!r}: {reason}"


class UnknownServiceError(CorraError):
    fmt = "Unknown service: {service_name!r}. Valid service names are: {known}."


class UnknownOperationError(CorraError):
    fmt = "Unknown operation {operation_name!r} for service {service_name!r}."


class ParamValidationError(CorraError):
    fmt = "Parameter validation failed:\n{report}"


class OperationNotAvailableError(CorraError):
    """An operation the contract marks ``x-corra-availability: planned``.

    The operation is in the SDK so your code, types and documentation are ready, but the product
    does not accept access-key tokens for it yet. Set ``Config(enable_planned_operations=True)``
    (or ``CORRA_ENABLE_PLANNED_OPERATIONS=true``) to call it anyway, e.g. against an
    environment where it is already enabled.
    """

    fmt = (
        "{service_name}.{operation_name} is not yet available to Corra access keys "
        "({product_name} lists it as planned). To call it anyway, set "
        "Config(enable_planned_operations=True) or CORRA_ENABLE_PLANNED_OPERATIONS=true."
    )


#: The name the developer guide uses for :class:`OperationNotAvailableError`.
NotYetAvailableError = OperationNotAvailableError


# ── Transport ──────────────────────────────────────────────────────────────────────────────

class HTTPClientError(CorraError):
    fmt = "An HTTP client error occurred: {error}"


class EndpointConnectionError(HTTPClientError):
    fmt = "Could not connect to the endpoint URL: {endpoint_url!r} ({error})"


class ConnectTimeoutError(EndpointConnectionError):
    fmt = "Connect timeout on endpoint URL: {endpoint_url!r}"


class ReadTimeoutError(HTTPClientError):
    fmt = "Read timeout on endpoint URL: {endpoint_url!r}"


class ResponseParserError(CorraError):
    fmt = "Unable to parse the response ({http_status}) from {operation_name}: {reason}"


# ── Waiters, transfers ─────────────────────────────────────────────────────────────────────

class WaiterError(CorraError):
    """A waiter ended without reaching its success state.

    ``reason`` says why; ``last_response`` is the last answer it saw (or ``None``).
    """

    fmt = "Waiter {name} failed: {reason}"


class TransferError(CorraError):
    fmt = "{error_msg}"


class ChecksumMismatchError(TransferError):
    fmt = "The uploaded file's checksum {received} does not match the local file's {expected}."


# ── Service errors ─────────────────────────────────────────────────────────────────────────

class ClientError(CorraError):
    """Corra received the request and refused it.

    Attributes:
        code: the stable error code (branch on it), e.g. ``FOLDER_NOT_PERMITTED``.
        message: a description for people (may change).
        details: structured details (``dict``), e.g. ``{"fields": {...}}``.
        request_id: the request id; quote it to Timefiber support.
        http_status: the HTTP status code.
        operation_name: the operation that was refused (e.g. ``CreateUpload``).
        service_name: the client's service (``datawarehouse``, ``intelligence``, ``dbaas``).
        response: the parsed error body (``dict``) and ``ResponseMetadata``.
        retry_after: seconds the service asked to wait, when it said (``Retry-After`` or the
            problem's ``retry_after_seconds``).

    Corra DBaaS answers errors as RFC 9457 problem details (``application/problem+json``); their
    members are attributes too (``None`` when the answer did not carry them):

    Attributes:
        detail: the problem's ``detail`` (also ``message``).
        title: the problem's ``title``.
        type: the problem's ``type`` URI.
        errors: ``errors[]``: what was wrong with the request, each with a JSON Pointer.
        retryable: whether Corra says repeating the request may succeed.
        retry_after_seconds: the problem's ``retry_after_seconds``.
        required_permission: the permission the call needs (on ``403``).
    """

    #: The HTTP statuses this class stands for (categories only).
    http_statuses: tuple = ()

    def __init__(
        self,
        error_response: Mapping[str, Any],
        operation_name: str,
        *,
        service_name: str = "",
    ) -> None:
        err = dict(error_response.get("Error") or {})
        meta = dict(error_response.get("ResponseMetadata") or {})
        self.response: Dict[str, Any] = dict(error_response)
        self.code: str = str(err.get("Code") or "Unknown")
        self.message: str = str(err.get("Message") or "")
        self.details: Dict[str, Any] = dict(err.get("Details") or {})
        self.request_id: Optional[str] = meta.get("RequestId")
        self.http_status: Optional[int] = meta.get("HTTPStatusCode")
        self.retry_after: Optional[float] = meta.get("RetryAfter")
        problem = dict(err.get("Problem") or {})
        self.detail: Optional[str] = problem.get("detail")
        self.title: Optional[str] = problem.get("title")
        self.type: Optional[str] = problem.get("type")
        errors = problem.get("errors")
        self.errors: Optional[List[Any]] = list(errors) if isinstance(errors, list) else None
        retryable = problem.get("retryable")
        self.retryable: Optional[bool] = retryable if isinstance(retryable, bool) else None
        seconds = problem.get("retry_after_seconds")
        self.retry_after_seconds: Optional[float] = (
            float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None)
        self.required_permission: Optional[str] = problem.get("required_permission")
        self.operation_name = operation_name
        self.service_name = service_name
        text = f"An error occurred ({self.code}) when calling the {operation_name} operation"
        if self.http_status:
            text += f" (HTTP {self.http_status})"
        text += f": {self.message}" if self.message else ""
        if self.request_id:
            text += f" [request id: {self.request_id}]"
        Exception.__init__(self, text)
        self.kwargs = {}

    def __reduce__(self):  # keep the error picklable (multiprocessing, logging handlers)
        return (_rebuild_client_error, (type(self).__name__, self.response, self.operation_name, self.service_name))


def _rebuild_client_error(name: str, response: Dict[str, Any], operation_name: str, service_name: str) -> ClientError:
    cls = CATEGORY_CLASSES.get(name, ClientError)
    return cls(response, operation_name, service_name=service_name)


class AuthenticationError(ClientError):
    """401: the token was refused (the SDK already fetched a new one and retried once)."""

    http_statuses = (401,)


class AccessDeniedError(ClientError):
    """403: the access key lacks a permission or constraint this call needs."""

    http_statuses = (403,)


class ResourceNotFoundError(ClientError):
    """404/410: no such resource for this key's organisation (or it may not see it), or gone."""

    http_statuses = (404, 410)


class ConflictError(ClientError):
    """409/412/428: the resource's state does not allow the call."""

    http_statuses = (409, 412, 428)


class ValidationError(ClientError):
    """400/413/415/422: the request is not valid."""

    http_statuses = (400, 413, 415, 422)


class PaymentRequiredError(ClientError):
    """402: the organisation has no credits left."""

    http_statuses = (402,)


class ThrottlingError(ClientError):
    """429: too many calls (retried automatically first)."""

    http_statuses = (429,)


class ServiceUnavailableError(ClientError):
    """5xx: Corra could not answer (retried automatically first)."""

    http_statuses = (500, 502, 503, 504)


class TokenRequestError(ClientError):
    """The Corra account token endpoint refused the access key (RFC 6749 error)."""


class InvalidClientError(TokenRequestError, AuthenticationError):
    """``invalid_client``: unknown, wrong, revoked or expired access key."""


class InvalidTargetError(TokenRequestError, ValidationError):
    """``invalid_target``: the key holds nothing in this Corra product."""


CATEGORY_CLASSES: Dict[str, Type[ClientError]] = {
    c.__name__: c
    for c in (
        ClientError, AuthenticationError, AccessDeniedError, ResourceNotFoundError, ConflictError,
        ValidationError, PaymentRequiredError, ThrottlingError, ServiceUnavailableError,
        TokenRequestError, InvalidClientError, InvalidTargetError,
    )
}


#: The eight categories every Corra SDK shares (Python suffix ``Error``; Java/.NET ``Exception``).
CATEGORIES: Dict[str, Type[ClientError]] = {
    "Validation": ValidationError,
    "Authentication": AuthenticationError,
    "PaymentRequired": PaymentRequiredError,
    "AccessDenied": AccessDeniedError,
    "ResourceNotFound": ResourceNotFoundError,
    "Conflict": ConflictError,
    "Throttling": ThrottlingError,
    "ServiceUnavailable": ServiceUnavailableError,
}


def category_name_for_status(status: Optional[int]) -> Optional[str]:
    """The category name (``"Validation"``, ...) for an HTTP status; None when it has none."""
    if status is None:
        return None
    for name, cls in CATEGORIES.items():
        if status in cls.http_statuses:
            return name
    return "ServiceUnavailable" if status >= 500 else None


def category_for_status(status: Optional[int]) -> Type[ClientError]:
    """The category class for an HTTP status (:class:`ClientError` when it has none)."""
    name = category_name_for_status(status)
    return CATEGORIES[name] if name else ClientError


_GUESSES = (
    (re.compile(r"not_?found", re.I), 404),
    (re.compile(r"rate_?limit|throttl|busy", re.I), 429),
    (re.compile(r"permission|forbidden|denied|not_permitted|mismatch|entitlement|restricted", re.I), 403),
    (re.compile(r"token_(invalid|expired)|unauthenticated|invalid_token", re.I), 401),
    (re.compile(r"unavailable|internal", re.I), 503),
    (re.compile(r"validation|invalid|malformed|too_large|unsupported|required", re.I), 400),
    (re.compile(r"conflict|in_progress|not_open|expired|incomplete|taken|exceeded|not_active", re.I), 409),
)


def guess_status(code: str) -> Optional[int]:
    """The HTTP status a code most likely comes with, when the contract does not say."""
    for pattern, status in _GUESSES:
        if pattern.search(code):
            return status
    return None


#: Stems that would clash with an SDK core class or a Python built-in exception: such a code's
#: class gets the prefix ``Code`` (``conflict`` -> ``CodeConflictError``), in every Corra SDK.
RESERVED_STEMS = frozenset({
    "Validation", "Authentication", "PaymentRequired", "AccessDenied", "ResourceNotFound", "Conflict",
    "Throttling", "ServiceUnavailable", "Client", "Corra", "CorraService", "OperationNotAvailable", "Waiter",
    "NotImplemented", "Timeout", "Connection", "Value", "Type", "Key", "Lookup", "Runtime",
})


def class_name_for_code(code: str) -> str:
    """``FOLDER_NOT_PERMITTED`` -> ``FolderNotPermittedError``; ``not_found`` -> ``NotFoundError``.

    The rule all three Corra SDKs share (their names differ only in the suffix): PascalCase of
    the code's words; ``Error`` added unless the name already ends with it; ``Code`` in front
    when the stem is a reserved one (:data:`RESERVED_STEMS`).
    """
    words = [w for w in re.split(r"[^0-9A-Za-z]+", code) if w]
    stem = "".join(w[:1].upper() + w[1:].lower() for w in words) or "Unknown"
    if stem[0].isdigit():
        stem = "E" + stem
    bare = stem[:-5] if stem.endswith("Error") else stem
    prefix = "Code" if bare in RESERVED_STEMS or stem in RESERVED_STEMS else ""
    return prefix + (stem if stem.endswith("Error") else stem + "Error")


class ClientExceptions:
    """``client.exceptions``: a class per error code the service's contract names.

    ``client.exceptions.FolderNotPermittedError`` and the like; ``from_code(code)`` returns the
    class for any code (a code the SDK does not know yet gets a class made from its HTTP
    status category). Every class derives from :class:`ClientError`.
    """

    def __init__(self, service_name: str, codes: Mapping[str, Mapping[str, Any]]) -> None:
        self._service_name = service_name
        self._by_code: Dict[str, Type[ClientError]] = {}
        self._by_name: Dict[str, Type[ClientError]] = {}
        for code, info in codes.items():
            if "category" in info:  # the model says (scripts/build_models.py)
                base = CATEGORIES[info["category"]] if info["category"] else ClientError
            else:
                base = category_for_status(info.get("status") or guess_status(code))
            self._register(code, base, info.get("python_name"))
        for name, cls in CATEGORY_CLASSES.items():
            self._by_name.setdefault(name, cls)

    def _register(self, code: str, base: Type[ClientError], name: Optional[str] = None) -> Type[ClientError]:
        name = name or class_name_for_code(code)
        cls = type(name, (base,), {"__doc__": f"Error code ``{code}``.", "code_value": code,
                                   "__module__": f"corra.services.{self._service_name}.errors"})
        self._by_code[code] = cls
        self._by_name[name] = cls
        return cls

    def from_code(self, code: str, http_status: Optional[int] = None) -> Type[ClientError]:
        cls = self._by_code.get(code)
        if cls is None:
            cls = self._register(code, category_for_status(http_status or guess_status(code)))
        return cls

    @property
    def codes(self) -> Dict[str, Type[ClientError]]:
        return dict(self._by_code)

    def __getattr__(self, name: str) -> Type[ClientError]:
        try:
            return self._by_name[name]
        except KeyError:
            raise AttributeError(f"{self._service_name} has no exception {name!r}") from None

    def __dir__(self):
        return sorted(set(self._by_name) | {"from_code", "codes"})
