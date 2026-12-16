"""Every operation of every model round-trips through its generated method.

For each operation the test builds parameters from the model (every member), calls the typed
method, and checks the request a mock Corra receives: the method, the path with its parameters
filled in and escaped, the query string, the headers and the JSON or binary body, each as the
contract places it. It then answers with a sample built from the operation's answer shape and
checks the SDK gives it back as the generated type, losslessly.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Tuple
from urllib.parse import quote

import httpx
import pytest

import corra
from corra.model import available_services, load_service_model
from tests.conftest import ENDPOINTS, ORG


def sample(model, ref: Dict[str, Any], name: str = "v", depth: int = 0) -> Any:
    if ref is None:
        return "x"
    if "shape" in ref:
        shape = model.shapes[ref["shape"]]
        if shape["type"] == "structure":
            if depth > 3:
                return {}
            return {k: sample(model, m, k, depth + 1) for k, m in shape["members"].items()}
        if shape["type"] == "alias":
            return sample(model, {"shape": shape["target"]}, name, depth)
        return sample(model, shape, name, depth)
    kind = ref.get("type", "any")
    if ref.get("enum"):
        return ref["enum"][0]
    if kind == "string":
        fmt = ref.get("format")
        if fmt == "date-time":
            return "2026-12-16T00:00:00Z"
        if fmt == "date":
            return "2026-12-16"
        if fmt == "uuid":
            return "0b8f6c1e-2c1d-4c7a-9a59-6f1d2e3a4b5c"
        return f"{name}-1"
    if kind == "integer":
        return int(ref.get("minimum", 1)) if ref.get("minimum", 1) >= 0 else 1
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "blob":
        return b"col_a,col_b\n1,2\n"
    if kind == "list":
        return [] if depth > 3 else [sample(model, ref.get("member"), name, depth + 1)]
    if kind == "map":
        return {"key": sample(model, ref.get("value"), name, depth + 1)} if depth <= 3 else {}
    if kind == "alias":
        return sample(model, {"shape": ref["target"]}, name, depth)
    return {"any": "value"}


def cases() -> List[Tuple[str, str]]:
    out = []
    for service in available_services():
        model = load_service_model(service)
        for op in model.operations():
            out.append((service, op.name))
    return out


ALL_CASES = cases()


def test_every_service_has_operations():
    services = {s for s, _ in ALL_CASES}
    assert services == {"datawarehouse", "intelligence", "dbaas"}
    counts = {s: sum(1 for x, _ in ALL_CASES if x == s) for s in services}
    # The final contracts of 2026-12-16 (DW gained sources, files, marts and pipeline runs; DBaaS
    # DeliverDatabaseUserCredential and GetCallerIdentity; Intelligence GetCallerIdentity, with
    # /auth/me now GetCurrentPrincipal).
    assert counts == {"datawarehouse": 18, "intelligence": 65, "dbaas": 114}


@pytest.mark.parametrize("service,operation", ALL_CASES, ids=[f"{s}.{o}" for s, o in ALL_CASES])
def test_operation_round_trips(service, operation, make_client, mock, planned_config):
    model = load_service_model(service)
    op = model.operation(operation)
    # Available operations send with the default configuration; planned ones need the switch.
    client = make_client(service, config=planned_config) if op.planned else make_client(service)
    method = getattr(client, op.python_name)

    params: Dict[str, Any] = {}
    for m in op.members:
        if m.auto == "content_sha256":
            continue
        value = sample(model, dict(m.ref), m.python_name)
        if m.location == "path" and isinstance(value, str):
            value = f"{m.python_name}/ id"  # must be escaped into one path segment
        params[m.python_name] = value

    expected_path = op.request_uri
    for m in op.members:
        if m.location == "path":
            expected_path = expected_path.replace("{" + m.name + "}", quote(str(params[m.python_name]), safe=""))
    base = ENDPOINTS[service]

    response_body: Any
    output = op.output or {}
    if output.get("content_type") in ("text", "blob"):
        response = httpx.Response(200, content=b"-----BEGIN CERTIFICATE-----\n",
                                  headers={"Content-Type": output.get("media_type", "text/plain")})
        response_body = None
    elif op.output is None:
        response = httpx.Response(204)
        response_body = None
    else:
        response_body = sample(model, output, "out")
        status = op.raw["http"]["responseCodes"][0] if op.raw["http"]["responseCodes"] else 200
        response = httpx.Response(status, json=response_body)

    route = mock.route(method=op.http_method, url=f"{base}{expected_path}").mock(return_value=response)
    result = method(**params)
    assert route.call_count == 1, f"{operation}: no request to {op.http_method} {expected_path}"
    request = route.calls[0].request
    assert request.url.raw_path.split(b"?")[0].decode() == "/" + (base + expected_path).split("/", 3)[3]

    # Query string
    query = {}
    for key, value in request.url.params.multi_items():
        query.setdefault(key, []).append(value)
    for m in op.members:
        if m.location == "query":
            assert m.name in query, f"{operation}: query {m.name} missing"
    assert set(query) == {m.name for m in op.members if m.location == "query"}

    # Headers
    for m in op.members:
        if m.location == "header":
            assert m.name.lower() in {k.lower() for k in request.headers}, f"{operation}: header {m.name}"
    if any(m.auto == "organisation" for m in op.members):
        assert request.headers.get("Corra-Organisation") == params.get("organisation_id")

    # Body
    if op.payload and op.payload["type"] == "binary":
        assert request.content == params["body"]
        assert request.headers["x-corra-content-sha256"] == hashlib.sha256(params["body"]).hexdigest()
    elif op.payload and op.payload["type"] == "json":
        sent = json.loads(request.content)
        expected = {m.name: params[m.python_name] for m in op.members if m.location == "body"}
        assert sent == json.loads(json.dumps(expected, default=str)), f"{operation}: body"
    elif op.payload and op.payload["type"] == "json-value":
        assert json.loads(request.content) == params["body"]
    else:
        assert not request.content

    # Answer
    assert result.response_metadata.http_status == response.status_code
    if response_body is not None:
        plain = result.to_dict()
        assert plain == response_body, f"{operation}: answer not round-tripped"
        if "shape" in output and model.shapes[output["shape"]]["type"] == "structure":
            assert type(result).__name__ == output["shape"]
            assert type(result).__module__ == f"corra.services.{service}.types"


def test_planned_flags_match_contracts():
    # Only Intelligence ListWorkspaces is still planned; the old DW contract had no
    # x-corra-availability at all (missing = available).
    planned = {service: sorted(op.name for op in load_service_model(service).operations() if op.planned)
               for service in available_services()}
    assert planned == {"datawarehouse": [], "intelligence": ["ListWorkspaces"], "dbaas": []}


def contract(service):
    import yaml

    from corra.model import _data_dir

    meta = load_service_model(service).metadata
    path = _data_dir().parent.parent / "models-src" / meta["source"]["file"]
    return yaml.safe_load(path.read_text())


def contract_operations(service):
    for item in contract(service)["paths"].values():
        for method, op in item.items():
            if isinstance(op, dict) and "operationId" in op:
                yield method, op


@pytest.mark.parametrize("service", ["datawarehouse", "intelligence", "dbaas"])
def test_availability_follows_the_contract(service):
    model = load_service_model(service)
    for _method, op in contract_operations(service):
        assert model.operation(op["operationId"]).planned == (op.get("x-corra-availability") == "planned")


@pytest.mark.parametrize("service", ["intelligence", "dbaas"])
def test_x_corra_idempotent_operations_are_retry_safe(service):
    model = load_service_model(service)
    marked = [op["operationId"] for _m, op in contract_operations(service) if op.get("x-corra-idempotent") is True]
    if service == "intelligence":
        assert len(marked) == 13 and "CancelAnalysisRun" in marked and "PauseScheduledAnalysis" in marked
    for name in marked:
        assert model.operation(name).idempotent, name


@pytest.mark.parametrize("service", ["intelligence", "dbaas"])
def test_paginators_follow_x_corra_pagination(service):
    model = load_service_model(service)
    by_op = {cfg["operation"]: cfg for cfg in model.paginators.values()}
    paged = 0
    for _method, op in contract_operations(service):
        spec = op.get("x-corra-pagination")
        name = op["operationId"]
        if spec is None:
            assert name not in by_op, name
            continue
        if spec.get("style") == "none":
            assert name not in by_op, f"{name} is a bounded list"
            continue
        paged += 1
        cfg = by_op[name]
        if "input_token" in spec:  # Intelligence: max_results/next_token -> {items, next_token}
            assert (cfg["input_token"], cfg["output_token"], cfg["limit_key"], cfg["result_key"]) == \
                ("next_token", "next_token", "max_results", "items")
        elif spec["style"] == "cursor":
            assert (cfg["input_token"], cfg["output_token"], cfg["limit_key"], cfg["result_key"]) == \
                ("cursor", "page.next_cursor", "limit", "items")
        else:
            assert spec["style"] == "sequence" and cfg["mode"] == "sequence" and cfg["input_token"] == "after_seq"
    assert paged == {"intelligence": 17, "dbaas": 18}[service]


def test_dbaas_waiters_are_generated_from_the_contract():
    model = load_service_model("dbaas")
    declared = {}
    for _method, op in contract_operations("dbaas"):
        for spec in op.get("x-corra-waiters") or []:
            declared[spec["name"]] = (op["operationId"], spec)
    from scripts.build_models import snake

    assert set(model.waiters) == {snake(n) for n in declared} == {
        "database_available", "database_stopped", "replica_available", "operation_completed", "backup_completed",
        "approval_decided", "approval_executed"}
    for name, (operation, spec) in declared.items():
        w = model.waiters[snake(name)]
        assert w["operation"] == operation
        assert w["delay"] == spec["poll_interval_seconds"] and w["max_wait_seconds"] == spec["max_wait_seconds"]
        success, failure = w["acceptors"][0], w["acceptors"][1]
        assert success == {"matcher": "path", "argument": spec["status_pointer"].strip("/"),
                           "expected": spec["success"], "state": "success"}
        assert failure["expected"] == spec["failure"] and failure["state"] == "failure"
        assert {"matcher": "error_status", "expected": 404, "state": "failure"} in w["acceptors"]


def _enum_values(service, shape_name, dotted):
    """The values the contract allows at a dotted path of an operation's answer shape."""
    model = load_service_model(service)
    ref = {"shape": shape_name}
    for part in dotted.split("."):
        shape = model.shapes[ref["shape"]]
        while shape["type"] == "alias":
            shape = model.shapes[shape["target"]]
        ref = shape["members"][part]
    if ref.get("enum"):
        return set(ref["enum"])
    if ref.get("type") == "boolean":
        return {True, False}
    # Corra Data Warehouse lists some states in the field's description: `a`, `b` or `c`.
    import re

    return set(re.findall(r"`([a-z_]+)`", ref.get("documentation", "")))


