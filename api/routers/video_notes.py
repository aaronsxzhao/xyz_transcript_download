"""Video note generation endpoints with background processing."""
import asyncio
import json
import os
import shutil
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Optional, Set

from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, UploadFile, File, Form, Query, Request

from api.media import sign_media_urls
from api.auth import get_current_user, User
from api.local_media import LOCAL_VIDEO_CHANNEL, LOCAL_VIDEO_EXTENSIONS
from api.upload_chunks import (
    assemble_upload_parts, expected_chunk_size, publish_upload_part, remove_upload_parts,
    save_upload_chunk, upload_session_lock, validated_upload_parts, write_upload_metadata,
)
from api.routers.processing import (
    manager, get_main_loop, ConnectionManager,
)
from config import (
    DATA_DIR,
    USE_SUPABASE,
    VIDEO_UPLOAD_ASSEMBLY_COPY_BYTES,
    VIDEO_UPLOAD_CHUNK_SIZE,
    VIDEO_UPLOAD_CLIENT_CONCURRENCY,
)
from logger import get_logger
from summary_errors import ProcessingCancelledError

logger = get_logger("video_notes")

router = APIRouter()

from resource_scheduler import TASK_EXECUTOR, start_task, task_started_at
VIDEO_EXECUTOR = TASK_EXECUTOR
OPTIONAL_VIDEO_SECONDS = 300

_list_cache: dict = {}
_LIST_TTL = 5.0
_channel_checks: set[str] = set()


def _invalidate_list_cache(user_id: str = None):
    prefix = user_id or "__local__"
    # Remove all cache entries for this user (tasks, channels, by-channel)
    to_delete = [k for k in _list_cache if k == prefix or k.startswith(f"{prefix}:")]
    for k in to_delete:
        _list_cache.pop(k, None)

_cancel_lock = threading.Lock()
_cancelled_tasks: Set[str] = set()
_video_attempts: dict[str, int] = {}
_video_worker = threading.local()
_video_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_video_workers: set[asyncio.Task] = set()
_last_upload_cleanup = 0.0


class VideoCancelledException(ProcessingCancelledError):
    pass


def _local_video_title(path_value: str) -> str:
    """Best-effort title for uploaded local files before metadata is fetched."""
    if not path_value:
        return ""
    name = os.path.basename(path_value)
    stem, _ = os.path.splitext(name)
    return stem or name


def _upload_session_dir(upload_id: str) -> Path:
    import re
    if not re.fullmatch(r"[a-f0-9-]{12,36}", upload_id):
        raise HTTPException(status_code=400, detail="Invalid upload session")
    return CHUNK_UPLOAD_DIR / upload_id


def _session_meta_path(upload_id: str) -> Path:
    return _upload_session_dir(upload_id) / "meta.json"


def _session_chunk_path(upload_id: str, index: int) -> Path:
    return _upload_session_dir(upload_id) / f"{index:06d}.part"


def _write_upload_meta(upload_id: str, meta: dict) -> dict:
    meta["last_updated"] = time.time()
    return write_upload_metadata(_session_meta_path(upload_id), meta)


def _get_upload_meta(upload_id: str, user: Optional[User]) -> dict:
    try:
        meta = json.loads(_session_meta_path(upload_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None
    except (OSError, ValueError):
        raise HTTPException(status_code=500, detail="Upload session is unavailable") from None
    if meta.get("user_id") != (user.id if user else None):
        raise HTTPException(status_code=403, detail="Upload session does not belong to this user")
    return meta


def _maybe_cleanup_stale_uploads(force: bool = False):
    global _last_upload_cleanup
    now = time.time()
    if not force and now - _last_upload_cleanup < 1800:
        return

    stale_before = now - (24 * 3600)
    cleaned = 0
    for session_dir in CHUNK_UPLOAD_DIR.iterdir():
        if not session_dir.is_dir():
            continue
        meta_path = session_dir / "meta.json"
        try:
            with upload_session_lock(session_dir, blocking=False):
                last_updated = meta_path.stat().st_mtime if meta_path.exists() else session_dir.stat().st_mtime
                if last_updated < stale_before:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    cleaned += 1
        except OSError:
            continue
    _last_upload_cleanup = now
    if cleaned:
        logger.info(f"Cleaned up {cleaned} stale upload session(s)")


def _upload_status_payload(upload_id: str, meta: dict) -> dict:
    size = int(meta.get("size") or 0)
    received_bytes = int(meta.get("received_bytes") or 0)
    assembled_bytes = int(meta.get("assembled_bytes") or 0)
    total_chunks = int(meta.get("total_chunks") or 0)
    received_chunks = sorted(int(i) for i in meta.get("received_chunks", []))
    phase = meta.get("phase") or "initializing"

    upload_percent = 100.0 if size <= 0 else min(100.0, (received_bytes / size) * 100)
    assemble_percent = 0.0 if size <= 0 else min(100.0, (assembled_bytes / size) * 100)

    if phase == "assembling":
        display_percent = max(upload_percent, assemble_percent)
        status_text = "Upload complete. Finalizing file on server..."
    elif phase == "complete":
        display_percent = 100.0
        status_text = "Upload complete. File is saved on the server."
    elif phase == "failed":
        display_percent = upload_percent
        status_text = meta.get("error") or "Upload failed"
    elif received_bytes > 0:
        display_percent = upload_percent
        status_text = f"Uploading to server... {len(received_chunks)}/{max(total_chunks, 1)} chunks received"
    else:
        display_percent = 0.0
        status_text = "Waiting for upload to start..."

    return {
        "upload_id": upload_id,
        "filename": meta.get("filename", ""),
        "size": size,
        "received_bytes": received_bytes,
        "assembled_bytes": assembled_bytes,
        "received_chunks": received_chunks,
        "received_chunks_count": len(received_chunks),
        "total_chunks": total_chunks,
        "phase": phase,
        "error": meta.get("error", ""),
        "path": meta.get("path", ""),
        "file_id": meta.get("file_id", ""),
        "last_updated": meta.get("last_updated", meta.get("created_at")),
        "upload_percent": upload_percent,
        "assemble_percent": assemble_percent,
        "percent": display_percent,
        "status_text": status_text,
        "location_label": "Server upload storage" if phase == "complete" else "Temporary server upload area",
    }


def _has_active_video_tasks(tasks: list[dict]) -> bool:
    for task in tasks:
        if task.get("status") not in ("success", "failed", "cancelled", "discovered"):
            return True
    return False


def is_video_task_cancelled(task_id: str) -> bool:
    from processing_execution import CURRENT
    execution = CURRENT.get()
    if execution and execution.cancelled: return True
    with _cancel_lock:
        return task_id in _cancelled_tasks or _attempt_superseded(task_id)


def _attempt_superseded(task_id: str) -> bool:
    attempt = getattr(_video_worker, "attempt_id", None)
    return (getattr(_video_worker, "task_id", None) == task_id and attempt is not None
            and attempt != _video_attempts.get(task_id))


def _new_video_attempt(task_id: str) -> int:
    with _cancel_lock:
        attempt = _video_attempts.get(task_id, 0) + 1
        _video_attempts[task_id] = attempt
        _cancelled_tasks.discard(task_id)
        return attempt


def _clear_cancelled(task_id: str):
    with _cancel_lock:
        if not _attempt_superseded(task_id):
            _cancelled_tasks.discard(task_id)

UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
CHUNK_UPLOAD_DIR = UPLOAD_DIR / "_chunks"
CHUNK_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


async def broadcast_video_job(task_id: str, task_data: dict, user_id: Optional[str] = None):
    """Broadcast video task update to WebSocket clients."""
    from api.media import sign_media_urls
    from api.progress_payload import video_progress_payload
    await manager.broadcast_to_user({
        "type": "video_job_update",
        "task": sign_media_urls({**video_progress_payload(task_data),"started_at":task_started_at("video",task_id)}, task_id),
    }, user_id)


def _broadcast_from_thread(task_id: str, task_data: dict, user_id: Optional[str] = None):
    """Thread-safe broadcast wrapper."""
    try:
        loop = get_main_loop()
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                broadcast_video_job(task_id, task_data, user_id), loop
            )
    except Exception as e:
        logger.debug(f"Broadcast error: {e}")


def _update_task_status(db, task_id: str, status: str, progress: float = 0,
                        message: str = "", user_id: Optional[str] = None, **kwargs):
    """Update task in DB and broadcast.

    Durable embedded readers consult storage. Progress needs no transcript;
    keep authoritative state reads without repeatedly downloading source text.
    """
    if _attempt_superseded(task_id) or (status not in ("cancelled", "failed") and is_video_task_cancelled(task_id)):
        return
    current_task = db.get_task(task_id, user_id, include_transcript=False)
    current_progress = 0.0
    if current_task:
        try:
            current_progress = float(current_task.get("progress") or 0)
        except Exception:
            current_progress = 0.0

    # Keep in-flight progress monotonic so optional branches (screenshots,
    # saved transcripts, video understanding) never make the bar jump backward.
    if status not in ("pending", "failed", "cancelled", "success"):
        progress = max(progress, current_progress)
    updates = {"status": status, "progress": progress, "message": message}
    updates.update(kwargs)
    db.update_task(task_id, updates)
    if status in ("success", "failed", "cancelled"):
        _invalidate_list_cache(user_id)
    # Read the accepted state after ordered writes; rejected events must not
    # be broadcast as though they were persisted.
    task = db.get_task(task_id, user_id, include_transcript=False)
    if task:
        _broadcast_from_thread(task_id, task, user_id)


CHANNEL_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="channel_fetch")


def _discover_channel_videos(
    channel_url: str,
    channel: str,
    channel_avatar: str,
    platform: str,
    user_id: Optional[str],
    current_url: str,
):
    """Fetch latest videos from a new channel and create 'discovered' tasks."""
    try:
        from video_downloader import list_channel_videos, normalize_video_url
        from video_task_db import get_video_task_db

        db = get_video_task_db()

        if platform not in ("youtube", "bilibili"):
            logger.info(
                f"Skipping automatic channel discovery for platform '{platform}' "
                f"({channel_url}) - not supported yet"
            )
            return

        existing_count = db.count_channel_tasks(channel, user_id)
        if existing_count > 1:
            logger.info(f"Channel '{channel}' already has {existing_count} tasks, skipping discovery")
            return

        logger.info(f"New channel detected: '{channel}' — fetching latest videos from {channel_url}")
        from cookie_manager import get_cookie_manager
        videos = list_channel_videos(channel_url, platform, cookies=get_cookie_manager(user_id).get_cookie(platform), limit=15)
        if not videos:
            logger.info(f"No videos found for channel '{channel}'")
            return

        current_url = normalize_video_url(current_url, platform)
        for v in videos:
            v["url"] = normalize_video_url(v["url"], platform)

        urls = [v["url"] for v in videos]
        existing_urls = db.get_existing_urls(urls, user_id)
        existing_urls.add(current_url)

        created = 0
        for v in videos:
            if v["url"] in existing_urls:
                continue
            try:
                db.create_task({
                    "url": v["url"],
                    "platform": platform,
                    "title": v.get("title", ""),
                    "thumbnail": v.get("thumbnail", ""),
                    "duration": v.get("duration", 0),
                    "published_at": v.get("published_at", ""),
                    "channel": channel,
                    "channel_url": channel_url,
                    "channel_avatar": channel_avatar,
                    "status": "discovered",
                    "user_id": user_id,
                })
                created += 1
            except Exception as e:
                logger.warning(f"Failed to create discovered task for {v['url']}: {e}")

        if created:
            _invalidate_list_cache(user_id)
            logger.info(f"Created {created} discovered tasks from channel '{channel}'")
    except Exception as e:
        logger.error(f"Channel discovery failed for '{channel}': {e}")


