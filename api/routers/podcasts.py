"""Podcast management endpoints."""
import asyncio
import json
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form, Query

from api.schemas import (
    PodcastResponse, PodcastCreate, EpisodeResponse, LocalAudioUploadResponse,
    ImportSubscriptionsRequest, ImportSubscriptionsResponse
)
from api.auth import get_current_user, User
from api.db import get_db
from api.workspace_reads import read_projection
from api.upload_chunks import (
    assemble_upload_parts, expected_chunk_size, publish_upload_part, remove_upload_parts,
    save_upload_chunk, upload_session_lock, validated_upload_parts, write_upload_metadata,
)
from api.local_media import (
    LOCAL_AUDIO_DIR,
    LOCAL_AUDIO_EXTENSIONS,
    LOCAL_PODCAST_AUTHOR,
    LOCAL_PODCAST_DESCRIPTION,
    LOCAL_PODCAST_PID,
    LOCAL_PODCAST_TITLE,
    get_local_audio_dir,
    make_local_episode_id,
)
from config import USE_SUPABASE
from logger import get_logger

logger = get_logger("podcasts")

router = APIRouter()
LOCAL_AUDIO_CHUNK_DIR = LOCAL_AUDIO_DIR / "_chunks"
LOCAL_AUDIO_CHUNK_DIR.mkdir(parents=True, exist_ok=True)


async def run_sync(func, *args):
    """Run a synchronous function in executor to avoid blocking event loop."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, func, *args)


async def _fetch_source_episodes(fetcher):
    """An unavailable source is not a successful refresh with zero episodes."""
    try:
        return await run_sync(fetcher)
    except Exception:
        logger.exception("Failed to read podcast episode source")
        raise HTTPException(status_code=502, detail="Could not read episodes from the podcast source. Please retry.")


def _get_media_duration_seconds(file_path: Path) -> int:
    """Read media duration with ffprobe. Returns 0 if unavailable."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return max(0, int(float((result.stdout or "0").strip() or 0)))
    except Exception:
        return 0


def _audio_upload_session_dir(upload_id: str) -> Path:
    import re
    if not re.fullmatch(r"[a-f0-9-]{12,36}", upload_id):
        raise HTTPException(status_code=400, detail="Invalid upload session")
    return LOCAL_AUDIO_CHUNK_DIR / upload_id


def _audio_upload_meta_path(upload_id: str) -> Path:
    return _audio_upload_session_dir(upload_id) / "meta.json"


def _audio_upload_chunk_path(upload_id: str, index: int) -> Path:
    return _audio_upload_session_dir(upload_id) / f"{index:06d}.part"


