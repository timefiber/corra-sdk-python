"""A local stand-in for the public Corra Data Warehouse API and the Corra account token endpoint.

It serves the contract ``corra-datawarehouse-2026-12-16`` over real HTTP on 127.0.0.1 with the
warehouse's own upload rules (tf-corra-warehouse ``ingestion/domain/file_uploads.py``): file
names cleaned and ending ``.csv``, 8 MiB parts in any order, each checked against its SHA-256,
part 1 starting with a row of lower-case column names, a name never replaced, a composite
checksum on completion, idempotency keys replayed, the error envelope with ``X-Request-Id``.
After completion ``GetUpload`` reports the load moving ``waiting`` -> ``loading`` -> ``loaded``.
It also serves the read-only sources, marts and pipelines of a sample warehouse, and pipeline
runs: ``StartPipelineRun`` answers an operation that has succeeded by the first
``GetPipelineOperation``, naming a run that has succeeded by its second ``GetPipelineRun``.
Every answer carries the ``RateLimit``/``RateLimit-Policy`` header fields.

Faults can be injected (``standin.faults``) to exercise retries, token renewal and resume.

Run it by hand for CLI trials::

    python -m tests.integration.dw_standin --port 8765
    CORRA_ENDPOINT_URL_DATAWAREHOUSE=http://127.0.0.1:8765/api/public \\
    CORRA_ENDPOINT_URL_ACCOUNT=http://127.0.0.1:8765/oauth2/token CORRA_REGION=dev \\
    CORRA_ACCESS_KEY_ID=CAKSTANDIN2KEY2ID2AB CORRA_SECRET_ACCESS_KEY=standin-secret-... corra dw upload drop-a f.csv
"""
from __future__ import annotations

import base64
import codecs
import csv
import hashlib
import json
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

PART_BYTES = 8 * 1024 * 1024
MAX_FILE = 5 * 1024 ** 3
KEY_ID = "CAKSTANDIN2KEY2ID2AB"
SECRET = "standin-secret-0123456789abcdefghijklmnop"[:40]
FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
HEADER = re.compile(r"^[a-z_][a-z0-9_]*$")
NAME_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def clean_file_name(raw: str) -> Optional[str]:
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, dot, ext = base.rpartition(".")
    if not dot or ext.lower() != "csv":
        return None
    stem = NAME_CHARS.sub("_", stem).strip("._-")[:120]
    return f"{stem}.csv" if stem else None


def header_problem(data: bytes) -> Optional[str]:
    sample = data[:65536]
    try:
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=False)
    except UnicodeDecodeError:
        return "The file isn't UTF-8 text."
    line = text.partition("\n")[0]
    names = [n.strip() for n in next(csv.reader([line.rstrip("\r")]), [])]
    if not names or names == [""]:
        return "The file is empty. Its first row must name its columns."
    bad = next((n for n in names if not HEADER.fullmatch(n)), None)
    if bad is not None:
        return f"Column {bad!r} in the first row isn't a lower-case name."
    return None


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Faults:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.fail_part_once: Dict[int, int] = {}      # part -> HTTP status to answer once
        self.corrupt_part_once: set = set()          # parts answered CHECKSUM_MISMATCH once
        self.drop_part: set = set()                  # parts accepted but forgotten (UPLOAD_INCOMPLETE)
        self.throttle_next = 0                       # answer RATE_LIMITED this many times
        self.expire_tokens = False                   # every token now answers TOKEN_EXPIRED once
        self.crash_after_parts: Optional[int] = None  # answer 400 (not retried) after N parts
        self.hold_loads = False                      # loads end "held" (the file's columns changed)


