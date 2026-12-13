"""Resolve local storage paths from trusted roots and individual file names."""
import os
from pathlib import Path

from fastapi import HTTPException


def storage_path(root: Path, *names: str) -> Path:
    """Reject aliases, traversal, drive names and links, even to another account."""
    path = Path(os.path.abspath(root))
    # A trailing separator keeps equally prefixed sibling directories outside.
    boundary = os.path.join(path, "")
    for name in names:
        if (not name or name in {".", ".."} or name.endswith((" ", "."))
                or any(c in name for c in ("/", "\\", ":", "\0"))
                or len(name.encode("utf-8")) > 255):
            raise HTTPException(404, "File not found")
        candidate = os.path.normpath(os.path.join(path, name))
        if not candidate.startswith(boundary):
            raise HTTPException(404, "File not found")
        path = Path(candidate)
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise HTTPException(404, "File not found")
    return path


def owned_video_path(raw: str, user_id: str, *, legacy_root: Path | None = None) -> Path:
    """Only inspect the single file directly inside the account's upload folder.

    Older tasks used a shared flat folder. Its caller must have already matched
    that exact path to an existing task belonging to the current account.
    """
    from api.local_media import get_local_video_dir
    candidate = Path(raw).absolute()
    root = get_local_video_dir(user_id).absolute()
    if legacy_root is not None and candidate.parent == legacy_root.absolute():
        root = legacy_root
    if candidate.parent == root and candidate.name:
        path = storage_path(root, candidate.name)
        if path.is_file():
            return path
    raise HTTPException(403, "Upload this video from your own account before processing it")