@pytest.mark.parametrize("service", ["datawarehouse", "intelligence", "dbaas"])
def test_every_waiter_state_exists_in_the_contract(service):
    model = load_service_model(service)
    for name, w in model.waiters.items():
        output = model.operation(w["operation"]).output
        for acceptor in w["acceptors"]:
            if acceptor["matcher"] != "path":
                continue
            allowed = _enum_values(service, output["shape"], acceptor["argument"])
            expected = acceptor["expected"] if isinstance(acceptor["expected"], list) else [acceptor["expected"]]
            assert allowed, f"{name}: no enum for {acceptor['argument']}"
            assert set(expected) <= allowed, f"{name}: {set(expected) - allowed} not in {sorted(allowed)}"


def test_waiter_sets_are_the_shared_ones():
    names = {s: set(load_service_model(s).waiters) for s in available_services()}
    assert names["datawarehouse"] == {"upload_loaded", "upload_completed", "pipeline_run_complete"}
    assert names["intelligence"] == {"analysis_run_complete", "discovery_run_complete", "answer_insights_ready",
                                     "scheduled_analysis_run_complete"}
    upload_loaded = load_service_model("datawarehouse").waiters["upload_loaded"]["acceptors"]
    assert [a["expected"] for a in upload_loaded if a["state"] == "success"] == ["loaded"]
    assert {x for a in upload_loaded if a["state"] == "failure" for x in a["expected"]} == \
        {"held", "failed", "aborted", "expired"}
    intel = load_service_model("intelligence").waiters
    # sdkregen decisions shared with Java and .NET: discovery "reviewing" finished (its model waits for review);
    # insights "unavailable" settled (none could be written, insights null): both end the wait as success.
    discovery = intel["discovery_run_complete"]["acceptors"]
    assert {x for a in discovery if a["state"] == "success" for x in a["expected"]} == {"completed", "reviewing"}
    assert {x for a in discovery if a["state"] == "failure" for x in a["expected"]} == \
        {"failed", "cancelled", "awaiting_input"}
    insights = intel["answer_insights_ready"]["acceptors"]
    assert {(a["argument"], a["expected"]) for a in insights if a["state"] == "success"} == \
        {("ready", True), ("unavailable", True)}