class StandIn:
    def __init__(self, folders=("drop-a", "drop-b"), token_lifetime: int = 900) -> None:
        self.folders = list(folders)
        self.token_lifetime = token_lifetime
        self.tokens: Dict[str, Dict[str, Any]] = {}
        self.uploads: Dict[str, Dict[str, Any]] = {}
        self.files: Dict[Tuple[str, str], bytes] = {}
        self.idempotency: Dict[str, Tuple[str, int, Dict[str, Any]]] = {}
        self.faults = Faults()
        self.lock = threading.Lock()
        self.calls: list = []
        self.token_requests = 0
        self.parts_put = 0
        self.server: Optional[ThreadingHTTPServer] = None
        self.operations: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.rate_left = 100

    # ── server lifecycle ─────────────────────────────────────────────────────────────────
    def start(self, port: int = 0) -> "StandIn":
        standin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def _go(self) -> None:
                standin.handle(self)

            do_GET = do_POST = do_PUT = do_DELETE = _go  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    @property
    def base(self) -> str:
        assert self.server
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    # ── plumbing ─────────────────────────────────────────────────────────────────────────
    def reply(self, h: BaseHTTPRequestHandler, status: int, body: Any, headers: Optional[Dict[str, str]] = None,
              request_id: Optional[str] = None) -> None:
        data = json.dumps(body).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("X-Request-Id", request_id or str(uuid.uuid4()))
        with self.lock:
            self.rate_left = max(0, self.rate_left - 1)
            left = self.rate_left
        h.send_header("RateLimit-Policy", '"access-key";q=100;w=60')
        h.send_header("RateLimit", f'"access-key";r={left};t=60')
        for k, v in (headers or {}).items():
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def error(self, h, status: int, code: str, message: str, details: Optional[Dict[str, Any]] = None,
              headers: Optional[Dict[str, str]] = None) -> None:
        rid = str(uuid.uuid4())
        self.reply(h, status, {"error": {"code": code, "message": message, "details": details or {},
                                         "correlation_id": rid}}, headers, rid)

    def handle(self, h: BaseHTTPRequestHandler) -> None:
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        parts = urlsplit(h.path)
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        with self.lock:
            self.calls.append((h.command, path))
        if path == "/oauth2/token" and h.command == "POST":
            return self.token(h, body)
        if not path.startswith("/api/public/dw/v1/"):
            return self.error(h, 404, "NOT_FOUND", "No such route.")
        auth = h.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        info = self.tokens.get(token)
        if info is None:
            return self.error(h, 401, "TOKEN_INVALID", "The token is not valid.",
                              headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        with self.faults.lock:
            if self.faults.expire_tokens:
                # Every token issued so far has expired (once): the next call must renew.
                self.faults.expire_tokens = False
                self.tokens.clear()
                return self.error(h, 401, "TOKEN_EXPIRED", "The token has expired.")
            if self.faults.throttle_next > 0:
                self.faults.throttle_next -= 1
                return self.error(h, 429, "RATE_LIMITED", "Slow down.", {"retry_after_seconds": 0},
                                  headers={"Retry-After": "0"})
        route = path[len("/api/public/dw/v1/"):]
        m = re.fullmatch(r"uploads/([^/]+)(?:/(parts/(\d+)|complete|abort))?", route)
        if route == "caller-identity" and h.command == "GET":
            return self.reply(h, 200, {"principal_type": "access_key", "access_key_id": KEY_ID,
                                       "organisation_id": "org-standin", "environment": "production",
                                       "workspace_id": "ws-standin", "roles": ["file_uploader", "data_engineer"],
                                       "expires_at": None, "token_expires_at": info.get("expires_at"),
                                       "folders": self.folders,
                                       "permissions": ["console.files.upload", "console.marts.read",
                                                       "console.pipelines.run"]})
        answered = self.warehouse_route(h, route, query, body)
        if answered:
            return None
        if route == "drop-folders" and h.command == "GET":
            items = [{"name": f, "source_id": f"src-{f}", "source_name": f"Source {f}", "max_file_bytes": MAX_FILE}
                     for f in sorted(self.folders)]
            return self.page(h, items, query)
        if route == "uploads" and h.command == "POST":
            return self.idempotent(h, lambda: self.create(body))
        if route == "uploads" and h.command == "GET":
            items = [self.view(u) for u in sorted(self.uploads.values(), key=lambda u: u["seq"], reverse=True)
                     if (not query.get("folder") or u["folder"] == query["folder"])
                     and (not query.get("status") or u["status"] == query["status"])]
            return self.page(h, items, query)
        if m:
            upload = self.uploads.get(unquote(m.group(1)))
            if upload is None:
                return self.error(h, 404, "NOT_FOUND", "No such upload.")
            if m.group(2) and m.group(2).startswith("parts/") and h.command == "PUT":
                return self.put_part(h, upload, int(m.group(3)), body)
            if m.group(2) == "complete" and h.command == "POST":
                return self.idempotent(h, lambda: self.complete(upload))
            if m.group(2) == "abort" and h.command == "POST":
                return self.idempotent(h, lambda: self.abort(upload))
            if not m.group(2) and h.command == "GET":
                self.advance_load(upload)
                return self.reply(h, 200, self.view(upload))
        return self.error(h, 404, "NOT_FOUND", "No such route.")

    # ── sources, marts, pipelines ────────────────────────────────────────────────────────
    SOURCES = [{"source_id": "src-loans", "name": "Loans", "kind": "postgres_replica", "mode": "cdc",
                "dataset": "loans", "folder": None, "status": "healthy", "status_reason": None, "freshness": "fresh",
                "watermark_at": "2026-12-16T06:00:00Z", "lag_seconds": 42, "quarantined_rows": 0,
                "schema_changes_pending": 0, "reconciliation": {"status": "matched"},
                "data_quality": {"status": "passing"}}]
    MARTS = [{"mart_id": "mart-1", "key": "loan_book", "name": "Loan book", "description": None, "status": "active",
              "stage": "Published", "lifecycle": "published", "workspace_id": "ws-standin",
              "destination_schema": "mart_loan_book", "publish_schema": "pub_loan_book", "latest_version": 3,
              "created_at": "2026-12-01T09:00:00Z", "updated_at": "2026-12-15T09:00:00Z"}]
    PIPELINES = [{"pipeline_id": "pl-1", "name": "loan_book_daily", "title": "Loan book, daily",
                  "purpose": "Builds the loan book mart.", "lifecycle": "active", "schedule": "0 6 * * *",
                  "schedule_state": "active", "deployed_commit": "abc1234", "last_run": None,
                  "updated_at": "2026-12-15T09:00:00Z"}]

    def warehouse_route(self, h, route: str, query: Dict[str, str], body: bytes) -> bool:
        if route == "sources" and h.command == "GET":
            self.page(h, self.SOURCES, query)
            return True
        m = re.fullmatch(r"sources/([^/]+)", route)
        if m and h.command == "GET":
            found = [s for s in self.SOURCES if s["source_id"] == unquote(m.group(1))]
            if found:
                self.reply(h, 200, found[0])
            else:
                self.error(h, 404, "NOT_FOUND", "No such source.")
            return True
        if route == "marts" and h.command == "GET":
            self.page(h, [mt for mt in self.MARTS if not query.get("status") or mt["status"] == query["status"]], query)
            return True
        if route == "pipelines" and h.command == "GET":
            self.page(h, self.PIPELINES, query)
            return True
        m = re.fullmatch(r"pipelines/([^/]+)/runs(?:/([^/]+))?", route)
        if m:
            pipeline_id = unquote(m.group(1))
            if pipeline_id not in {p["pipeline_id"] for p in self.PIPELINES}:
                self.error(h, 404, "NOT_FOUND", "No such pipeline.")
                return True
            if not m.group(2) and h.command == "POST":
                self.idempotent(h, lambda: self.start_run(pipeline_id, body))
                return True
            if not m.group(2) and h.command == "GET":
                self.page(h, [self.run_view(r) for r in self.runs.values() if r["pipeline_id"] == pipeline_id], query)
                return True
            if m.group(2) and h.command == "GET":
                run = self.runs.get(unquote(m.group(2)))
                if run is None:
                    self.error(h, 404, "NOT_FOUND", "No such run.")
                    return True
                run["polls"] += 1
                if run["polls"] >= 2 and run["status"] == "running":
                    run.update(status="succeeded", state="success", ended_at=now())
                self.reply(h, 200, dict(self.run_view(run), tasks=[
                    {"task_id": "build_loan_book", "map_index": -1, "state": run["state"], "status": run["status"],
                     "try_number": 1, "started_at": run["started_at"], "ended_at": run["ended_at"],
                     "duration_seconds": None, "rows_read": 1000, "rows_inserted": 1000}]))
                return True
        m = re.fullmatch(r"pipeline-operations/([^/]+)", route)
        if m and h.command == "GET":
            op = self.operations.get(unquote(m.group(1)))
            if op is None:
                self.error(h, 404, "NOT_FOUND", "No such operation.")
                return True
            if op["state"] == "accepted":  # the run starts by the first look
                run_pk = f"run-{len(self.runs) + 1}"
                self.runs[run_pk] = {"run_id": run_pk, "pipeline_id": op["pipeline_id"], "status": "running",
                                     "state": "running", "started_at": now(), "ended_at": None, "polls": 0,
                                     "note": op["note"]}
                op.update(state="succeeded", finished_at=now(),
                          result={"run_id": run_pk, "runtime_run_id": f"manual__{run_pk}"})
            self.reply(h, 200, {k: v for k, v in op.items() if k != "note"})
            return True
        return False

    def start_run(self, pipeline_id: str, body: bytes):
        request = json.loads(body or b"{}")
        if set(request) - {"logical_date", "conf", "note", "confirm_overlap"}:
            return 422, {"code": "VALIDATION_FAILED", "message": "Unknown field.", "details": {}}
        operation_id = f"pop-{len(self.operations) + 1}"
        self.operations[operation_id] = {"operation_id": operation_id, "kind": "trigger", "state": "accepted",
                                         "pipeline_id": pipeline_id, "resource": {"pipeline_id": pipeline_id},
                                         "result": None, "error": None, "created_at": now(), "finished_at": None,
                                         "note": request.get("note")}
        return 202, {k: v for k, v in self.operations[operation_id].items() if k != "note"}

    def run_view(self, run: Dict[str, Any]) -> Dict[str, Any]:
        return {"run_id": run["run_id"], "runtime_run_id": f"manual__{run['run_id']}",
                "display_id": f"RUN-{run['run_id'][4:].zfill(5)}", "pipeline_id": run["pipeline_id"],
                "state": run["state"], "status": run["status"], "sync_status": "synced", "trigger_source": "manual",
                "logical_date": None, "data_interval_start": None, "data_interval_end": None,
                "queued_at": run["started_at"], "started_at": run["started_at"], "ended_at": run["ended_at"],
                "commit_id": "abc1234", "note": run["note"]}

    def page(self, h, items, query) -> None:
        size = int(query.get("max_results") or 50)
        start = int(base64.urlsafe_b64decode(query["next_token"]).decode()) if query.get("next_token") else 0
        chunk = items[start:start + size]
        nxt = base64.urlsafe_b64encode(str(start + size).encode()).decode() if start + size < len(items) else None
        self.reply(h, 200, {"items": chunk, "next_token": nxt})

    def idempotent(self, h, action) -> None:
        key = h.headers.get("Idempotency-Key")
        if not key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
            return self.error(h, 422, "VALIDATION_FAILED", "Idempotency-Key is required.",
                              {"fields": {"Idempotency-Key": "required"}})
        fingerprint = f"{h.command} {h.path}"
        with self.lock:
            seen = self.idempotency.get(key)
        if seen:
            if seen[0] != fingerprint:
                return self.error(h, 409, "IDEMPOTENCY_KEY_REUSED", "That key was used for another request.")
            return self.reply(h, seen[1], seen[2], {"Idempotency-Replayed": "true"})
        status, body = action()
        if status < 300:
            with self.lock:
                self.idempotency[key] = (fingerprint, status, body)
            return self.reply(h, status, body)
        return self.error(h, status, body["code"], body["message"], body.get("details"))

    # ── the operations ───────────────────────────────────────────────────────────────────
    def token(self, h, body: bytes) -> None:
        self.token_requests += 1
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        auth = h.headers.get("Authorization", "")
        key_id = secret = None
        if auth.startswith("Basic "):
            user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
            key_id, secret = unquote(user), unquote(pw)
        if form.get("grant_type") != "client_credentials":
            return self.reply(h, 400, {"error": "unsupported_grant_type"})
        if key_id != KEY_ID or secret != SECRET:
            return self.reply(h, 401, {"error": "invalid_client", "error_description": "Unknown access key."})
        if form.get("resource") != "urn:corra:api:datawarehouse":
            return self.reply(h, 400, {"error": "invalid_target", "error_description": "No roles there."})
        token = secrets.token_urlsafe(24)
        self.tokens[token] = {"key": key_id, "expires_at": (datetime.now(timezone.utc) + timedelta(
            seconds=self.token_lifetime)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.reply(h, 200, {"access_token": token, "token_type": "Bearer", "expires_in": self.token_lifetime,
                            "scope": ""})

    def create(self, body: bytes):
        try:
            req = json.loads(body)
        except ValueError:
            return 422, {"code": "VALIDATION_FAILED", "message": "Not JSON."}
        folder, raw_name, size = req.get("folder"), req.get("file_name", ""), req.get("size_bytes")
        if not isinstance(folder, str) or not FOLDER.fullmatch(folder):
            return 422, {"code": "VALIDATION_FAILED", "message": "Bad folder.", "details": {"fields": {"folder": "x"}}}
        if folder not in self.folders:
            return 403, {"code": "FOLDER_NOT_PERMITTED", "message": "Not one of this key's folders.",
                         "details": {"folder": folder}}
        name = clean_file_name(raw_name)
        if name is None:
            return 422, {"code": "VALIDATION_FAILED", "message": "Not a CSV file name.",
                         "details": {"fields": {"file_name": "must end .csv"}}}
        if not isinstance(size, int) or not (1 <= size <= MAX_FILE):
            return 422, {"code": "VALIDATION_FAILED", "message": "Bad size.", "details": {"fields": {"size_bytes": "x"}}}
        if (folder, name) in self.files or any(u["folder"] == folder and u["file_name"] == name
                                               and u["status"] in ("uploading", "uploaded")
                                               for u in self.uploads.values()):
            return 422, {"code": "VALIDATION_FAILED", "message": "A file of that name is already in the folder.",
                         "details": {"fields": {"file_name": "already in the folder"}}}
        upload_id = "upl_" + uuid.uuid4().hex[:26].upper()
        total = max(1, -(-size // PART_BYTES))
        upload = {"upload_id": upload_id, "folder": folder, "file_name": name, "status": "uploading",
                  "size_bytes": size, "part_size_bytes": PART_BYTES, "parts_total": total, "parts": {},
                  "data": {}, "file_sha256": req.get("sha256"), "checksum_sha256": None,
                  "created_at": now(), "expires_at": (datetime.now(timezone.utc) + timedelta(hours=24))
                  .strftime("%Y-%m-%dT%H:%M:%SZ"), "completed_at": None, "load": {"status": "none"},
                  "seq": len(self.uploads), "polls": 0}
        with self.lock:
            self.uploads[upload_id] = upload
        return 201, self.view(upload)

    def part_size(self, upload, n: int) -> int:
        if n < upload["parts_total"]:
            return PART_BYTES
        return upload["size_bytes"] - PART_BYTES * (upload["parts_total"] - 1)

    def put_part(self, h, upload, n: int, data: bytes) -> None:
        with self.faults.lock:
            if self.faults.crash_after_parts is not None and self.parts_put >= self.faults.crash_after_parts:
                return self.error(h, 400, "VALIDATION_FAILED", "Injected failure (not retryable).")
            status = self.faults.fail_part_once.pop(n, None)
            if status:
                return self.error(h, status, "DOWNSTREAM_UNAVAILABLE", "Injected.", headers={"Retry-After": "0"})
            if n in self.faults.corrupt_part_once:
                self.faults.corrupt_part_once.discard(n)
                return self.error(h, 422, "CHECKSUM_MISMATCH", "The part changed on the way.", {"part_number": n})
        if upload["status"] != "uploading":
            return self.error(h, 409, "UPLOAD_NOT_OPEN", "This upload is finished.", {"status": upload["status"]})
        if not (1 <= n <= upload["parts_total"]):
            return self.error(h, 422, "VALIDATION_FAILED", "No such part.", {"fields": {"part_number": "x"}})
        if (h.headers.get("Content-Type") or "").split(";")[0] != "application/octet-stream":
            return self.error(h, 415, "UNSUPPORTED_MEDIA_TYPE", "Send application/octet-stream.")
        if len(data) > PART_BYTES + 65536:
            return self.error(h, 413, "PAYLOAD_TOO_LARGE", "Too big.")
        sha = (h.headers.get("x-corra-content-sha256") or "").lower()
        if hashlib.sha256(data).hexdigest() != sha:
            return self.error(h, 422, "CHECKSUM_MISMATCH", "The part changed on the way.", {"part_number": n})
        if len(data) != self.part_size(upload, n):
            return self.error(h, 422, "VALIDATION_FAILED", "Wrong part size.", {"fields": {"body": "size"}})
        if n == 1:
            problem = header_problem(data)
            if problem:
                return self.error(h, 422, "VALIDATION_FAILED", problem, {"fields": {"file": problem}})
        with self.lock:
            self.parts_put += 1
            if n not in self.faults.drop_part:
                upload["parts"][str(n)] = sha
                upload["data"][n] = data
            else:
                self.faults.drop_part.discard(n)
        self.reply(h, 200, {"upload_id": upload["upload_id"], "part_number": n, "size_bytes": len(data),
                            "sha256": sha, "parts_received": len(upload["parts"])})

    def complete(self, upload):
        if upload["status"] == "uploaded":
            return 200, self.view(upload)
        if upload["status"] != "uploading":
            return 409, {"code": "UPLOAD_NOT_OPEN", "message": "Finished.", "details": {"status": upload["status"]}}
        total = upload["parts_total"]
        missing = [n for n in range(1, total + 1) if str(n) not in upload["parts"]]
        if missing:
            return 409, {"code": "UPLOAD_INCOMPLETE", "message": f"{len(missing)} parts missing.",
                         "details": {"missing_parts": missing[:20]}}
        digest = hashlib.sha256(b"".join(bytes.fromhex(upload["parts"][str(n)]) for n in range(1, total + 1)))
        upload["checksum_sha256"] = f"{digest.hexdigest()}-{total}"
        upload["status"] = "uploaded"
        upload["completed_at"] = now()
        upload["load"] = {"status": "waiting", "status_label": "Waiting to load"}
        content = b"".join(upload["data"][n] for n in range(1, total + 1))
        self.files[(upload["folder"], upload["file_name"])] = content
        upload["data"] = {}
        return 200, self.view(upload)

    def abort(self, upload):
        if upload["status"] == "uploading":
            upload["status"] = "aborted"
            upload["data"] = {}
        elif upload["status"] == "uploaded":
            return 409, {"code": "UPLOAD_NOT_OPEN", "message": "Already uploaded.", "details": {"status": "uploaded"}}
        return 200, self.view(upload)

    def advance_load(self, upload) -> None:
        if upload["status"] != "uploaded":
            return
        upload["polls"] += 1
        if self.faults.hold_loads and upload["polls"] >= 2:
            upload["load"] = {"status": "held", "status_label": "Held: its columns changed"}
            return
        order = ["waiting", "loading", "loaded"]
        idx = min(len(order) - 1, order.index(upload["load"]["status"]) + 1) \
            if upload["load"]["status"] in order else 2
        if upload["polls"] >= 2:
            status = order[idx]
            upload["load"] = {"status": status, "status_label": status.capitalize()}
            if status == "loaded":
                content = self.files[(upload["folder"], upload["file_name"])]
                upload["load"].update(rows_loaded=max(0, content.count(b"\n") - 1), rows_quarantined=0,
                                      loaded_at=now())

    def view(self, upload) -> Dict[str, Any]:
        return {k: v for k, v in upload.items() if k not in ("parts", "data", "seq", "polls")} | {
            "parts_received": len(upload["parts"]), "encryption": "Encrypted at rest with the organisation's key"}


def main() -> None:  # pragma: no cover - manual use
    import argparse
    import time

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    s = StandIn().start(args.port)
    print(f"Corra Data Warehouse stand-in on {s.base} (key {KEY_ID}; secret in tests/integration/dw_standin.py)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        s.stop()


if __name__ == "__main__":  # pragma: no cover
    main()
