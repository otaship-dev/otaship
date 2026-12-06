"""Storage backends.

The server needs two kinds of storage:

* **Blobs** — immutable, content-addressed files (`<md5><ext>`). These are large and
  are the natural thing to put on S3 / R2 / a CDN origin.
* **Metadata** — small JSON documents (channel indexes and update documents) that are
  rewritten atomically under a per-channel lock.

`Storage` is the interface. `LocalStorage` keeps both on a local filesystem, which is
the recommended production setup for a single server (serve `blobs/` straight from
nginx or put a CDN in front). To store blobs in an object store, implement the blob
methods of `Storage` and keep metadata local (or on a shared POSIX filesystem): the
per-channel lock relies on `flock`. See docs/STORAGE.md.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import logging
import os
import pathlib
import secrets
from collections.abc import Iterator
from typing import Any, BinaryIO, Protocol

from .validation import valid_blob_name

log = logging.getLogger("expo_ota_server")

class StorageError(OSError):
    """Metadata exists but cannot be read or parsed. Never treated as "missing"."""


_KEY_PART_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class Storage(Protocol):
    def has_blob(self, name: str) -> bool: ...

    def blob_path(self, name: str) -> pathlib.Path | None: ...

    def read_blob(self, name: str) -> bytes | None: ...

    def put_blob(self, name: str, src: BinaryIO) -> None: ...

    def new_upload_file(self) -> tuple[pathlib.Path, BinaryIO]: ...

    def read_json(self, key: str) -> dict[str, Any] | None: ...

    def write_json(self, key: str, data: dict[str, Any]) -> None: ...

    def list_children(self, key: str) -> list[str]: ...

    def lock(self, key: str) -> contextlib.AbstractContextManager[None]: ...


def _check_key(key: str) -> list[str]:
    parts = key.split("/")
    for part in parts:
        if not part or part in (".", "..") or not set(part) <= _KEY_PART_OK:
            raise ValueError(f"unsafe storage key {key!r}")
    return parts


@functools.lru_cache(maxsize=512)
def _read_json_cached(path: str, mtime_ns: int, size: int, inode: int) -> dict[str, Any]:
    # Keyed on (path, mtime, size, inode): every atomic replace yields a new key, so the
    # cache never serves stale data and needs no manual invalidation.
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class LocalStorage:
    """Filesystem storage rooted at `root` (layout: blobs/, updates/, tmp/)."""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self.blobs = root / "blobs"
        self.tmp = root / "tmp"
        for d in (self.root, self.blobs, self.tmp, root / "updates"):
            d.mkdir(parents=True, exist_ok=True)

    # ---- blobs -------------------------------------------------------------
    def _blob(self, name: str) -> pathlib.Path:
        if not valid_blob_name(name):
            raise ValueError(f"invalid blob name {name!r}")
        return self.blobs / name

    def has_blob(self, name: str) -> bool:
        return self._blob(name).is_file()

    def blob_path(self, name: str) -> pathlib.Path | None:
        p = self._blob(name)
        return p if p.is_file() else None

    def read_blob(self, name: str) -> bytes | None:
        try:
            return self._blob(name).read_bytes()
        except FileNotFoundError:
            return None

    def new_upload_file(self) -> tuple[pathlib.Path, BinaryIO]:
        path = self.tmp / f"upload-{secrets.token_hex(8)}"
        return path, open(path, "xb")  # noqa: SIM115 - caller owns the handle

    def put_blob(self, name: str, src: BinaryIO) -> None:
        """Atomically publish an uploaded temp file (opened by `new_upload_file`) as a blob."""
        dest = self._blob(name)
        src.flush()
        os.fsync(src.fileno())
        src_path = pathlib.Path(src.name)
        src.close()
        os.replace(src_path, dest)

    # ---- metadata ----------------------------------------------------------
    def _meta(self, key: str) -> pathlib.Path:
        return self.root.joinpath(*_check_key(key))

    def read_json(self, key: str) -> dict[str, Any] | None:
        path = self._meta(key)
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StorageError(f"cannot stat metadata {key}") from exc
        try:
            data = _read_json_cached(str(path), st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.error("could not read %s", path, exc_info=True)
            raise StorageError(f"unreadable metadata {key}") from exc
        if not isinstance(data, dict):
            raise StorageError(f"metadata {key} is not a JSON object")
        # Callers get a deep copy so they can never mutate the cached object.
        return json.loads(json.dumps(data))

    def write_json(self, key: str, data: dict[str, Any]) -> None:
        """Write via temp file + fsync + rename: readers see the old or the new file, never a mix."""
        path = self._meta(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            with contextlib.suppress(OSError):
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()

    def list_children(self, key: str) -> list[str]:
        path = self._meta(key)
        if not path.is_dir():
            return []
        return sorted(p.name for p in path.iterdir() if p.is_dir() and not p.name.startswith("."))

    @contextlib.contextmanager
    def lock(self, key: str) -> Iterator[None]:
        """Exclusive cross-process lock (flock) on the directory `key`."""
        d = self._meta(key)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / ".lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
