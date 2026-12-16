#!/usr/bin/env python3
"""Build the SDK's service models from the Corra public API contracts.

    python scripts/build_models.py            # models-src/*.yaml -> corra/data/<service>/<version>/

Each Corra product publishes one OpenAPI 3.1 contract per API version (the single source the
Python, Java and .NET SDKs are generated from). This script turns each into a normalised,
botocore-style service model that the SDK loads at run time:

- ``service-1.json``: metadata (endpoint, token resource, protocol quirks), operations (HTTP
  binding, input members with their location, output shape, availability, idempotency) and
  shapes (structures, lists, maps, enums).
- ``paginators-1.json``: from each list operation's ``x-corra-pagination`` (or, where a contract
  has none, from its paging parameters and answer).
- ``waiters-1.json``: from the contract's ``x-corra-waiters`` (Corra DBaaS). A product whose
  contract declares none keeps a hand-written ``waiters-1.json`` (validated by the tests).

The script needs PyYAML (a development dependency); the SDK itself reads only JSON.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import keyword
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from corra.exceptions import category_name_for_status, class_name_for_code, guess_status  # noqa: E402

SRC = ROOT / "models-src"
DATA = ROOT / "corra" / "data"

#: The products, by the file name stem of their contract.
SERVICES = {
    "corra-datawarehouse": {
        "service_name": "datawarehouse",
        "class_name": "DataWarehouse",
        "product_name": "Corra Data Warehouse",
        "cli_aliases": ["dw"],
        "protocol": {
            "error_style": "envelope",
            "request_id_headers": ["X-Request-Id"],
        },
    },
    "corra-intelligence": {
        "service_name": "intelligence",
        "class_name": "Intelligence",
        "product_name": "Corra Intelligence",
        "cli_aliases": ["ai"],
        "protocol": {
            # AppError envelope, FastAPI's {"detail": [...]} for 422 and the per-IP throttle's
            # {"error": "Rate limit exceeded: ..."} string.
            "error_style": "envelope",
            "request_id_headers": ["X-Request-ID"],
        },
        # FastAPI answers a request that fails validation with {"detail": [...]}; every Corra SDK
        # maps it to this code.
        "extra_errors": {"REQUEST_VALIDATION_FAILED": 422},
    },
    "corra-dbaas": {
        "service_name": "dbaas",
        "class_name": "DBaaS",
        "product_name": "Corra DBaaS",
        "cli_aliases": ["db"],
        "protocol": {
            "error_style": "problem",
            "request_id_headers": ["Corra-Request-Id"],
            "organisation_header": "Corra-Organisation",
        },
    },
}

#: Header parameters the SDK fills in itself. The caller may still pass them.
AUTO_HEADERS = {
    "idempotency-key": "idempotency_token",
    "corra-organisation": "organisation",
    "x-corra-content-sha256": "content_sha256",
}
#: Header parameters whose value the SDK must percent-encode (RFC 3986).
PERCENT_ENCODED_HEADERS = {"corra-justification"}

#: Names a response object reserves for its own methods.
RESERVED_ATTRIBUTES = {"to_dict", "get", "response_metadata"}


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    s = re.sub(r"[^0-9A-Za-z_]+", "_", s).strip("_").lower()
    s = re.sub(r"_+", "_", s)
    if not s:
        s = "value"
    if s[0].isdigit():
        s = "n_" + s
    if keyword.iskeyword(s) or s in {"self", "kwargs"}:
        s += "_"
    return s


def pascal(name: str) -> str:
    parts = re.split(r"[^0-9A-Za-z]+", name)
    out = "".join(p[:1].upper() + p[1:] for p in parts if p)
    if not out or out[0].isdigit():
        out = "N" + out
    return out


class Builder:
    def __init__(self, doc: dict[str, Any], spec: dict[str, Any]):
        self.doc = doc
        self.spec = spec
        self.schemas: dict[str, Any] = doc.get("components", {}).get("schemas", {})
        self.shapes: dict[str, Any] = {}
        self.building: set[str] = set()
        #: operationId -> the contract's x-corra-pagination / x-corra-waiters.
        self.pagination: dict[str, Any] = {}
        self.waiter_specs: dict[str, list[Any]] = {}

    # ── $ref helpers ──────────────────────────────────────────────────────────────────────
    def deref(self, node: Any) -> Any:
        seen = 0
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/"):
                raise ValueError(f"external $ref not supported: {ref}")
            cur: Any = self.doc
            for part in ref[2:].split("/"):
                cur = cur[part.replace("~1", "/").replace("~0", "~")]
            node = cur
            seen += 1
            if seen > 50:
                raise ValueError(f"$ref loop at {ref}")
        return node

    # ── shapes ────────────────────────────────────────────────────────────────────────────
    def unique_name(self, base: str) -> str:
        name = pascal(base)
        if name not in self.shapes and name not in self.schemas and name not in self.building:
            return name
        i = 2
        while f"{name}{i}" in self.shapes or f"{name}{i}" in self.schemas:
            i += 1
        return f"{name}{i}"

    def ref(self, schema: Any, context: str) -> dict[str, Any]:
        """A member reference ({"shape": name} or an inline primitive) for a schema."""
        if schema is None or schema is True or schema == {}:
            return {"type": "any"}
        if isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1]
                self.named_shape(name)
                target = self.shapes.get(name)
                if target is not None and target["type"] not in ("structure",):
                    # Enums, lists and aliases are inlined at the point of use (keeps the
                    # model readable) but keep their name for documentation.
                    inline = {k: v for k, v in target.items() if k != "documentation"}
                    inline["alias"] = name
                    return inline
                return {"shape": name}
            return self.ref(self.deref(schema), context)
        return self.inline(schema, context)

    def named_shape(self, name: str) -> None:
        if name in self.shapes or name in self.building:
            return
        self.building.add(name)
        schema = self.schemas[name]
        shape = self.build_shape(schema, name)
        self.building.discard(name)
        self.shapes[name] = shape

    def nullable_split(self, schema: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """(the schema without its null alternative, whether null is allowed)."""
        nullable = False
        types = schema.get("type")
        if isinstance(types, list) and "null" in types:
            rest = [t for t in types if t != "null"]
            schema = dict(schema)
            schema["type"] = rest[0] if len(rest) == 1 else rest
            nullable = True
        for key in ("anyOf", "oneOf"):
            alts = schema.get(key)
            if alts and any(isinstance(a, dict) and a.get("type") == "null" for a in alts):
                others = [a for a in alts if not (isinstance(a, dict) and a.get("type") == "null")]
                nullable = True
                base = {k: v for k, v in schema.items() if k != key}
                if len(others) == 1:
                    merged = dict(others[0])
                    for k in ("description", "default", "title"):
                        if k in base and k not in merged:
                            merged[k] = base[k]
                    schema = merged
                else:
                    base[key] = others
                    schema = base
        return schema, nullable

    def inline(self, schema: dict[str, Any], context: str) -> dict[str, Any]:
        schema, nullable = self.nullable_split(schema)
        out = self._inline(schema, context)
        if nullable:
            out["nullable"] = True
        return out

    def _inline(self, schema: dict[str, Any], context: str) -> dict[str, Any]:
        if "$ref" in schema:
            return self.ref(schema, context)
        if "allOf" in schema:
            parts = schema["allOf"]
            if len(parts) == 1 and not schema.get("properties"):
                return self.ref(parts[0], context)
            return self.structure_ref(self.merge_all_of(schema), context)
        for key in ("anyOf", "oneOf"):
            if key in schema:
                alts = schema[key]
                if len(alts) == 1:
                    return self.ref(alts[0], context)
                return {"type": "any", "variants": [self.variant_name(a) for a in alts]}
        t = schema.get("type")
        if isinstance(t, list):
            return {"type": "any", "variants": t}
        if "const" in schema and t is None:
            t = type_of_value(schema["const"])
        if t == "object" or (t is None and "properties" in schema):
            if schema.get("properties"):
                return self.structure_ref(schema, context)
            extra = schema.get("additionalProperties")
            if isinstance(extra, dict) and extra:
                return {"type": "map", "value": self.ref(extra, context + "Value")}
            return {"type": "map", "value": {"type": "any"}}
        if t == "array":
            return {"type": "list", "member": self.ref(schema.get("items"), context + "Item")}
        if t in ("string", "integer", "number", "boolean"):
            out: dict[str, Any] = {"type": t}
            if "enum" in schema:
                out["enum"] = [v for v in schema["enum"] if v is not None]
            if "const" in schema:
                out["enum"] = [schema["const"]]
            if schema.get("format"):
                out["format"] = schema["format"]
            if t == "string" and (schema.get("format") == "binary" or schema.get("contentMediaType")):
                out["type"] = "blob"
            if "default" in schema and isinstance(schema["default"], (str, int, float, bool)):
                out["default"] = schema["default"]
            for bound in ("minimum", "maximum"):
                if isinstance(schema.get(bound), (int, float)) and not isinstance(schema.get(bound), bool):
                    out[bound] = schema[bound]
            return out
        if t == "null":
            return {"type": "any", "nullable": True}
        return {"type": "any"}

    def variant_name(self, alt: Any) -> str:
        if isinstance(alt, dict) and "$ref" in alt:
            return alt["$ref"].rsplit("/", 1)[-1]
        if isinstance(alt, dict):
            return str(alt.get("type", "object"))
        return "any"

    def merge_all_of(self, schema: dict[str, Any]) -> dict[str, Any]:
        merged: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        for part in schema.get("allOf", []):
            part = self.deref(part)
            if "allOf" in part:
                part = self.merge_all_of(part)
            merged["properties"].update(part.get("properties", {}))
            merged["required"] += [r for r in part.get("required", []) if r not in merged["required"]]
            if "description" in part and "description" not in merged:
                merged["description"] = part["description"]
        merged["properties"].update(schema.get("properties", {}))
        merged["required"] += [r for r in schema.get("required", []) if r not in merged["required"]]
        if "description" in schema:
            merged["description"] = schema["description"]
        return merged

    def structure_ref(self, schema: dict[str, Any], context: str) -> dict[str, Any]:
        name = self.unique_name(context)
        self.building.add(name)
        shape = self.build_structure(schema, name)
        self.building.discard(name)
        self.shapes[name] = shape
        return {"shape": name}

    def build_shape(self, schema: dict[str, Any], name: str) -> dict[str, Any]:
        schema_nn, nullable = self.nullable_split(schema)
        if "allOf" in schema_nn and not (len(schema_nn["allOf"]) == 1 and not schema_nn.get("properties")):
            schema_nn = self.merge_all_of(schema_nn)
        is_struct = schema_nn.get("type") == "object" or (
            schema_nn.get("type") is None and "properties" in schema_nn)
        if is_struct and schema_nn.get("properties"):
            return self.build_structure(schema_nn, name)
        out = self._inline(schema_nn, name)
        if "shape" in out:  # an alias of another structure
            target = out["shape"]
            out = {"type": "alias", "target": target}
        if nullable:
            out["nullable"] = True
        doc = schema.get("description")
        if doc:
            out["documentation"] = doc.strip()
        return out

    def build_structure(self, schema: dict[str, Any], name: str) -> dict[str, Any]:
        required = set(schema.get("required", []))
        members: dict[str, Any] = {}
        used_py: set[str] = set()
        for prop, sub in (schema.get("properties") or {}).items():
            ref = self.ref(sub, f"{name}_{prop}")
            sub_d = sub if isinstance(sub, dict) else {}
            doc = sub_d.get("description") or (self.deref(sub_d).get("description") if "$ref" in sub_d else None)
            member = dict(ref)
            if prop in required:
                member["required"] = True
            if doc:
                member["documentation"] = str(doc).strip()
            py = snake(prop) if not prop.isidentifier() or keyword.iskeyword(prop) else prop
            if py in RESERVED_ATTRIBUTES:
                py += "_"
            while py in used_py:
                py += "_"
            used_py.add(py)
            if py != prop:
                member["python_name"] = py
            members[prop] = member
        out: dict[str, Any] = {"type": "structure", "members": members}
        if schema.get("description"):
            out["documentation"] = schema["description"].strip()
        return out

    # ── operations ────────────────────────────────────────────────────────────────────────
    def operations(self) -> dict[str, Any]:
        ops: dict[str, Any] = {}
        for path, item in self.doc["paths"].items():
            shared = item.get("parameters", [])
            for method in ("get", "put", "post", "patch", "delete"):
                op = item.get(method)
                if op is None:
                    continue
                ops[op["operationId"]] = self.operation(path, method.upper(), op, shared)
        return dict(sorted(ops.items()))

    def operation(self, path: str, method: str, op: dict[str, Any], shared: list[Any]) -> dict[str, Any]:
        name = op["operationId"]
        params: dict[str, Any] = {}
        for p in shared + op.get("parameters", []):
            p = self.deref(p)
            params[(p["in"], p["name"])] = p  # operation level wins
        members: list[dict[str, Any]] = []
        used: set[str] = set()
        idempotency = False
        for (loc, wire), p in params.items():
            if loc == "cookie":
                continue
            ref = self.ref(p.get("schema"), f"{name}_{wire}")
            m: dict[str, Any] = {"name": wire, "python_name": snake(wire), "location": loc, **ref}
            if p.get("required"):
                m["required"] = True
            if p.get("description"):
                m["documentation"] = p["description"].strip()
            if loc == "header":
                auto = AUTO_HEADERS.get(wire.lower())
                if auto:
                    m["auto"] = auto
                    m.pop("required", None)
                    if auto == "idempotency_token":
                        idempotency = True
                        m["python_name"] = "idempotency_key"
                    elif auto == "organisation":
                        m["python_name"] = "organisation_id"
                    elif auto == "content_sha256":
                        m["python_name"] = "content_sha256"
                if wire.lower() in PERCENT_ENCODED_HEADERS:
                    m["encoding"] = "percent"
                    m["python_name"] = "justification"
            members.append(m)
            used.add(m["python_name"])

        payload: dict[str, Any] | None = None
        body = op.get("requestBody")
        if body is not None:
            body = self.deref(body)
            content = body.get("content", {})
            required = bool(body.get("required"))
            if "application/json" in content:
                schema = content["application/json"].get("schema")
                resolved = self.deref(schema) if schema else {}
                resolved_nn, _ = self.nullable_split(resolved)
                if "allOf" in resolved_nn:
                    resolved_nn = self.merge_all_of(resolved_nn)
                ref = self.ref(schema, f"{name}Request")
                if resolved_nn.get("properties") and "shape" in ref:
                    payload = {"type": "json", "shape": ref["shape"], "required": required}
                    shape = self.shapes[ref["shape"]]
                    for prop, mdef in shape["members"].items():
                        py = mdef.get("python_name", prop)
                        py = snake(py) if not py.isidentifier() else py
                        if py in used:
                            py = "body_" + py
                        m = {k: v for k, v in mdef.items() if k not in ("python_name", "required")}
                        m.update({"name": prop, "python_name": py, "location": "body"})
                        if mdef.get("required") and required:
                            m["required"] = True
                        members.append(m)
                        used.add(py)
                else:
                    payload = {"type": "json-value", "required": required}
                    m = {"name": "body", "python_name": "body", "location": "payload", **ref}
                    if required:
                        m["required"] = True
                    members.append(m)
            elif any(c.startswith("application/octet-stream") or "binary" in json.dumps(v) for c, v in content.items()):
                media = next(iter(content))
                payload = {"type": "binary", "media_type": media, "required": required}
                m = {"name": "body", "python_name": "body", "location": "payload", "type": "blob",
                     "documentation": "The bytes to send: ``bytes``, ``bytearray`` or ``memoryview``."}
                if required:
                    m["required"] = True
                members.append(m)
            else:
                raise ValueError(f"{name}: unsupported request content {list(content)}")

        # Output: the first 2xx answer with a body.
        output: dict[str, Any] | None = None
        success = []
        errors: list[str] = []
        for status, resp in (op.get("responses") or {}).items():
            resp = self.deref(resp)
            if str(status).startswith("2"):
                success.append(int(status))
                if output is None:
                    content = resp.get("content") or {}
                    if "application/json" in content:
                        output = {"content_type": "json",
                                  **self.ref(content["application/json"].get("schema"), f"{name}Response")}
                    elif content:
                        media = next(iter(content))
                        output = {"content_type": "text" if media.startswith(("text/", "application/x-pem")) else "blob",
                                  "media_type": media, "type": "blob"}
            else:
                errors += codes_in(resp.get("description", ""), self.spec["protocol"]["error_style"])

        documentation = (op.get("summary") or "").strip()
        description = (op.get("description") or "").strip()
        out: dict[str, Any] = {
            "name": name,
            "python_name": snake(name),
            "http": {"method": method, "requestUri": path, "responseCodes": sorted(success)},
            "documentation": documentation,
            "members": members,
        }
        if description:
            out["description"] = description
        if payload:
            out["payload"] = payload
        if output:
            out["output"] = output
        if op.get("tags"):
            out["tags"] = op["tags"]
        if op.get("x-corra-availability"):
            out["availability"] = op["x-corra-availability"]
        if op.get("x-corra-machine") is not None:
            out["machine"] = bool(op["x-corra-machine"])
        # Safe to retry after the request may have reached the service: read-only and
        # replace-style methods, changes the service de-duplicates by Idempotency-Key, and
        # operations the contract marks x-corra-idempotent (reads sent as POST, cancels, pauses).
        out["idempotent"] = method in ("GET", "HEAD", "PUT", "DELETE") or idempotency \
            or op.get("x-corra-idempotent") is True
        if idempotency:
            out["idempotency_key"] = True
        if op.get("x-corra-pagination") is not None:
            self.pagination[name] = op["x-corra-pagination"]
        if op.get("x-corra-waiters"):
            self.waiter_specs[name] = list(op["x-corra-waiters"])
        gaps = op.get("x-corra-convention-gap")
        if gaps:
            out["convention_gaps"] = [g if isinstance(g, str) else f"{g.get('topic')}: {g.get('detail')}" for g in gaps]
        xc = op.get("x-corra")
        if isinstance(xc, dict) and xc.get("permission"):
            out["permission"] = xc["permission"]
        if op.get("deprecated"):
            out["deprecated"] = True
        if errors:
            out["errors"] = sorted(set(errors))
        return out

    # ── pagination ────────────────────────────────────────────────────────────────────────
    def paginators(self, ops: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, op in ops.items():
            if name in self.pagination:
                cfg = self.declared_paginator(name, self.pagination[name])
                if cfg:
                    out[op["python_name"]] = {"operation": name, **cfg}
                continue
            if op["http"]["method"] != "GET":
                continue
            q = {m["name"]: m for m in op["members"] if m["location"] == "query"}
            output = op.get("output") or {}
            out_shape = self.shapes.get(output.get("shape", "")) if "shape" in output else None
            members = (out_shape or {}).get("members", {})
            cfg: dict[str, Any] | None = None
            if "next_token" in q and "next_token" in members:
                cfg = {"input_token": "next_token", "output_token": "next_token",
                       "limit_key": "max_results" if "max_results" in q else None,
                       "result_key": "items"}
            elif "cursor" in q and "meta" in members and "data" in members:
                cfg = {"input_token": "cursor", "output_token": "meta.next_cursor",
                       "more_results": "meta.has_more", "limit_key": "limit" if "limit" in q else None,
                       "result_key": "data"}
            elif "cursor" in q and "page" in members and "items" in members:
                cfg = {"input_token": "cursor", "output_token": "page.next_cursor",
                       "limit_key": "limit" if "limit" in q else None, "result_key": "items"}
            elif "offset" in q and "limit" in q:
                limit = q["limit"]
                if output.get("type") == "list":
                    result_key = ""
                elif "data" in members:
                    result_key = "data"
                elif "items" in members:
                    result_key = "items"
                else:
                    continue
                cfg = {"mode": "offset", "input_token": "offset", "limit_key": "limit",
                       "result_key": result_key, "default_page_size": default_of(self, limit) or 50}
            if cfg:
                out[op["python_name"]] = {"operation": name, **{k: v for k, v in cfg.items() if v is not None}}
        return dict(sorted(out.items()))


    def declared_paginator(self, name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        """A paginator from an operation's ``x-corra-pagination``; None for a bounded list."""
        style = spec.get("style")
        if style is None and "input_token" in spec:  # Corra Intelligence: the names themselves
            cfg = {"input_token": spec["input_token"], "output_token": pointer_path(spec["output_token"]),
                   "result_key": pointer_path(spec.get("items", "items"))}
            if spec.get("limit_key"):
                cfg["limit_key"] = spec["limit_key"]
            return cfg
        if style == "none":
            return None
        request = spec.get("request") or {}
        response = spec.get("response") or {}
        if style == "cursor":
            cfg = {"input_token": request["page_token"], "output_token": pointer_path(response["next_page_token"]),
                   "result_key": pointer_path(response.get("items", "/items"))}
            if request.get("page_size"):
                cfg["limit_key"] = request["page_size"]
            return cfg
        if style == "sequence":
            # The next page starts after the last item's sequence number; a short page is the last.
            convention = (spec.get("convention") or {}).get("next_token (response)", "items[-1].seq")
            match = re.fullmatch(r"\w+\[-1\]\.(\w+)", convention)
            return {"mode": "sequence", "input_token": request["page_token"],
                    "limit_key": request.get("page_size"),
                    "result_key": pointer_path(response.get("items", "/items")),
                    "sequence_key": match.group(1) if match else "seq",
                    "default_page_size": (spec.get("page_size") or {}).get("default", 100)}
        raise ValueError(f"{name}: unknown x-corra-pagination style {style!r}")

    # ── waiters ───────────────────────────────────────────────────────────────────────────
    def waiters(self, ops: dict[str, Any]) -> dict[str, Any] | None:
        """Waiters from the contract's ``x-corra-waiters``; None when it declares none."""
        if not self.waiter_specs:
            return None
        out: dict[str, Any] = {}
        for op_name, specs in sorted(self.waiter_specs.items()):
            for spec in specs:
                argument = pointer_path(spec["status_pointer"])
                states = self.enum_of(spec.get("status_schema"))
                for state in list(spec.get("success", [])) + list(spec.get("failure", [])):
                    if states is not None and state not in states:
                        raise ValueError(f"waiter {spec['name']}: {state!r} is not in {spec.get('status_schema')}")
                interval = spec.get("poll_interval_seconds", 15)
                waiter: dict[str, Any] = {
                    "description": waiter_description(spec, ops[op_name]),
                    "operation": op_name,
                    "delay": interval,
                    "max_delay": interval,
                    "max_wait_seconds": spec.get("max_wait_seconds"),
                    "status_schema": spec.get("status_schema"),
                    "acceptors": [
                        {"matcher": "path", "argument": argument, "expected": list(spec.get("success", [])),
                         "state": "success"},
                        {"matcher": "path", "argument": argument, "expected": list(spec.get("failure", [])),
                         "state": "failure"},
                        # A 404 while waiting is a failure (the contract's rule for every waiter).
                        {"matcher": "error_status", "expected": 404, "state": "failure"},
                    ],
                }
                out[snake(spec["name"])] = {k: v for k, v in waiter.items() if v is not None}
        return {"version": "1.0", "generated_from": "x-corra-waiters", "waiters": dict(sorted(out.items()))}

    def enum_of(self, schema_ref: str | None) -> list[Any] | None:
        """The enum values of ``Schema`` or ``Schema.property`` (None when it has no enum)."""
        if not schema_ref:
            return None
        name, _, prop = schema_ref.partition(".")
        schema = self.deref(self.schemas.get(name, {}))
        if prop:
            schema = self.deref((schema.get("properties") or {}).get(prop, {}))
        schema, _ = self.nullable_split(schema)
        values = schema.get("enum")
        return [v for v in values if v is not None] if values else None


