"""Paginators (three paging styles), waiters and log redaction."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

import corra
from corra._logging import redact, short_key_id
from corra.exceptions import WaiterError
from corra.model import available_services, load_service_model
from tests.conftest import ENDPOINTS, KEY_ID, SECRET

DW = ENDPOINTS["datawarehouse"]
AI = ENDPOINTS["intelligence"]
DB = ENDPOINTS["dbaas"]


def upload(i, **kw):
    base = {"upload_id": f"upl_{i}", "folder": "f", "file_name": f"{i}.csv", "status": "uploaded",
            "size_bytes": 1, "part_size_bytes": 8388608, "parts_total": 1, "parts_received": 1,
            "created_at": "t", "expires_at": "t", "load": {"status": "loaded", "rows_loaded": i}}
    base.update(kw)
    return base


def test_next_token_paginator(make_client, mock):
    pages = {None: ([upload(1), upload(2)], "t2"), "t2": ([upload(3)], None)}

    def answer(request):
        token = request.url.params.get("next_token")
        items, nxt = pages[token]
        return httpx.Response(200, json={"items": items, "next_token": nxt})

    route = mock.get(f"{DW}/dw/v1/uploads").mock(side_effect=answer)
    dw = make_client("datawarehouse")
    assert dw.can_paginate("list_uploads") and not dw.can_paginate("get_upload")
    result = list(dw.get_paginator("list_uploads").paginate(folder="f"))
    assert [len(p.items) for p in result] == [2, 1]
    assert all(c.request.url.params["folder"] == "f" for c in route.calls)
    full = dw.get_paginator("list_uploads").paginate(folder="f").build_full_result()
    assert [u.upload_id for u in full["items"]] == ["upl_1", "upl_2", "upl_3"]


def test_max_items_and_resume_token(make_client, mock):
    pages = {None: ([upload(1), upload(2)], "t2"), "t2": ([upload(3), upload(4)], "t3"), "t3": ([upload(5)], None)}
    mock.get(f"{DW}/dw/v1/uploads").mock(side_effect=lambda r: httpx.Response(200, json=dict(
        zip(("items", "next_token"), pages[r.url.params.get("next_token")]))))
    dw = make_client("datawarehouse")
    it = dw.get_paginator("list_uploads").paginate(pagination_config={"max_items": 3, "page_size": 2})
    first = [u.upload_id for u in it.items()]
    assert first == ["upl_1", "upl_2", "upl_3"]
    assert it.resume_token
    rest = dw.get_paginator("list_uploads").paginate(PaginationConfig={"StartingToken": it.resume_token})
    assert [u.upload_id for u in rest.items()] == ["upl_4", "upl_5"]


def test_intelligence_max_results_next_token_paginator(make_client, mock):
    pages = {None: ([{"dashboard_id": "a"}], "t2"), "t2": ([{"dashboard_id": "b"}], None)}
    route = mock.get(f"{AI}/dashboards").mock(side_effect=lambda r: httpx.Response(200, json=dict(
        zip(("items", "next_token"), pages[r.url.params.get("next_token")]))))
    ai = make_client("intelligence")
    items = list(ai.get_paginator("list_dashboards").paginate(pagination_config={"page_size": 1}).items())
    assert [d.dashboard_id for d in items] == ["a", "b"]
    assert route.call_count == 2 and route.calls[0].request.url.params["max_results"] == "1"
    assert route.calls[1].request.url.params["next_token"] == "t2"


def test_dbaas_sequence_paginator(make_client, mock):
    events = [{"seq": i, "type": "step"} for i in range(1, 6)]

    def answer(request):
        after = int(request.url.params.get("after_seq", 0))
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json={"items": [e for e in events if e["seq"] > after][:limit]})

    route = mock.get(f"{DB}/v1/operations/op1/events").mock(side_effect=answer)
    db = make_client("dbaas")
    pages = db.get_paginator("list_operation_events").paginate(operation_id="op1", pagination_config={"page_size": 2})
    assert [e.seq for e in pages.items()] == [1, 2, 3, 4, 5]
    assert [c.request.url.params.get("after_seq") for c in route.calls] == [None, "2", "4"]


def test_dbaas_cursor_page_paginator(make_client, mock):
    pages = {None: ([{"id": "d1"}], "c2"), "c2": ([{"id": "d2"}], None)}
    mock.get(f"{DB}/v1/databases").mock(side_effect=lambda r: httpx.Response(200, json={
        "items": pages[r.url.params.get("cursor")][0],
        "page": {"next_cursor": pages[r.url.params.get("cursor")][1], "limit": 25}}))
    db = make_client("dbaas")
    assert [d.id for d in db.get_paginator("list_databases").paginate().items()] == ["d1", "d2"]


def test_paginator_stops_on_repeated_token(make_client, mock):
    mock.get(f"{DW}/dw/v1/uploads").respond(200, json={"items": [upload(1)], "next_token": "same"})
    pages = list(make_client("datawarehouse").get_paginator("list_uploads").paginate())
    assert len(pages) == 2


def test_paginator_configs_are_valid():
    for service in available_services():
        model = load_service_model(service)
        for name, cfg in model.paginators.items():
            op = model.operation(cfg["operation"])
            assert op.python_name == name
            names = {m.name for m in op.members}
            assert cfg["input_token"] in names
            if cfg.get("limit_key"):
                assert cfg["limit_key"] in names


def test_waiter_configs_are_valid():
    for service in available_services():
        model = load_service_model(service)
        assert model.waiters, service
        for name, cfg in model.waiters.items():
            op = model.operation(cfg["operation"])
            out = model.shapes[op.output["shape"]]
            for acc in cfg["acceptors"]:
                assert acc["state"] in ("success", "failure", "retry")
                if acc["matcher"] == "path":
                    first = acc["argument"].split(".")[0]
                    assert first in out["members"], f"{service}.{name}: {acc['argument']}"
                    values = acc["expected"] if isinstance(acc["expected"], list) else [acc["expected"]]
                    ref = out["members"][first]
                    if "." in acc["argument"]:
                        ref = model.shapes[ref["shape"]]["members"][acc["argument"].split(".")[1]]
                    enum = ref.get("enum") or model.shapes.get(ref.get("shape", ""), {}).get("enum")
                    if enum:
                        assert set(values) <= set(enum), f"{service}.{name}: {values} not in {enum}"


def test_upload_loaded_waiter(make_client, mock, sleeper):
    states = iter(["waiting", "loading", "loaded"])
    route = mock.get(f"{DW}/dw/v1/uploads/upl_1").mock(side_effect=lambda r: httpx.Response(
        200, json=upload(1, load={"status": next(states), "rows_loaded": 42})))
    dw = make_client("datawarehouse")
    result = dw.get_waiter("upload_loaded").wait(upload_id="upl_1", max_wait_seconds=600)
    assert result.load.status == "loaded" and result.load.rows_loaded == 42
    assert route.call_count == 3
    assert sleeper.calls == [5.0, 7.5]


@pytest.mark.parametrize("load", ["held", "failed"])
def test_held_or_failed_load_ends_the_wait_with_an_error(make_client, mock, sleeper, load):
    # The shared behaviour of all three Corra SDKs (sdkregen BRIEF item 7): only "loaded"
    # succeeds; the upload is the error's last_response.
    mock.get(f"{DW}/dw/v1/uploads/upl_1").respond(200, json=upload(1, load={"status": load}))
    with pytest.raises(WaiterError) as info:
        make_client("datawarehouse").get_waiter("upload_loaded").wait(upload_id="upl_1")
    assert info.value.last_response.load.status == load


def test_pipeline_run_complete_waiter(make_client, mock, sleeper):
    run = {"run_id": "r1", "runtime_run_id": "manual__r1", "pipeline_id": "p1", "state": "running",
           "sync_status": "synced", "trigger_source": "manual", "tasks": []}
    route = mock.get(f"{DW}/dw/v1/pipelines/p1/runs/r1").mock(side_effect=[
        httpx.Response(200, json=dict(run, status="queued")), httpx.Response(200, json=dict(run, status="running")),
        httpx.Response(200, json=dict(run, status="succeeded", state="success"))])
    dw = make_client("datawarehouse")
    assert dw.get_waiter("pipeline_run_complete").wait(pipeline_id="p1", run_id="r1").status == "succeeded"
    assert route.call_count == 3
    mock.get(f"{DW}/dw/v1/pipelines/p1/runs/r2").respond(200, json=dict(run, run_id="r2", status="upstream_failed"))
    with pytest.raises(WaiterError):
        dw.get_waiter("pipeline_run_complete").wait(pipeline_id="p1", run_id="r2")


def test_generated_dbaas_waiter_uses_the_contract_interval_and_longest_wait(make_client, mock, sleeper):
    route = mock.get(f"{DB}/v1/operations/op1").respond(200, json={"id": "op1", "status": "running"})
    db = make_client("dbaas")
    with pytest.raises(WaiterError) as info:
        db.get_waiter("operation_completed").wait(operation_id="op1")
    # x-corra-waiters OperationCompleted: poll_interval_seconds 5, max_wait_seconds 7200.
    assert set(sleeper.calls[:-1]) == {5} and sum(sleeper.calls) == pytest.approx(7200)
    assert "timed out after 7200" in str(info.value) and route.call_count == 7200 // 5 + 1
    mock.get(f"{DB}/v1/operations/op2").respond(200, json={"id": "op2", "status": "requires_action"})
    with pytest.raises(WaiterError, match="failure state"):
        db.get_waiter("operation_completed").wait(operation_id="op2")
    mock.get(f"{DB}/v1/approvals/a1").respond(200, json={"id": "a1", "status": "executed"})
    assert db.get_waiter("approval_executed").wait(approval_id="a1").status == "executed"


def test_waiter_failure_and_timeout(make_client, mock, sleeper):
    mock.get(f"{DW}/dw/v1/uploads/upl_x").respond(200, json=upload(1, status="aborted", load={"status": "none"}))
    dw = make_client("datawarehouse")
    with pytest.raises(WaiterError) as info:
        dw.get_waiter("upload_loaded").wait(upload_id="upl_x")
    assert "failure state" in str(info.value) and info.value.last_response.status == "aborted"
    mock.get(f"{DW}/dw/v1/uploads/upl_w").respond(200, json=upload(1, load={"status": "waiting"}))
    with pytest.raises(WaiterError) as info:
        dw.get_waiter("upload_loaded").wait(upload_id="upl_w", max_wait_seconds=30)
    assert "timed out" in str(info.value)
    assert sum(sleeper.calls[-10:]) <= 30 + 1e-6
    with pytest.raises(WaiterError):
        dw.get_waiter("upload_loaded").wait(upload_id="upl_w", WaiterConfig={"Delay": 1, "MaxAttempts": 2})
    with pytest.raises(ValueError):
        dw.get_waiter("nope")


def test_waiter_error_acceptor(make_client, mock, sleeper):
    # A 404 while waiting is a failure (the contract's rule for every DBaaS waiter).
    route = mock.get(f"{DB}/v1/databases/d1").respond(404, json={"type": "x", "title": "t", "status": 404,
                                                                  "code": "not_found", "request_id": "r"})
    with pytest.raises(WaiterError) as info:
        make_client("dbaas").get_waiter("database_available").wait(database_id="d1")
    assert "not_found" in str(info.value) and route.call_count == 1


def test_redaction():
    text = (f"Authorization: Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig Basic Q0FLOnNlY3JldA== "
            f"client_secret={SECRET} corra_secret_access_key = {SECRET} password: hunter22")
    out = redact(text)
    assert SECRET not in out and "eyJ" not in out and "Q0FLOnNlY3JldA" not in out and "hunter22" not in out
    assert short_key_id(KEY_ID) == "CAKQ…5C7H"


def test_logs_never_contain_secrets_or_tokens(make_client, mock, caplog):
    mock.get(f"{DW}/dw/v1/caller-identity").respond(200, json={})
    with caplog.at_level(logging.DEBUG, logger="corra"):
        dw = make_client("datawarehouse")
        dw.get_caller_identity()
        logging.getLogger("corra.client").info("leak test Bearer %s", "eyJabcdefgh.eyJabcdefgh.sig")
    text = caplog.text
    assert SECRET not in text and "eyJabcdefgh" not in text
    assert "GetCallerIdentity" in text and "request" in text
    assert KEY_ID not in text


def test_set_stream_logger(capsys):
    handler = corra.set_stream_logger("corra.test", logging.INFO)
    try:
        logging.getLogger("corra.test").info("token %s", "Bearer eyJaaaaaaa.eyJbbbbbbb.c")
        err = capsys.readouterr().err
        assert "Bearer ***" in err and "eyJaaaaaaa" not in err
    finally:
        logging.getLogger("corra.test").removeHandler(handler)


def test_error_is_picklable(make_client, mock):
    import pickle

    mock.get(f"{DW}/dw/v1/uploads/u").respond(404, json={"error": {"code": "NOT_FOUND", "message": "m",
                                                                   "details": {}}})
    with pytest.raises(corra.exceptions.ClientError) as info:
        make_client("datawarehouse").get_upload(upload_id="u")
    again = pickle.loads(pickle.dumps(info.value))
    assert again.code == "NOT_FOUND" and json.dumps(again.response["Error"])