def _save_original_source(db, task_id, user_id, source, *, embedded_media_unavailable=False):
    from processing_execution import assert_lease

    if is_video_task_cancelled(task_id):
        raise VideoCancelledException('Cancelled')
    assert_lease()
    markdown = source.markdown()
    if embedded_media_unavailable:
        markdown += '\n\n> Embedded video could not be transcribed. Open the original X Article to play it.'
    db.update_task(task_id, {'style':'original','formats':['original'],'model':'','duration':0,'transcript_json':''})
    _update_task_status(db, task_id, 'saving', 95, 'Saving original text — no AI summarization…', user_id)
    db.complete_task(task_id, markdown, 'original', '', user_id)
    _invalidate_list_cache(user_id)
    _broadcast_from_thread(task_id, db.get_task(task_id, user_id), user_id)


def process_video_note_sync(
    task_id: str,
    url: str,
    platform: str,
    style: str,
    formats: list,
    quality: str,
    llm_model: str,
    extras: str,
    video_understanding: bool,
    video_interval: int,
    grid_cols: int,
    grid_rows: int,
    user_id: Optional[str],
    video_quality: str = "720",
    attempt_id: Optional[int] = None,
    coverage_review: Optional[str] = None,
    coverage_media_warning: str = '',
):
    """Synchronous video note processing pipeline."""
    start_task("video", task_id)
    _video_worker.task_id = task_id
    _video_worker.attempt_id = attempt_id
    from video_task_db import get_video_task_db
    from video_downloader import VideoDownloadError
    db = get_video_task_db()
    downloader = None
    video_download_future = None
    isolated_video_preparation = False
    download_stop = threading.Event()
    try:
        if coverage_review:
            from saved_note_review import review_saved_note
            def check_review():
                if _attempt_superseded(task_id) or is_video_task_cancelled(task_id):
                    raise VideoCancelledException('Coverage review cancelled')
            review_saved_note(db, task_id, user_id, coverage_review,
                lambda value,message: _update_task_status(db,task_id,'summarizing',value,message,user_id),
                check_review, coverage_media_warning)
            _invalidate_list_cache(user_id)
            _broadcast_from_thread(task_id, db.get_task(task_id,user_id),user_id)
            return
        from social_content import social_platform, resolve_social_content, SocialSourceError
        from content_sources import resolve_content, saved_web_media
        social_source = None
        if not platform and url.startswith(('http://','https://')):
            from video_downloader import detect_platform
            platform = detect_platform(url)
        if platform == 'web' or social_platform(url):
            if is_video_task_cancelled(task_id):
                raise VideoCancelledException('Cancelled')
            saved_task = db.get_task(task_id, user_id)
            if not saved_task:
                return
            _update_task_status(db, task_id, 'parsing', 5, 'Reading original article or media…', user_id)
            from urllib.parse import urlsplit
            host = urlsplit(url).hostname or ''
            generic = platform == 'web' or (platform == 'substack' and host != 'substack.com' and not host.endswith('.substack.com'))
            social_source = saved_web_media(saved_task)
            if social_source is None:
                social_source = resolve_content(url) if generic else resolve_social_content(url)
            platform = social_source.platform
            if not social_source.publication and platform in ('web', 'substack'):
                from article_publication import clean_publication
                social_source.publication = clean_publication((saved_task.get('source_metadata') or {}).get('publication'))
            db.update_task(task_id, {'platform':platform,'title':social_source.title,'thumbnail':social_source.thumbnail,
                'channel':social_source.publication or social_source.author or platform,'channel_url':social_source.author_url or social_source.url,'published_at':social_source.published})
            if platform in ('web', 'substack'):
                db.update_task(task_id, {'source_metadata':social_source.metadata()})
            if not social_source.media:
                _save_original_source(db, task_id, user_id, social_source)
                return
            if all(item['kind']=='audio' for item in social_source.media):
                formats=[value for value in formats if value!='screenshot']
                video_understanding=False
            # Timestamps refer to the combined attachments; generic source links
            # must not pretend that every service supports timestamp deep links.
            formats=[value for value in formats if value!='link']
            if style=='original': style='detailed'
            db.update_task(task_id, {'formats':formats,'video_understanding':video_understanding,'style':style})
        from api.user_settings import get_user_settings
        preferences = get_user_settings(user_id)
        llm_model = llm_model or preferences.get("llm_model", "")
        from api.llm_settings import resolve_llm_settings
        llm_settings = resolve_llm_settings(preferences, llm_model)
        llm_model = llm_settings["model"]
        if video_understanding and llm_settings["base_url"].rstrip('/') == "https://api.groq.com/openai/v1":
            raise ValueError("Groq summaries use the transcript. Turn off Video Understanding, or choose a vision-capable provider in Settings.")
        from video_downloader import (
            get_downloader, detect_platform, normalize_video_url,
            YoutubeDownloader, YtdlpDownloader, youtube_download_error,
        )
        from cookie_manager import get_cookie_manager
        from note_summarizer import get_note_summarizer
        from screenshot_extractor import (
            extract_timestamps_from_markdown,
            extract_screenshots_batch,
            replace_screenshot_markers,
            replace_content_markers,
            extract_first_frame_thumbnail,
        )

        def read_platform_cookie(source_platform):
            if source_platform == "youtube":
                try:
                    return get_cookie_manager(user_id).get_cookie(source_platform, strict=True)
                except Exception:
                    raise youtube_download_error("storage_unavailable") from None
            return get_cookie_manager(user_id).get_cookie(source_platform)

        def task_downloader(source_platform, cookies):
            instance = get_downloader(source_platform, cookies)
            if isinstance(instance, YtdlpDownloader):
                instance.media_owner = user_id
            if isinstance(instance, YoutubeDownloader):
                instance.use_saved_cookies = False
            return instance

        if is_video_task_cancelled(task_id):
            _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
            _clear_cancelled(task_id)
            return

        # Check if we already have a transcript from a previous run (for retry)
        existing_task = db.get_task(task_id, user_id)
        if not existing_task:
            return
        bilibili_part = None
        if platform == 'bilibili':
            from bilibili_parts import prepare_parts, same_part_source
            from resource_scheduler import NETWORK_EXECUTOR
            downloader = task_downloader(platform, read_platform_cookie(platform))
            _update_task_status(db, task_id, 'parsing', 3, 'Checking Bilibili parts before processing…', user_id)
            manifest_future = NETWORK_EXECUTOR.submit(downloader.resolve_parts, url)
            try:
                parts = manifest_future.result(timeout=45)
            except FutureTimeout:
                manifest_future.cancel()
                raise VideoDownloadError('Bilibili part listing timed out. Retry to process the complete collection.', 'PARTS_UNAVAILABLE')
            options = dict(style=style, formats=formats, quality=quality, llm_model=llm_model,
                           model=llm_model, extras=extras, video_understanding=video_understanding,
                           video_interval=video_interval, grid_cols=grid_cols, grid_rows=grid_rows,
                           video_quality=video_quality)

            def check_part_cancel():
                from processing_execution import assert_lease
                assert_lease()
                if is_video_task_cancelled(task_id):
                    raise VideoCancelledException('Cancelled during collection admission')

            def submit_part(child_id, child_url):
                from execution_store import enabled, get_store
                payload = {key:value for key,value in options.items() if key != 'model'}
                payload.update(url=child_url, platform='bilibili', user_id=user_id)
                if enabled():
                    store = get_store()
                    latest = store.latest(user_id, 'video', child_id)
                    if not latest or latest['state'] not in ('queued', 'running'):
                        _new_video_attempt(child_id)
                    store.enqueue(user_id, 'video', child_id, 'video:' + child_id + ':' + str(uuid.uuid4()), payload)
                else:
                    loop = get_main_loop()
                    if not loop or not loop.is_running():
                        raise RuntimeError('Cannot queue Bilibili parts: processing loop unavailable')
                    async def admit_child():
                        if any(worker.get_name() == 'video:' + child_id and not worker.done() for worker in _video_workers):
                            return
                        payload['attempt_id'] = _new_video_attempt(child_id)
                        await enqueue_video_note(child_id, **payload)
                    asyncio.run_coroutine_threadsafe(admit_child(), loop).result(timeout=15)

            # A share redirect can select P2 (or P1); do not expand that link
            # into all parts merely because the submitted URL was shortened.
            bilibili_part = prepare_parts(db, existing_task, parts, downloader.resolved_url, options, submit_part, check_part_cancel)
            db.flush_task(task_id, strict=True)
            url = bilibili_part['url']
            existing_task = db.get_task(task_id, user_id)
            _invalidate_list_cache(user_id)
        # Keep a readable previous result stable until complete_task atomically
        # saves its replacement. First attempts may still expose partial output.
        preserve_existing_note = bool((existing_task.get("markdown") or "").strip())
        existing_transcript = existing_task.get("transcript") if existing_task else None
        has_saved_transcript = (
            existing_transcript
            and existing_transcript.get("text")
            and len(existing_transcript["text"]) > 50
            and (bilibili_part is None or same_part_source(existing_transcript.get('bilibili_part'), bilibili_part))
        )

        if social_source:
            from social_downloader import SocialDownloader
            downloader = SocialDownloader(social_source)
        else:
            downloader = None
        title = (existing_task or {}).get("title", "")
        thumbnail = (existing_task or {}).get("thumbnail", "")
        duration = (existing_task or {}).get("duration", 0)
        channel = (existing_task or {}).get("channel", "")
        channel_url = (existing_task or {}).get("channel_url", "")
        channel_avatar = (existing_task or {}).get("channel_avatar", "")
        tags = []
        transcript_text = ""
        transcript_segments = []
        audio_path = None
        video_path = None
        media_warning = ''
        visual_context = ''
        video_prepared = False
        video_deadline = 0

        def start_video_preparation(independent_download=False):
            nonlocal video_download_future, video_deadline, isolated_video_preparation, media_warning
            from processing_execution import CURRENT
            if video_download_future is not None or not CURRENT.get() or not ('screenshot' in formats or video_understanding):
                return
            # Some sources derive audio from the same video file. Start those
            # only after audio extraction; independent platforms use a separate
            # downloader to avoid racing mutable metadata/cookie state.
            try:
                if independent_download and isinstance(downloader, YoutubeDownloader):
                    media_downloader = downloader.fork_for_video()
                elif independent_download or downloader is None:
                    media_downloader = task_downloader(platform, read_platform_cookie(platform))
                else:
                    media_downloader = downloader
            except VideoDownloadError as error:
                media_warning = str(error)
                return
            isolated_video_preparation = isinstance(media_downloader, YtdlpDownloader)
            video_deadline = time.monotonic() + OPTIONAL_VIDEO_SECONDS
            media_title = title
            def check_media(*_):
                from processing_parallel import check_cancelled
                check_cancelled()
                if download_stop.is_set() or is_video_task_cancelled(task_id) or (attempt_id is not None and attempt_id != _video_attempts.get(task_id)):
                    raise VideoCancelledException('Cancelled during video preparation')
                if isolated_video_preparation and time.monotonic() >= video_deadline:
                    raise VideoDownloadError('Optional video preparation reached its time limit.')
            def prepare():
                check_media()
                path = media_downloader.download_video(url, task_id, video_quality=video_quality, progress_callback=check_media)
                check_media()
                context = ''
                if path and video_understanding:
                    from video_understanding import GRIDS_DIR, extract_frame_grids, analyze_grids
                    grid_source = f"{task_id}-{uuid.uuid4().hex}" if isolated_video_preparation else task_id
                    try:
                        grids = extract_frame_grids(str(path), grid_source, interval=video_interval,
                            grid_cols=grid_cols, grid_rows=grid_rows, check_cancel=check_media)
                        check_media()
                        if grids:
                            context = analyze_grids(grids, title=media_title, check_cancel=check_media, **llm_settings)
                    except Exception as error:
                        from summary_errors import is_cancellation
                        if is_cancellation(error):
                            raise
                        logger.warning('Optional visual analysis failed: %s', type(error).__name__)
                    finally:
                        if isolated_video_preparation:
                            for grid in GRIDS_DIR.glob(f"{grid_source}_grid_*.jpg"):
                                grid.unlink(missing_ok=True)
                check_media()
                return path, context
            import contextvars
            from resource_scheduler import NETWORK_EXECUTOR
            video_download_future = NETWORK_EXECUTOR.submit(contextvars.copy_context().run, prepare)

        def finish_video_preparation():
            nonlocal video_path, visual_context, video_prepared, media_warning
            if video_prepared or video_download_future is None:
                return
            try:
                wait_seconds = max(0, video_deadline - time.monotonic()) if isolated_video_preparation else OPTIONAL_VIDEO_SECONDS
                video_path, visual_context = video_download_future.result(timeout=wait_seconds)
            except (VideoDownloadError, SocialSourceError, FutureTimeout):
                download_stop.set()
                video_path = None
                media_warning = 'Notes are ready. Screenshot media is unavailable; use Repair screenshots to retry it.'
            video_prepared = True

        if has_saved_transcript:
            logger.info(f"Reusing saved transcript for {task_id} ({len(existing_transcript['text'])} chars), skipping download+transcribe")
            _update_task_status(db, task_id, "transcribing", 60, "Reusing saved transcript — skipping download and transcription", user_id)
            transcript_text = existing_transcript["text"]
            transcript_segments = existing_transcript.get("segments", [])
        else:
            # Full pipeline: metadata → download → transcribe

            # Phase 1: Parse / metadata (0-10%)
            _update_task_status(db, task_id, "parsing", 5, "Fetching video info...", user_id)

            if not platform:
                platform = detect_platform(url)
            if not platform:
                _update_task_status(db, task_id, "failed", 0, "Could not detect platform", user_id,
                                    error="Unsupported URL")
                return
            url = normalize_video_url(url, platform)
            is_local = platform == "local"

            cookies = read_platform_cookie(platform)

            if platform == "bilibili" and not cookies:
                _update_task_status(
                    db, task_id, "failed", 0,
                    "BiliBili requires login. Go to Settings → Platform Accounts → BiliBili to scan QR code.",
                    user_id,
                    error="BILIBILI_LOGIN_REQUIRED",
                )
                return

            if platform == "youtube" and not cookies and USE_SUPABASE:
                logger.warning(
                    f"[{task_id}] YouTube without cookies on cloud server — "
                    "may fail due to bot detection. Recommend uploading cookies."
                )

            downloader = downloader or task_downloader(platform, cookies)

            metadata = None
            try:
                from resource_scheduler import NETWORK_EXECUTOR
                metadata_future = NETWORK_EXECUTOR.submit(downloader.get_metadata, url)
                metadata = metadata_future.result(timeout=45)
            except FutureTimeout:
                metadata_future.cancel()
                logger.warning(f"[{task_id}] Metadata fetch timed out for {url}; continuing without metadata")
            published_at = ""
            if metadata:
                if is_local:
                    title = title or metadata.title
                else:
                    title = metadata.title or title
                thumbnail = metadata.thumbnail or thumbnail
                duration = metadata.duration or duration
                tags = metadata.tags or []
                channel = metadata.channel or channel
                channel_url = metadata.channel_url or channel_url
                channel_avatar = metadata.channel_avatar or channel_avatar
                published_at = metadata.published_at or ""

            task_updates: dict = {
                # Keep the collection URL as its admission identity on retries.
                "url": existing_task['url'] if bilibili_part else url,
                "title": title,
                "thumbnail": thumbnail,
                "duration": duration,
                "channel": channel,
                "channel_url": channel_url,
                "channel_avatar": channel_avatar,
            }
            if published_at:
                task_updates["published_at"] = published_at
            db.update_task(task_id, task_updates)
            _update_task_status(db, task_id, "parsing", 10, f"Found: {title}", user_id)

            if channel and channel_url:
                CHANNEL_FETCH_EXECUTOR.submit(
                    _discover_channel_videos,
                    channel_url, channel, channel_avatar,
                    platform, user_id, url,
                )

            if is_video_task_cancelled(task_id):
                _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
                _clear_cancelled(task_id)
                return

            if platform == 'bilibili':
                start_video_preparation(independent_download=True)

            # Phase 2: Check for subtitles first (avoids downloading audio entirely)
            _update_task_status(db, task_id, "downloading", 12, "Checking for existing subtitles on platform...", user_id)
            subtitles = downloader.get_subtitles(url, task_id)
            if platform == 'youtube':
                start_video_preparation(independent_download=True)

            if subtitles:
                _update_task_status(db, task_id, "transcribing", 24, "Found platform subtitles — skipping audio download", user_id)
                transcript_segments = subtitles
                transcript_text = " ".join(s["text"] for s in subtitles)
                logger.info(f"Using platform subtitles for {task_id}, skipping audio download")
            else:
                _update_task_status(db, task_id, "downloading", 14, "No subtitles found — downloading audio for transcription...", user_id)

                last_audio_update = [0.0]
                def audio_progress(pct: float, msg: str):
                    if is_video_task_cancelled(task_id):
                        raise VideoCancelledException("Cancelled during download")
                    now = time.monotonic()
                    if pct < 1 and now - last_audio_update[0] < 1:
                        return
                    last_audio_update[0] = now
                    job_pct = 14 + pct * 10
                    _update_task_status(db, task_id, "downloading", job_pct, msg, user_id)

                try:
                    audio_path = downloader.download_audio(url, task_id, quality, progress_callback=audio_progress)
                except VideoDownloadError as e:
                    if (e.error_code == 'FFMPEG_MISSING' and platform == 'twitter'
                            and social_source and social_source.is_article and not preserve_existing_note):
                        _save_original_source(db, task_id, user_id, social_source, embedded_media_unavailable=True)
                        return
                    _update_task_status(db, task_id, "failed", 0, str(e), user_id,
                                        error=e.error_code)
                    return
                if not audio_path:
                    _update_task_status(db, task_id, "failed", 0, "Audio download failed", user_id,
                                        error="Download failed")
                    return

                dl_info = getattr(downloader, 'get_last_download_info', lambda: None)()
                if dl_info:
                    if not title or title == "Untitled":
                        title = dl_info.title or title
                    if not thumbnail:
                        thumbnail = dl_info.thumbnail
                    if not duration and dl_info.duration:
                        duration = dl_info.duration
                    if not tags and dl_info.tags:
                        tags = dl_info.tags
                    if not channel and dl_info.channel:
                        channel = dl_info.channel
                    if not channel_url and dl_info.channel_url:
                        channel_url = dl_info.channel_url
                    if not channel_avatar and dl_info.channel_avatar:
                        channel_avatar = dl_info.channel_avatar
                    downloaded_updates = {
                        "title": title,
                        "thumbnail": thumbnail,
                        "duration": duration,
                        "channel": channel,
                        "channel_url": channel_url,
                        "channel_avatar": channel_avatar,
                    }
                    if dl_info.published_at and not published_at:
                        published_at = dl_info.published_at
                        downloaded_updates["published_at"] = published_at
                    db.update_task(task_id, downloaded_updates)

            if not subtitles:
                _update_task_status(db, task_id, "downloading", 24, "Audio download complete", user_id)

            if is_video_task_cancelled(task_id):
                _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
                _clear_cancelled(task_id)
                return

            start_video_preparation()

            # Phase 3: Transcribe (42-60%) — only if subtitles weren't found
            if not transcript_text:
                _update_task_status(db, task_id, "transcribing", 42, "Transcribing audio with Whisper...", user_id)

                from transcriber import get_transcriber
                transcriber = get_transcriber(model=preferences.get("whisper_model") or None, **({"preferences": preferences} if preferences.get("transcription_provider") == "custom" else {}))

                last_progress = [42]
                last_transcription_message = [""]

                def transcribe_progress(progress: float):
                    if is_video_task_cancelled(task_id):
                        raise VideoCancelledException("Cancelled during transcription")
                    job_progress = 42 + (progress * 18)
                    from reading_progress import transcription_message
                    detail = transcription_message(progress)
                    if job_progress - last_progress[0] >= 0.5 or detail != last_transcription_message[0]:
                        last_transcription_message[0] = detail
                        last_progress[0] = job_progress
                        _update_task_status(
                            db, task_id, "transcribing", job_progress,
                            detail, user_id,
                        )

                transcript = transcriber.transcribe(
                    audio_path, task_id,
                    progress_callback=transcribe_progress,
                )
                if not transcript:
                    if is_video_task_cancelled(task_id):
                        _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
                        _clear_cancelled(task_id)
                        return
                    transcribe_error = getattr(transcriber, "last_error", "") or "Transcription failed"
                    _update_task_status(db, task_id, "failed", 0, transcribe_error, user_id,
                                        error=transcribe_error)
                    return
                transcript_text = transcript.text
                transcript_segments = [
                    {"start": s.start, "end": s.end, "text": s.text}
                    for s in transcript.segments
                ]

            # Save transcript
            if social_source and not duration:
                duration=max((float(segment.get('end') or 0) for segment in transcript_segments),default=0)
                db.update_task(task_id,{'duration':duration})
            db.update_task(task_id, {
                "transcript_json": json.dumps({
                    "text": transcript_text,
                    "segments": transcript_segments,
                    "duration": duration,
                    **({'bilibili_part':bilibili_part} if bilibili_part else {}),
                }, ensure_ascii=False),
            })
            _update_task_status(db, task_id, "transcribing", 60, "Transcription complete — preparing to generate notes...", user_id)

        # Download video whenever screenshots or video understanding are requested.
        # This must also run for retry/re-process paths that reuse an existing transcript.
        start_video_preparation()
        needs_video = "screenshot" in formats or video_understanding
        if needs_video and not video_path and video_download_future is None:
            _update_task_status(db, task_id, "downloading", 26, "Downloading video for screenshots...", user_id)

            last_video_update = [0.0]
            def video_progress(pct: float, msg: str):
                if download_stop.is_set() or is_video_task_cancelled(task_id):
                    raise VideoCancelledException("Cancelled during video download")
                if video_download_future is not None:
                    return
                # Accept either normalized 0..1 progress or legacy 0..100 values.
                pct = pct / 100.0 if pct > 1 else pct
                pct = max(0.0, min(pct, 1.0))
                now = time.monotonic()
                if pct < 1 and now - last_video_update[0] < 1:
                    return
                last_video_update[0] = now
                job_pct = 26 + pct * 14
                _update_task_status(db, task_id, "downloading", job_pct, msg, user_id)

            try:
                if not platform:
                    platform = detect_platform(url)
                if platform and downloader is None:
                    cookies = read_platform_cookie(platform)
                    downloader = task_downloader(platform, cookies)
                if downloader:
                    video_path = downloader.download_video(url,task_id,video_quality=video_quality,progress_callback=video_progress)
            except (VideoDownloadError, SocialSourceError) as e:
                logger.warning(f"Optional video download failed, continuing with transcript: {e}")
                media_warning = 'Screenshots could not be downloaded. Check the original media link or platform connection and retry screenshots.'
                video_path = None

        if video_download_future is not None and (video_understanding or video_download_future.done()):
            if video_understanding:
                _update_task_status(db, task_id, 'transcribing', 62, 'Waiting for video analysis…', user_id)
            finish_video_preparation()

        # Thumbnail fallback: extract first frame if no thumbnail was fetched
        if not thumbnail:
            source = video_path or audio_path
            if source:
                thumb_url = extract_first_frame_thumbnail(str(source), task_id)
                if thumb_url:
                    thumbnail = thumb_url
                    db.update_task(task_id, {"thumbnail": thumbnail})
                    logger.info(f"[{task_id}] Thumbnail fallback from local file succeeded")
        # Phase 3b: Video understanding (60-70%)
        if video_understanding and video_path and not video_prepared:
            _update_task_status(db, task_id, "transcribing", 62, "Analyzing video frames...", user_id)
            try:
                from video_understanding import extract_frame_grids, analyze_grids
                grids = extract_frame_grids(
                    str(video_path), task_id,
                    interval=video_interval,
                    grid_cols=grid_cols,
                    grid_rows=grid_rows,
                )
                if grids:
                    _update_task_status(db, task_id, "transcribing", 68, "Running vision analysis...", user_id)
                    visual_context = analyze_grids(
                        grids, title=title, **llm_settings,
                    )
            except Exception as e:
                logger.warning(f"Video understanding failed: {e}")

        if is_video_task_cancelled(task_id):
            _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
            _clear_cancelled(task_id)
            return

        # Incomplete segment metadata must not replace a complete raw source.
        if ("screenshot" in formats or "link" in formats) and transcript_segments:
            from source_coverage import video_source_text
            transcript_text = video_source_text(transcript_text, transcript_segments)

        generation_mode = preferences.get('summary_generation_mode', 'single')
        message = ('Starting full-transcript generation...' if generation_mode == 'single'
                   else 'Starting segmented generation with whole-draft verification...')
        _update_task_status(db, task_id, "summarizing", 72, message, user_id)
        note_summarizer = get_note_summarizer(**llm_settings, generation_mode=generation_mode)

        from reading_progress import SummaryProgress
        import time as _time
        def check_summary_cancelled():
            if is_video_task_cancelled(task_id):
                raise VideoCancelledException("Cancelled during summarization")
        summary_progress = SummaryProgress(
            lambda value, message: _update_task_status(db, task_id, "summarizing", value, message, user_id),
            72, 94, check_summary_cancelled)
        _last_stream_broadcast = [0.0]
        _stream_interval = 2.0 if USE_SUPABASE else 0.6

        def summarize_progress(chars, partial_text="", chunk_num=0, total_chunks=0):
            check_summary_cancelled()
            summary_progress.stream(chars)
            now = _time.monotonic()
            if partial_text and not preserve_existing_note and now - _last_stream_broadcast[0] >= _stream_interval:
                _last_stream_broadcast[0] = now
                _update_task_status(db, task_id, "summarizing", summary_progress.value,
                                    summary_progress.message, user_id, markdown=partial_text)

        markdown = note_summarizer.generate_note(
            title=title,
            transcript_text=transcript_text,
            style=style,
            formats=formats,
            visual_context=visual_context,
            tags=tags,
            extras=extras,
            progress_callback=summarize_progress,
            stage_callback=summary_progress.stage,
            duration=duration,
        )
        if is_video_task_cancelled(task_id):
            raise VideoCancelledException("Cancelled during summarization")

        if not markdown:
            _update_task_status(db, task_id, "failed", 0, "Note generation failed", user_id,
                                error="LLM failed")
            return

        if video_download_future is not None and not video_prepared:
            _update_task_status(db, task_id, "saving", 94, "Notes generated — waiting for screenshot media...", user_id)
            finish_video_preparation()
            if video_path and not thumbnail:
                thumbnail = extract_first_frame_thumbnail(str(video_path),task_id)
                if thumbnail: db.update_task(task_id,{'thumbnail':thumbnail})

        # Phase 5: Post-processing (94-100%)
        _update_task_status(db, task_id, "saving", 94, "Notes generated — adding links and screenshots...", user_id)

        # Replace *Content-[mm:ss] markers with clickable links to original video
        if "link" in formats:
            markdown = replace_content_markers(markdown, url, platform)

        # Extract and capture screenshots if needed
        if "screenshot" in formats:
            if video_path:
                timestamps = extract_timestamps_from_markdown(markdown)
                if timestamps:
                    _update_task_status(db, task_id, "saving", 96,
                                        f"Extracting {len(timestamps)} screenshots...", user_id)
                    captured = extract_screenshots_batch(str(video_path), timestamps, task_id)
                    if sum(bool(filename) for _, filename in captured) < len(set(timestamps)):
                        media_warning = 'Some screenshots could not be extracted or uploaded. Retry screenshots to complete this note.'
                    markdown = replace_screenshot_markers(markdown, task_id, keep_missing=True)
            else:
                media_warning = media_warning or 'Screenshots are unavailable. Check the original media link or platform connection, then use Repair screenshots.'
                # Preserve deterministic image references so a screenshot-only
                # retry can fill them later without changing the saved note.
                markdown = replace_screenshot_markers(markdown, task_id, keep_missing=True)

        if social_source:
            # Quoting keeps generated-note cleanup and marker replacement from
            # interpreting the original author's headings or media markers.
            original='\n'.join('> '+line for line in social_source.markdown().splitlines())
            markdown += '\n\n---\n\n## Original post / article\n\n' + original

        if _attempt_superseded(task_id) or is_video_task_cancelled(task_id):
            raise VideoCancelledException('Processing superseded or cancelled')
        from processing_execution import assert_lease
        assert_lease()
        try:
            db.complete_task(task_id, markdown, style, llm_model, user_id, media_warning)
        except Exception as save_error:
            raise RuntimeError('The final save could not be confirmed. A recovery copy was retained. Use Recover pending save before regenerating.') from save_error
        _invalidate_list_cache(user_id)
        _broadcast_from_thread(task_id, db.get_task(task_id, user_id), user_id)
        logger.info(f"Video note completed: {task_id} ({title})")

    except VideoCancelledException:
        _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
        _clear_cancelled(task_id)
        db.flush_task(task_id)
        logger.info(f"Video task cancelled: {task_id}")
    except VideoDownloadError as e:
        _update_task_status(db, task_id, "failed", 0, str(e), user_id, error=e.error_code)
        db.flush_task(task_id)
    except Exception as e:
        import traceback
        traceback.print_exc()
        try:
            if is_video_task_cancelled(task_id):
                _update_task_status(db, task_id, "cancelled", 0, "Cancelled", user_id)
                _clear_cancelled(task_id)
            else:
                _update_task_status(db, task_id, "failed", 0, f"Error: {str(e)}", user_id,
                                    error=str(e))
            db.flush_task(task_id)
        except Exception:
            logger.error(f"[Video {task_id}] Failed during error handling: {e}")
    finally:
        download_stop.set()
        if video_download_future is not None:
            video_download_future.cancel()
            if not isolated_video_preparation:
                # These adapters can share temporary source files with transcription.
                try:
                    video_download_future.result()
                except BaseException:
                    pass
        if platform == 'web' and downloader is not None:
            cleanup = getattr(downloader, 'cleanup', None)
            if cleanup:
                def clean_media(_=None):
                    try: cleanup()
                    except OSError: logger.warning('Temporary public media cleanup will be retried later')
                if video_download_future is not None and not video_download_future.done():
                    video_download_future.add_done_callback(clean_media)
                else:
                    clean_media()


