"""Response objects.

Every answer is a :class:`CorraObject`: read fields as attributes (``upload.load.status``) or
as keys (``upload["load"]["status"]``). Each operation's answer has a generated subclass with
typed attributes (``corra.services.<service>.types``), so editors and type checkers know the
fields. Fields Corra adds later are kept (and reachable by key) even before the SDK knows them.

``to_dict()`` gives plain JSON-ready dicts and lists back. ``response_metadata`` holds the
request id, HTTP status and headers.
"""
from __future__ import annotations

import keyword
import re
from typing import Any, ClassVar, Dict, FrozenSet, Iterator, List, Mapping, NamedTuple, Optional


class _JsonNull:
    """Send JSON ``null`` for a field (``None`` means "leave the field out")."""

    _instance: Optional["_JsonNull"] = None

    def __new__(cls) -> "_JsonNull":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "corra.JSON_NULL"

    def __bool__(self) -> bool:
        return False


#: Pass as a parameter's value to send JSON ``null`` (to clear a field in an update).
JSON_NULL = _JsonNull()


class RateLimit(NamedTuple):
    """Where the caller stands against one rate-limit policy (IETF ``RateLimit`` header fields).

    From ``RateLimit-Policy: "access-key";q=100;w=60`` and ``RateLimit: "access-key";r=42;t=17``.
    A value the answer did not carry is ``None``.
    """

    policy: str
    limit: Optional[int]
    window_seconds: Optional[int]
    remaining: Optional[int]
    reset_seconds: Optional[int]


class DeprecationInfo(NamedTuple):
    """A call Corra marks deprecated: the ``Deprecation`` and ``Sunset`` header values and the
    ``Link`` with ``rel="deprecation"`` (``None`` when absent)."""

    deprecation: Optional[str]
    sunset: Optional[str]
    link: Optional[str]


_ITEM = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|([A-Za-z0-9_.*-]+))((?:\s*;\s*[A-Za-z0-9_.*-]+(?:=[^;,]*)?)*)')


def _structured_list(value: Optional[str]) -> Dict[str, Dict[str, str]]:
    """A Structured Fields list of named items with parameters: {name: {param: value}}.

    Tolerant: malformed parts are skipped, never raised.
    """
    out: Dict[str, Dict[str, str]] = {}
    for part in (value or "").split(","):
        match = _ITEM.match(part)
        if not match or not (match.group(1) or match.group(2)):
            continue
        name = match.group(1) if match.group(1) is not None else match.group(2)
        params: Dict[str, str] = {}
        for param in match.group(3).split(";"):
            key, _, val = param.strip().partition("=")
            if key:
                params[key.strip().lower()] = val.strip().strip('"')
        out.setdefault(name, params)
    return out


def _int(value: Optional[str]) -> Optional[int]:
    try:
        return int(str(value).strip()) if value is not None else None
    except ValueError:
        return None


def parse_rate_limits(policy_header: Optional[str], limit_header: Optional[str]) -> List[RateLimit]:
    """Every policy in ``RateLimit-Policy``/``RateLimit``, in the order the policy header names them."""
    policies = _structured_list(policy_header)
    current = _structured_list(limit_header)
    names = list(policies) + [n for n in current if n not in policies]
    return [RateLimit(policy=name, limit=_int(policies.get(name, {}).get("q")),
                      window_seconds=_int(policies.get(name, {}).get("w")),
                      remaining=_int(current.get(name, {}).get("r")),
                      reset_seconds=_int(current.get(name, {}).get("t")))
            for name in names]


def parse_deprecation_link(link_header: Optional[str]) -> Optional[str]:
    """The target of the ``Link`` whose ``rel`` includes ``deprecation``."""
    for match in re.finditer(r"<([^>]*)>((?:\s*;\s*[^,;<]+)*)", link_header or ""):
        for param in match.group(2).split(";"):
            key, _, val = param.strip().partition("=")
            if key.strip().lower() == "rel" and "deprecation" in val.strip().strip('"').lower().split():
                return match.group(1).strip()
    return None


