"""Publish upload chunks only after the request has been read successfully."""
import os
import json
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException, UploadFile

try:
    import fcntl
except ImportError:
    fcntl = None

_local_locks = tuple(threading.Lock() for _ in range(64))


@contextmanager
def upload_session_lock(session_dir: Path, *, blocking: bool = True):
    """Coordinate publication, finalization and expiry for the same session."""
    if fcntl is None:
        lock = _local_locks[hash(session_dir) % len(_local_locks)]
        if not lock.acquire(blocking=blocking):
            raise BlockingIOError()
        try:
            if not session_dir.is_dir():
                raise FileNotFoundError(session_dir)
            yield
        finally:
            lock.release()
    else:
        directory = os.open(session_dir, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0))
        try:
            fcntl.flock(directory, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(directory)


def write_upload_metadata(path: Path, data: dict) -> dict:
    """Readers see either the previous receipt or the complete new receipt."""
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary_path = Path(output.name)
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
    return data


def assemble_upload_parts(parts: list[Path], target: Path, expected_size: int, copy_bytes: int, on_progress=None) -> int:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=parts[0].parent, prefix=".assembling-", suffix=".tmp", delete=False) as output:
            temporary_path = Path(output.name)
            for part in parts:
                with part.open("rb") as source:
                    shutil.copyfileobj(source, output, length=copy_bytes)
                if on_progress:
                    on_progress(output.tell())
            size = output.tell()
            if size <= 0 or (expected_size > 0 and size != expected_size):
                raise HTTPException(status_code=400, detail="Uploaded file size does not match the expected size.")
            output.flush()
            os.fsync(output.fileno())
        temporary_path.replace(target)
        return size
    finally:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)


def remove_upload_parts(parts: list[Path]):
    for part in parts:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            # The session expiry sweep will retry cleanup after a committed upload.
            pass


def expected_chunk_size(meta: dict, index: int) -> int | None:
    total = int(meta.get("total_chunks") or 0)
    if index < 0 or (total and index >= total):
        raise HTTPException(status_code=400, detail="Chunk index is out of range.")
    size = int(meta.get("chunk_size") or 0)
    return min(size, int(meta["size"]) - index * size) if size else None


def publish_upload_part(temporary_path: Path, part_path: Path, index: int, size: int, meta: dict) -> dict:
    """Record a whole part under the session lock."""
    received = meta.get("received_chunks", [])
    previous_size = part_path.stat().st_size if index in received and part_path.exists() else 0
    temporary_path.replace(part_path)
    return {
        **meta,
        "received_bytes": max(0, int(meta.get("received_bytes") or 0) - previous_size + size),
        "received_chunks": sorted({*received, index}),
    }

def validated_upload_parts(session_dir: Path, total_chunks: int, expected_size: int) -> list[Path]:
    """Reject incomplete sessions before assembly can consume their chunks."""
    parts = sorted(session_dir.glob("*.part"))
    if any(part.is_symlink() or not part.is_file() for part in parts):
        raise HTTPException(status_code=400, detail="Invalid upload part")
    if not parts:
        raise HTTPException(status_code=400, detail="No uploaded chunks found")
    if total_chunks > 0 and (
        len(parts) != total_chunks or
        any(part.name != f"{index:06d}.part" for index, part in enumerate(parts))
    ):
        raise HTTPException(status_code=400, detail="Upload incomplete: missing or unexpected chunks")
    sizes = [part.stat().st_size for part in parts]
    if any(size <= 0 for size in sizes):
        raise HTTPException(status_code=400, detail="Uploaded chunk is empty")
    size = sum(sizes)
    if expected_size > 0 and size != expected_size:
        raise HTTPException(
            status_code=400,
            detail=f"Upload incomplete: expected {expected_size} bytes, received {size} bytes",
        )
    return parts


async def save_upload_chunk(chunk: UploadFile, part_path: Path, expected_size: int | None, publish):
    """Stage a complete request and delegate its publication to the session owner.

    Each request has its own temporary file so overlapping retries cannot write
    into the same inode. Never replace a previously saved part with partial bytes.
    """
    from anyio import to_thread
    temporary_path = None
    size = 0
    try:
        try:
            with tempfile.NamedTemporaryFile(
                dir=part_path.parent, prefix=f".{part_path.name}.", suffix=".tmp", delete=False,
            ) as output:
                temporary_path = Path(output.name)
                while data := await chunk.read(1024 * 1024):
                    size += len(data)
                    if expected_size is not None and size > expected_size:
                        raise HTTPException(status_code=400, detail="Uploaded chunk is larger than expected.")
                    output.write(data)
        finally:
            await chunk.close()

        if size <= 0:
            raise HTTPException(status_code=400, detail="Uploaded chunk is empty")
        if expected_size is not None and size != expected_size:
            raise HTTPException(status_code=400, detail="Uploaded chunk size does not match the expected size.")
        return await to_thread.run_sync(publish, temporary_path, size)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