async def process_video_note_async(task_id: str, **kwargs):
    loop = asyncio.get_event_loop()
    lock = _video_locks.setdefault(task_id, asyncio.Lock())
    try:
        async with lock:
            attempt = kwargs.get("attempt_id")
            if attempt is not None and attempt != _video_attempts.get(task_id):
                return
            await loop.run_in_executor(
                VIDEO_EXECUTOR,
                lambda: process_video_note_sync(task_id, **kwargs),
            )
    except Exception as e:
        logger.error(f"[Video {task_id}] Unhandled error: {e}")


async def enqueue_video_note(task_id: str, **kwargs):
    """End the submission request after admission, not after media processing.

    Keep strong references until completion. The existing bounded executor,
    per-task lock and attempt checks still control actual processing.
    """
    from execution_store import enabled, get_store
    if enabled():
        store = get_store()
        owner = kwargs.get('user_id')
        previous = await asyncio.to_thread(store.latest, owner, 'video', task_id)
        source = ('coverage:'+task_id+':'+kwargs['coverage_review']) if kwargs.get('coverage_review') else (
            previous['source_id'] if previous and previous['state'] != 'completed' and not previous.get('payload',{}).get('coverage_review') else 'video:' + task_id + ':' + str(uuid.uuid4()))
        await asyncio.to_thread(store.enqueue, owner, 'video', task_id, source, kwargs)
        return
    worker = asyncio.create_task(process_video_note_async(task_id, **kwargs), name='video:' + task_id)
    _video_workers.add(worker)
    worker.add_done_callback(_video_workers.discard)


