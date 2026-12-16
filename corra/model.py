"""Service models: the data the SDK is driven by (``corra/data/<service>/<version>/``).

Built from each product's public OpenAPI contract by ``scripts/build_models.py``. A model says,
for every operation, its HTTP method and path, where each parameter goes (path, query, header
or body), the shape of its answer, whether it is safe to retry and whether it is available to
access keys yet.
"""
from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Type

from .exceptions import UnknownOperationError, UnknownServiceError
from .objects import CorraList, CorraObject

DATA_PACKAGE = "corra.data"


def _data_dir() -> Path:
    # A plain path: corra/data has no __init__.py, and importlib.resources cannot open such a
    # folder on Python 3.9. The SDK is never imported from a zip file.
    return Path(__file__).resolve().parent / "data"


@cache
def available_services() -> tuple:
    return tuple(sorted(p.name for p in _data_dir().iterdir() if p.is_dir() and not p.name.startswith(("_", "."))))


@cache
def api_versions(service_name: str) -> tuple:
    if service_name not in available_services():
        raise UnknownServiceError(service_name=service_name, known=", ".join(available_services()))
    folder = _data_dir() / service_name
    return tuple(sorted(p.name for p in folder.iterdir() if p.is_dir()))


@cache
def load_json(service_name: str, api_version: str, kind: str) -> Dict[str, Any]:
    """``kind`` is ``service``, ``paginators`` or ``waiters``."""
    path = _data_dir() / service_name / api_version / f"{kind}-1.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


class Member:
    __slots__ = ("name", "python_name", "location", "required", "auto", "encoding", "ref", "documentation")

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.name: str = raw["name"]
        self.python_name: str = raw["python_name"]
        self.location: str = raw["location"]
        self.required: bool = bool(raw.get("required"))
        self.auto: Optional[str] = raw.get("auto")
        self.encoding: Optional[str] = raw.get("encoding")
        self.documentation: str = raw.get("documentation", "")
        self.ref: Dict[str, Any] = {k: v for k, v in raw.items()
                                    if k not in ("name", "python_name", "location", "required", "auto",
                                                 "encoding", "documentation")}


class OperationModel:
    def __init__(self, service: "ServiceModel", raw: Mapping[str, Any]) -> None:
        self.service = service
        self.raw = raw
        self.name: str = raw["name"]
        self.python_name: str = raw["python_name"]
        self.http_method: str = raw["http"]["method"]
        self.request_uri: str = raw["http"]["requestUri"]
        self.documentation: str = raw.get("documentation", "")
        self.description: str = raw.get("description", "")
        self.members: List[Member] = [Member(m) for m in raw["members"]]
        self.by_python_name: Dict[str, Member] = {m.python_name: m for m in self.members}
        self.payload: Optional[Dict[str, Any]] = raw.get("payload")
        self.output: Optional[Dict[str, Any]] = raw.get("output")
        self.availability: str = raw.get("availability", "available")
        self.idempotent: bool = bool(raw.get("idempotent"))
        self.errors: List[str] = raw.get("errors", [])

    @property
    def planned(self) -> bool:
        return self.availability == "planned"

    @property
    def has_idempotency_key(self) -> bool:
        return any(m.auto == "idempotency_token" for m in self.members)

    def __repr__(self) -> str:
        return f"OperationModel({self.service.service_name}.{self.name})"


class ServiceModel:
    def __init__(self, raw: Mapping[str, Any], paginators: Mapping[str, Any], waiters: Mapping[str, Any]) -> None:
        self.raw = raw
        self.metadata: Dict[str, Any] = raw["metadata"]
        self.service_name: str = self.metadata["service_name"]
        self.api_version: str = self.metadata["api_version"]
        self.product_name: str = self.metadata["product_name"]
        self.protocol: Dict[str, Any] = self.metadata["protocol"]
        self.shapes: Dict[str, Any] = raw["shapes"]
        self.errors: Dict[str, Any] = raw.get("errors", {})
        self._ops = {name: OperationModel(self, op) for name, op in raw["operations"].items()}
        self._by_python = {op.python_name: op for op in self._ops.values()}
        self.paginators: Dict[str, Any] = dict(paginators.get("paginators", {}))
        self.waiters: Dict[str, Any] = dict(waiters.get("waiters", {}))
        self._classes: Dict[str, Type[CorraObject]] = {}

    @property
    def operation_names(self) -> List[str]:
        return list(self._ops)

    def operation(self, name: str) -> OperationModel:
        op = self._ops.get(name) or self._by_python.get(name)
        if op is None:
            raise UnknownOperationError(operation_name=name, service_name=self.service_name)
        return op

    def operations(self) -> List[OperationModel]:
        return list(self._ops.values())

    # ── answers to objects ────────────────────────────────────────────────────────────────
    def register_types(self, classes: Mapping[str, Type[CorraObject]]) -> None:
        """The generated classes, by shape name."""
        self._classes = dict(classes)

    def build(self, ref: Optional[Mapping[str, Any]], value: Any) -> Any:
        """Wrap a decoded JSON value into response objects, following the model."""
        if value is None or ref is None:
            return _generic(value)
        if "shape" in ref:
            shape = self.shapes.get(ref["shape"])
            if shape is None:
                return _generic(value)
            if shape["type"] == "alias":
                return self.build({"shape": shape["target"]}, value)
            if shape["type"] != "structure":
                return self.build(shape, value)
            if not isinstance(value, dict):
                return _generic(value)
            cls = self._classes.get(ref["shape"], CorraObject)
            members = shape["members"]
            data = {k: (self.build(members[k], v) if k in members else _generic(v)) for k, v in value.items()}
            return cls(data)
        kind = ref.get("type")
        if kind == "list" and isinstance(value, list):
            return [self.build(ref.get("member"), v) for v in value]
        if kind == "map" and isinstance(value, dict):
            inner = ref.get("value")
            return CorraObject({k: self.build(inner, v) for k, v in value.items()})
        return _generic(value)

    def build_output(self, op: OperationModel, value: Any) -> Any:
        output = op.output
        if output is None:
            return CorraObject(value if isinstance(value, dict) else {})
        built = self.build(output, value)
        if isinstance(built, list):
            return CorraList(built)
        if not isinstance(built, CorraObject):
            return CorraObject({"value": built})
        return built


def _generic(value: Any) -> Any:
    if isinstance(value, dict):
        return CorraObject({k: _generic(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_generic(v) for v in value]
    return value


def load_service_model(service_name: str, api_version: Optional[str] = None) -> ServiceModel:
    """The service model (the newest API version unless one is named); one object per version."""
    versions = api_versions(service_name)
    if api_version is None:
        api_version = versions[-1]
    elif api_version not in versions:
        raise UnknownServiceError(service_name=f"{service_name} (API version {api_version})",
                                  known=", ".join(f"{service_name} {v}" for v in versions))
    return _load(service_name, api_version)


@cache
def _load(service_name: str, api_version: str) -> ServiceModel:
    return ServiceModel(load_json(service_name, api_version, "service"),
                        load_json(service_name, api_version, "paginators"),
                        load_json(service_name, api_version, "waiters"))