def pointer_path(pointer: str) -> str:
    """A JSON Pointer (``/page/next_cursor``) or dotted path as the SDK's dotted path."""
    return pointer.strip("/").replace("/", ".") if pointer.startswith("/") else pointer


def waiter_description(spec: dict[str, Any], op: dict[str, Any]) -> str:
    success = ", ".join(spec.get("success", []))
    failure = ", ".join(spec.get("failure", []))
    text = f"Wait until {op['name']} answers {spec['status_pointer'].strip('/')} {success}"
    if failure:
        text += f"; {failure} (or 404) end the wait with an error"
    return text + f". Checks every {spec.get('poll_interval_seconds', 15)} s for up to {spec.get('max_wait_seconds')} s."


def default_of(builder: Builder, member: dict[str, Any]) -> int | None:
    """The page size a list operation uses when none is given (its ``limit`` default)."""
    return member.get("default")


def type_of_value(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


CODE_UPPER = re.compile(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)`")
CODE_SNAKE = re.compile(r"`(?:\d{3} )?([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")


def codes_in(text: str, style: str) -> list[str]:
    pattern = CODE_SNAKE if style == "problem" else CODE_UPPER
    return [c for c in pattern.findall(text or "") if "<" not in c]


def collect_errors(builder: Builder, ops: dict[str, Any], doc: dict[str, Any], style: str) -> dict[str, Any]:
    """Every error code the contract names, with the HTTP status it comes with."""
    found: dict[str, int | None] = {}

    def add(code: str, status: int | None) -> None:
        if code not in found or (found[code] is None and status is not None):
            found[code] = status

    responses = doc.get("components", {}).get("responses", {})
    for op_path in doc["paths"].values():
        for _method, op in op_path.items():
            if not isinstance(op, dict) or "responses" not in op:
                continue
            for status, resp in op["responses"].items():
                desc = builder.deref(resp).get("description", "")
                st = int(status) if str(status).isdigit() else None
                for c in codes_in(desc, style):
                    add(c, st)
    for resp in responses.values():
        for c in codes_in(resp.get("description", ""), style):
            add(c, None)
    schemas = doc.get("components", {}).get("schemas", {})
    if style == "problem" and "ProblemCode" in schemas:
        for c in schemas["ProblemCode"].get("enum", []):
            add(c, None)
    env = schemas.get("ErrorEnvelope", {})
    code_desc = (((env.get("properties") or {}).get("error") or {}).get("properties") or {}).get("code", {}).get("description", "")
    for c in re.findall(r"\b([A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+)\b", code_desc):
        add(c, None)
    for c in codes_in(doc.get("info", {}).get("description", ""), style):
        add(c, None)
    # Status codes written next to the code in the description ("`403 organisation_mismatch`").
    info = doc.get("info", {}).get("description", "")
    for st, c in re.findall(r"`(\d{3}) ([A-Za-z_]+)`", info):
        if c in found:
            found[c] = int(st)
    # Not codes: header names, schema names and the like that match the pattern.
    for noise in ("X_REQUEST_ID", "CORRA_ENDPOINT_URL_INTELLIGENCE", "CORRA_ENDPOINT_URL_DBAAS",
                  "UPPER_SNAKE", "RESOURCE_NOT_FOUND", "AGENTS_ENABLED", "ANALYSIS_ENABLED"):
        found.pop(noise, None)
    for c in list(found):
        if c.startswith(("CORRA_", "VITE_")) or c.endswith("_ENABLED") or c.endswith("_ALLOWLIST"):
            found.pop(c)
    # A code the error envelope's "Known codes" list names is always a code (FEATURE_NOT_ENABLED is
    # not a feature flag); its status is the "CODE (NNN)" an operation's description writes.
    text = json.dumps(doc)
    for c in re.findall(r"\b([A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+)\b", code_desc.split("Known codes:", 1)[-1]):
        if found.get(c) is None:
            m = re.search(re.escape(c) + r"`?\s*\((\d{3})\)", text)
            found[c] = int(m.group(1)) if m else found.get(c)
    # A server setting named in prose, not a code.
    found.pop("ACCESS_KEY_RATE_LIMIT_PER_MINUTE", None)
    if style == "problem" and "ProblemCode" in schemas:
        # The enum is authoritative; backticked snake_case words elsewhere are often field names.
        allowed = set(schemas["ProblemCode"].get("enum", []))
        found = {c: s for c, s in found.items() if c in allowed}
        # ... and so is its status table, for RFC 9457 problems.
        for c, st in (schemas["ProblemCode"].get("x-corra-http-status") or {}).items():
            found[c] = int(st)
    for c, st in (builder.spec.get("extra_errors") or {}).items():
        found.setdefault(c, st)
    return {c: ({"status": s} if s else {}) for c, s in sorted(found.items())}


def error_classes(errors: dict[str, Any]) -> dict[str, Any]:
    """Each code's status, category and Python class name (the rule all three SDKs share)."""
    out: dict[str, Any] = {}
    for code, info in errors.items():
        status = info.get("status") or guess_status(code)
        entry: dict[str, Any] = {"python_name": class_name_for_code(code), "category": category_name_for_status(status)}
        if status:
            entry["status"] = status
        out[code] = entry
    return out


def build(path: Path) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    match = re.fullmatch(r"(corra-[a-z]+)-(\d{4}-\d{2}-\d{2})", path.stem)
    if not match:
        raise ValueError(f"{path.name}: expected corra-<product>-<YYYY-MM-DD>.yaml")
    spec = SERVICES[match.group(1)]
    raw = path.read_bytes()
    doc = yaml.safe_load(raw)
    version = doc["info"]["version"]
    builder = Builder(doc, spec)
    ops = builder.operations()
    for name in list(doc.get("components", {}).get("schemas", {})):
        builder.named_shape(name)  # keep every schema the contract names
    server = doc["servers"][0]
    schemes = doc.get("components", {}).get("securitySchemes", {})
    scheme = next(iter(schemes.values()))
    flows = scheme.get("flows", {}).get("clientCredentials", {})
    resource = (scheme.get("x-corra-resource") or flows.get("x-corra-resource")
                or (flows.get("x-corra-token-request") or {}).get("resource"))
    token_template = (scheme.get("x-corra-token-url-template") or flows.get("x-corra-token-url-template")
                      or "https://{cell}-id.corra.timefiber.co/oauth2/token")
    style = spec["protocol"]["error_style"]
    metadata = {
        "service_name": spec["service_name"],
        "class_name": spec["class_name"],
        "product_name": spec["product_name"],
        "api_version": version,
        "title": doc["info"]["title"],
        "summary": (doc["info"].get("summary") or "").strip(),
        "documentation": (doc["info"].get("description") or "").strip(),
        "endpoint_template": server["url"],
        "cells": server.get("variables", {}).get("cell", {}).get("enum", []),
        "token_resource": resource,
        "token_url_template": token_template,
        "protocol": spec["protocol"],
        "cli_aliases": spec["cli_aliases"],
        "source": {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest()},
    }
    if not resource:
        raise ValueError(f"{path.name}: no token resource")
    model = {
        "version": "1.0",
        "metadata": metadata,
        "operations": ops,
        "shapes": dict(sorted(builder.shapes.items())),
        "errors": error_classes(collect_errors(builder, ops, doc, style)),
    }
    paginators = {"version": "1.0", "paginators": builder.paginators(ops)}
    return spec["service_name"], version, model, paginators, builder.waiters(ops)


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=1, sort_keys=False, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if the models on disk are stale")
    args = parser.parse_args(argv)
    stale = []
    for path in sorted(SRC.glob("corra-*.yaml")):
        service, version, model, paginators, waiters = build(path)
        out = DATA / service / version
        files = [("service-1.json", model), ("paginators-1.json", paginators)]
        if waiters is not None:
            files.append(("waiters-1.json", waiters))
        for fname, obj in files:
            target = out / fname
            text = dump(obj)
            if args.check:
                if not target.exists() or target.read_text(encoding="utf-8") != text:
                    stale.append(str(target.relative_to(ROOT)))
                continue
            out.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        if not args.check:
            print(f"{service} {version}: {len(model['operations'])} operations, {len(model['shapes'])} shapes, "
                  f"{len(paginators['paginators'])} paginators, {len(model['errors'])} error codes")
    if stale:
        print("stale models (run scripts/build_models.py):\n  " + "\n  ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