def _owned_collection(task_id, user):
    from video_task_db import get_video_task_db
    if USE_SUPABASE and not user:
        raise HTTPException(401, 'Authentication required')
    db = get_video_task_db()
    task = db.get_task(task_id, user.id if user else None, include_transcript=False)
    if not task or task.get('platform') != 'bilibili':
        raise HTTPException(404, 'Bilibili task not found')
    parts = (task.get('source_metadata') or {}).get('bilibili_parts')
    if not parts:
        from bilibili_parts import public_collection_metadata
        from video_downloader import VideoDownloadError
        import requests
        try:
            current = ((task.get('source_metadata') or {}).get('bilibili_part') or {})
            discovered = public_collection_metadata(current.get('url') or task.get('url') or '')
        except (ValueError, requests.RequestException, VideoDownloadError) as error:
            raise HTTPException(503, 'The source part list is temporarily unavailable. Retry later; your saved episodes are unchanged.') from error
        # Enrich this response only. Reading a legacy directory must never
        # backfill, regenerate or invalidate saved notes and transcripts.
        task = {**task, 'source_metadata': {**(task.get('source_metadata') or {}), **discovered}}
        parts = discovered['bilibili_parts']
    return db, task, parts


@router.get('/collections/{task_id}/parts')
def collection_parts(task_id: str, user: Optional[User] = Depends(get_current_user)):
    db, task, parts = _owned_collection(task_id, user)
    urls = [part['url'] for part in parts]
    base = urls[0].split('?')[0]
    rows = {row['url']:row for row in db.part_statuses([*urls, base], task.get('user_id'))}
    result = []
    current_page = ((task.get('source_metadata') or {}).get('bilibili_part') or {}).get('page')
    for part in parts:
        # The viewed task may retain an original short or tracking URL. Its
        # resolved part identity is authoritative, independent of URL spelling.
        row = task if part['page'] == current_page else (rows.get(part['url']) or (rows.get(base) if part['page'] == 1 else None))
        result.append({**part, 'task_id':row['id'] if row else None,
                       'status':row['status'] if row else 'not_started',
                       'progress':row.get('progress',0) if row else 0,
                       'error':str(row.get('error') or '')[:600] if row else ''})
    return {'parts':result}