class ResponseMetadata:
    """What came with an answer, besides its body.

    ``request_id``, ``http_status``, ``headers``, ``retry_attempts``, and parsed from the headers:
    :attr:`idempotency_replayed`, :attr:`rate_limit` (and :attr:`rate_limits`) and
    :attr:`deprecation`.
    """

    __slots__ = ("request_id", "http_status", "headers", "retry_attempts", "operation_name")

    def __init__(self, request_id: Optional[str], http_status: int, headers: Mapping[str, str],
                 retry_attempts: int = 0, operation_name: str = "") -> None:
        self.request_id = request_id
        self.http_status = http_status
        self.headers = dict(headers)
        self.retry_attempts = retry_attempts
        self.operation_name = operation_name

    def header(self, name: str) -> Optional[str]:
        lname = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lname:
                return value
        return None

    @property
    def idempotency_replayed(self) -> bool:
        """True when Corra answered an earlier call made with the same idempotency key."""
        value = self.header("Idempotency-Replayed") or self.header("Idempotent-Replayed")
        return (value or "").lower() == "true"

    @property
    def rate_limits(self) -> List[RateLimit]:
        """Every rate-limit policy the answer reports (``[]`` when it reports none)."""
        return parse_rate_limits(self.header("RateLimit-Policy"), self.header("RateLimit"))

    @property
    def rate_limit(self) -> Optional[RateLimit]:
        """The access key's own policy (``"access-key"``), else the first one reported, else None."""
        limits = self.rate_limits
        for item in limits:
            if item.policy == "access-key":
                return item
        return limits[0] if limits else None

    @property
    def deprecation(self) -> Optional[DeprecationInfo]:
        """Set when Corra marks the call deprecated (``Deprecation``, ``Sunset`` or a
        ``Link; rel="deprecation"``); None otherwise."""
        return deprecation_of(self.headers)

    @property
    def etag(self) -> Optional[str]:
        return self.header("ETag")

    @property
    def credits_charged(self) -> Optional[str]:
        """Corra Intelligence: the AI credits this call was charged (``X-Corra-Credits-Charged``)."""
        return self.header("X-Corra-Credits-Charged")

    def to_dict(self) -> Dict[str, Any]:
        rate = self.rate_limit
        dep = self.deprecation
        return {"RequestId": self.request_id, "HTTPStatusCode": self.http_status,
                "HTTPHeaders": dict(self.headers), "RetryAttempts": self.retry_attempts,
                "IdempotencyReplayed": self.idempotency_replayed,
                "RateLimit": rate._asdict() if rate else None,
                "Deprecation": dep._asdict() if dep else None}

    def __repr__(self) -> str:
        return (f"ResponseMetadata(request_id={self.request_id!r}, http_status={self.http_status}, "
                f"retry_attempts={self.retry_attempts})")


def deprecation_of(headers: Mapping[str, str]) -> Optional[DeprecationInfo]:
    lower = {k.lower(): v for k, v in headers.items()}
    info = DeprecationInfo(deprecation=lower.get("deprecation") or None, sunset=lower.get("sunset") or None,
                           link=parse_deprecation_link(lower.get("link")))
    return info if (info.deprecation or info.sunset or info.link) else None


def _attr_key(name: str) -> str:
    if name.endswith("_") and keyword.iskeyword(name[:-1]):
        return name[:-1]
    return name


class CorraObject:
    """A JSON object from Corra, readable by attribute or by key."""

    __slots__ = ("_data", "response_metadata")

    #: Python attribute -> JSON key, where they differ (generated).
    _aliases: ClassVar[Dict[str, str]] = {}
    #: Every field the contract names (generated); unset ones read as ``None``.
    _fields: ClassVar[FrozenSet[str]] = frozenset()
    #: The shape this class stands for (generated).
    _shape: ClassVar[str] = ""

    def __init__(self, data: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        values = dict(data or {})
        values.update(fields)
        object.__setattr__(self, "_data", values)
        object.__setattr__(self, "response_metadata", None)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        data = object.__getattribute__(self, "_data")
        key = type(self)._aliases.get(name, name)
        if key in data:
            return data[key]
        key = _attr_key(name)
        if key in data:
            return data[key]
        if name in type(self)._fields or key in type(self)._fields:
            return None
        raise AttributeError(f"{type(self).__name__} has no field {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "response_metadata":
            object.__setattr__(self, name, value)
            return
        key = type(self)._aliases.get(name, _attr_key(name))
        self._data[key] = value

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data[key] = value

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def to_dict(self) -> Dict[str, Any]:
        """Plain dicts and lists, ready for ``json.dumps``."""
        return {k: to_plain(v) for k, v in self._data.items()}

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CorraObject):
            return self.to_dict() == other.to_dict()
        if isinstance(other, Mapping):
            return self.to_dict() == dict(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __dir__(self) -> List[str]:
        names = set(type(self)._fields) | {k for k in self._data if k.isidentifier()}
        return sorted(names | {"to_dict", "get", "response_metadata"})

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.to_dict()!r})"


class CorraList(list):
    """A JSON array answer (some Corra Intelligence lists), with ``response_metadata``."""

    response_metadata: Optional[ResponseMetadata] = None

    def to_dict(self) -> List[Any]:  # named like CorraObject's for symmetry
        return [to_plain(v) for v in self]


class BlobResponse(CorraObject):
    """A non-JSON answer (e.g. a PEM certificate): ``body`` (``str`` for text, else ``bytes``)."""

    __slots__ = ()
    _fields = frozenset({"body", "content_type"})
    _shape = "BlobResponse"
    body: Any
    content_type: Optional[str]


def to_plain(value: Any) -> Any:
    if isinstance(value, CorraObject):
        return value.to_dict()
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: to_plain(v) for k, v in value.items()}
    return value
