"""End to end over real sockets: the SDK and the CLI against the local Data Warehouse stand-in."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys

import pytest

import corra
from corra.exceptions import ClientError, InvalidClientError, ParamValidationError
from corra.transfer import TransferConfig
from tests.integration.dw_standin import KEY_ID, PART_BYTES, SECRET, StandIn

pytestmark = pytest.mark.integration


@pytest.fixture
def standin():
    s = StandIn().start()
    yield s
    s.stop()


@pytest.fixture
def dw(standin, tmp_path):
    client = corra.client(
        "datawarehouse", region_name="dev", endpoint_url=f"{standin.base}/api/public",
        access_key_id=KEY_ID, secret_access_key=SECRET,
        config=corra.Config(token_url=f"{standin.base}/oauth2/token", retries={"max_attempts": 5}),
    )
    yield client
    client.close()


def make_csv(path, size):
    header = b"account_id,amount,booked_on\n"
    row = b"ACC0000001,12345.67,2026-12-16\n"
    body = bytearray(header)
    while len(body) < size:
        body += row
    path.write_bytes(bytes(body[:size - 1]) + b"\n")
    return path


def test_identity_and_folders(dw):
    identity = dw.get_caller_identity()
    assert identity.access_key_id == KEY_ID
    names = [f.name for f in dw.get_paginator("list_drop_folders").paginate(
        pagination_config={"page_size": 1}).items()]
    assert names == ["drop-a", "drop-b"]


def test_upload_file_multipart_parallel_and_load(dw, standin, tmp_path):
    path = make_csv(tmp_path / "loans-2026-12-16.csv", 20 * 1024 * 1024 + 123)
    seen = []
    upload = dw.upload_file(path, "drop-a", callback=seen.append, config=TransferConfig(max_concurrency=3))
    assert upload.status == "uploaded" and upload.parts_total == 3
    assert sum(seen) == path.stat().st_size
    assert standin.files[("drop-a", "loans-2026-12-16.csv")] == path.read_bytes()
    assert upload.file_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    loaded = dw.get_waiter("upload_loaded").wait(upload_id=upload.upload_id, delay=0.01, max_wait_seconds=10)
    assert loaded.load.status == "loaded" and loaded.load.rows_loaded > 0
    listed = dw.get_paginator("list_uploads").paginate(folder="drop-a").build_full_result()["items"]
    assert [u.upload_id for u in listed] == [upload.upload_id]


def test_upload_retries_a_failed_part_and_a_damaged_part(dw, standin, tmp_path):
    path = make_csv(tmp_path / "a.csv", 2 * PART_BYTES + 10)
    standin.faults.fail_part_once[2] = 503
    standin.faults.corrupt_part_once.add(3)
    standin.faults.throttle_next = 2
    upload = dw.upload_file(path, "drop-a")
    assert upload.status == "uploaded"
    assert standin.files[("drop-a", "a.csv")] == path.read_bytes()


def test_upload_sends_parts_reported_missing(dw, standin, tmp_path):
    path = make_csv(tmp_path / "b.csv", PART_BYTES + 5)
    standin.faults.drop_part.add(2)
    upload = dw.upload_file(path, "drop-a")
    assert upload.status == "uploaded"


def test_token_expiry_mid_upload_is_invisible(dw, standin, tmp_path):
    dw.get_caller_identity()
    standin.faults.expire_tokens = True
    path = make_csv(tmp_path / "c.csv", 1000)
    assert dw.upload_file(path, "drop-a").status == "uploaded"
    assert standin.token_requests >= 2


def test_failed_upload_is_aborted(dw, standin, tmp_path):
    path = make_csv(tmp_path / "d.csv", 2 * PART_BYTES + 1)
    standin.faults.crash_after_parts = 1
    with pytest.raises(ClientError):
        dw.upload_file(path, "drop-a", config=TransferConfig(use_threads=False))
    assert [u["status"] for u in standin.uploads.values()] == ["aborted"]


def test_resume_sends_only_missing_parts(dw, standin, tmp_path):
    path = make_csv(tmp_path / "e.csv", 3 * PART_BYTES + 7)
    cfg = TransferConfig(use_threads=False, resume=True, checkpoint_dir=str(tmp_path / "ckpt"))
    standin.faults.crash_after_parts = 2
    with pytest.raises(ClientError):
        dw.upload_file(path, "drop-a", config=cfg)
    (only,) = standin.uploads.values()
    assert only["status"] == "uploading" and len(only["parts"]) == 2
    standin.faults.crash_after_parts = None
    before = standin.parts_put
    progress = []
    upload = dw.upload_file(path, "drop-a", config=cfg, callback=progress.append)
    assert upload.upload_id == only["upload_id"] and upload.status == "uploaded"
    assert standin.parts_put - before == 2
    assert sum(progress) == path.stat().st_size
    assert not list((tmp_path / "ckpt").glob("*.json"))
    assert standin.files[("drop-a", "e.csv")] == path.read_bytes()


def test_upload_fileobj(dw, standin):
    data = b"col_a,col_b\n1,2\n3,4\n"
    upload = dw.upload_fileobj(io.BytesIO(data), "drop-b", "from-memory.csv")
    assert standin.files[("drop-b", "from-memory.csv")] == data and upload.size_bytes == len(data)


def test_refusals(dw, standin, tmp_path):
    path = make_csv(tmp_path / "f.csv", 100)
    with pytest.raises(dw.exceptions.FolderNotPermittedError) as info:
        dw.upload_file(path, "someone-elses")
    assert info.value.request_id and info.value.http_status == 403
    dw.upload_file(path, "drop-a")
    with pytest.raises(dw.exceptions.ValidationFailedError) as info:
        dw.upload_file(path, "drop-a")
    assert info.value.details["fields"]["file_name"] == "already in the folder"
    bad = tmp_path / "Upper.csv"
    bad.write_bytes(b"Account,Amount\n1,2\n")
    with pytest.raises(dw.exceptions.ValidationFailedError):
        dw.upload_file(bad, "drop-b")
    txt = tmp_path / "notes.txt"
    txt.write_text("x")
    calls = len(standin.calls)
    with pytest.raises(ParamValidationError):
        dw.upload_file(txt, "drop-a")
    assert len(standin.calls) == calls  # a local check: nothing sent


def test_idempotent_create_replays(dw, standin):
    a = dw.create_upload(folder="drop-a", file_name="g.csv", size_bytes=10, idempotency_key="nightly-run-0001")
    b = dw.create_upload(folder="drop-a", file_name="g.csv", size_bytes=10, idempotency_key="nightly-run-0001")
    assert a.upload_id == b.upload_id and b.response_metadata.idempotency_replayed


def test_wrong_secret(standin):
    client = corra.client("datawarehouse", region_name="dev", endpoint_url=f"{standin.base}/api/public",
                          access_key_id=KEY_ID, secret_access_key="wrong" * 8,
                          config=corra.Config(token_url=f"{standin.base}/oauth2/token"))
    with pytest.raises(InvalidClientError):
        client.get_caller_identity()
    client.close()


def test_cli_upload_and_list(standin, tmp_path):
    path = make_csv(tmp_path / "cli-upload.csv", PART_BYTES + 50)
    env = {"CORRA_ENDPOINT_URL_DATAWAREHOUSE": f"{standin.base}/api/public",
           "CORRA_ENDPOINT_URL_ACCOUNT": f"{standin.base}/oauth2/token", "CORRA_REGION": "dev",
           "CORRA_ACCESS_KEY_ID": KEY_ID, "CORRA_SECRET_ACCESS_KEY": SECRET,
           "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    run = subprocess.run([sys.executable, "-m", "corra", "dw", "upload", "drop-a", str(path), "--wait",
                          "--max-wait-seconds", "60"], capture_output=True, text=True, env=env, timeout=120)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["status"] == "uploaded" and out["load"]["status"] == "loaded"
    assert SECRET not in run.stdout + run.stderr
    listed = subprocess.run([sys.executable, "-m", "corra", "dw", "uploads", "list", "--folder", "drop-a"],
                            capture_output=True, text=True, env=env, timeout=60)
    assert listed.returncode == 0 and json.loads(listed.stdout)["items"][0]["file_name"] == "cli-upload.csv"
    generic = subprocess.run([sys.executable, "-m", "corra", "datawarehouse", "get-upload", "--upload-id",
                              out["upload_id"]], capture_output=True, text=True, env=env, timeout=60)
    assert generic.returncode == 0 and json.loads(generic.stdout)["upload_id"] == out["upload_id"]
    refused = subprocess.run([sys.executable, "-m", "corra", "dw", "get-upload", "--upload-id", "upl_NOPE"],
                             capture_output=True, text=True, env=env, timeout=60)
    assert refused.returncode == 254 and "NOT_FOUND" in refused.stderr and "request id" in refused.stderr
