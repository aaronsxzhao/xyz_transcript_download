"""Resolve local storage paths from trusted roots and individual file names."""
import os
from pathlib import Path

from fastapi import HTTPException


def storage_path(root: Path, *names: str) -> Path:
    """Reject aliases, traversal, drive names and links, even to another account."""
    path = root
    for name in names:
        if (not name or name in {".", ".."} or name.endswith((" ", "."))
                or any(c in name for c in ("/", "\\", ":", "\0"))
                or len(name.encode("utf-8")) > 255):
            raise HTTPException(404, "File not found")
        # Do not turn an invalid name into a valid basename of another file.
        path = path / os.path.basename(name)
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise HTTPException(404, "File not found")
    return path


def owned_video_path(raw: str, user_id: str, *, legacy_root: Path | None = None) -> Path:
    """Only inspect the single file directly inside the account's upload folder.

    Older tasks used a shared flat folder. Its caller must have already matched
    that exact path to an existing task belonging to the current account.
    """
    from api.local_media import get_local_video_dir
    candidate = Path(raw)
    root = get_local_video_dir(user_id)
    if legacy_root is not None and candidate.parent == legacy_root:
        root = legacy_root
    if candidate.parent == root and candidate.name:
        path = storage_path(root, candidate.name)
        if path.is_file():
            return path
    raise HTTPException(403, "Upload this video from your own account before processing it")
