"""High-level helpers on the Corra Data Warehouse client."""
from __future__ import annotations

import os
from typing import IO, TYPE_CHECKING, Any, Callable, Optional, Union

from ..transfer import TransferConfig, upload

if TYPE_CHECKING:  # pragma: no cover
    from ..services.datawarehouse.types import Upload


class DataWarehouseCustomizations:
    """``upload_file`` and ``upload_fileobj``, as in boto3's S3 client."""

    def upload_file(
        self,
        filename: Union[str, "os.PathLike[str]"],
        folder: str,
        *,
        file_name: Optional[str] = None,
        callback: Optional[Callable[[int], Any]] = None,
        config: Optional[TransferConfig] = None,
        resume: Optional[bool] = None,
    ) -> "Upload":
        """Upload a CSV file into a secure file drop folder, in parallel parts.

        Works out the file's size and SHA-256, starts an upload, sends 8 MiB parts several at
        a time (each with its own SHA-256, checked by Corra on arrival; a failed part is sent
        again on its own), completes the upload and checks Corra's checksum. If it cannot
        finish it aborts the upload, unless ``resume=True``: then the next call for the same
        file and folder sends only the parts still missing (within 24 hours).

        Args:
            filename: the local file (CSV, UTF-8, a first row of lower-case column names, at
                most 5 GiB).
            folder: a drop folder named on the access key (``list_drop_folders``).
            file_name: the name to keep it under (default: the file's own name). Letters,
                digits, ``.``, ``_`` and ``-``, ending ``.csv``; a name already in the folder
                is refused (``VALIDATION_FAILED``): Corra never replaces a file.
            callback: called with the number of bytes sent each time a part arrives, like
                boto3's ``Callback`` (e.g. to drive a progress bar). Called from worker threads.
            config: a :class:`~corra.transfer.TransferConfig` (concurrency, resume, ...).
            resume: shorthand for ``TransferConfig(resume=...)``.

        Returns:
            The completed upload (``status`` ``uploaded``). Corra Data Warehouse then loads
            it; wait with ``get_waiter("upload_loaded")``.

        Raises:
            ParamValidationError: a local check failed (not a file, not ``.csv``, empty, over
                5 GiB). Nothing was sent.
            ClientError: Corra refused it, e.g. ``FOLDER_NOT_PERMITTED``.
            ChecksumMismatchError: Corra's checksum of the parts differs from the file's.
        """
        config = _with_resume(config, resume)
        return upload(self, folder=folder, path=filename, file_name=file_name, callback=callback, config=config)

    def upload_fileobj(
        self,
        fileobj: IO[bytes],
        folder: str,
        file_name: str,
        *,
        callback: Optional[Callable[[int], Any]] = None,
        config: Optional[TransferConfig] = None,
    ) -> "Upload":
        """Upload from a seekable binary file object (from its current position to its end).

        As :meth:`upload_file`; ``file_name`` is required. Resume is not available for file
        objects.
        """
        config = _with_resume(config, False)
        return upload(self, folder=folder, fileobj=fileobj, file_name=file_name, callback=callback, config=config)


def _with_resume(config: Optional[TransferConfig], resume: Optional[bool]) -> TransferConfig:
    config = config or TransferConfig()
    if resume is not None and resume != config.resume:
        config = TransferConfig(max_concurrency=config.max_concurrency, use_threads=config.use_threads,
                                max_part_attempts=config.max_part_attempts, resume=resume,
                                checkpoint_dir=config.checkpoint_dir, send_content_md5=config.send_content_md5)
    return config
