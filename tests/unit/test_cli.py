"""The ``corra`` command: configure, generic operations, exit codes."""
from __future__ import annotations

import io
import json
import os
import stat

from corra.cli.main import EXIT_OTHER, EXIT_SERVICE, EXIT_USAGE, kebab, main
from tests.conftest import ENDPOINTS, KEY_ID, REGION, SECRET


def run(args, stdin_answers=None, monkeypatch=None):
    out, err = io.StringIO(), io.StringIO()
    if stdin_answers is not None:
        answers = iter(stdin_answers)
        monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    code = main(args, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_version_and_help():
    code, out, _ = run(["--version"])
    assert code == 0 and out.startswith("corra-sdk-python/")
    code, out, _ = run(["help"])
    assert code == 0 and "corra configure" in out
    code, out, _ = run(["dbaas", "help"])
    assert code == 0 and "create-database" in out and "deliver-database-user-credential" in out \
        and "[planned]" not in out
    code, out, _ = run(["ai", "help"])
    assert code == 0 and "get-caller-identity" in out and "list-workspaces" in out and "[planned]" in out


def test_configure_writes_private_files(isolated, monkeypatch):
    code, _, err = run(["configure"], [KEY_ID, SECRET, "ng"], monkeypatch)
    assert code == 0, err
    creds = isolated / ".corra" / "credentials"
    config = isolated / ".corra" / "config"
    assert f"corra_access_key_id = {KEY_ID}" in creds.read_text()
    assert "region = ng" in config.read_text()
    if os.name == "posix":
        assert stat.S_IMODE(creds.stat().st_mode) == 0o600
        assert stat.S_IMODE(creds.parent.stat().st_mode) == 0o700
    # Blank answers keep what is there.
    code, _, _ = run(["configure"], ["", "", ""], monkeypatch)
    assert f"corra_secret_access_key = {SECRET}" in creds.read_text()
    code, out, _ = run(["configure", "list"])
    assert code == 0 and "CAKQ…5C7H" in out and SECRET not in out
    code, out, _ = run(["configure", "get", "region"])
    assert out.strip() == "ng"
    code, _, err = run(["configure", "get", "corra_secret_access_key"])
    assert code == EXIT_USAGE and SECRET not in err
    run(["configure", "set", "max_attempts", "8", "--profile", "uploads"])
    assert "[profile uploads]" in config.read_text()


def test_configure_warns_on_malformed_key_id(isolated, monkeypatch):
    code, _, err = run(["configure"], ["not-a-key", SECRET, ""], monkeypatch)
    assert code == 0 and "CAK" in err


def test_generic_operation_parameters(make_client, mock, monkeypatch, planned_config):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", REGION)
    monkeypatch.setenv("CORRA_ENABLE_PLANNED_OPERATIONS", "true")
    route = mock.post(f"{ENDPOINTS['intelligence']}/ai/chat").respond(201, json={"chat_id": "c1", "title": "t"})
    code, out, err = run(["ai", "ask-insights-agent", "--message", "What were sales?",
                          "--global-filters", '[{"filter_id": "f1", "values": ["x"]}]'])
    assert code == 0, err
    sent = json.loads(route.calls[0].request.content)
    assert sent == {"message": "What were sales?", "global_filters": [{"filter_id": "f1", "values": ["x"]}]}
    assert json.loads(out)["chat_id"] == "c1"
    assert "cli/" in route.calls[0].request.headers["User-Agent"]


def test_generic_operation_paginates(mock, monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", REGION)
    pages = {None: ([{"name": "a", "source_id": "s", "source_name": "S"}], "t2"),
             "t2": ([{"name": "b", "source_id": "s", "source_name": "S"}], None)}
    import httpx

    mock.get(f"{ENDPOINTS['datawarehouse']}/dw/v1/drop-folders").mock(side_effect=lambda r: httpx.Response(
        200, json=dict(zip(("items", "next_token"), pages[r.url.params.get("next_token")]))))
    code, out, _ = run(["dw", "list-drop-folders"])
    assert code == 0 and [f["name"] for f in json.loads(out)["items"]] == ["a", "b"]
    code, out, _ = run(["dw", "list-drop-folders", "--no-paginate"])
    assert json.loads(out)["next_token"] == "t2"


def test_cli_input_json_and_missing_arguments(mock, monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", REGION)
    route = mock.post(f"{ENDPOINTS['datawarehouse']}/dw/v1/uploads").respond(201, json={"upload_id": "u"})
    code, _, err = run(["dw", "create-upload", "--folder", "f"])
    assert code == EXIT_USAGE and "--file-name" in err and "--size-bytes" in err
    code, _, err = run(["dw", "create-upload", "--cli-input-json",
                        '{"folder": "f", "file_name": "a.csv", "size_bytes": 5}'])
    assert code == 0, err
    assert json.loads(route.calls[0].request.content)["size_bytes"] == 5


def test_exit_codes(mock, monkeypatch):
    code, _, err = run(["nosuchservice", "x"])
    assert code == EXIT_USAGE
    code, _, err = run(["dw", "get-upload", "--upload-id", "u"])
    assert code == EXIT_OTHER and "credentials" in err.lower()
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", REGION)
    mock.get(f"{ENDPOINTS['datawarehouse']}/dw/v1/uploads/u").respond(
        404, json={"error": {"code": "NOT_FOUND", "message": "No such upload.", "details": {}}},
        headers={"X-Request-Id": "rid-42"})
    code, _, err = run(["dw", "get-upload", "--upload-id", "u"])
    assert code == EXIT_SERVICE and "NOT_FOUND" in err and "rid-42" in err
    code, _, err = run(["ai", "list-workspaces"])
    assert code == EXIT_OTHER and "planned" in err


def test_kebab():
    assert kebab("ListDropFolders") == "list-drop-folders"
    assert kebab("GetDatabaseCaCertificate") == "get-database-ca-certificate"


def test_dw_upload_local_check(monkeypatch, tmp_path):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", REGION)
    p = tmp_path / "x.txt"
    p.write_text("a")
    code, _, err = run(["dw", "upload", "folder", str(p)])
    assert code == EXIT_OTHER and "CSV" in err