TENANT_WORDS = ("portfolio_id", "event_ids", "channel_ids", "customer_type_codes")
#: SHA-256 of former customer names (kept as hashes so this public code never spells them out):
#: (length, digest). Any substring of that length whose digest matches is a hit.
TENANT_NAME_HASHES = ((6, "83006a438f94daf3a7dd9c7b27f70c15e443c0ca55d58fcdfa76899ae466b455"),
                      (8, "2e21a046e35efd3b3edc102753a19e5b99b6be67ed745dc564f6d286879041e1"))


def names_a_customer(text):
    import hashlib
    text = text.lower()
    return any(hashlib.sha256(text[i:i + n].encode()).hexdigest() == digest
               for n, digest in TENANT_NAME_HASHES for i in range(len(text) - n + 1))


def _names(model):
    for op in model.operations():
        yield op.name
        yield op.python_name
        for m in op.members:
            yield m.name
            yield m.python_name
    for shape_name, shape in model.shapes.items():
        yield shape_name
        for member, ref in (shape.get("members") or {}).items():
            yield member
            yield ref.get("python_name", member)


@pytest.mark.parametrize("service", ["datawarehouse", "intelligence", "dbaas"])
def test_no_tenant_specific_names(service):
    """The contracts are tenant-neutral: Intelligence's legacy per-tenant filters are gone."""
    model = load_service_model(service)
    names = [n.lower() for n in _names(model)]
    for word in TENANT_WORDS:
        assert not [n for n in names if word in n], word
    assert not [n for n in names if names_a_customer(n)]
    if service == "intelligence":
        for name in ("GetChartData", "QueryChartData", "DrillChart"):
            assert "countries" not in {m.name for m in model.operation(name).members}


def test_every_change_with_an_idempotency_key_is_marked_idempotent():
    for service in available_services():
        for op in load_service_model(service).operations():
            if op.has_idempotency_key:
                assert op.idempotent, op.name
            if op.http_method == "GET":
                assert op.idempotent, op.name


def test_client_methods_match_operations(make_client):
    for service in available_services():
        client = make_client(service)
        model = load_service_model(service)
        for op in model.operations():
            assert callable(getattr(client, op.python_name)), op.python_name
        assert client.meta.service_model is model
        assert corra.__version__


def test_organisation_default_uses_token_claim(make_client, mock, planned_config):
    route = mock.get(f"{ENDPOINTS['dbaas']}/v1/regions").respond(200, json={})
    make_client("dbaas", config=planned_config).list_regions()
    assert route.calls[0].request.headers["Corra-Organisation"] == ORG


def test_the_customer_name_check_finds_a_hashed_name_inside_a_longer_word():
    import codecs
    assert names_a_customer("get_" + codecs.decode("zryyba", "rot13") + "mart_sales")
    assert not names_a_customer("get_chart_data")