@router.post('/collections/{task_id}/parts/{page}/process')
async def process_collection_part(task_id: str, page: int, user: Optional[User] = Depends(get_current_user)):
    """Admit one selected part and acknowledge its queue write before returning."""
    from bilibili_parts import ensure_part_task
    from execution_store import enabled, get_store
    db, parent, parts = await asyncio.to_thread(_owned_collection, task_id, user)
    part = next((part for part in parts if part['page'] == page), None)
    if not part:
        raise HTTPException(404, 'Part not found in this collection')
    owner = parent.get('user_id')
    options = {key:parent.get(key, default) for key,default in {
        'style':'detailed','formats':['summary'],'quality':'medium','video_quality':'720',
        'model':'','extras':'','video_understanding':False,'video_interval':4,'grid_cols':3,'grid_rows':3}.items()}
    child = await asyncio.to_thread(ensure_part_task, db, parent, part, options)
    child_id = child['id']
    if child.get('status') == 'success':
        return {'task_id':child_id, 'skipped':True}
    if enabled():
        latest = await asyncio.to_thread(get_store().latest, owner, 'video', child_id)
        if latest and latest['state'] in ('queued','running') and not latest.get('cancel_requested'):
            return {'task_id':child_id, 'skipped':True}
    elif any(worker.get_name() == 'video:' + child_id and not worker.done() for worker in _video_workers):
        return {'task_id':child_id, 'skipped':True}
    updates = {**options, 'status':'pending', 'progress':0, 'error':'', 'message':'Queued for processing…'}
    await asyncio.to_thread(db.update_task, child_id, updates)
    await asyncio.to_thread(db.flush_task, child_id, strict=True)
    payload = {key:value for key,value in options.items() if key != 'model'}
    payload.update(url=part['url'], platform='bilibili', user_id=owner, llm_model=options['model'],
                   attempt_id=_new_video_attempt(child_id))
    try:
        await enqueue_video_note(child_id, **payload)
    except Exception as error:
        raise HTTPException(503, 'Queue confirmation was not received. Refresh part statuses before retrying.') from error
    _invalidate_list_cache(owner)
    return {'task_id':child_id, 'skipped':False}


@router.post("/generate")
def generate_note(
    background_tasks: BackgroundTasks,
    url: str = Form(""),
    title: str = Form(""),
    platform: str = Form(""),
    style: str = Form("detailed"),
    formats: str = Form("[]"),
    quality: str = Form("medium"),
    video_quality: str = Form("720"),
    llm_model: str = Form(""),
    extras: str = Form(""),
    video_understanding: bool = Form(False),
    video_interval: int = Form(4),
    grid_cols: int = Form(3),
    grid_rows: int = Form(3),
    user: Optional[User] = Depends(get_current_user),
):
    """Start video note generation."""
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    user_id = user.id if user else None

    if not user_id and USE_SUPABASE:
        raise HTTPException(status_code=401, detail="Authentication required. Please log in and try again.")

    try:
        fmt_list = json.loads(formats) if isinstance(formats, str) else formats
    except (json.JSONDecodeError, TypeError):
        fmt_list = []

    from video_task_db import get_video_task_db
    from video_downloader import normalize_video_url, detect_platform
    db = get_video_task_db()
    platform = detect_platform(url) or platform
    try:
        url = normalize_video_url(url, platform)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    platform = detect_platform(url) or platform
    is_local = platform == "local"

    _invalidate_list_cache(user_id)

    from bilibili_parts import find_task
    existing = find_task(db, url, user_id) if platform == 'bilibili' else db.get_task_by_url(url, user_id)
    if is_local and USE_SUPABASE:
        from api.local_media import get_local_video_dir
        candidate = Path(url).resolve()
        owned_root = get_local_video_dir(user_id).resolve()
        legacy_owned = existing and candidate.is_relative_to(UPLOAD_DIR.resolve())
        if not candidate.is_file() or not (candidate.is_relative_to(owned_root) or legacy_owned):
            raise HTTPException(status_code=403, detail="Upload this video from your own account before processing it")
    if existing:
        task_id = existing["id"]
        db.update_task(task_id, {
            "title": title or (_local_video_title(url) if is_local and not existing.get("title") else existing.get("title", "")),
            "platform": platform or existing.get('platform',''),
            "style": style,
            "formats": fmt_list,
            "quality": quality,
            "video_quality": video_quality,
            "model": llm_model,
            "extras": extras,
            "status": "pending",
            "progress": 0,
            "message": "Queued for processing...",
            "error": "",
        })
    else:
        try:
            task_id = db.create_task({
                "url": url,
                "platform": platform,
                "title": title or (_local_video_title(url) if is_local else ""),
                "style": style,
                "formats": fmt_list,
                "quality": quality,
                "video_quality": video_quality,
                "model": llm_model,
                "extras": extras,
                "video_understanding": video_understanding,
                "video_interval": video_interval,
                "grid_cols": grid_cols,
                "grid_rows": grid_rows,
                "user_id": user_id,
                "channel": LOCAL_VIDEO_CHANNEL if is_local else "",
            })
            db.update_task(task_id, {
                "status": "pending",
                "progress": 0,
                "message": "Queued for processing...",
                "error": "",
            })
        except Exception as e:
            logger.error(f"[generate] create_task failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Failed to create task: {type(e).__name__}: {e}")

    background_tasks.add_task(
        enqueue_video_note,
        task_id,
        attempt_id=_new_video_attempt(task_id),
        url=url,
        platform=platform,
        style=style,
        formats=fmt_list,
        quality=quality,
        llm_model=llm_model,
        extras=extras,
        video_understanding=video_understanding,
        video_interval=video_interval,
        grid_cols=grid_cols,
        grid_rows=grid_rows,
        user_id=user_id,
        video_quality=video_quality,
    )

    return {"task_id": task_id, "message": "Processing started"}


@router.get("/submission")
def video_submission(url: str = Query(..., max_length=2048), platform: str = Query('', max_length=32),
                     user: Optional[User] = Depends(get_current_user)):
    """Reconcile a lost acknowledgement without re-submitting processing work."""
    from video_task_db import get_video_task_db
    from video_downloader import normalize_video_url, detect_platform
    if USE_SUPABASE and not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    from bilibili_parts import find_task
    platform = detect_platform(url) or platform
    normalized = normalize_video_url(url, platform)
    task = find_task(get_video_task_db(), normalized, user.id if user else None) if platform == 'bilibili' else get_video_task_db().get_task_by_url(normalized, user.id if user else None)
    if not task or task.get('status') == 'discovered':
        return {"task_id": None}
    return {"task_id": task['id'], "status": task.get('status')}


