"""Uploading files to a Corra Data Warehouse secure file drop, like boto3's ``upload_file``.

``dw.upload_file(path, folder)`` does in one call what the API does in several:

1. works out the file's size and SHA-256 and starts an upload (``CreateUpload``);
2. sends the file in parts of the size Corra answers (8 MiB), several at a time, each with
   its own SHA-256 that Corra checks on arrival (``UploadPart``); a part that fails is sent again
   on its own (``PUT`` replaces a part, so it is always safe);
3. completes the upload (``CompleteUpload``), sending any part Corra reports missing first, and
   checks Corra's checksum of the parts against its own.

If it cannot finish, it aborts the upload (``AbortUpload``) so a half-sent file is never
loaded, unless ``resume=True``: then the upload stays open (Corra keeps it 24 hours) with a
checkpoint in ``~/.corra/cache/uploads``, and the next ``upload_file`` of the same file to the
same folder sends only the parts still missing.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Union

from ._logging import get_logger, kv
from .exceptions import ChecksumMismatchError, ClientError, ParamValidationError, TransferError

logger = get_logger("corra.transfer")

MAX_FILE_BYTES = 5 * 1024 ** 3
HASH_BLOCK = 1024 * 1024
CHECKPOINT_DIR = "~/.corra/cache/uploads"


class TransferConfig:
    """How ``upload_file`` sends a file.

    Args:
        max_concurrency: parts sent at the same time (default 4; memory use is about
            ``max_concurrency`` x 8 MiB).
        use_threads: ``False`` sends one part at a time on the calling thread.
        max_part_attempts: how often one part is sent when Corra reports it arrived damaged
            (``CHECKSUM_MISMATCH``). Network errors and throttling are retried by the client
            itself, per its retry settings.
        resume: keep a failed upload open and resume it next time (see the module docs).
        checkpoint_dir: where resume checkpoints are kept (default ``~/.corra/cache/uploads``).
        send_content_md5: also send each part's ``Content-MD5`` (RFC 1864) for Corra to check.
    """

    def __init__(self, max_concurrency: int = 4, use_threads: bool = True, max_part_attempts: int = 3,
                 resume: bool = False, checkpoint_dir: Optional[str] = None,
                 send_content_md5: bool = False) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self.max_concurrency = max_concurrency
        self.use_threads = use_threads
        self.max_part_attempts = max(1, max_part_attempts)
        self.resume = resume
        self.checkpoint_dir = checkpoint_dir
        self.send_content_md5 = send_content_md5


class _Source:
    """Reads parts from a path (a handle per read) or a seekable file object (one handle, locked)."""

    def __init__(self, path: Optional[Path], fileobj: Optional[IO[bytes]], size: int) -> None:
        self.path = path
        self.fileobj = fileobj
        self.size = size
        self._lock = threading.Lock()
        self._start = fileobj.tell() if fileobj is not None else 0

    def read(self, offset: int, length: int) -> bytes:
        if self.path is not None:
            with open(self.path, "rb") as fh:
                fh.seek(offset)
                return _read_exact(fh, length)
        assert self.fileobj is not None
        with self._lock:
            self.fileobj.seek(self._start + offset)
            return _read_exact(self.fileobj, length)

    def sha256(self) -> str:
        digest = hashlib.sha256()
        offset = 0
        while offset < self.size:
            block = self.read(offset, min(HASH_BLOCK * 8, self.size - offset))
            if not block:
                raise TransferError(error_msg="The file got shorter while it was read.")
            digest.update(block)
            offset += len(block)
        return digest.hexdigest()


def _read_exact(fh: IO[bytes], length: int) -> bytes:
    chunks = []
    left = length
    while left > 0:
        chunk = fh.read(left)
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


class _Progress:
    def __init__(self, callback: Optional[Callable[[int], Any]]) -> None:
        self._callback = callback
        self._lock = threading.Lock()

    def __call__(self, amount: int) -> None:
        if self._callback is None or amount <= 0:
            return
        with self._lock:
            self._callback(amount)


class _Checkpoint:
    def __init__(self, directory: Path, key: str) -> None:
        self.path = directory / f"{key}.json"
        self._lock = threading.Lock()

    def load(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    os.chmod(self.path.parent, 0o700)
                except OSError:  # pragma: no cover
                    pass
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)

    def delete(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _composite(part_digests: Dict[int, str], total: int) -> str:
    joined = b"".join(bytes.fromhex(part_digests[n]) for n in range(1, total + 1))
    return f"{hashlib.sha256(joined).hexdigest()}-{total}"


def upload(
    client: Any,
    *,
    folder: str,
    path: Optional[Union[str, "os.PathLike[str]"]] = None,
    fileobj: Optional[IO[bytes]] = None,
    file_name: Optional[str] = None,
    callback: Optional[Callable[[int], Any]] = None,
    config: Optional[TransferConfig] = None,
) -> Any:
    config = config or TransferConfig()
    if (path is None) == (fileobj is None):
        raise ParamValidationError(report="Give exactly one of a file path or a file object")
    source_path: Optional[Path] = None
    if path is not None:
        source_path = Path(path).expanduser()
        if not source_path.is_file():
            raise ParamValidationError(report=f"{source_path} is not a file")
        size = source_path.stat().st_size
        name = file_name or source_path.name
    else:
        assert fileobj is not None
        if not (hasattr(fileobj, "seek") and hasattr(fileobj, "tell")) or not getattr(fileobj, "seekable", lambda: True)():
            raise ParamValidationError(report="The file object must be seekable and opened in binary mode")
        if not file_name:
            raise ParamValidationError(report="file_name is required with a file object")
        start = fileobj.tell()
        fileobj.seek(0, os.SEEK_END)
        size = fileobj.tell() - start
        fileobj.seek(start)
        name = file_name
    if not str(name).lower().endswith(".csv"):
        raise ParamValidationError(report=f"{name!r} is not a CSV file: Corra Data Warehouse secure file drops "
                                          "take CSV files (UTF-8, a first row of lower-case column names) "
                                          "whose name ends .csv")
    if size <= 0:
        raise ParamValidationError(report=f"{name!r} is empty: its first row must name its columns")
    if size > MAX_FILE_BYTES:
        raise ParamValidationError(report=f"{name!r} is {size:,} bytes; a file may be at most 5 GiB")
    source = _Source(source_path, fileobj, size)
    started = time.monotonic()
    file_sha = source.sha256()
    progress = _Progress(callback)

    checkpoint: Optional[_Checkpoint] = None
    state: Dict[str, Any] = {}
    upload_obj: Any = None
    if config.resume:
        identity = json.dumps([client.meta.endpoint_url, folder, str(name), size, file_sha,
                               str(source_path.resolve()) if source_path else ""])
        key = hashlib.sha256(identity.encode()).hexdigest()[:32]
        checkpoint = _Checkpoint(Path(os.path.expanduser(config.checkpoint_dir or CHECKPOINT_DIR)), key)
        saved = checkpoint.load()
        if saved and saved.get("upload_id"):
            try:
                current = client.get_upload(upload_id=saved["upload_id"])
            except ClientError as exc:
                logger.info("resume: upload %s is gone (%s); starting again", saved["upload_id"], exc.code)
                current = None
            if current is not None and current.status == "uploaded":
                checkpoint.delete()
                progress(size)
                return current
            if current is not None and current.status == "uploading":
                upload_obj = current
                state = saved
                logger.info("resume: %s", kv(upload_id=current.upload_id, parts_done=len(saved.get("parts", {})),
                                             parts_total=current.parts_total))
            else:
                checkpoint.delete()

    if upload_obj is None:
        upload_obj = client.create_upload(folder=folder, file_name=str(name), size_bytes=size, sha256=file_sha)
        state = {"upload_id": upload_obj.upload_id, "folder": folder, "file_name": upload_obj.file_name,
                 "size": size, "sha256": file_sha, "part_size": upload_obj.part_size_bytes, "parts": {}}
        if checkpoint is not None:
            checkpoint.save(state)

    upload_id: str = upload_obj.upload_id
    part_size = int(upload_obj.part_size_bytes)
    total = int(upload_obj.parts_total)
    digests: Dict[int, str] = {int(k): v for k, v in (state.get("parts") or {}).items()}
    if digests:
        progress(sum(min(part_size, size - (n - 1) * part_size) for n in digests))

    def send(number: int) -> None:
        offset = (number - 1) * part_size
        length = min(part_size, size - offset)
        data = source.read(offset, length)
        if len(data) != length:
            raise TransferError(error_msg=f"The file changed while it was uploaded (part {number} is short).")
        digest = hashlib.sha256(data).hexdigest()
        extra: Dict[str, Any] = {}
        if config.send_content_md5:
            extra["content_md5"] = _md5_b64(data)
        for attempt in range(1, config.max_part_attempts + 1):
            try:
                client.upload_part(upload_id=upload_id, part_number=number, body=data, content_sha256=digest, **extra)
                break
            except ClientError as exc:
                if exc.code == "CHECKSUM_MISMATCH" and attempt < config.max_part_attempts:
                    logger.warning("part %d arrived damaged; sending it again (attempt %d)", number, attempt + 1)
                    continue
                raise
        digests[number] = digest
        if checkpoint is not None:
            state["parts"] = {str(k): v for k, v in sorted(digests.items())}
            checkpoint.save(state)
        progress(length)

    def send_all(numbers: List[int]) -> None:
        if not numbers:
            return
        if not config.use_threads or config.max_concurrency == 1 or len(numbers) == 1:
            for n in numbers:
                send(n)
            return
        with ThreadPoolExecutor(max_workers=min(config.max_concurrency, len(numbers)),
                                thread_name_prefix="corra-upload") as pool:
            futures: List[Future] = [pool.submit(send, n) for n in numbers]
            done, pending = wait(futures, return_when=FIRST_EXCEPTION)
            for f in pending:
                f.cancel()
            for f in futures:
                if f.done() and not f.cancelled() and f.exception() is not None:
                    raise f.exception()  # type: ignore[misc]

    try:
        send_all([n for n in range(1, total + 1) if n not in digests])
        try:
            result = client.complete_upload(upload_id=upload_id)
        except ClientError as exc:
            if exc.code != "UPLOAD_INCOMPLETE":
                raise
            missing = [int(n) for n in (exc.details.get("missing_parts") or []) if 1 <= int(n) <= total]
            logger.warning("Corra reports parts %s missing; sending them again", missing)
            for n in missing:
                digests.pop(n, None)
            send_all(missing or [n for n in range(1, total + 1) if n not in digests])
            result = client.complete_upload(upload_id=upload_id)
    except BaseException as exc:
        if checkpoint is not None and not isinstance(exc, ParamValidationError):
            logger.warning("upload %s stopped (%s); run the same upload_file again to resume it within 24 hours",
                           upload_id, type(exc).__name__)
        else:
            try:
                client.abort_upload(upload_id=upload_id)
                logger.info("aborted upload %s after %s", upload_id, type(exc).__name__)
            except Exception as abort_exc:  # noqa: BLE001 - report the first error, not this one
                logger.warning("could not abort upload %s: %s", upload_id, type(abort_exc).__name__)
        raise

    if checkpoint is not None:
        checkpoint.delete()
    received = getattr(result, "checksum_sha256", None)
    if received and len(digests) == total:
        expected = _composite(digests, total)
        if received.lower() != expected:
            raise ChecksumMismatchError(received=received, expected=expected)
    logger.info("%s", kv(op="upload_file", folder=folder, file_name=result.file_name, bytes=size, parts=total,
                         upload_id=upload_id, ms=int((time.monotonic() - started) * 1000),
                         request_id=getattr(result.response_metadata, "request_id", None)))
    return result


def _md5_b64(data: bytes) -> str:
    """Base64 MD5 for ``Content-MD5`` (an integrity check, not security)."""
    import base64

    try:
        digest = hashlib.md5(data, usedforsecurity=False).digest()  # type: ignore[call-arg]
    except TypeError:  # pragma: no cover - Python without the flag
        digest = hashlib.md5(data).digest()  # noqa: S324
    return base64.b64encode(digest).decode()