def _get_audio_upload_meta(upload_id: str, user: Optional[User]) -> dict:
    try:
        meta = json.loads(_audio_upload_meta_path(upload_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None
    except (OSError, ValueError):
        raise HTTPException(status_code=500, detail="Upload session is unavailable") from None
    if meta.get("user_id") != (user.id if user else None):
        raise HTTPException(status_code=403, detail="Upload session does not belong to this user")
    return meta


def _write_audio_upload_meta(upload_id: str, meta: dict) -> dict:
    return write_upload_metadata(_audio_upload_meta_path(upload_id), meta)


def _maybe_cleanup_stale_audio_uploads(max_age_seconds: int = 12 * 60 * 60) -> None:
    now = time.time()
    for session_dir in LOCAL_AUDIO_CHUNK_DIR.iterdir():
        if not session_dir.is_dir():
            continue
        try:
            meta_path = session_dir / "meta.json"
            with upload_session_lock(session_dir, blocking=False):
                last_updated = meta_path.stat().st_mtime if meta_path.exists() else session_dir.stat().st_mtime
                if now - last_updated > max_age_seconds:
                    shutil.rmtree(session_dir, ignore_errors=True)
        except OSError:
            continue


def _podcast_response_from_record(db, podcast) -> PodcastResponse:
    episodes = db.get_episodes_by_podcast(podcast.pid)
    summary_ids = db.get_summary_episode_ids()
    summarized_count = sum(1 for ep in episodes if ep.eid in summary_ids)
    return PodcastResponse(
        pid=podcast.pid,
        title=podcast.title,
        author=podcast.author,
        description=podcast.description,
        cover_url=podcast.cover_url,
        episode_count=len(episodes),
        summarized_count=summarized_count,
        platform=getattr(podcast, "platform", "xiaoyuzhou") or "xiaoyuzhou",
        feed_url=getattr(podcast, "feed_url", "") or "",
    )


def _episode_response_from_record(db, episode) -> EpisodeResponse:
    return EpisodeResponse(
        eid=episode.eid,
        pid=episode.pid,
        title=episode.title,
        description=episode.description,
        duration=episode.duration,
        pub_date=episode.pub_date,
        cover_url="",
        audio_url=episode.audio_url,
        status=episode.status,
        source_status=episode.source_status,
        has_transcript=db.has_transcript(episode.eid),
        has_summary=db.has_summary(episode.eid),
        topics_count=0,
        key_points_count=0,
        created_at=episode.created_at,
    )


def _ensure_local_podcast(db):
    podcast = db.get_podcast(LOCAL_PODCAST_PID)
    if podcast:
        return podcast
    podcast_id = db.add_podcast(
        LOCAL_PODCAST_PID,
        LOCAL_PODCAST_TITLE,
        LOCAL_PODCAST_AUTHOR,
        LOCAL_PODCAST_DESCRIPTION,
        "",
        platform="local",
    )
    if not podcast_id:
        raise RuntimeError("Failed to create local podcast")
    podcast = db.get_podcast(LOCAL_PODCAST_PID)
    if not podcast:
        raise RuntimeError("Local podcast created but could not be loaded")
    return podcast


def _podcast_content(db, owner, preview_limit=12, only_pid=None, offset=0):
    if db.use_supabase:
        return db.db.client.rpc('podcast_content_index', {
            'owner_id': owner, 'preview_limit': preview_limit,
            'only_pid': only_pid, 'page_offset': offset,
        }).execute().data
    records = db.get_all_podcasts() if only_pid is None else [db.get_podcast(only_pid)]
    records = [p for p in records if p]
    counts = db.get_episode_counts_by_podcast()
    summarized = db.get_summarized_counts_by_podcast()
    previews = {}
    for podcast in records[:24]:
        episodes = db.get_episodes_by_podcast(podcast.pid, offset, preview_limit)
        annotations = db.get_episode_annotations([ep.eid for ep in episodes])
        previews[podcast.pid] = [EpisodeResponse(
            eid=ep.eid, pid=ep.pid, title=ep.title, description=(ep.description or '')[:280],
            duration=ep.duration, pub_date=ep.pub_date, status=ep.status, created_at=ep.created_at, source_status=ep.source_status,
            **annotations.get(ep.eid, {'has_transcript':False,'has_summary':False}),
        ).model_dump() for ep in episodes]
    return {'podcasts':[PodcastResponse(
        pid=p.pid,title=p.title,author=p.author,description=p.description,cover_url=p.cover_url,
        episode_count=counts.get(p.pid,0),summarized_count=summarized.get(p.pid,0),
        platform=getattr(p,'platform','xiaoyuzhou') or 'xiaoyuzhou',feed_url=getattr(p,'feed_url','') or '',
    ).model_dump(exclude_none=True) for p in records], 'previews':previews}


@router.get("", response_model=List[PodcastResponse], response_model_exclude_none=True)
async def list_podcasts(include_content: int = Query(0, ge=0, le=12), user: Optional[User] = Depends(get_current_user)):
    """List all subscribed podcasts."""
    if USE_SUPABASE and not user:
        return []
    
    db = get_db(user.id if user else None)
    
    if include_content:
        content = await run_sync(_podcast_content, db, user.id if user else None, include_content)
        return [PodcastResponse(**p, episode_preview=content['previews'].get(p['pid'])) for p in content['podcasts']]

    if db.use_supabase:
        rows = await run_sync(read_projection, db.db.client, 'workspace_podcast_catalog', {'owner_id': user.id})
        if rows is not None:
            return [PodcastResponse(**row) for row in rows]

    podcasts, episode_counts, summarized_counts = await asyncio.gather(
        run_sync(db.get_all_podcasts),
        run_sync(db.get_episode_counts_by_podcast),
        run_sync(db.get_summarized_counts_by_podcast),
    )
    
    return [
        PodcastResponse(
            pid=p.pid,
            title=p.title,
            author=p.author,
            description=p.description,
            cover_url=p.cover_url,
            episode_count=episode_counts.get(p.pid, 0),
            summarized_count=summarized_counts.get(p.pid, 0),
            platform=getattr(p, 'platform', 'xiaoyuzhou') or 'xiaoyuzhou',
            feed_url=getattr(p, 'feed_url', '') or '',
        )
        for p in podcasts
    ]


@router.post("", response_model=PodcastResponse)
async def add_podcast(data: PodcastCreate, user: Optional[User] = Depends(get_current_user)):
    """Subscribe to a new podcast by URL.
    
    Supports Xiaoyuzhou, Apple Podcasts and Spotify episode URLs.
    If an episode URL is provided (Xiaoyuzhou), it resolves to the parent podcast.
    """
    from apple_podcasts_client import detect_platform as detect_podcast_platform
    
    db = get_db(user.id if user else None)
    url = data.url.strip()
    platform = detect_podcast_platform(url)
    if not platform:
        raise HTTPException(status_code=400, detail="Use a Xiaoyuzhou, Apple Podcasts or Spotify episode link. Video and social links belong in Add content.")
    
    try:
        from spotify_podcasts_client import is_spotify_url, resolve_spotify_episode, SpotifySourceError
        if is_spotify_url(url):
            from api.podcast_import import save_public_episode
            try:
                resolution = await run_sync(resolve_spotify_episode, url)
            except SpotifySourceError as error:
                raise HTTPException(status_code=422, detail=str(error)) from None
            podcast = await run_sync(save_public_episode, db, resolution)
            response = await run_sync(_podcast_response_from_record, db, podcast)
            return response.model_copy(update={"resolved_episode_id": resolution.episode.eid,
                                               "resolved_episode_title": resolution.episode.title})
        if platform == "apple":
            return await _add_apple_podcast(url, db)
        return await _add_xyz_podcast(url, db)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Could not fetch podcast information. Please retry.")


@router.post("/upload-audio", response_model=LocalAudioUploadResponse)
async def upload_local_audio(
    file: UploadFile = File(...),
    title: str = Form(""),
    description: str = Form(""),
    user: Optional[User] = Depends(get_current_user),
):
    """Upload a local audio file into the user's local podcast."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    original_name = Path(file.filename).name
    ext = Path(original_name).suffix.lower()
    if ext not in LOCAL_AUDIO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported audio format: {ext or 'unknown'}")

    user_id = user.id if user else None
    db = get_db(user_id)
    podcast = await run_sync(_ensure_local_podcast, db)

    eid = make_local_episode_id()
    save_dir = get_local_audio_dir(user_id)
    save_path = save_dir / f"{eid}{ext}"
    file_size = 0

    try:
        with open(save_path, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                file_size += len(chunk)
    finally:
        await file.close()

    if file_size <= 0:
        try:
            save_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    duration = await run_sync(_get_media_duration_seconds, save_path)
    episode_title = title.strip() or Path(original_name).stem
    episode_description = description.strip()
    pub_date = datetime.now(timezone.utc).isoformat()

    def save_episode():
        return db.add_episode(
            eid=eid,
            pid=podcast.pid,
            podcast_id=podcast.id,
            title=episode_title,
            description=episode_description,
            duration=duration,
            pub_date=pub_date,
            audio_url=str(save_path),
        )

    await run_sync(save_episode)
    episode = await run_sync(db.get_episode, eid)
    if not episode:
        raise HTTPException(status_code=500, detail="Failed to load uploaded episode")

    podcast_response, episode_response = await asyncio.gather(
        run_sync(_podcast_response_from_record, db, podcast),
        run_sync(_episode_response_from_record, db, episode),
    )
    return LocalAudioUploadResponse(podcast=podcast_response, episode=episode_response)


@router.post("/upload-audio/init")
async def init_chunked_audio_upload(
    filename: str = Form(...),
    size: int = Form(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Initialize a chunked local audio upload session."""
    _maybe_cleanup_stale_audio_uploads()

    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")

    ext = Path(filename).suffix.lower()
    if ext not in LOCAL_AUDIO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported audio format: {ext or 'unknown'}")

    if size <= 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    upload_id = str(uuid.uuid4())[:16]
    session_dir = _audio_upload_session_dir(upload_id)
    session_dir.mkdir(parents=True)

    chunk_size = 5 * 1024 * 1024
    total_chunks = (size + chunk_size - 1) // chunk_size
    _write_audio_upload_meta(upload_id, {
        "filename": Path(filename).name,
        "size": size,
        "ext": ext,
        "user_id": user.id if user else None,
        "received_chunks": [],
        "received_bytes": 0,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "created_at": time.time(),
    })
    return {
        "upload_id": upload_id,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
    }


@router.post("/upload-audio/chunk")
async def upload_local_audio_chunk(
    upload_id: str = Form(...),
    index: int = Form(...),
    chunk: UploadFile = File(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Upload one chunk of a local audio file."""
    meta = _get_audio_upload_meta(upload_id, user)
    expected = expected_chunk_size(meta, index)
    part_path = _audio_upload_chunk_path(upload_id, index)

    def publish(temporary_path, size):
        with upload_session_lock(part_path.parent):
            current = _get_audio_upload_meta(upload_id, user)
            if not current.get("episode_id"):
                current = publish_upload_part(temporary_path, part_path, index, size, current)
                _write_audio_upload_meta(upload_id, current)
            return size

    try:
        chunk_size = await save_upload_chunk(chunk, part_path, expected, publish)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None
    return {"upload_id": upload_id, "index": index, "size": chunk_size}


@router.get("/upload-audio/status")
def get_chunked_audio_upload_status(
    upload_id: str = Query(...),
    user: Optional[User] = Depends(get_current_user),
):
    meta = _get_audio_upload_meta(upload_id, user)
    return {"received_chunks": meta["received_chunks"], "complete": bool(meta.get("episode_id"))}


def _complete_audio_upload(upload_id: str, title: str, description: str, user: Optional[User]):
    session_dir = _audio_upload_session_dir(upload_id)
    user_id = user.id if user else None
    try:
        with upload_session_lock(session_dir):
            meta = _get_audio_upload_meta(upload_id, user)
            original_name = meta.get("filename", "")
            ext = Path(original_name).suffix.lower() or meta.get("ext", "")
            if ext not in LOCAL_AUDIO_EXTENSIONS:
                raise HTTPException(status_code=400, detail="Unsupported audio format")

            # The same upload can be completed again after a lost response or a restart.
            eid = "local_" + uuid.uuid5(uuid.NAMESPACE_URL, "local-audio-upload:" + upload_id).hex[:16]
            save_path = get_local_audio_dir(user_id) / f"{eid}{ext}"
            db = get_db(user_id)
            episode = db.get_episode(eid)
            if meta.get("episode_id") and not episode:
                raise HTTPException(status_code=410, detail="The uploaded episode was removed.")
            if not episode:
                expected = int(meta.get("size") or 0)
                parts = validated_upload_parts(session_dir, int(meta.get("total_chunks") or 0), expected)
                if not (expected > 0 and save_path.is_file() and save_path.stat().st_size == expected):
                    assemble_upload_parts(parts, save_path, expected, 1024 * 1024)
                podcast = _ensure_local_podcast(db)
                db.add_episode(
                    eid=eid,
                    pid=podcast.pid,
                    podcast_id=podcast.id,
                    title=title.strip() or Path(original_name).stem,
                    description=description.strip(),
                    duration=_get_media_duration_seconds(save_path),
                    pub_date=datetime.now(timezone.utc).isoformat(),
                    audio_url=str(save_path),
                )
                episode = db.get_episode(eid)
            if not episode or episode.audio_url != str(save_path):
                raise HTTPException(status_code=500, detail="Could not confirm the uploaded episode. Retry to use the saved chunks.")

            _write_audio_upload_meta(upload_id, {**meta, "episode_id": eid})
            remove_upload_parts(list(session_dir.glob("*.part")))
            podcast = _ensure_local_podcast(db)
            return LocalAudioUploadResponse(
                podcast=_podcast_response_from_record(db, podcast),
                episode=_episode_response_from_record(db, episode),
            )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not finalize uploaded audio. Retry to use the saved chunks.") from None


@router.post("/upload-audio/complete", response_model=LocalAudioUploadResponse)
async def complete_chunked_audio_upload(
    upload_id: str = Form(...),
    title: str = Form(""),
    description: str = Form(""),
    user: Optional[User] = Depends(get_current_user),
):
    """Assemble a chunked audio upload and save one episode."""
    return await run_sync(_complete_audio_upload, upload_id, title, description, user)


async def _add_apple_podcast(url: str, db) -> PodcastResponse:
    """Add a podcast from Apple Podcasts."""
    from apple_podcasts_client import get_podcast_by_url, get_episodes_from_feed
    
    podcast = await run_sync(get_podcast_by_url, url)
    if not podcast:
        raise HTTPException(
            status_code=404,
            detail="Could not fetch podcast. This may be an Apple-exclusive podcast without a public RSS feed."
        )
    
    existing = await run_sync(db.get_podcast, podcast.pid)
    if existing:
        raise HTTPException(status_code=400, detail="Already subscribed to this podcast")

    def fetch_episodes():
        return get_episodes_from_feed(podcast.feed_url, podcast.pid, limit=50, strict=True)
    episodes = await _fetch_source_episodes(fetch_episodes)
    
    def save_podcast():
        return db.add_podcast(
            podcast.pid, podcast.title, podcast.author,
            podcast.description, podcast.cover_url,
            platform="apple", feed_url=podcast.feed_url,
        )
    podcast_id = await run_sync(save_podcast)
    if podcast_id is None:
        raise HTTPException(status_code=409, detail="Podcast subscription was not saved. Refresh your subscriptions and retry.")
    
    def save_episodes():
        for ep in episodes:
            db.add_episode(
                eid=ep.eid, pid=ep.pid, podcast_id=podcast_id,
                title=ep.title, description=ep.description,
                duration=ep.duration, pub_date=ep.pub_date,
                audio_url=ep.audio_url,
            )
    await run_sync(save_episodes)
    
    return PodcastResponse(
        pid=podcast.pid, title=podcast.title, author=podcast.author,
        description=podcast.description, cover_url=podcast.cover_url,
        episode_count=len(episodes), summarized_count=0,
        platform="apple", feed_url=podcast.feed_url,
    )


async def _add_xyz_podcast(url: str, db) -> PodcastResponse:
    """Add a podcast from Xiaoyuzhou."""
    from xyz_client import get_client
    
    client = get_client()
    is_episode_url = "/episode/" in url
    
    if is_episode_url:
        episode = await run_sync(client.get_episode_by_share_url, url)
        if not episode:
            raise HTTPException(status_code=404, detail="Could not fetch episode from URL")
        pid = episode.pid
        if not pid:
            pid = await run_sync(client.get_episode_podcast_id, episode.eid)
        if not pid:
            raise HTTPException(status_code=400, detail="Could not find parent podcast for this episode")
        podcast = await run_sync(client.get_podcast, pid)
        if not podcast:
            raise HTTPException(status_code=404, detail="Could not fetch parent podcast")
    else:
        episode = None
        podcast = await run_sync(client.get_podcast_by_url, url)
        if not podcast:
            raise HTTPException(status_code=404, detail="Could not fetch podcast from URL")
    
    existing = await run_sync(db.get_podcast, podcast.pid)
    if existing:
        raise HTTPException(status_code=400, detail="Already subscribed to this podcast")

    def fetch_episodes():
        return client.get_episodes_from_page(podcast.pid, limit=50, strict=True)
    episodes = await _fetch_source_episodes(fetch_episodes)
    episode_count = len(episodes)
    
    def save_podcast():
        return db.add_podcast(
            podcast.pid, podcast.title, podcast.author,
            podcast.description, podcast.cover_url,
            platform="xiaoyuzhou",
        )
    podcast_id = await run_sync(save_podcast)
    if podcast_id is None:
        raise HTTPException(status_code=409, detail="Podcast subscription was not saved. Refresh your subscriptions and retry.")
    
    def save_episodes():
        for ep in episodes:
            db.add_episode(
                eid=ep.eid, pid=ep.pid, podcast_id=podcast_id,
                title=ep.title, description=ep.description,
                duration=ep.duration, pub_date=ep.pub_date,
                audio_url=ep.audio_url,
            )
    await run_sync(save_episodes)
    
    if is_episode_url and episode:
        episode_eids = {ep.eid for ep in episodes}
        if episode.eid not in episode_eids:
            def save_original_episode():
                db.add_episode(
                    eid=episode.eid, pid=episode.pid or podcast.pid,
                    podcast_id=podcast_id, title=episode.title,
                    description=episode.description, duration=episode.duration,
                    pub_date=episode.pub_date, audio_url=episode.audio_url,
                )
            await run_sync(save_original_episode)
            episode_count += 1
    
    return PodcastResponse(
        pid=podcast.pid, title=podcast.title, author=podcast.author,
        description=podcast.description, cover_url=podcast.cover_url,
        episode_count=episode_count, summarized_count=0,
        platform="xiaoyuzhou",
    )


@router.get("/content", response_model=List[EpisodeResponse])
async def podcast_content_page(pid: str = Query(..., min_length=1, max_length=128),
                               offset: int = Query(0,ge=0), limit: int = Query(50,ge=1,le=50),
                               user: Optional[User] = Depends(get_current_user)):
    db = get_db(user.id if user else None)
    content = await run_sync(_podcast_content,db,user.id if user else None,limit,pid,offset)
    if not content['podcasts']:
        raise HTTPException(status_code=404,detail="Podcast not found")
    return [EpisodeResponse(**row) for row in content['previews'].get(pid,[])]


@router.get("/{pid}", response_model=PodcastResponse)
async def get_podcast(pid: str, user: Optional[User] = Depends(get_current_user)):
    """Get podcast details by ID."""
    db = get_db(user.id if user else None)
    
    # Cloud metadata must not download every episode and summary ID just to count them.
    # Reuse the owner-filtered index already used by the episode list; its preview is bounded.
    if db.use_supabase:
        content = await run_sync(_podcast_content, db, user.id if user else None, 1, pid)
        if not content['podcasts']:
            raise HTTPException(status_code=404, detail="Podcast not found")
        return PodcastResponse(**content['podcasts'][0])

    podcast = await run_sync(db.get_podcast, pid)
    
    if not podcast:
        raise HTTPException(status_code=404, detail="Podcast not found")
    
    # Fetch episodes and summary IDs in parallel
    episodes, summary_ids = await asyncio.gather(
        run_sync(db.get_episodes_by_podcast, pid),
        run_sync(db.get_summary_episode_ids),
    )
    
    # Count episodes with summaries
    summarized_count = sum(1 for ep in episodes if ep.eid in summary_ids)
    
    return PodcastResponse(
        pid=podcast.pid,
        title=podcast.title,
        author=podcast.author,
        description=podcast.description,
        cover_url=podcast.cover_url,
        episode_count=len(episodes),
        summarized_count=summarized_count,
        platform=getattr(podcast, 'platform', 'xiaoyuzhou') or 'xiaoyuzhou',
        feed_url=getattr(podcast, 'feed_url', '') or '',
    )


@router.delete("/{pid}")
async def remove_podcast(pid: str, user: Optional[User] = Depends(get_current_user)):
    """Unsubscribe from a podcast."""
    db = get_db(user.id if user else None)
    
    podcast = await run_sync(db.get_podcast, pid)
    
    if not podcast:
        # Try force delete for edge cases (e.g., episode mistakenly added as podcast)
        deleted = await run_sync(db.force_delete_podcast, pid)
        if deleted:
            return {"message": f"Removed entry: {pid}"}
        raise HTTPException(status_code=404, detail="Podcast not found")
    
    if not await run_sync(db.delete_podcast, pid):
        raise HTTPException(status_code=503, detail="Could not confirm podcast removal. Refresh the list before retrying.")
    
    return {"message": f"Unsubscribed from {podcast.title}"}


@router.get("/{pid}/episodes", response_model=List[EpisodeResponse])
async def list_podcast_episodes(pid: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), compact: bool = Query(False), user: Optional[User] = Depends(get_current_user)):
    """List episodes for a podcast."""
    db = get_db(user.id if user else None)
    
    if compact:
        content = await run_sync(_podcast_content, db, user.id if user else None, min(limit,50), pid, offset)
        if not content['podcasts']:
            raise HTTPException(status_code=404, detail="Podcast not found")
        return [EpisodeResponse(**row) for row in content['previews'].get(pid, [])]

    podcast, episodes = await asyncio.gather(
        run_sync(db.get_podcast, pid),
        run_sync(db.get_episodes_by_podcast, pid, offset, limit),
    )
    
    if not podcast:
        raise HTTPException(status_code=404, detail="Podcast not found")
    
    annotations = await run_sync(db.get_episode_annotations, [ep.eid for ep in episodes])
    
    # Build episode list using pre-fetched status sets
    return [
        EpisodeResponse(
            eid=ep.eid,
            pid=ep.pid,
            title=ep.title,
            description=ep.description,
            duration=ep.duration,
            pub_date=ep.pub_date,
            cover_url="",
            audio_url=ep.audio_url,
            status=ep.status,
            source_status=ep.source_status,
            **annotations.get(ep.eid, {"has_transcript": False, "has_summary": False}),
            created_at=ep.created_at,
        )
        for ep in episodes
    ]


@router.post("/{pid}/refresh")
async def refresh_podcast_episodes(pid: str, user: Optional[User] = Depends(get_current_user)):
    """Refresh episodes for a podcast (also updates missing cover images)."""
    db = get_db(user.id if user else None)
    
    podcast = await run_sync(db.get_podcast, pid)
    if not podcast:
        raise HTTPException(status_code=404, detail="Podcast not found")
    
    platform = getattr(podcast, 'platform', 'xiaoyuzhou') or 'xiaoyuzhou'
    feed_url = getattr(podcast, 'feed_url', '') or ''
    
    if platform in ("apple", "spotify"):
        if not feed_url:
            raise HTTPException(status_code=422, detail="This podcast has no saved public RSS feed. Import its original link again to restore the source.")
        from apple_podcasts_client import get_episodes_from_feed
        def fetch_episodes():
            return get_episodes_from_feed(feed_url, pid, limit=50, strict=True)
        episodes = await _fetch_source_episodes(fetch_episodes)
    elif platform == 'xiaoyuzhou':
        from xyz_client import get_client
        client = get_client()
        if not podcast.cover_url:
            fresh_info = await run_sync(client.get_podcast, pid)
            if fresh_info and fresh_info.cover_url:
                await run_sync(db.update_podcast_cover, pid, fresh_info.cover_url)
        def fetch_episodes():
            return client.get_episodes_from_page(pid, limit=50, strict=True)
        episodes = await _fetch_source_episodes(fetch_episodes)
    else:
        raise HTTPException(status_code=400, detail="This podcast source does not support automatic episode refresh.")
    
    def save_new_episodes():
        new_count = 0
        for ep in episodes:
            existing = db.get_episode(ep.eid)
            if not existing:
                db.add_episode(
                    eid=ep.eid,
                    pid=ep.pid or pid,
                    podcast_id=podcast.id,
                    title=ep.title,
                    description=ep.description,
                    duration=ep.duration,
                    pub_date=ep.pub_date,
                    audio_url=ep.audio_url,
                )
                new_count += 1
        return new_count
    
    new_count = await run_sync(save_new_episodes)
    
    return {"message": f"Found {new_count} new episodes", "total": len(episodes), 'new_episodes':new_count}


@router.post("/import-subscriptions", response_model=ImportSubscriptionsResponse)
async def import_user_subscriptions(
    data: ImportSubscriptionsRequest,
    user: Optional[User] = Depends(get_current_user)
):
    """
    Import all podcasts from a Xiaoyuzhou user's subscription list.
    Requires explicit subscription data; a public profile alone is insufficient.
    
    This will:
    1. Fetch the user's subscribed podcasts from their public profile
    2. Add each podcast to the database if not already subscribed
    3. Fetch up to 20 recent episodes for each new podcast
    4. Return a summary of the import results
    """
    from xyz_client import get_client, SubscriptionSourceError
    
    if USE_SUPABASE and not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    
    client = get_client()
    db = get_db(user.id if user else None)
    
    username = data.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required")
    
    # Extract user ID from input (could be URL or username)
    user_id = client.extract_user_id(username)
    if not user_id:
        raise HTTPException(status_code=400, detail="Enter the 24-character Xiaoyuzhou user ID or profile share URL. Nicknames cannot be searched.")
    
    logger.info(f"Importing subscriptions for user: {user_id}")
    
    # Fetch user's subscribed podcasts
    try:
        subscribed_podcasts = await run_sync(client.get_user_subscriptions, user_id)
    except SubscriptionSourceError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None
    except Exception:
        raise HTTPException(status_code=503, detail="Could not read Xiaoyuzhou subscriptions. No subscriptions were imported. Please retry later.") from None

    if not subscribed_podcasts:
        raise HTTPException(
            status_code=404, 
            detail="The shared profile returned an empty subscription list. No subscriptions were imported."
        )
    
    total_found = len(subscribed_podcasts)
    newly_added = 0
    already_subscribed = 0
    failed = 0
    imported_names = []
    
    logger.info(f"Found {total_found} subscribed podcasts for user {user_id}")
    
    for podcast in subscribed_podcasts:
        try:
            # Check if already subscribed
            existing = await run_sync(db.get_podcast, podcast.pid)
            if existing:
                already_subscribed += 1
                logger.debug(f"Already subscribed to: {podcast.title}")
                continue
            
            # If podcast data is incomplete, fetch full details
            if not podcast.title or podcast.title.startswith("Podcast "):
                full_podcast = await run_sync(client.get_podcast, podcast.pid)
                if full_podcast:
                    podcast = full_podcast
            
            # Fetch first: failed imports must remain retryable rather than
            # becoming empty subscriptions that the next import skips.
            def fetch_episodes():
                return client.get_episodes_from_page(podcast.pid, limit=20, strict=True)
            episodes = await _fetch_source_episodes(fetch_episodes)

            # Save podcast to database
            def save_podcast():
                return db.add_podcast(
                    podcast.pid, podcast.title, podcast.author,
                    podcast.description, podcast.cover_url
                )
            podcast_id = await run_sync(save_podcast)
            if podcast_id is None:
                raise RuntimeError("Podcast subscription was not saved")
            
            def save_episodes():
                for ep in episodes:
                    db.add_episode(
                        eid=ep.eid,
                        pid=ep.pid,
                        podcast_id=podcast_id,
                        title=ep.title,
                        description=ep.description,
                        duration=ep.duration,
                        pub_date=ep.pub_date,
                        audio_url=ep.audio_url,
                    )
            await run_sync(save_episodes)
            
            newly_added += 1
            imported_names.append(podcast.title)
            logger.info(f"Imported podcast: {podcast.title} ({len(episodes)} episodes)")
            
            # Small delay to avoid rate limiting
            await asyncio.sleep(0.5)
            
        except Exception as e:
            failed += 1
            logger.error(f"Failed to import podcast {podcast.pid}: {e}")
    
    logger.info(f"Import complete: {newly_added} added, {already_subscribed} existing, {failed} failed")
    
    return ImportSubscriptionsResponse(
        total_found=total_found,
        newly_added=newly_added,
        already_subscribed=already_subscribed,
        failed=failed,
        podcasts=imported_names,
    )