@router.post("/generate-json")
def generate_note_json(
    data: dict,
    background_tasks: BackgroundTasks,
    user: Optional[User] = Depends(get_current_user),
):
    """Start video note generation (JSON body)."""
    url = data.get("url", "")
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    user_id = user.id if user else None

    if not user_id and USE_SUPABASE:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please log in and try again."
        )

    from video_task_db import get_video_task_db
    from video_downloader import normalize_video_url, detect_platform
    db = get_video_task_db()
    platform = data.get("platform", "")
    platform = detect_platform(url) or platform
    try:
        url = normalize_video_url(url, platform)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    platform = detect_platform(url) or platform
    is_local = platform == "local"

    _invalidate_list_cache(user_id)

    from bilibili_parts import find_task
    existing = find_task(db, url, user_id) if platform == 'bilibili' else db.get_task_by_url(url, user_id)
    if existing and data.get("skip_existing") and existing.get("status") != "discovered":
        return {"task_id":existing["id"], "skipped":True}
    if is_local and USE_SUPABASE:
        from api.local_media import get_local_video_dir
        candidate = Path(url).resolve()
        owned_root = get_local_video_dir(user_id).resolve()
        legacy_owned = existing and candidate.is_relative_to(UPLOAD_DIR.resolve())
        if not candidate.is_file() or not (candidate.is_relative_to(owned_root) or legacy_owned):
            raise HTTPException(status_code=403, detail="Upload this video from your own account before processing it")
    if existing:
        task_id = existing["id"]
        db.update_task(task_id, {
            "title": data.get("title", "") or (_local_video_title(url) if is_local and not existing.get("title") else existing.get("title", "")),
            "platform": platform or existing.get('platform',''),
            "style": data.get("style", "detailed"),
            "formats": data.get("formats", []),
            "quality": data.get("quality", "medium"),
            "video_quality": data.get("video_quality", "720"),
            "model": data.get("llm_model", ""),
            "extras": data.get("extras", ""),
            "status": "pending",
            "progress": 0,
            "message": "Queued for processing...",
            "error": "",
        })
    else:
        task_payload = {
            "url": url,
            "platform": platform,
            "title": data.get("title", "") or (_local_video_title(url) if is_local else ""),
            "style": data.get("style", "detailed"),
            "formats": data.get("formats", []),
            "quality": data.get("quality", "medium"),
            "video_quality": data.get("video_quality", "720"),
            "model": data.get("llm_model", ""),
            "extras": data.get("extras", ""),
            "video_understanding": data.get("video_understanding", False),
            "video_interval": data.get("video_interval", 4),
            "grid_cols": data.get("grid_cols", 3),
            "grid_rows": data.get("grid_rows", 3),
            "user_id": user_id,
            "channel": LOCAL_VIDEO_CHANNEL if is_local else "",
        }
        try:
            task_id = db.create_task(task_payload)
            db.update_task(task_id, {
                "status": "pending",
                "progress": 0,
                "message": "Queued for processing...",
                "error": "",
            })
        except Exception as e:
            logger.error(f"[generate-json] create_task failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Failed to create task: {type(e).__name__}: {e}")

    background_tasks.add_task(
        enqueue_video_note,
        task_id,
        attempt_id=_new_video_attempt(task_id),
        url=url,
        platform=platform,
        style=data.get("style", "detailed"),
        formats=data.get("formats", []),
        quality=data.get("quality", "medium"),
        llm_model=data.get("llm_model", ""),
        extras=data.get("extras", ""),
        video_understanding=data.get("video_understanding", False),
        video_interval=data.get("video_interval", 4),
        grid_cols=data.get("grid_cols", 3),
        grid_rows=data.get("grid_rows", 3),
        user_id=user_id,
        video_quality=data.get("video_quality", "720"),
    )

    return {"task_id": task_id, "message": "Processing started"}


@router.get('/progress')
def video_progress(known: str = Query('', max_length=5000), user: Optional[User] = Depends(get_current_user)):
    from video_task_db import get_video_task_db
    import re
    ids = [value for value in known.split(',') if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value)][:100]
    tasks = get_video_task_db().list_progress_tasks(user.id if user else None, ids)
    return {'tasks': sign_media_urls([{**task,'started_at':task_started_at('video',task['id'])} for task in tasks])}


@router.get("/tasks")
def list_tasks(user: Optional[User] = Depends(get_current_user)):
    """List all video note tasks (cached for 5s to avoid excessive Supabase calls)."""
    from video_task_db import get_video_task_db
    user_id = user.id if user else None
    cache_key = user_id or "__local__"
    now = time.monotonic()
    entry = _list_cache.get(cache_key)
    if entry and now - entry["t"] < _LIST_TTL and not _has_active_video_tasks(entry["data"].get("tasks", [])):
        return entry["data"]
    db = get_video_task_db()
    tasks = db.list_tasks(user_id)
    result = {"tasks": sign_media_urls(tasks)}
    if not _has_active_video_tasks(tasks):
        _list_cache[cache_key] = {"t": now, "data": result}
    else:
        _list_cache.pop(cache_key, None)
    return result


@router.get("/channels")
def list_channels(user: Optional[User] = Depends(get_current_user)):
    """List all channels with aggregated stats (count, done, thumbnail). No task payload."""
    from video_task_db import get_video_task_db
    user_id = user.id if user else None
    cache_key = f"{user_id or '__local__'}:channels"
    now = time.monotonic()
    entry = _list_cache.get(cache_key)
    if entry and now - entry["t"] < _LIST_TTL:
        return entry["data"]
    db = get_video_task_db()
    try:
        channels = db.list_channels_with_stats(user_id)
    except Exception:
        logger.warning('Video channel read failed', exc_info=True)
        raise HTTPException(status_code=503, detail="Video channels are temporarily unavailable. Your saved videos are unchanged. Please retry.")
    result = {"channels": [sign_media_urls(ch, Path(ch.get("thumbnail") or "").stem.split("_")[0]) for ch in channels]}
    _list_cache[cache_key] = {"t": now, "data": result}
    return result


@router.get("/tasks/by-channel")
def list_tasks_by_channel(
    channel: str = Query(..., max_length=300), platform: str = Query(..., max_length=32),
    limit: int = Query(40, ge=1, le=60), cursor: str = Query('', max_length=512),
    q: str = Query('', max_length=200), status: str = Query('', max_length=32),
    sort: str = Query('newest', pattern='^(newest|oldest)$'),
    user: Optional[User] = Depends(get_current_user),
):
    from video_task_db import get_video_task_db
    from api.channel_paging import page
    try:
        result = page(get_video_task_db()._backend, channel, platform, user.id if user else None, limit, cursor, q, status, sort)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    result['tasks'] = sign_media_urls(result['tasks'])
    return result


@router.get("/recent")
def list_recent_tasks(
    limit: int = Query(6, ge=1, le=20),
    user: Optional[User] = Depends(get_current_user),
):
    """List recent successful video notes for the dashboard."""
    from video_task_db import get_video_task_db
    user_id = user.id if user else None
    cache_key = f"{user_id or '__local__'}:recent:{limit}"
    now = time.monotonic()
    entry = _list_cache.get(cache_key)
    if entry and now - entry["t"] < _LIST_TTL:
        return entry["data"]

    db = get_video_task_db()
    tasks = db.list_recent_success_tasks(user_id, limit)
    result = {"tasks": sign_media_urls(tasks)}
    _list_cache[cache_key] = {"t": now, "data": result}
    return result


@router.get("/tasks/{task_id}")
def get_task(task_id: str, view: str = Query("full", pattern="^(full|note)$"), user: Optional[User] = Depends(get_current_user)):
    """Get a video note task with versions."""
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    task = db.get_task(task_id, user_id, include_transcript=view == "full")
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    task["versions"] = db.get_versions(task_id, include_content=view == "full")
    if task.get('style') == 'original' and task.get('platform') in ('twitter', 'substack', 'web'):
        from article_markdown import repair_article_markdown
        task['versions'] = [{**v, 'content': repair_article_markdown(v['content'])} if v.get('content') and v.get('style') == 'original' else v for v in task['versions']]
    from api.media import sign_media_urls
    return sign_media_urls(task, task_id)


@router.get("/tasks/{task_id}/transcript")
def get_task_transcript(task_id: str, user: User = Depends(get_current_user)):
    from video_task_db import get_video_task_db
    task = get_video_task_db().get_task(task_id, user.id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"transcript": task.get("transcript")}


@router.get("/tasks/{task_id}/versions/{version_id}")
def get_task_version(task_id: str, version_id: str, user: User = Depends(get_current_user)):
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    task = db.get_task(task_id, user.id, include_transcript=False)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    version = db.get_version(task_id, version_id)
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    if task.get('platform') in ('twitter', 'substack', 'web') and version.get('style') == 'original':
        from article_markdown import repair_article_markdown
        version = {**version, 'content': repair_article_markdown(version.get('content') or '')}
        if task.get('platform') == 'web':
            from article_markdown import repair_web_attribution
            from api.article_images import sign_article_markdown
            version['content'] = sign_article_markdown(repair_web_attribution(version['content'], task.get('url') or ''))
    return sign_media_urls(version, task_id)


@router.delete("/tasks/{task_id}/summary")
def delete_task_summary(task_id: str, user: Optional[User] = Depends(get_current_user)):
    """Delete generated notes/versions, retaining source, transcript and list entry."""
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    outcome = db.delete_summary(task_id, user_id)
    if outcome == 'busy':
        raise HTTPException(status_code=409, detail="Wait for processing to finish or cancel it before deleting the summary.")
    if outcome == 'not_found': raise HTTPException(status_code=404, detail="Task not found")
    if outcome != 'applied': raise HTTPException(status_code=503, detail="Could not confirm summary deletion")
    _invalidate_list_cache(user_id)
    return {"message": "Summary deleted"}


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str, user: Optional[User] = Depends(get_current_user)):
    """Delete a video note task and cancel any in-progress processing."""
    from screenshot_extractor import delete_task_assets
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    if not db.get_task(task_id, user_id):
        raise HTTPException(status_code=404, detail="Task not found")
    from execution_store import enabled, get_store
    if enabled(): get_store().cancel(user_id, 'video', task_id, deleted=True)
    with _cancel_lock:
        _cancelled_tasks.add(task_id)

    deleted = db.delete_task(task_id, user_id)
    if not deleted:
        _clear_cancelled(task_id)
        raise HTTPException(status_code=404, detail="Task not found")
    delete_task_assets(task_id)
    _invalidate_list_cache(user_id)
    return {"message": "Task deleted"}


@router.delete("/channels/{channel_name}")
def delete_channel(channel_name: str, user: Optional[User] = Depends(get_current_user)):
    """Delete all video tasks for a channel."""
    from screenshot_extractor import delete_task_assets
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    if channel_name == "__unknown__":
        tasks = [task for task in db.list_tasks(user_id, limit=10000) if not task.get("channel")]
    else:
        tasks = [task for task in db.list_tasks(user_id, limit=10000) if task.get("channel") == channel_name]
    from execution_store import enabled, get_store
    if enabled():
        for task in tasks: get_store().cancel(user_id,'video',task['id'],deleted=True)
    count = db.delete_channel(channel_name, user_id)
    if count == 0:
        raise HTTPException(status_code=404, detail="Channel not found or no tasks to delete")
    with _cancel_lock:
        _cancelled_tasks.update(task["id"] for task in tasks if task.get("id"))
    for task in tasks:
        task_id = task.get("id")
        if task_id:
            delete_task_assets(task_id)
    _invalidate_list_cache(user_id)
    return {"message": f"Deleted {count} video(s) from channel '{channel_name}'", "deleted": count}


@router.post("/tasks/{task_id}/dismiss")
async def dismiss_task_notification(task_id: str, user: Optional[User] = Depends(get_current_user)):
    from video_task_db import get_video_task_db
    user_id = user.id if user else None
    try:
        task = await asyncio.to_thread(get_video_task_db().dismiss_task, task_id, user_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=503, detail="Could not save dismissal. Please retry.")
    await broadcast_video_job(task_id, task, user_id)
    from api.progress_payload import video_progress_payload
    return video_progress_payload(task)


@router.post("/tasks/{task_id}/review-coverage")
async def retry_coverage_review(task_id: str, user: Optional[User] = Depends(get_current_user)):
    """Queue only the coverage check; preserve the saved note and media."""
    from video_task_db import get_video_task_db
    from saved_note_review import needs_review, snapshot_key, saved_transcript
    from execution_store import enabled, get_store
    db = get_video_task_db()
    owner = user.id if user else None
    task = await asyncio.to_thread(db.get_task,task_id,owner)
    if not task: raise HTTPException(404,'Task not found')
    if task['status'] not in ('success','failed','cancelled'):
        raise HTTPException(409,'This task is already running. Follow its progress before retrying.')
    if enabled():
        active = await asyncio.to_thread(get_store().latest,owner,'video',task_id)
        if active and active['state'] in ('queued','running'):
            raise HTTPException(409,'A task is already queued or running for this note.')
    if not needs_review(task.get('markdown')) or not saved_transcript(task):
        raise HTTPException(400,'This note needs an unfinished coverage review and a saved transcript.')
    await asyncio.to_thread(db.update_task,task_id,{'status':'pending','progress':0,
        'message':'Coverage review queued · saved note preserved','error':''})
    try:
        await enqueue_video_note(task_id,attempt_id=_new_video_attempt(task_id),
            url=task['url'],platform=task['platform'],style=task.get('style') or 'detailed',
            formats=task.get('formats') or [],quality=task.get('quality') or 'medium',
            llm_model=task.get('model') or '',extras='',video_understanding=False,
            video_interval=4,grid_cols=3,grid_rows=3,user_id=owner,
            coverage_review=snapshot_key(task),coverage_media_warning=task.get('error','') if task['status']=='success' else '')
    except Exception as error:
        # Admission may have succeeded despite a lost response. Do not overwrite
        # a running worker's state or encourage a duplicate full regeneration.
        try:
            latest = await asyncio.to_thread(get_store().latest,owner,'video',task_id) if enabled() else None
            if not latest or latest['state'] not in ('queued','running'):
                await asyncio.to_thread(db.update_task,task_id,{'status':'failed','progress':0,
                    'message':'Coverage review could not be queued. Retry coverage review; the saved note is unchanged.',
                    'error':'Coverage review could not be queued.'})
        except Exception:
            pass
        raise HTTPException(503,'Queue confirmation was not received. Refresh task status before retrying.') from error
    _invalidate_list_cache(owner)
    return {'task_id':task_id,'message':'Coverage review queued'}


@router.post("/tasks/{task_id}/retry")
async def retry_task(
    task_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    user: Optional[User] = Depends(get_current_user),
):
    """Retry a video note task.

    If the client sends processing defaults in the JSON body, prefer those
    values so retry/re-process uses the user's current Settings selections.
    """
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    task = await asyncio.to_thread(db.get_task, task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    retryable = ("failed", "cancelled", "cancelling", "success", "downloading", "parsing", "transcribing", "summarizing", "saving", "pending", "discovered")
    if task["status"] not in retryable:
        raise HTTPException(status_code=400, detail=f"Cannot retry task in '{task['status']}' status")

    from execution_store import enabled
    if enabled() and task['status'] in ('downloading','parsing','transcribing','summarizing','saving','pending','cancelling'):
        raise HTTPException(status_code=409, detail='This task is still running or stopping. Wait for it to finish before retrying.')
    overrides: dict = {}
    try:
        body = await request.json()
        if isinstance(body, dict):
            overrides = body
    except Exception:
        pass

    style = overrides.get("style", task.get("style") or "detailed")
    formats = overrides.get("formats", task.get("formats") or ["toc", "summary", "screenshot"])
    quality = overrides.get("quality", task.get("quality") or "medium")
    video_quality = overrides.get("video_quality", task.get("video_quality") or "720")
    llm_model = overrides.get("llm_model", task.get("model") or "")

    if isinstance(formats, str):
        try:
            formats = json.loads(formats)
        except (json.JSONDecodeError, TypeError):
            formats = ["toc", "summary", "screenshot"]
    if not formats:
        formats = overrides.get("formats", ["toc", "summary", "screenshot"])

    await asyncio.to_thread(db.update_task, task_id, {
        "status": "pending", "progress": 0,
        "message": "Starting..." if task["status"] == "discovered" else "Retrying...",
        "error": "",
        "style": style,
        "formats": formats,
        "quality": quality,
        "video_quality": video_quality,
        "model": llm_model,
    })

    background_tasks.add_task(
        enqueue_video_note,
        task_id,
        attempt_id=_new_video_attempt(task_id),
        url=task["url"],
        platform=task["platform"],
        style=style,
        formats=formats,
        quality=quality,
        llm_model=llm_model,
        extras=task.get("extras", ""),
        video_understanding=task.get("video_understanding", False),
        video_interval=task.get("video_interval", 4),
        grid_cols=task.get("grid_cols", 3),
        grid_rows=task.get("grid_rows", 3),
        user_id=user_id,
        video_quality=video_quality,
    )

    _invalidate_list_cache(user_id)
    return {"message": "Retry started", "task_id": task_id}


@router.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: str,
    user: Optional[User] = Depends(get_current_user),
):
    """Cancel an in-progress video note task."""
    from video_task_db import get_video_task_db
    db = get_video_task_db()
    user_id = user.id if user else None
    task = db.get_task(task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    terminal = ("success", "failed", "cancelled")
    if task["status"] in terminal:
        return {"message": f"Task already {task['status']}", "status": task["status"]}

    from execution_store import enabled, get_store
    if enabled(): get_store().cancel(user_id, 'video', task_id)
    with _cancel_lock:
        _cancelled_tasks.add(task_id)

    next_status = "cancelled" if task["status"] == "pending" else "cancelling"
    outcome = db.update_task(task_id, {"status": next_status, "message": "Cancelled" if next_status == "cancelled" else "Stopping safely…"})
    if outcome in ('stale', 'terminal'):
        latest = db.get_task(task_id, user_id)
        if latest:
            next_status = latest['status']
    _invalidate_list_cache(user_id)
    logger.info(f"Cancel requested for video task: {task_id}")
    return {"message": "Cancel requested", "task_id": task_id, "status": next_status}


@router.post("/upload")
async def upload_video(
    file: UploadFile = File(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Upload a local video file."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    ext = Path(file.filename).suffix.lower()
    if ext not in LOCAL_VIDEO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported format: {ext}")

    file_id = str(uuid.uuid4())[:12]
    from api.local_media import get_local_video_dir
    save_path = get_local_video_dir(user.id if user else None) / f"{file_id}{ext}"
    total_size = 0

    try:
        with open(save_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                total_size += len(chunk)
    finally:
        await file.close()

    if total_size <= 0:
        save_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    return {
        "file_id": file_id,
        "filename": file.filename,
        "path": str(save_path),
        "size": total_size,
    }


@router.post("/upload/init")
def init_chunked_upload(
    filename: str = Form(...),
    size: int = Form(...),
    content_type: str = Form(""),
    user: Optional[User] = Depends(get_current_user),
):
    """Initialize a chunked local video upload session."""
    _maybe_cleanup_stale_uploads()

    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")

    ext = Path(filename).suffix.lower()
    if ext not in LOCAL_VIDEO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported format: {ext}")

    if size <= 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    upload_id = str(uuid.uuid4())[:16]
    session_dir = _upload_session_dir(upload_id)
    session_dir.mkdir(parents=True)
    chunk_size = VIDEO_UPLOAD_CHUNK_SIZE
    total_chunks = (size + chunk_size - 1) // chunk_size
    _write_upload_meta(upload_id, {
        "filename": Path(filename).name,
        "size": size,
        "content_type": content_type or "",
        "ext": ext,
        "user_id": user.id if user else None,
        "created_at": time.time(),
        "received_bytes": 0,
        "assembled_bytes": 0,
        "received_chunks": [],
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "phase": "initializing",
        "error": "",
    })
    return {
        "upload_id": upload_id,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "recommended_concurrency": VIDEO_UPLOAD_CLIENT_CONCURRENCY,
    }


@router.post("/upload/chunk")
async def upload_video_chunk(
    upload_id: str = Form(...),
    index: int = Form(...),
    chunk: UploadFile = File(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Upload one chunk of a local video file."""
    meta = _get_upload_meta(upload_id, user)
    expected = expected_chunk_size(meta, index)
    part_path = _session_chunk_path(upload_id, index)

    def publish(temporary_path, size):
        with upload_session_lock(part_path.parent):
            current = _get_upload_meta(upload_id, user)
            if current.get("phase") == "complete":
                return current, size
            current = publish_upload_part(temporary_path, part_path, index, size, current)
            current["phase"] = "uploaded" if len(current["received_chunks"]) >= int(current.get("total_chunks") or 0) else "uploading"
            current["error"] = ""
            return _write_upload_meta(upload_id, current), size

    try:
        status, size = await save_upload_chunk(chunk, part_path, expected, publish)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None
    return {
        "upload_id": upload_id,
        "index": index,
        "size": size,
        "status": _upload_status_payload(upload_id, status),
    }


def _completed_video_upload(upload_id: str, meta: dict) -> dict:
    return {
        "file_id": meta["file_id"],
        "filename": meta.get("filename", ""),
        "path": meta["path"],
        "size": meta["assembled_bytes"],
        "status": _upload_status_payload(upload_id, meta),
    }


@router.post("/upload/complete")
def complete_chunked_upload(
    upload_id: str = Form(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Assemble the video once and return the same receipt on retry."""
    from api.local_media import get_local_video_dir

    session_dir = _upload_session_dir(upload_id)
    try:
        with upload_session_lock(session_dir):
            meta = _get_upload_meta(upload_id, user)
            if meta.get("phase") == "complete":
                return _completed_video_upload(upload_id, meta)

            expected = int(meta.get("size") or 0)
            ext = meta.get("ext") or Path(meta.get("filename", "")).suffix.lower()
            if ext not in LOCAL_VIDEO_EXTENSIONS:
                raise HTTPException(status_code=400, detail="Unsupported video format")
            save_path = get_local_video_dir(user.id if user else None) / f"{upload_id}{ext}"
            parts = validated_upload_parts(session_dir, int(meta.get("total_chunks") or 0), expected)

            def progress(size):
                meta.update(phase="assembling", assembled_bytes=size, error="")
                _write_upload_meta(upload_id, meta)

            try:
                # If the server restarted after publication, the atomic output is already complete.
                if expected > 0 and save_path.is_file() and save_path.stat().st_size == expected:
                    written = expected
                else:
                    progress(0)
                    written = assemble_upload_parts(parts, save_path, expected, VIDEO_UPLOAD_ASSEMBLY_COPY_BYTES, progress)
                meta.update(phase="complete", file_id=upload_id, path=str(save_path), assembled_bytes=written,
                            received_bytes=written, error="")
                final_meta = _write_upload_meta(upload_id, meta)
            except OSError:
                meta.update(phase="failed", error="Finalization was interrupted. Retry to use the saved chunks.")
                _write_upload_meta(upload_id, meta)
                raise HTTPException(status_code=500, detail=meta["error"]) from None
            remove_upload_parts(parts)
            return _completed_video_upload(upload_id, final_meta)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Upload session not found") from None


@router.get("/upload/status")
def get_chunked_upload_status(
    upload_id: str = Query(...),
    user: Optional[User] = Depends(get_current_user),
):
    """Get current status for a chunked upload session."""
    return _upload_status_payload(upload_id, _get_upload_meta(upload_id, user))


@router.post("/check-channels")
async def check_channels_for_updates(
    channel: Optional[str] = Query(None, description="Filter to a specific channel name"),
    platform: Optional[str] = Query(None, description="Filter to a specific platform"),
    paged: bool = Query(False, description="Check one source per request"),
    cursor: Optional[str] = Query(None, max_length=100),
    request: Request = None,
    user: Optional[User] = Depends(get_current_user),
):
    """Scan video channels for new videos and create discovered tasks.

    Without filters: checks all channels.
    With platform: checks only channels on that platform.
    With channel: checks only that specific channel.
    """
    from video_task_db import get_video_task_db
    from video_downloader import list_channel_videos
    from cookie_manager import get_cookie_manager

    db = get_video_task_db()
    user_id = user.id if user else None
    defaults: dict = {}
    if request is not None:
        try:
            body = await request.json()
            if isinstance(body, dict):
                defaults = body
        except Exception:
            pass

    paged = paged is True  # Direct callers may receive FastAPI Query defaults.
    cursor = cursor if isinstance(cursor, str) else None
    try:
        all_channels = await asyncio.wait_for(asyncio.to_thread(db.get_distinct_channels, user_id), timeout=10)
    except TimeoutError:
        raise HTTPException(status_code=504, detail='Loading saved sources timed out. No source check was started; retry.') from None

    if platform:
        all_channels = [c for c in all_channels if c.get("platform") == platform]
    if channel:
        all_channels = [c for c in all_channels if c.get("channel") == channel]
    supported = {'youtube','bilibili','douyin','twitter','substack'}
    skipped = sum(c.get('platform') not in supported for c in all_channels)
    # Legacy social imports saved a post URL on every item. Scan each displayed
    # source once, preferring an already saved author/publication URL.
    grouped = {}
    for item in all_channels:
        if item.get('platform') not in supported: continue
        key = (item.get('platform'), item.get('channel'))
        if item.get('platform') == 'substack' and item.get('channel_url'):
            from source_updates import author_url
            from social_content import SocialSourceError
            try: key += (author_url('substack',item['channel_url']),)
            except (SocialSourceError, ValueError): key += ('unavailable',)
        if key not in grouped or (item.get('channel_url') and not any(part in item['channel_url'] for part in ('/status/','/article/','/p/','/note/'))):
            grouped[key] = item
    keys = sorted(grouped, key=lambda key: tuple(str(value or '') for value in key))
    all_channels = [grouped[key] for key in keys]
    total = len(all_channels)
    offset = 0
    next_cursor = None
    if paged:
        import hashlib
        fingerprint = hashlib.sha256(json.dumps([user_id, keys], ensure_ascii=False).encode()).hexdigest()[:24]
        if cursor:
            try:
                token, position = cursor.split(':')
                offset = int(position)
                if token != fingerprint or not 0 < offset < total:
                    raise ValueError()
            except (ValueError, TypeError):
                raise HTTPException(status_code=409, detail='The source list changed. Previously found items were saved; check updates again.')
        all_channels = all_channels[offset:offset+1]
        if offset + 1 < total:
            next_cursor = f'{fingerprint}:{offset+1}'
        if offset:
            skipped = 0

    if not all_channels:
        return {"message": "No sources with automatic updates found", "new_videos": 0, "channels_checked": 0,'channels_failed':0,'channels_skipped':skipped,'failures':[], 'next_cursor':None, 'channels_total':0, 'channels_processed':0}

    loop = asyncio.get_event_loop()
    total_created = 0
    checked = 0
    failures = []
    saving = []
    semaphore = asyncio.Semaphore(3)
    deadline = time.monotonic()+40
    owner_key = user_id or '__local__'
    if owner_key in _channel_checks:
        raise HTTPException(status_code=409,detail='An update check is already running. Wait for its result before checking again.')
    _channel_checks.add(owner_key)

    async def scan(ch):
        nonlocal total_created, checked
        ch_name = ch.get("channel", "")
        channel_url = ch.get("channel_url", "")
        channel_avatar = ch.get("channel_avatar", "")
        ch_platform = ch.get("platform", "")
        if not channel_url:
            failures.append({'channel':ch_name,'platform':ch_platform,'message':'No original source URL is saved. Import an original link again.'})
            return
        try:
            if ch_platform in ('twitter','substack'):
                from source_updates import list_author_updates
                fetch = lambda: list_author_updates(channel_url,ch_platform,limit=15)
            else:
                fetch = lambda: list_channel_videos(channel_url,ch_platform,cookies=get_cookie_manager(user_id).get_cookie(ch_platform),limit=15,strict=True)
            remaining = deadline-time.monotonic()
            if remaining <= 0: raise TimeoutError()
            videos = await asyncio.wait_for(loop.run_in_executor(None,fetch),timeout=min(20,remaining))
            if not videos:
                checked += 1
                return
            if paged:
                rows = [{
                    'url': v['url'], 'platform': ch_platform,
                    'title': v.get('title', ''), 'thumbnail': v.get('thumbnail', ''),
                    'duration': v.get('duration', 0), 'channel': ch_name,
                    'channel_url': v.get('channel_url') or channel_url,
                    'channel_avatar': channel_avatar,
                    'style': defaults.get('style', 'detailed'),
                    'formats': defaults.get('formats', ['toc', 'summary', 'screenshot']),
                    'quality': defaults.get('quality', 'medium'),
                    'video_quality': defaults.get('video_quality', '720'),
                    'model': defaults.get('llm_model', ''), 'status': 'discovered',
                    'published_at': v.get('published_at') or '',
                } for v in videos[:15]]
                save = asyncio.create_task(asyncio.to_thread(db.save_discoveries, rows, user_id))
                saving.append(save)
                # A timeout stops waiting, not an already submitted DB write.
                # Keep the owner lock until acknowledgement actually arrives.
                total_created += await asyncio.wait_for(asyncio.shield(save), timeout=25)
                checked += 1
                return
            urls = [v["url"] for v in videos]
            existing_urls = await asyncio.to_thread(db.get_existing_urls, urls, user_id)
            # Backfill published_at on existing tasks that are missing it
            for v in videos:
                if v["url"] in existing_urls and v.get("published_at"):
                    existing = await asyncio.to_thread(db.get_task_by_url, v["url"], user_id)
                    if existing and not existing.get("published_at"):
                        await asyncio.to_thread(db.update_task, existing["id"], {"published_at": v["published_at"]})
            for v in videos:
                if v["url"] in existing_urls:
                    continue
                try:
                    await asyncio.to_thread(db.create_task, {
                        "url": v["url"],
                        "platform": ch_platform,
                        "title": v.get("title", ""),
                        "thumbnail": v.get("thumbnail", ""),
                        "duration": v.get("duration", 0),
                        "channel": ch_name,
                        "channel_url": v.get('channel_url') or channel_url,
                        "channel_avatar": channel_avatar,
                        "style": defaults.get("style", "detailed"),
                        "formats": defaults.get("formats", ["toc", "summary", "screenshot"]),
                        "quality": defaults.get("quality", "medium"),
                        "video_quality": defaults.get("video_quality", "720"),
                        "model": defaults.get("llm_model", ""),
                        "status": "discovered",
                        "user_id": user_id,
                        "published_at": v.get("published_at", ""),
                    })
                    total_created += 1
                    existing_urls.add(v['url'])
                except Exception as e:
                    raise RuntimeError('Could not save a discovered item') from e
            checked += 1
        except Exception as e:
            from social_content import SocialSourceError
            message = str(e) if isinstance(e,SocialSourceError) else 'This source could not be checked or saved. Previously discovered items were kept; retry this source.'
            failures.append({'channel':ch_name,'platform':ch_platform,'message':message})
            logger.warning('Source update check failed: platform=%s error=%s',ch_platform,type(e).__name__)

    async def bounded(ch):
        async with semaphore:
            await scan(ch)
    try:
        await asyncio.gather(*(bounded(ch) for ch in all_channels))
    finally:
        if any(not save.done() for save in saving):
            def saved(_):
                _invalidate_list_cache(user_id)
                _channel_checks.discard(owner_key)
            asyncio.gather(*saving, return_exceptions=True).add_done_callback(saved)
        else:
            _channel_checks.discard(owner_key)

    if total_created:
        _invalidate_list_cache(user_id)

    return {
        "message": f"Found {total_created} new item(s); {len(failures)} source(s) could not be checked" if failures else f"Found {total_created} new item(s)" if total_created else "No new items found",
        "new_videos": total_created,
        "channels_checked": checked,
        'channels_failed':len(failures),'channels_skipped':skipped,'failures':failures,
        'next_cursor':next_cursor, 'channels_total':total,
        'channels_processed':offset+len(all_channels),
    }


@router.get("/sys-health")
def sys_health():
    """Check system dependencies (FFmpeg, yt-dlp)."""
    from video_downloader import check_ffmpeg, check_ytdlp
    result = {
        "ffmpeg": check_ffmpeg(),
        "ytdlp": check_ytdlp(),
    }
    return result


@router.get("/styles")
def get_styles():
    """Get available note styles."""
    from note_summarizer import get_available_styles
    return {"styles": get_available_styles()}
