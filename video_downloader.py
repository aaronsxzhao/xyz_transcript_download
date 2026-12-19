"""
Video downloader supporting multiple platforms: Bilibili, YouTube, Douyin, Kuaishou, and local files.
Uses yt-dlp Python library for Bilibili/YouTube and custom HTTP for Douyin/Kuaishou.
"""

import json
import hashlib
import html
import os
import re
import shutil
import subprocess
import time
from copy import copy, deepcopy
from resource_scheduler import run_media_process
from summary_errors import ProcessingCancelledError
import uuid
import tempfile
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, List, Optional

import yt_dlp

from config import DATA_DIR
from publication_dates import publication_date
from logger import get_logger
from youtube_errors import MESSAGES as YOUTUBE_MESSAGES, QuietYoutubeLogger, failure_category

logger = get_logger("video_downloader")


@contextmanager
def account_youtube_dl(options):
    """Give each extraction/download its own 0600 cookie file and remove it."""
    options = dict(options)
    cookies = options.pop('_account_cookies', '')
    validate_youtube_cookies = options.pop('_validate_youtube_cookies', False)
    if cookies and validate_youtube_cookies:
        from platform_cookie_import import normalize_cookie_import
        try:
            cookies, _ = normalize_cookie_import("youtube", cookies, require_login=False)
        except ValueError:
            raise youtube_download_error("invalid_cookie") from None
    with tempfile.TemporaryDirectory(prefix='platform-session-') as directory:
        if cookies:
            path = Path(directory) / 'cookies.txt'
            path.touch(mode=0o600)
            path.write_text(cookies, encoding='utf-8')
            options['cookiefile'] = str(path)
        with yt_dlp.YoutubeDL(options) as downloader:
            yield downloader

VIDEO_DIR = DATA_DIR / "videos"
UPLOAD_DIR = DATA_DIR / "uploads"
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
VIDEO_AUDIO_DIR = DATA_DIR / "video_audio"
COVER_DIR = DATA_DIR / "cover"

for d in [VIDEO_DIR, UPLOAD_DIR, SCREENSHOTS_DIR, VIDEO_AUDIO_DIR, COVER_DIR]:
    d.mkdir(parents=True, exist_ok=True)

QUALITY_MAP = {
    "fast": "32",
    "medium": "64",
    "slow": "128",
}

try:
    import imageio_ffmpeg
    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except ImportError:
    FFMPEG_PATH = shutil.which("ffmpeg") or "ffmpeg"


def _fetch_youtube_channel_avatar(channel_url: str) -> str:
    """Extract channel avatar URL from a YouTube channel page."""
    if not channel_url:
        return ""
    try:
        import requests as _req
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = _req.get(channel_url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return ""
        m = re.search(r'"avatar":\{"thumbnails":\[\{"url":"(https://yt3\.[^"]+)"', resp.text)
        if m:
            return m.group(1)
    except Exception as e:
        logger.debug(f"Failed to fetch YouTube channel avatar: {e}")
    return ""


@dataclass
class VideoMetadata:
    """Metadata extracted from a video."""
    title: str = ""
    description: str = ""
    thumbnail: str = ""
    duration: float = 0
    platform: str = ""
    url: str = ""
    tags: list = None
    channel: str = ""
    channel_url: str = ""
    channel_avatar: str = ""
    published_at: str = ""

    def __post_init__(self):
        if self.tags is None:
            self.tags = []

    def to_dict(self) -> dict:
        return asdict(self)


class VideoDownloadError(Exception):
    """Raised when a download fails with a user-facing reason."""

    def __init__(self, message: str, error_code: str = "DOWNLOAD_FAILED"):
        super().__init__(message)
        self.error_code = error_code


YOUTUBE_ERROR_CODES = {
    "invalid_cookie": "YOUTUBE_COOKIE_INVALID",
    "cookie_expired": "YOUTUBE_COOKIE_EXPIRED",
    "sign_in_or_bot_challenge": "LOGIN_REQUIRED",
    "rate_limited": "RATE_LIMITED",
    "forbidden": "YOUTUBE_FORBIDDEN",
    "unavailable": "VIDEO_UNAVAILABLE",
    "private": "VIDEO_PRIVATE",
    "members_only": "YOUTUBE_MEMBERS_ONLY",
    "age_restricted": "AGE_RESTRICTED",
    "geo_restricted": "GEO_RESTRICTED",
    "copyright": "COPYRIGHT_BLOCKED",
    "runtime_missing": "YOUTUBE_RUNTIME_UNAVAILABLE",
    "timeout": "YOUTUBE_TIMEOUT",
    "network_error": "YOUTUBE_NETWORK_ERROR",
    "no_media": "FORMAT_UNAVAILABLE",
    "storage_unavailable": "YOUTUBE_ACCOUNT_STORAGE",
    "ffmpeg": "FFMPEG_MISSING",
    "unsupported_url": "UNSUPPORTED_URL",
}


def youtube_download_error(category: str) -> VideoDownloadError:
    return VideoDownloadError(YOUTUBE_MESSAGES[category], YOUTUBE_ERROR_CODES.get(category, "DOWNLOAD_FAILED"))


def _classify_ytdlp_error(e: Exception, platform: str, diagnostic_logger=None) -> VideoDownloadError:
    """Classify a yt-dlp exception into an actionable user-facing error."""
    if platform == "youtube":
        category = failure_category(str(e), session_failure=getattr(diagnostic_logger, "session_failure", None))
        logger.info("YouTube media request failed: %s", category)
        return youtube_download_error(category)
    msg = str(e).lower()
    raw = str(e)
    logger.error(f"[yt-dlp error] platform={platform}, error={raw[:500]}")

    # Specific restrictions take precedence over generic 403/sign-in hints.
    if any(term in msg for term in ("rate limit", "too many requests", "http error 429", "status code 429")):
        return VideoDownloadError(
            f"Rate limited by {platform}. Please wait a few minutes and try again.",
            "RATE_LIMITED",
        )
    if "copyright" in msg:
        return VideoDownloadError("This video is blocked due to copyright restrictions.", "COPYRIGHT_BLOCKED")
    if any(term in msg for term in ("geo-restrict", "geo restrict", "geo-block", "geoblock",
            "not available in your country", "not available in your region", "not available from your location",
            "not made this video available in your country")):
        return VideoDownloadError("This video is not available in your region.", "GEO_RESTRICTED")
    if any(term in msg for term in ("private video", "video is private", "private content", "account is private")):
        return VideoDownloadError("This video is private. Only accounts with access can view it.", "VIDEO_PRIVATE")
    if any(term in msg for term in ("age-restrict", "age restrict", "age verif", "age gate", "confirm your age", "verify your age")):
        return VideoDownloadError(
            f"This video is age-restricted on {platform}. Please set cookies from a logged-in browser in Settings.",
            "AGE_RESTRICTED",
        )
    if "removed" in msg or "deleted" in msg:
        return VideoDownloadError("This video has been removed or is no longer available.", "VIDEO_UNAVAILABLE")

    if "412" in msg or "precondition" in msg:
        if platform == "bilibili":
            return VideoDownloadError(
                "BiliBili returned 412 (anti-bot). Your cookies may have expired. "
                "Please go to Settings → Platform Accounts → BiliBili and re-login via QR code.",
                "BILIBILI_LOGIN_REQUIRED",
            )
        return VideoDownloadError(
            f"Server rejected the request (412). You may need to set cookies for {platform} in Settings.",
            "COOKIES_REQUIRED",
        )

    # Chinese: 登录 = login, 请先 = please first, 未登录 = not logged in, 需要 = need
    auth_patterns = ["sign in", "login", "need to log in", "confirm your age",
                     "not a bot", "bot detection",
                     "登录", "请先", "未登录", "需要登录", "cookie", "banned",
                     "403", "unauthorized", "authentication"]
    if any(p in msg for p in auth_patterns):
        if platform == "bilibili":
            return VideoDownloadError(
                "BiliBili login expired or invalid. "
                "Please go to Settings → Platform Accounts → BiliBili and re-login via QR code.",
                "BILIBILI_LOGIN_REQUIRED",
            )
        return VideoDownloadError(
            f"This video requires login on {platform}. "
            f"Please go to Settings → Platform Accounts → {platform} and import cookies.",
            "LOGIN_REQUIRED",
        )

    if any(term in msg for term in ("unavailable", "not available", "not found")):
        return VideoDownloadError(
            "The source reports this video is unavailable. Check the original link before retrying.",
            "VIDEO_UNAVAILABLE",
        )

    if "ffmpeg" in msg or "ffprobe" in msg:
        return VideoDownloadError(
            "FFmpeg is not installed or not found. It is required for audio extraction.",
            "FFMPEG_MISSING",
        )

    if "unsupported url" in msg or "no suitable" in msg:
        return VideoDownloadError(
            "This URL is not supported. Please check the URL and try again.",
            "UNSUPPORTED_URL",
        )

    if "no video formats" in msg or "requested format" in msg or "no matching format" in msg:
        return VideoDownloadError(
            f"No downloadable format found for this video on {platform}.",
            "FORMAT_UNAVAILABLE",
        )

    return VideoDownloadError(
        f"Download failed: {e}",
        "DOWNLOAD_FAILED",
    )


def detect_platform(url: str) -> str:
    """Auto-detect the video platform from a URL."""
    url = extract_first_url(url)
    from social_content import social_platform
    social = social_platform(url)
    if social:
        return social
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ('http','https') or parsed.username or parsed.password or parsed.port not in (None,80,443):
            return ''
        host = (parsed.hostname or '').lower()
        for platform, domains in {'bilibili':('bilibili.com','b23.tv'),'youtube':('youtube.com','youtu.be','youtube-nocookie.com'),
                                  'douyin':('douyin.com','tiktok.com'),'kuaishou':('kuaishou.com','kwai.com')}.items():
            if any(host == domain or host.endswith('.'+domain) for domain in domains):
                return platform
        # Podcasts retain their separate import flow. Other public HTTP links
        # are resolved by the document/media adapter, not yt-dlp's website probe.
        if host and host not in ('xiaoyuzhoufm.com','www.xiaoyuzhoufm.com','podcasts.apple.com','itunes.apple.com','open.spotify.com'):
            from public_content_fetch import normalize_public_url
            normalize_public_url(url)
            return 'web'
    except ValueError:
        pass
    return ""


def extract_first_url(text: str) -> str:
    """Extract the first http(s) URL from pasted share text."""
    if not text:
        return text
    match = re.search(r'https?://[^\s]+', text)
    if not match:
        return text.strip()
    url = match.group(0).strip()
    return url.rstrip('\'"）)]}>,.;，。！？】」')


def normalize_video_url(url: str, platform: str = "") -> str:
    """Normalize share URLs to stable canonical URLs for dedupe/storage."""
    if not url:
        return url
    url = extract_first_url(url)
    if url.startswith(('http://','https://')):
        from public_content_fetch import normalize_public_url
        normalize_public_url(url)
    from social_content import social_platform, normalize_social_url
    if social_platform(url):
        return normalize_social_url(url)

    platform = platform or detect_platform(url)
    if platform == 'web':
        from content_sources import normalize_document_url
        return normalize_document_url(url)
    try:
        parsed = urlparse(url)
    except Exception:
        return url

    if platform == "youtube" and detect_platform(url) == 'youtube':
        video_id = ""
        host = (parsed.netloc or "").lower()
        if "youtu.be" in host:
            video_id = parsed.path.strip("/").split("/")[0]
        elif re.match(r'/(?:shorts|embed|live)/', parsed.path):
            m = re.search(r"/(?:shorts|embed|live)/([\w-]+)", parsed.path)
            if m:
                video_id = m.group(1)
        else:
            qs = parse_qs(parsed.query or "")
            video_id = (qs.get("v") or [""])[0]
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"

    if platform == "bilibili" and detect_platform(url) == 'bilibili':
        from bilibili_parts import selected_part
        selected_part(url)  # Do not turn malformed explicit selections into collections.
        m = re.search(r"/video/(BV[\w]+)", url, re.IGNORECASE)
        page = ""
        try:
            qs = parse_qs(parsed.query or "")
            page_num = (qs.get("p") or [""])[0]
            if page_num and page_num.isdigit() and int(page_num) >= 1:
                page = f"?p={int(page_num)}"
        except Exception:
            page = ""
        if m:
            return f"https://www.bilibili.com/video/{m.group(1)}{page}"
        m = re.search(r"av(\d+)", url, re.IGNORECASE)
        if m:
            return f"https://www.bilibili.com/video/av{m.group(1)}{page}"

    return url


def _channel_videos_url(channel_url: str, platform: str) -> str:
    """Convert a channel URL to the videos listing URL for yt-dlp."""
    if not channel_url:
        return ""
    if platform == "youtube":
        url = channel_url.rstrip("/")
        if not url.endswith("/videos"):
            url += "/videos"
        return url
    if platform == "bilibili":
        url = channel_url.rstrip("/")
        if not url.endswith("/video"):
            url += "/video"
        return url
    return channel_url


def _netscape_cookie_header(cookies: str) -> str:
    pairs = []
    for line in (cookies or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5]:
            pairs.append(f"{parts[5]}={parts[6]}")
    return "; ".join(pairs)


def _extract_douyin_sec_user_id(channel_url: str) -> str:
    if not channel_url:
        return ""
    m = re.search(r"douyin\.com/user/([^/?#]+)", channel_url)
    return m.group(1) if m else ""


def _list_douyin_channel_videos(channel_url: str, cookies: str = "", limit: int = 15) -> List[dict]:
    import requests

    sec_user_id = _extract_douyin_sec_user_id(channel_url)
    if not sec_user_id:
        return []

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "Referer": channel_url,
        "Accept": "application/json, text/plain, */*",
    }
    cookie_header = _netscape_cookie_header(cookies)
    if cookie_header:
        headers["Cookie"] = cookie_header

    params = {
        "device_platform": "webapp",
        "aid": "6383",
        "channel": "channel_pc_web",
        "sec_user_id": sec_user_id,
        "max_cursor": "0",
        "locate_query": "false",
        "show_live_replay_strategy": "1",
        "need_time_list": "1",
        "time_list_query": "0",
        "whale_cut_token": "",
        "cut_version": "1",
        "count": str(max(limit, 1)),
        "publish_video_strategy_type": "2",
        "from_user_page": "1",
    }

    resp = requests.get(
        "https://www.douyin.com/aweme/v1/web/aweme/post/",
        headers=headers,
        params=params,
        timeout=20,
    )
    data = resp.json()
    if data.get("status_code") != 0:
        logger.warning(f"Douyin post API returned status_code={data.get('status_code')}")
        return []

    videos = []
    for item in data.get("aweme_list") or []:
        aweme_id = item.get("aweme_id")
        if not aweme_id:
            continue
        video = item.get("video") or {}
        cover = ((video.get("cover") or {}).get("url_list") or [""])[0]
        pub = ""
        ts = item.get("create_time")
        if ts:
            from datetime import datetime as _dt, timezone as _tz
            try:
                pub = _dt.fromtimestamp(int(ts), tz=_tz.utc).strftime("%Y-%m-%d")
            except (ValueError, OSError):
                pub = ""

        videos.append({
            "url": f"https://www.douyin.com/video/{aweme_id}",
            "title": item.get("desc") or "",
            "thumbnail": cover,
            "duration": (video.get("duration") or 0) / 1000.0,
            "published_at": pub,
        })
        if len(videos) >= limit:
            break

    logger.info(f"Listed {len(videos)} Douyin videos from channel {channel_url}")
    return videos


def list_channel_videos(
    channel_url: str,
    platform: str,
    cookies: str = "",
    limit: int = 15,
    *, strict: bool = False,
) -> List[dict]:
    """List recent videos from a channel URL using yt-dlp flat extraction.

    Returns a list of dicts with keys: url, title, thumbnail, duration.
    """
    listing_url = _channel_videos_url(channel_url, platform)
    if not listing_url:
        if strict: raise ValueError('Missing channel URL')
        return []

    if not cookies:
        try:
            from cookie_manager import get_cookie_manager
            cookies = get_cookie_manager().get_cookie(platform)
        except Exception:
            cookies = ""

    if platform == "douyin":
        try:
            return _list_douyin_channel_videos(channel_url, cookies=cookies, limit=limit)
        except Exception as e:
            logger.error(f"Failed to list Douyin channel videos for {channel_url}: {e}")
            if strict: raise
            return []

    fetch_limit = limit * 3 if platform == "bilibili" else limit
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": fetch_limit,
        "noplaylist": False,
        "ignoreerrors": True,
        "socket_timeout": 20,
    }

    if cookies:
        opts['_account_cookies'] = cookies

    if platform == "youtube":
        opts["js_runtimes"] = {"deno": {}, "node": {}, "bun": {}}
        opts["remote_components"] = {"ejs:github"}

    try:
        with account_youtube_dl(opts) as ydl:
            info = ydl.extract_info(listing_url, download=False)
        if not info:
            if strict: raise ValueError('The source returned no channel listing')
            return []
        entries = info.get("entries") or []
        videos = []
        for entry in entries:
            if not entry:
                continue
            vid_url = entry.get("url") or entry.get("webpage_url") or ""
            if not vid_url:
                continue
            if platform == "youtube" and not vid_url.startswith("http"):
                vid_url = f"https://www.youtube.com/watch?v={vid_url}"
            if platform == "bilibili" and "/video/" not in vid_url:
                continue
            thumb = entry.get("thumbnail") or entry.get("thumbnails", [{}])[0].get("url", "") if entry.get("thumbnails") else entry.get("thumbnail", "")
            pub = publication_date(entry)
            videos.append({
                "url": vid_url,
                "title": entry.get("title") or "",
                "thumbnail": thumb or "",
                "duration": entry.get("duration") or 0,
                "published_at": pub,
            })
            if len(videos) >= limit:
                break

        if platform == "bilibili":
            videos = _enrich_bilibili_entries(videos, cookies)

        if platform == "youtube":
            videos = _enrich_youtube_publish_dates(videos, channel_url)

        logger.info(f"Listed {len(videos)} videos from channel {channel_url}")
        return videos
    except Exception as e:
        logger.error(f"Failed to list channel videos for {channel_url}: {e}")
        if strict: raise
        return []


def _enrich_bilibili_entries(videos: List[dict], cookies: str = "") -> List[dict]:
    """Fetch title/thumbnail/duration for Bilibili entries missing metadata."""
    import requests

    needs_enrichment = [v for v in videos if not v.get("title")]
    if not needs_enrichment:
        return videos

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://www.bilibili.com/",
    }
    cookie_str = cookies
    if not cookie_str:
        try:
            from cookie_manager import get_cookie_manager
            cookie_str = get_cookie_manager().get_cookie("bilibili")
        except Exception:
            pass
    if cookie_str:
        pairs = []
        for line in cookie_str.strip().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                pairs.append(f"{parts[5]}={parts[6]}")
        if pairs:
            headers["Cookie"] = "; ".join(pairs)

    url_to_video = {v["url"]: v for v in videos}
    for v in needs_enrichment:
        bvid_match = re.search(r"(BV[\w]+)", v["url"])
        if not bvid_match:
            continue
        bvid = bvid_match.group(1)
        try:
            resp = requests.get(
                "https://api.bilibili.com/x/web-interface/view",
                params={"bvid": bvid}, headers=headers, timeout=10,
            )
            data = resp.json()
            if data.get("code") != 0:
                continue
            d = data["data"]
            thumb = d.get("pic", "")
            if thumb and thumb.startswith("http://"):
                thumb = thumb.replace("http://", "https://", 1)
            ud = str(d.get("pubdate", ""))
            pub = ""
            if ud and ud.isdigit():
                from datetime import datetime, timezone
                pub = datetime.fromtimestamp(int(ud), tz=timezone.utc).strftime("%Y-%m-%d")
            entry = url_to_video[v["url"]]
            entry["title"] = d.get("title", "") or entry["title"]
            entry["thumbnail"] = thumb or entry["thumbnail"]
            entry["duration"] = d.get("duration", 0) or entry["duration"]
            if pub:
                entry["published_at"] = pub
        except Exception as e:
            logger.debug(f"Failed to enrich Bilibili video {bvid}: {e}")

    return videos


def _enrich_youtube_publish_dates(videos: List[dict], channel_url: str) -> List[dict]:
    """Fill in missing published_at for YouTube videos using the channel RSS feed."""
    needs = [v for v in videos if not v.get("published_at")]
    if not needs:
        return videos

    channel_id = ""
    m = re.search(r"youtube\.com/channel/(UC[\w-]+)", channel_url)
    if m:
        channel_id = m.group(1)
    else:
        m = re.search(r"youtube\.com/@([\w.-]+)", channel_url)
        if m:
            try:
                import requests
                resp = requests.get(
                    channel_url, timeout=10,
                    headers={"User-Agent": "Mozilla/5.0"},
                    allow_redirects=True,
                )
                cid_match = re.search(r'"externalId"\s*:\s*"(UC[\w-]+)"', resp.text)
                if cid_match:
                    channel_id = cid_match.group(1)
            except Exception:
                pass

    if not channel_id:
        return videos

    try:
        import requests
        from xml.etree import ElementTree
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        resp = requests.get(rss_url, timeout=10,
                            headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            return videos

        ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
        root = ElementTree.fromstring(resp.text)
        vid_dates: dict[str, str] = {}
        for entry in root.findall("atom:entry", ns):
            vid_id_el = entry.find("yt:videoId", ns)
            pub_el = entry.find("atom:published", ns)
            if vid_id_el is not None and pub_el is not None and vid_id_el.text and pub_el.text:
                vid_dates[vid_id_el.text] = pub_el.text[:10]

        for v in needs:
            vid_id_match = re.search(r"[?&]v=([\w-]+)", v["url"]) or re.search(r"youtu\.be/([\w-]+)", v["url"])
            if vid_id_match:
                vid_id = vid_id_match.group(1)
                if vid_id in vid_dates:
                    v["published_at"] = vid_dates[vid_id]
    except Exception as e:
        logger.debug(f"YouTube RSS publish date enrichment failed: {e}")

    return videos


ProgressCallback = Optional["Callable[[float, str], None]"]


def original_subtitle_language(info: dict, subtitles: dict, hint: str = '') -> Optional[str]:
    """Use a proven original track; ambiguous translated tracks defer to ASR."""
    original = info.get('language') or hint
    if isinstance(original, str) and original:
        base = original.lower().split('-')[0]
        for key in (original + '-orig', original):
            if key in subtitles:
                return key
        variants = [key for key in subtitles if key.lower().split('-')[0] == base]
        return variants[0] if len(variants) == 1 else None
    originals = [key for key in subtitles if key.endswith('-orig')]
    return originals[0] if len(originals) == 1 else None


def _original_youtube_caption(info: dict):
    """Select one native track using evidence of the original audio language."""
    manual = info.get("subtitles") or {}
    automatic = info.get("automatic_captions") or {}
    native = {}
    for tracks in (automatic, manual):
        for language, entries in tracks.items():
            if not re.fullmatch(r"[A-Za-z0-9-]{1,32}", language) or language.startswith("ai-"):
                continue
            formats = [entry for entry in entries if entry.get("ext") in ("json3", "vtt", "srt")
                       and entry.get("url") and "tlang" not in parse_qs(urlparse(entry["url"]).query)]
            if formats:
                native[language] = formats
    original_audio_languages = {
        entry["language"] for entry in info.get("formats") or ()
        if entry.get("language") and entry.get("language_preference") == 10
    }
    original_language = next(iter(original_audio_languages)) if len(original_audio_languages) == 1 else ""
    original = original_subtitle_language(info, native, original_language)
    return (original, native[original]) if original else (None, [])


VTT_TIMING = re.compile(
    r"(?P<start>(?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3})[ \t]+-->[ \t]+"
    r"(?P<end>(?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3})(?:[ \t]+[^\n]*)?"
)


def _parse_vtt(path: Path) -> Optional[list]:
    def seconds(value: str) -> float:
        return sum(float(unit) * 60 ** index for index, unit in enumerate(reversed(value.split(":"))))

    content = path.read_text(encoding="utf-8-sig").strip()
    if not content:
        return None
    blocks = re.split(r"\n[ \t]*\n", content)
    if not re.fullmatch(r"WEBVTT(?:[ \t][^\n]*)?", blocks[0].splitlines()[0]):
        return None
    segments = []
    previous_start = 0
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines or re.match(r"^(?:NOTE|STYLE|REGION)(?:\s|$)", lines[0]):
            continue
        timing_index = 0 if "-->" in lines[0] else 1
        match = VTT_TIMING.fullmatch(lines[timing_index]) if len(lines) > timing_index else None
        if not match:
            return None
        start, end = seconds(match["start"]), seconds(match["end"])
        if start < previous_start or end < start:
            return None
        previous_start = start
        text = html.unescape(re.sub(r"<[^>\n]+>", "", "\n".join(lines[timing_index + 1:]))).strip()
        if not text or start == end:
            continue
        if segments and text == segments[-1]["text"] and start < segments[-1]["end"]:
            segments[-1]["end"] = max(end, segments[-1]["end"])
        else:
            segments.append({"start": start, "end": end, "text": text})
    return segments or None


class BaseDownloader(ABC):
    """Base class for platform-specific downloaders."""

    @abstractmethod
    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        pass

    @abstractmethod
    def download_audio(self, url: str, task_id: str, quality: str = "medium",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        pass

    @abstractmethod
    def download_video(self, url: str, task_id: str, video_quality: str = "720",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        pass

    def get_subtitles(self, url: str, task_id: str) -> Optional[list]:
        """Try to extract platform subtitles. Returns list of segments or None."""
        return None


class YtdlpDownloader(BaseDownloader):
    """Downloader using yt-dlp Python library (for Bilibili, YouTube, etc.)."""

    def __init__(self, platform: str, cookies: str = "", use_saved_cookies: bool = True):
        self.platform = platform
        self.cookies = cookies
        self.use_saved_cookies = use_saved_cookies
        self._aria2_failed = False
        self.media_owner = None

    def _get_base_opts(self) -> dict:
        """Build base yt-dlp options with cookie support from QR login or manual input."""
        import shutil

        opts = {
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "concurrent_fragment_downloads": 8,
            "retries": 10,
            "fragment_retries": 10,
            "socket_timeout": 30,
            "http_chunk_size": 10485760,
            "throttled_rate": 100_000,
            "buffersize": 1024 * 1024,
            # Metadata/subtitles stay native. Media may opt into bounded aria2
            # acceleration through _download_media, with automatic fallback.
            "external_downloader": {"default": "native"},
            "js_runtimes": {"deno": {}, "node": {}, "bun": {}},
            "remote_components": {"ejs:github"},
        }

        node_path = shutil.which("node")
        deno_path = shutil.which("deno")
        if self.platform == "youtube":
            opts.update(logger=QuietYoutubeLogger(), no_warnings=False, _validate_youtube_cookies=True)
            try:
                import yt_dlp_ejs  # noqa: F401
                has_ejs = True
            except ImportError:
                has_ejs = False
            logger.info(
                f"[yt-dlp] Platform=youtube, node={node_path}, deno={deno_path}, "
                f"yt-dlp-ejs={has_ejs}"
            )
            if not node_path and not deno_path:
                logger.warning(
                    "[yt-dlp] No JS runtime (node/deno) found! "
                    "YouTube downloads may fail. Install Node.js or Deno."
                )

        cookie_str = self.cookies
        if not cookie_str and self.use_saved_cookies:
            try:
                from cookie_manager import get_cookie_manager
                cookie_str = get_cookie_manager().get_cookie(self.platform)
            except Exception:
                pass

        if cookie_str:
            opts['_account_cookies'] = cookie_str
        elif self.platform == "youtube":
            logger.info("[yt-dlp] No YouTube cookies found, relying on JS challenge solver")
        return opts

    def _best_thumbnail(self, info: dict) -> str:
        thumb = info.get("thumbnail", "")
        if thumb:
            return thumb
        thumbnails = info.get("thumbnails")
        if thumbnails:
            best = max(thumbnails, key=lambda t: t.get("preference", 0))
            return best.get("url", "")
        return ""

    def _extract_metadata_info(self, ydl, url: str):
        return ydl.extract_info(url, download=False)

    def _channel_avatar(self, channel_url: str) -> str:
        if self.platform == "youtube" and channel_url:
            cached_url, avatar = getattr(self, "_cached_avatar", ("", ""))
            if cached_url != channel_url:
                avatar = _fetch_youtube_channel_avatar(channel_url)
                self._cached_avatar = channel_url, avatar
            return avatar
        return ""

    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        opts = {}
        try:
            url = normalize_video_url(url, self.platform)
            opts = self._get_base_opts()
            opts["skip_download"] = True
            with account_youtube_dl(opts) as ydl:
                info = self._extract_metadata_info(ydl, url)
            if not info:
                return None
            ch_url = info.get("channel_url") or info.get("uploader_url") or ""

            pub = publication_date(info)

            self._source_language = info.get("language") or ""
            return VideoMetadata(
                title=info.get("title", ""),
                description=info.get("description", ""),
                thumbnail=self._best_thumbnail(info),
                duration=info.get("duration", 0) or 0,
                platform=self.platform,
                url=url,
                tags=info.get("tags", []) or [],
                channel=info.get("channel") or info.get("uploader") or "",
                channel_url=ch_url,
                channel_avatar=self._channel_avatar(ch_url),
                published_at=pub,
            )
        except Exception as e:
            if self.platform == "youtube":
                classified = e if isinstance(e, VideoDownloadError) else _classify_ytdlp_error(e, self.platform, opts.get("logger"))
                self._metadata_failure = url, classified
            else:
                logger.error("Failed to get metadata for %s: %s", self.platform, e)
            return None

    def _make_progress_hook(self, progress_callback: ProgressCallback, label: str = "Downloading"):
        """Create a yt-dlp progress hook that calls our callback."""
        if not progress_callback:
            return []
        last_pct = [-1.0]
        last_callback = [None]

        def hook(d):
            # The callback also carries cancellation. Slow or unknown-length
            # downloads must not wait for another 2% before observing a stop.
            import time
            now = time.monotonic()
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                if total > 0:
                    pct = downloaded / total
                    if pct - last_pct[0] >= 0.02 or last_callback[0] is None or now - last_callback[0] >= 1:
                        last_pct[0] = pct
                        last_callback[0] = now
                        speed = d.get("speed")
                        eta = d.get("eta")
                        parts = [f"{label}... {pct:.0%}"]
                        if speed and speed > 0:
                            parts.append(f"{speed / 1024 / 1024:.1f} MB/s")
                        if eta and eta > 0:
                            parts.append(f"ETA {eta}s")
                        progress_callback(pct, " | ".join(parts))
                elif last_callback[0] is None or now - last_callback[0] >= 1:
                    last_callback[0] = now
                    progress_callback(0, f"{label}... {downloaded / 1024 / 1024:.1f} MB")
            elif d.get("status") == "finished":
                progress_callback(1.0, f"{label} complete, processing...")

        return [hook]

    @staticmethod
    def _discard_aria2_partials(directory: Path, task_id: str):
        # aria2 parts may contain out-of-order ranges. The native downloader
        # cannot resume them as a contiguous prefix; keep native parts and
        # completed files, but discard parts identified by aria2 control files.
        for control in directory.glob(f"{task_id}.*.part.aria2"):
            control.with_suffix("").unlink(missing_ok=True)
            control.unlink(missing_ok=True)

    def _transfer_info(self, ydl, url: str, audio: bool):
        return ydl.extract_info(url, download=True) if audio else ydl.download([url])

    def _download_media(self, url: str, opts: dict, directory: Path, task_id: str,
                        audio: bool, progress_callback: ProgressCallback):
        """Try at most two transports; never mix their partial byte ranges."""
        available = bool(shutil.which('aria2c')) and not self._aria2_failed
        first = 'aria2c' if available and self.platform != 'bilibili' else 'native'
        transports = [first, 'native' if first == 'aria2c' else 'aria2c'] if available else ['native']
        attempt_dir = directory / f'.{task_id}.aria2'
        first_error = None
        for index, transport in enumerate(transports):
            attempt_opts = dict(opts)
            if len(transports) > 1:
                # Reach the alternate transport before exhausting a long retry
                # budget on the same broken connection strategy.
                attempt_opts['retries'] = min(opts.get('retries', 10), 1 if index == 0 else 3)
                attempt_opts['socket_timeout'] = min(opts.get('socket_timeout', 30), 20)
            if transport == 'aria2c':
                attempt_dir.mkdir(parents=True, exist_ok=True)
                attempt_opts.update({
                    # HLS/DASH remain native; aria2 accelerates direct HTTP only.
                    'external_downloader': {'http': 'aria2c', 'default': 'native'},
                    'external_downloader_args': {'aria2c': ['-x', '4', '-s', '4', '-k', '1M',
                        '--max-tries=1', '--connect-timeout=10', '--timeout=15']},
                    'outtmpl': str(attempt_dir / Path(opts['outtmpl']).name),
                })
            try:
                with account_youtube_dl(attempt_opts) as ydl:
                    info = self._transfer_info(ydl, url, audio)
                if transport == 'aria2c':
                    # Publish only completed media; control/part files stay isolated.
                    for path in attempt_dir.glob(f'{task_id}.*'):
                        if path.suffix in ('.mp3', '.m4a', '.wav', '.ogg', '.mp4', '.mkv', '.webm'):
                            path.replace(directory / path.name)
                return info
            except yt_dlp.utils.DownloadError as error:
                original = (error.exc_info or (None, None, None))[1] or error.__cause__
                if isinstance(original, ProcessingCancelledError):
                    raise original
                message = str(error).lower()
                aria_failure = bool(re.search(r'aria2c\s+exited\s+with\s+code\s+\d+', message))
                if aria_failure:
                    self._aria2_failed = True
                native_failure = (bool(re.search(r'unable to download (?:video data|audio|media)|\[download\]\s+got error:', message))
                    and 'fragment' not in message
                    and bool(re.search(r'timeout|timed? out|connection reset|connection refused|remote end closed|incomplete\s*read|bytes read|content too short|network is unreachable|temporary failure in name resolution|http error 5\d\d', message)))
                # Restriction/cancellation/postprocessing errors cannot be repaired
                # by a second transport. Only an actual transfer failure switches.
                restricted = bool(re.search(r'\b(?:401|403|404|412|429)\b|cancel|sign in|private video|copyright|geo.restrict|ffmpeg|postprocess', message))
                retryable = aria_failure if transport == 'aria2c' else native_failure
                if index + 1 == len(transports) or restricted or not retryable:
                    if first_error is not None and aria_failure:
                        if self.platform == "youtube":
                            raise _classify_ytdlp_error(first_error, self.platform, opts.get("logger")) from None
                        raise VideoDownloadError(f'Native download failed: {first_error}. '
                            'The aria2c fallback also failed. Retry later or check the original source.') from error
                    raise
                first_error = error
                logger.warning('Download transport %s failed on %s; switching to %s',
                               transport, self.platform, transports[index + 1])
                if progress_callback:
                    progress_callback(0, f'{transport} download interrupted; switching to {transports[index + 1]}…')
            finally:
                # Failed/cancelled attempts must not leave hidden media behind
                # outside the task's ordinary cache/deletion paths.
                if transport == 'aria2c':
                    shutil.rmtree(attempt_dir, ignore_errors=True)

    def _download_task_media(self, url, task_id, quality, opts, directory, extensions, *, audio, progress_callback):
        # The identity includes the admitted task, the canonical source and the requested media profile.
        identity = json.dumps([self.media_owner, self.platform, url, quality, bool(audio)])
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()[:24]
        name = f"{task_id}.{fingerprint}"
        for extension in extensions:
            path = directory / f"{name}{extension}"
            if path.is_file() and path.stat().st_size > 0:
                if progress_callback:
                    progress_callback(1.0, "Using completed media for this source…")
                return path

        # A legacy filename or another attempt's partial data cannot satisfy this download.
        self._discard_aria2_partials(directory, task_id)
        with tempfile.TemporaryDirectory(prefix=f".{task_id}.media-", dir=directory) as staging:
            stage = Path(staging)
            opts["outtmpl"] = str(stage / f"{task_id}.%(ext)s")
            info = self._download_media(url, opts, stage, task_id, audio, progress_callback)
            if audio and info:
                self._last_info = info
            for extension in extensions:
                downloaded = stage / f"{task_id}{extension}"
                if downloaded.is_file() and downloaded.stat().st_size > 0:
                    if progress_callback:
                        progress_callback(1.0, "Media download complete")
                    finished = directory / f"{name}{extension}"
                    downloaded.replace(finished)
                    return finished
        return None

    def download_audio(self, url: str, task_id: str, quality: str = "medium",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        url = normalize_video_url(url, self.platform)
        bitrate = QUALITY_MAP.get(quality, "64")
        self._last_info = None
        opts = {}
        try:
            opts = self._get_base_opts()
            # Prefer smaller audio: worst acceptable quality first, fall back to best
            if quality == "fast":
                audio_fmt = "worstaudio[ext=m4a]/worstaudio/bestaudio[ext=m4a]/bestaudio/best"
            elif quality == "medium":
                audio_fmt = "bestaudio[ext=m4a][abr<=128]/bestaudio[abr<=128]/bestaudio[ext=m4a]/bestaudio/best"
            else:
                audio_fmt = "bestaudio[ext=m4a]/bestaudio/best"
            opts.update({
                "format": audio_fmt,
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": bitrate,
                }],
                "progress_hooks": self._make_progress_hook(progress_callback, "Downloading audio"),
            })
            return self._download_task_media(url, task_id, quality, opts, VIDEO_AUDIO_DIR,
                                             (".mp3", ".m4a", ".wav", ".ogg"),
                                             audio=True, progress_callback=progress_callback)
        except (VideoDownloadError, ProcessingCancelledError):
            raise
        except Exception as e:
            raise _classify_ytdlp_error(e, self.platform, opts.get("logger")) from None

    def get_last_download_info(self) -> Optional[VideoMetadata]:
        """Get metadata from the last download (useful when get_metadata fails)."""
        info = getattr(self, "_last_info", None)
        if not info:
            return None
        ch_url = info.get("channel_url") or info.get("uploader_url") or ""
        pub = publication_date(info)
        return VideoMetadata(
            title=info.get("title", ""),
            description=info.get("description", ""),
            thumbnail=self._best_thumbnail(info),
            duration=info.get("duration", 0) or 0,
            platform=self.platform,
            url=info.get("webpage_url", ""),
            tags=info.get("tags", []) or [],
            channel=info.get("channel") or info.get("uploader") or "",
            channel_url=ch_url,
            channel_avatar=self._channel_avatar(ch_url),
            published_at=pub,
        )

    def download_video(self, url: str, task_id: str, video_quality: str = "720",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        url = normalize_video_url(url, self.platform)
        opts = {}
        try:
            opts = self._get_base_opts()
            if video_quality == "best":
                vfmt = "bv*[ext=mp4]+ba[ext=m4a]/best[ext=mp4]/best"
            else:
                h = int(video_quality) if video_quality.isdigit() else 720
                vfmt = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/best[height<={h}]/best[ext=mp4]/best"
            opts.update({
                "format": vfmt,
                "merge_output_format": "mp4",
                "progress_hooks": self._make_progress_hook(progress_callback, "Downloading video"),
            })
            return self._download_task_media(url, task_id, video_quality, opts, VIDEO_DIR,
                                             (".mp4", ".mkv", ".webm"),
                                             audio=False, progress_callback=progress_callback)
        except (VideoDownloadError, ProcessingCancelledError):
            raise
        except Exception as e:
            raise _classify_ytdlp_error(e, self.platform, opts.get("logger")) from None

    def get_subtitles(self, url: str, task_id: str) -> Optional[list]:
        """Try to extract subtitles from the video platform."""
        try:
            url = normalize_video_url(url, self.platform)
            opts = self._get_base_opts()
            opts.update({
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": list(dict.fromkeys([getattr(self, "_source_language", "") or "en-orig", "en-orig", "zh-orig", "zh-Hans", "zh", "zh-CN", "ai-zh", "en"])),
                "subtitlesformat": "json3/srt/vtt/best",
                "skip_download": True,
            })
            with tempfile.TemporaryDirectory(prefix="platform-caption-") as directory:
                opts["outtmpl"] = str(Path(directory) / "source.%(ext)s")
                with account_youtube_dl(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                subtitles = (info or {}).get("requested_subtitles") or {}
                language = original_subtitle_language(info or {}, subtitles, getattr(self, '_source_language', ''))
                if not language or not re.fullmatch(r"[A-Za-z0-9-]{1,32}", language):
                    return None
                extension = subtitles[language].get("ext")
                return self._read_caption(Path(directory), language, extension)
        except Exception as e:
            logger.warning(f"Subtitle extraction failed: {e}")
            return None

    def _read_caption(self, directory: Path, language: str, extension: str | None) -> Optional[list]:
        parsers = {"json3": self._parse_json3, "srt": self._parse_srt, "vtt": _parse_vtt}
        if extension not in parsers:
            return None
        path = directory / f"source.{language}.{extension}"
        if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
            return None
        return parsers[extension](path)

    def _parse_json3(self, path: Path) -> Optional[list]:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        segments = []
        for event in data.get("events", []):
            segs = event.get("segs", [])
            text = "".join(s.get("utf8", "") for s in segs).strip()
            if text and text != "\n":
                start_ms = event.get("tStartMs", 0)
                dur_ms = event.get("dDurationMs", 0)
                segments.append({
                    "start": start_ms / 1000.0,
                    "end": (start_ms + dur_ms) / 1000.0,
                    "text": text,
                })
        return segments if segments else None

    def _parse_srt(self, path: Path) -> Optional[list]:
        content = path.read_text(encoding="utf-8")
        pattern = r"(\d+)\n(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})\n(.*?)(?=\n\n|\n\d+\n|$)"
        matches = re.findall(pattern, content, re.DOTALL)
        segments = []
        for _, start_time, end_time, text in matches:
            text = text.strip()
            if not text:
                continue

            def time_to_seconds(t):
                parts = t.replace(",", ".").split(":")
                return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])

            segments.append({
                "start": time_to_seconds(start_time),
                "end": time_to_seconds(end_time),
                "text": text,
            })
        return segments if segments else None


class BilibiliDownloader(YtdlpDownloader):
    def __init__(self, cookies: str = ""):
        super().__init__("bilibili", cookies)

    @staticmethod
    def _resolve_short_url(url: str) -> str:
        """Resolve share redirects before metadata extraction, without sending cookies."""
        import requests
        from urllib.parse import urljoin
        current = url
        for _ in range(4):
            parsed = urlparse(current)
            host = (parsed.hostname or '').lower()
            if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
                break
            # b23.tv can redirect to a localized video path (Bilibili overseas-transform locale list).
            if host in ('bilibili.com', 'www.bilibili.com', 'm.bilibili.com') and re.fullmatch(
                r'/(?:(?:zh-Hans|zh-Hant|en|th|vi|id|ja|ar|pt|es|tr|ru|ms)/)?video/(?:BV\w+|av\d+)/?', parsed.path
            ):
                return normalize_video_url(current, 'bilibili')
            if host not in ('b23.tv', 'www.b23.tv'):
                break
            try:
                response = requests.get(current, allow_redirects=False, stream=True, timeout=10,
                                        headers={'User-Agent': 'Mozilla/5.0'})
                try:
                    if response.status_code not in (301, 302, 303, 307, 308):
                        break
                    location = response.headers.get('Location')
                    if not location:
                        break
                    current = urljoin(current, location)
                finally:
                    response.close()
            except requests.RequestException as exc:
                raise VideoDownloadError('Bilibili share link could not be resolved. Retry or paste the full bilibili.com video URL.', 'PARTS_UNAVAILABLE') from exc
        raise VideoDownloadError('Bilibili share link could not be resolved. Retry or paste the full bilibili.com video URL.', 'PARTS_UNAVAILABLE')

    @staticmethod
    def _media_id(url, task_id):
        from bilibili_parts import selected_part
        return f'{task_id}-bp{selected_part(url) or 1}'

    def download_audio(self, url, task_id, quality='medium', progress_callback=None):
        return super().download_audio(url, self._media_id(url, task_id), quality, progress_callback)

    def download_video(self, url, task_id, video_quality='720', progress_callback=None):
        return super().download_video(url, self._media_id(url, task_id), video_quality, progress_callback)

    def get_subtitles(self, url, task_id):
        return super().get_subtitles(url, self._media_id(url, task_id))

    def resolve_parts(self, url: str) -> list:
        """Resolve the complete manifest before admitting any part of a collection.

        A failed API read is not evidence that the video contains only one part.
        Never silently fall back to yt-dlp's first-part metadata here.
        """
        self._manifest_metadata = None
        self._parts = None
        self._parts_failure = ''
        metadata = self.get_metadata(url)
        if self._parts is None and metadata and metadata.url != url:
            canonical = normalize_video_url(metadata.url, 'bilibili')
            if self._extract_bvid(canonical) or self._extract_aid(canonical):
                metadata = self.get_metadata(canonical)
        if not self._parts:
            raise VideoDownloadError(self._parts_failure or 'Could not read the complete Bilibili part list. Retry the request; no first-part-only result was accepted.', 'PARTS_UNAVAILABLE')
        # The same task immediately asks for the admitted part's metadata.
        # Reuse only this successful manifest and only for that exact part.
        from bilibili_parts import selected_part
        page = selected_part(self.resolved_url) or 1
        if metadata and page <= len(self._parts) and metadata.url == self.resolved_url:
            self._manifest_metadata = (self._parts[page - 1]['url'], metadata)
        return self._parts

    @staticmethod
    def _extract_bvid(url: str) -> Optional[str]:
        m = re.search(r'(BV[\w]+)', url)
        return m.group(1) if m else None

    @staticmethod
    def _extract_aid(url: str) -> Optional[str]:
        m = re.search(r'av(\d+)', url, re.IGNORECASE)
        return m.group(1) if m else None

    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        """Fetch metadata from Bilibili's public API, fall back to yt-dlp."""
        import requests

        normalized_url = normalize_video_url(url, "bilibili")
        snapshot = getattr(self, '_manifest_metadata', None)
        self._manifest_metadata = None
        if snapshot and snapshot[0] == normalized_url:
            return snapshot[1]
        if (urlparse(normalized_url).hostname or '').lower() in ('b23.tv', 'www.b23.tv'):
            normalized_url = self._resolve_short_url(normalized_url)
        self.resolved_url = normalized_url
        url = normalized_url
        page_num = 1
        try:
            parsed = urlparse(normalized_url)
            qs = parse_qs(parsed.query or "")
            page_num = int((qs.get("p") or ["1"])[0] or "1")
        except Exception:
            page_num = 1

        bvid = self._extract_bvid(url)
        aid = self._extract_aid(url)
        if not bvid and not aid:
            return super().get_metadata(url)

        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                "Referer": "https://www.bilibili.com/",
            }
            cookie_str = self.cookies
            if not cookie_str:
                try:
                    from cookie_manager import get_cookie_manager
                    cookie_str = get_cookie_manager().get_cookie("bilibili")
                except Exception:
                    pass
            if cookie_str:
                cookie_header = _netscape_cookie_header(cookie_str)
                if cookie_header:
                    headers["Cookie"] = cookie_header

            params = {"bvid": bvid} if bvid else {"aid": aid}
            resp = requests.get(
                "https://api.bilibili.com/x/web-interface/view",
                params=params, headers=headers, timeout=15,
            )
            if resp.status_code in (403, 412, 429):
                self._parts_failure = f'Bilibili part list request was rejected by the source (HTTP {resp.status_code}). Retry later; the complete list has not been confirmed.'
            data = resp.json()
            if data.get("code") != 0:
                logger.warning(f"Bilibili API returned code {data.get('code')}: {data.get('message')}")
                return super().get_metadata(url)

            d = data["data"]
            owner = d.get("owner", {})
            mid = owner.get("mid", "")
            pages = d.get("pages") or []
            from bilibili_parts import part_manifest
            self._parts = part_manifest(d, normalized_url)
            current_page = pages[page_num - 1] if 1 <= page_num <= len(pages) else {}

            thumbnail = d.get("pic", "")
            if thumbnail and thumbnail.startswith("http://"):
                thumbnail = thumbnail.replace("http://", "https://", 1)

            title = d.get("title", "")
            part_title = current_page.get("part") or ""
            if len(pages) > 1:
                title = f"{title} · P{page_num}/{len(pages)} {part_title}".strip()

            published_at = ""
            pub_ts = d.get("pubdate")
            if pub_ts:
                try:
                    from datetime import datetime, timezone
                    published_at = datetime.fromtimestamp(int(pub_ts), tz=timezone.utc).strftime("%Y-%m-%d")
                except Exception:
                    published_at = ""

            return VideoMetadata(
                title=title,
                description=d.get("desc", ""),
                thumbnail=thumbnail,
                duration=current_page.get("duration") or d.get("duration", 0) or 0,
                platform="bilibili",
                url=normalized_url,
                tags=[t.get("tag_name", "") for t in d.get("tag", []) if t.get("tag_name")],
                channel=owner.get("name", ""),
                channel_url=f"https://space.bilibili.com/{mid}" if mid else "",
                channel_avatar=owner.get("face", "").replace("http://", "https://", 1) if owner.get("face") else "",
                published_at=published_at,
            )
        except Exception as e:
            logger.warning(f"Bilibili API metadata failed: {e}, falling back to yt-dlp")
            return super().get_metadata(url)


class YoutubeDownloader(YtdlpDownloader):
    def __init__(self, cookies: str = ""):
        super().__init__("youtube", cookies)
        self._snapshot = None
        self._metadata_failure = None

    def fork_for_video(self):
        # Each branch has a separate yt-dlp instance and output directory.
        # The retained extraction is treated as read-only and copied on use.
        return copy(self)

    def _source_info(self, ydl, url: str):
        snapshot = self._snapshot
        if snapshot and snapshot[0] == url and time.time() < snapshot[1]:
            _, _, info, cookies = snapshot
            for cookie in cookies:
                ydl.cookiejar.set_cookie(copy(cookie))
            return deepcopy(info)

        info = ydl.extract_info(url, process=False, download=False)
        if (info and info.get("_type", "video") == "video" and info.get("id")
                and info.get("live_status") not in ("is_live", "is_upcoming", "post_live")):
            expiry = time.time() + 240
            for option in info.get("formats") or ():
                expires = parse_qs(urlparse(option.get("url") or "").query).get("expire", [""])[0]
                if expires.isascii() and expires.isdecimal() and len(expires) <= 12:
                    expiry = min(expiry, int(expires) - 60)
            try:
                snapshot_info = deepcopy(info)
            except (TypeError, ValueError):
                return info
            self._snapshot = (url, expiry, snapshot_info, tuple(copy(cookie) for cookie in ydl.cookiejar))
        return info

    def _extract_metadata_info(self, ydl, url: str):
        self._metadata_failure = None
        info = self._source_info(ydl, url)
        return ydl.process_ie_result(info, download=False) if info else None

    def _transfer_info(self, ydl, url: str, audio: bool):
        info = self._source_info(ydl, url)
        return ydl.process_ie_result(info, download=True) if info else None

    def get_subtitles(self, url: str, task_id: str) -> Optional[list]:
        url = normalize_video_url(url, self.platform)
        failure = self._metadata_failure
        if failure and failure[0] == url and failure[1].error_code not in {
            "YOUTUBE_TIMEOUT", "YOUTUBE_NETWORK_ERROR", "DOWNLOAD_FAILED", "FORMAT_UNAVAILABLE",
        }:
            # Don't repeat extraction or start optional media for a terminal source restriction.
            raise failure[1]
        try:
            opts = self._get_base_opts()
            opts.update(socket_timeout=min(opts["socket_timeout"], 15), retries=1, extractor_retries=1)
            with tempfile.TemporaryDirectory(prefix="youtube-caption-") as directory:
                opts.update(
                    writesubtitles=True, writeautomaticsub=False,
                    subtitlesformat="json3/vtt/srt", skip_download=True, ignore_no_formats_error=True,
                    outtmpl=str(Path(directory) / "source.%(ext)s"),
                )
                with account_youtube_dl(opts) as ydl:
                    info = self._source_info(ydl, url)
                    if not info or info.get("_type", "video") != "video":
                        return None
                    language, formats = _original_youtube_caption(info)
                    if not formats:
                        return None
                    # yt-dlp still handles impersonation, headers and authenticated requests.
                    info["subtitles"] = {language: formats}
                    info["automatic_captions"] = {}
                    ydl.params["subtitleslangs"] = [re.escape(language)]
                    delivered = ydl.process_ie_result(info, download=True)
                track = (delivered.get("requested_subtitles") or {}).get(language) if delivered else None
                extension = track.get("ext") if track else None
                segments = self._read_caption(Path(directory), language, extension)
                if segments and self._caption_covers_source(segments, info.get("duration")):
                    return segments
        except (VideoDownloadError, ProcessingCancelledError):
            raise
        except Exception as error:
            logger.info("YouTube caption unavailable: %s", type(error).__name__)
        return None

    @staticmethod
    def _caption_covers_source(segments: list, duration: Optional[float]) -> bool:
        """Fall back to speech recognition when the caption stops far before the media ends."""
        end = max(segment["end"] for segment in segments)
        if not duration:
            return end > 0
        tail_limit = min(120, max(5, duration * 0.12))
        return end > 0 and segments[0]["start"] <= tail_limit and duration - tail_limit <= end <= duration + 5


class DouyinDownloader(BaseDownloader):
    """Downloader for Douyin/TikTok videos using HTTP requests."""

    def __init__(self, cookies: str = ""):
        if not cookies:
            try:
                from cookie_manager import get_cookie_manager
                cookies = get_cookie_manager().get_cookie("douyin")
            except Exception:
                pass
        self.cookies = cookies
        self.browser_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        }
        self.headers = {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1",
            "Referer": "https://www.douyin.com/",
        }
        cookie_header = self._cookie_header()
        if cookie_header:
            self.headers["Cookie"] = cookie_header

    def _cookie_header(self) -> str:
        pairs = []
        for line in (self.cookies or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5]:
                pairs.append(f"{parts[5]}={parts[6]}")
        return "; ".join(pairs)

    def _cookiefile_path(self) -> Optional[str]:
        if not self.cookies:
            return None
        try:
            cookie_file = DATA_DIR / "douyin_cookies.txt"
            cookie_file.write_text(self.cookies, encoding="utf-8")
            return str(cookie_file)
        except Exception:
            return None

    @staticmethod
    def _normalize_playwright_expires(raw_expires: str) -> Optional[int]:
        """Normalize cookie expiry into a Playwright-compatible Unix timestamp.

        Some imported browser cookies arrive as Chromium/WebKit timestamps
        (microseconds since 1601) instead of Unix seconds. Playwright rejects
        those giant values directly.
        """
        try:
            exp = int(float(raw_expires))
        except Exception:
            return None

        if exp == -1:
            return -1
        if exp <= 0:
            return None

        # Normal Unix timestamp in seconds.
        if exp <= 253402300799:
            return exp

        # Chromium/WebKit timestamp: microseconds since 1601-01-01.
        unix_from_chromium = int(exp / 1_000_000 - 11644473600)
        if 0 < unix_from_chromium <= 253402300799:
            return unix_from_chromium

        return None

    def _playwright_cookies(self) -> list[dict]:
        cookies = []
        for line in (self.cookies or "").splitlines():
            line = line.strip()
            if not line:
                continue
            http_only = False
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
                http_only = True
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, _, path, secure, expires, name, value = parts[:7]
            if not name:
                continue
            cookie = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path or "/",
                "secure": (secure or "").upper() == "TRUE",
            }
            if http_only:
                cookie["httpOnly"] = True
            normalized_expires = self._normalize_playwright_expires(expires)
            if normalized_expires is not None:
                cookie["expires"] = normalized_expires
            cookies.append(cookie)
        return cookies

    def _browser_probe(self, url: str) -> dict:
        """Use a real browser context as a fallback when yt-dlp is blocked."""
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            logger.warning(f"Playwright unavailable for Douyin fallback: {e}")
            return {}

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(user_agent=self.browser_headers["User-Agent"])
                cookies = self._playwright_cookies()
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()
                detail_holder = {}

                def on_response(resp):
                    if "/aweme/v1/web/aweme/detail/" in resp.url:
                        try:
                            data = resp.json()
                            detail_holder["detail"] = data.get("aweme_detail", {})
                        except Exception:
                            pass

                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(5000)

                video_url = ""
                thumbnail = ""
                duration = 0.0
                audio_url = ""
                author = {}
                detail = detail_holder.get("detail") or {}
                video = detail.get("video", {}) if isinstance(detail, dict) else {}
                if video:
                    video_url = (
                        (video.get("play_addr_h264") or {}).get("url_list", [""])[0]
                        or (video.get("play_addr") or {}).get("url_list", [""])[0]
                        or (video.get("download_addr") or {}).get("url_list", [""])[0]
                    )
                    thumbnail = (video.get("cover") or {}).get("url_list", [""])[0]
                    duration = float(video.get("duration", 0) or 0) / 1000.0
                    author = detail.get("author", {}) or {}
                    audio_tracks = video.get("bit_rate_audio") or []
                    if audio_tracks:
                        best_audio = max(
                            audio_tracks,
                            key=lambda x: (x.get("audio_meta", {}) or {}).get("bitrate", 0),
                        )
                        audio_urls = (best_audio.get("audio_meta", {}) or {}).get("url_list", {}) or {}
                        audio_url = (
                            audio_urls.get("main_url")
                            or audio_urls.get("backup_url")
                            or audio_urls.get("fallback_url")
                            or ""
                        )

                if page.locator("video").count():
                    if not video_url:
                        video_url = page.locator("video").first.evaluate(
                            """(el) => el.currentSrc || el.src ||
                            (el.querySelector('source') && el.querySelector('source').src) || ''"""
                        )
                    if not thumbnail:
                        thumbnail = page.locator("video").first.evaluate("(el) => el.poster || ''")
                    if not duration:
                        try:
                            duration = float(page.locator("video").first.evaluate("(el) => el.duration || 0") or 0)
                        except Exception:
                            duration = 0.0

                if not thumbnail and page.locator('meta[property="og:image"]').count():
                    thumbnail = page.locator('meta[property="og:image"]').first.get_attribute("content") or ""

                title = (detail.get("desc") if isinstance(detail, dict) else "") or (page.title() or "").strip()
                if title.endswith(" - 抖音"):
                    title = title[:-5].strip()

                result = {
                    "page_url": page.url,
                    "video_url": video_url,
                    "audio_url": audio_url,
                    "title": title or "Douyin Video",
                    "thumbnail": thumbnail,
                    "duration": duration,
                    "channel": author.get("nickname", ""),
                    "channel_url": f"https://www.douyin.com/user/{author.get('sec_uid', '')}" if author.get("sec_uid") else "",
                }
                browser.close()
                return result
        except Exception as e:
            logger.warning(f"Douyin browser fallback failed: {e}")
            return {}

    def _download_browser_video(
        self,
        page_url: str,
        video_url: str,
        output_path: Path,
        progress_callback: ProgressCallback = None,
    ) -> Optional[Path]:
        import requests

        headers = {
            "User-Agent": self.browser_headers["User-Agent"],
            "Referer": page_url or "https://www.douyin.com/",
        }
        try:
            with requests.get(video_url, headers=headers, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", "0") or 0)
                downloaded = 0
                with open(output_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback and total > 0:
                            pct = min(downloaded / total, 1.0)
                            progress_callback(pct, f"Downloading video... {pct:.0%}")
            return output_path if output_path.exists() else None
        except Exception as e:
            logger.warning(f"Douyin browser video download failed: {e}")
            return None

    def _probe_media_streams(self, media_path: Path) -> dict:
        try:
            result = run_media_process(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(media_path)],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            data = json.loads(result.stdout or "{}")
            streams = data.get("streams") or []
            return {
                "has_audio": any(s.get("codec_type") == "audio" for s in streams),
                "has_video": any(s.get("codec_type") == "video" for s in streams),
            }
        except Exception:
            return {"has_audio": False, "has_video": False}

    def _has_usable_cached_video(self, media_path: Path) -> bool:
        if not media_path.exists():
            return False
        streams = self._probe_media_streams(media_path)
        return bool(streams.get("has_video") and streams.get("has_audio"))

    def _merge_browser_audio(self, video_path: Path, audio_url: str, page_url: str, task_id: str) -> Optional[Path]:
        import requests

        audio_path = VIDEO_DIR / f"{task_id}.douyin-audio.m4a"
        merged_path = VIDEO_DIR / f"{task_id}.merged.mp4"
        headers = {
            "User-Agent": self.browser_headers["User-Agent"],
            "Referer": page_url or "https://www.douyin.com/",
        }
        try:
            with requests.get(audio_url, headers=headers, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                with open(audio_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if chunk:
                            f.write(chunk)

            run_media_process(
                [
                    FFMPEG_PATH, "-y",
                    "-i", str(video_path),
                    "-i", str(audio_path),
                    "-c:v", "copy",
                    "-c:a", "aac",
                    str(merged_path),
                ],
                capture_output=True,
                timeout=600,
                check=True,
            )
            if merged_path.exists():
                try:
                    video_path.unlink(missing_ok=True)
                except Exception:
                    pass
                merged_path.replace(video_path)
                return video_path
        except Exception as e:
            logger.warning(f"Douyin audio merge fallback failed: {e}")
        finally:
            try:
                audio_path.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                merged_path.unlink(missing_ok=True)
            except Exception:
                pass
        return None

    def _extract_video_id(self, url: str) -> Optional[str]:
        match = re.search(r'/video/(\d+)', url)
        if match:
            return match.group(1)
        # Handle short URLs by following redirect
        try:
            import requests
            resp = requests.head(url, allow_redirects=True, timeout=10, headers=self.headers)
            match = re.search(r'/video/(\d+)', resp.url)
            if match:
                return match.group(1)
        except Exception:
            pass
        try:
            import requests
            resp = requests.get(url, allow_redirects=True, timeout=15, headers=self.headers)
            match = re.search(r'/video/(\d+)', resp.url)
            if match:
                return match.group(1)
        except Exception:
            pass
        return None

    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        try:
            url = normalize_video_url(url, "douyin")
            import requests
            video_id = self._extract_video_id(url)
            if not video_id:
                return VideoMetadata(title="Douyin Video", platform="douyin", url=url)

            api_url = f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={video_id}"
            resp = requests.get(api_url, headers=self.headers, timeout=15)
            if resp.status_code == 200 and resp.text.strip():
                data = resp.json()
                detail = data.get("aweme_detail", {})
                author = detail.get("author", {})
                return VideoMetadata(
                    title=detail.get("desc", "Douyin Video"),
                    thumbnail=detail.get("video", {}).get("cover", {}).get("url_list", [""])[0],
                    duration=detail.get("video", {}).get("duration", 0) / 1000.0,
                    platform="douyin",
                    url=url,
                    channel=author.get("nickname", ""),
                    channel_url=f"https://www.douyin.com/user/{author.get('sec_uid', '')}" if author.get("sec_uid") else "",
                )
            probe = self._browser_probe(url)
            return VideoMetadata(
                title=probe.get("title") or "Douyin Video",
                thumbnail=probe.get("thumbnail", ""),
                duration=probe.get("duration", 0) or 0,
                platform="douyin",
                url=probe.get("page_url") or url,
                channel=probe.get("channel", ""),
                channel_url=probe.get("channel_url", ""),
            )
        except Exception as e:
            logger.error(f"Douyin metadata error: {e}")
            probe = self._browser_probe(url)
            return VideoMetadata(
                title=probe.get("title") or "Douyin Video",
                thumbnail=probe.get("thumbnail", ""),
                duration=probe.get("duration", 0) or 0,
                platform="douyin",
                url=probe.get("page_url") or url,
                channel=probe.get("channel", ""),
                channel_url=probe.get("channel_url", ""),
            )

    def download_audio(self, url: str, task_id: str, quality: str = "medium",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        video_path = self.download_video(url, task_id, progress_callback=progress_callback)
        if not video_path:
            return None
        audio_path = self._extract_audio(video_path, task_id, quality)
        if audio_path:
            return audio_path

        # Self-heal old cached fallback files that contained only a silent preview clip.
        streams = self._probe_media_streams(video_path)
        if not streams.get("has_audio"):
            try:
                video_path.unlink(missing_ok=True)
            except Exception:
                pass
            bad_audio = VIDEO_AUDIO_DIR / f"{task_id}.mp3"
            try:
                bad_audio.unlink(missing_ok=True)
            except Exception:
                pass
            redownloaded = self.download_video(url, task_id, progress_callback=progress_callback)
            if redownloaded:
                return self._extract_audio(redownloaded, task_id, quality)
        return None

    def download_video(self, url: str, task_id: str, video_quality: str = "720",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        url = normalize_video_url(url, "douyin")
        output_path = VIDEO_DIR / f"{task_id}.mp4"
        if output_path.exists():
            if self._has_usable_cached_video(output_path):
                return output_path
            try:
                output_path.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            if video_quality == "best":
                vfmt = "best"
            else:
                h = int(video_quality) if video_quality.isdigit() else 720
                vfmt = f"best[height<={h}]/best"
            opts = {
                "format": vfmt,
                "outtmpl": str(VIDEO_DIR / f"{task_id}.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
                "http_headers": self.browser_headers,
            }
            cookiefile = self._cookiefile_path()
            if cookiefile:
                opts["cookiefile"] = cookiefile
            with account_youtube_dl(opts) as ydl:
                ydl.download([url])
            if output_path.exists():
                if self._has_usable_cached_video(output_path):
                    return output_path
                try:
                    output_path.unlink(missing_ok=True)
                except Exception:
                    pass
            for f in VIDEO_DIR.glob(f"{task_id}.*"):
                if f.suffix in (".mp4", ".mkv", ".webm"):
                    if self._has_usable_cached_video(f):
                        return f
                    try:
                        f.unlink(missing_ok=True)
                    except Exception:
                        pass
        except VideoDownloadError:
            raise
        except Exception as e:
            logger.warning(f"Douyin yt-dlp download failed, trying browser fallback: {e}")
            probe = self._browser_probe(url)
            video_url = probe.get("video_url", "")
            if video_url:
                if progress_callback:
                    progress_callback(0.02, "yt-dlp blocked by Douyin, switching to browser fallback...")
                downloaded = self._download_browser_video(
                    probe.get("page_url") or url,
                    video_url,
                    output_path,
                    progress_callback,
                )
                if downloaded:
                    streams = self._probe_media_streams(downloaded)
                    if not streams.get("has_audio") and probe.get("audio_url"):
                        merged = self._merge_browser_audio(
                            downloaded,
                            probe.get("audio_url", ""),
                            probe.get("page_url") or url,
                            task_id,
                        )
                        if merged:
                            return merged
                    return downloaded
            logger.error(f"Douyin video download failed: {e}")
            raise _classify_ytdlp_error(e, "douyin")
        return None

    def _extract_audio(self, video_path: Path, task_id: str, quality: str) -> Optional[Path]:
        output_path = VIDEO_AUDIO_DIR / f"{task_id}.mp3"
        if output_path.exists():
            return output_path
        bitrate = QUALITY_MAP.get(quality, "64")
        try:
            cmd = [
                FFMPEG_PATH, "-i", str(video_path),
                "-vn", "-acodec", "libmp3lame", "-ab", f"{bitrate}k",
                "-y", str(output_path),
            ]
            run_media_process(cmd, capture_output=True, timeout=300, check=True)
            return output_path if output_path.exists() else None
        except Exception as e:
            logger.error(f"Audio extraction failed: {e}")
            return None


class KuaishouDownloader(BaseDownloader):
    """Downloader for Kuaishou videos."""

    def __init__(self, cookies: str = ""):
        if not cookies:
            try:
                from cookie_manager import get_cookie_manager
                cookies = get_cookie_manager().get_cookie("kuaishou")
            except Exception:
                pass
        self.cookies = cookies
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.kuaishou.com/",
        }
        if cookies:
            self.headers["Cookie"] = cookies

    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        return VideoMetadata(title="Kuaishou Video", platform="kuaishou", url=url)

    def download_audio(self, url: str, task_id: str, quality: str = "medium",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        video_path = self.download_video(url, task_id, progress_callback=progress_callback)
        if not video_path:
            return None
        return self._extract_audio(video_path, task_id, quality)

    def download_video(self, url: str, task_id: str, video_quality: str = "720",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        output_path = VIDEO_DIR / f"{task_id}.mp4"
        if output_path.exists():
            return output_path
        try:
            if video_quality == "best":
                vfmt = "best"
            else:
                h = int(video_quality) if video_quality.isdigit() else 720
                vfmt = f"best[height<={h}]/best"
            opts = {
                "format": vfmt,
                "outtmpl": str(VIDEO_DIR / f"{task_id}.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
            }
            with account_youtube_dl(opts) as ydl:
                ydl.download([url])
            if output_path.exists():
                return output_path
            for f in VIDEO_DIR.glob(f"{task_id}.*"):
                if f.suffix in (".mp4", ".mkv", ".webm"):
                    return f
        except VideoDownloadError:
            raise
        except Exception as e:
            logger.error(f"Kuaishou video download failed: {e}")
            raise _classify_ytdlp_error(e, "kuaishou")
        return None

    def _extract_audio(self, video_path: Path, task_id: str, quality: str) -> Optional[Path]:
        output_path = VIDEO_AUDIO_DIR / f"{task_id}.mp3"
        if output_path.exists():
            return output_path
        bitrate = QUALITY_MAP.get(quality, "64")
        try:
            cmd = [
                FFMPEG_PATH, "-i", str(video_path),
                "-vn", "-acodec", "libmp3lame", "-ab", f"{bitrate}k",
                "-y", str(output_path),
            ]
            run_media_process(cmd, capture_output=True, timeout=300, check=True)
            return output_path if output_path.exists() else None
        except Exception as e:
            logger.error(f"Audio extraction failed: {e}")
            return None


class LocalVideoHandler(BaseDownloader):
    """Handler for locally uploaded video files."""

    def get_metadata(self, url: str) -> Optional[VideoMetadata]:
        from screenshot_extractor import extract_embedded_thumbnail

        file_path = Path(url)
        if not file_path.exists():
            return None
        title = file_path.stem
        duration = 0
        thumbnail = extract_embedded_thumbnail(str(file_path), file_path.stem)
        try:
            cmd = [
                FFMPEG_PATH, "-i", str(file_path),
                "-f", "null", "-",
            ]
            result = run_media_process(cmd, capture_output=True, text=True, timeout=30)
            duration_match = re.search(r"Duration: (\d+):(\d+):(\d+)\.(\d+)", result.stderr)
            if duration_match:
                h, m, s, _ = duration_match.groups()
                duration = int(h) * 3600 + int(m) * 60 + int(s)
        except Exception:
            pass
        return VideoMetadata(
            title=title,
            thumbnail=thumbnail or "",
            duration=duration,
            platform="local",
            url=str(file_path),
        )

    def download_audio(self, url: str, task_id: str, quality: str = "medium",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        file_path = Path(url)
        if not file_path.exists():
            return None
        output_path = VIDEO_AUDIO_DIR / f"{task_id}.mp3"
        if output_path.exists():
            return output_path
        bitrate = QUALITY_MAP.get(quality, "64")
        try:
            cmd = [
                FFMPEG_PATH, "-i", str(file_path),
                "-vn", "-acodec", "libmp3lame", "-ab", f"{bitrate}k",
                "-y", str(output_path),
            ]
            run_media_process(cmd, capture_output=True, timeout=600, check=True)
            return output_path if output_path.exists() else None
        except Exception as e:
            logger.error(f"Audio extraction failed: {e}")
            return None

    def download_video(self, url: str, task_id: str, video_quality: str = "720",
                       progress_callback: ProgressCallback = None) -> Optional[Path]:
        file_path = Path(url)
        if not file_path.exists():
            return None
        if progress_callback:
            progress_callback(1.0, "Using uploaded local video file...")
        # Reuse the uploaded source file directly instead of copying the full video
        # into the task directory again. FFmpeg and screenshot extraction can read
        # the original file path, which avoids an extra large-file disk copy.
        return file_path


def get_downloader(platform: str, cookies: str = "") -> BaseDownloader:
    """Factory to get the appropriate downloader for a platform."""
    if platform in ('twitter','substack','web'):
        from social_downloader import SocialLinkDownloader
        return SocialLinkDownloader(platform)
    downloaders = {
        "bilibili": lambda: BilibiliDownloader(cookies),
        "youtube": lambda: YoutubeDownloader(cookies),
        "douyin": lambda: DouyinDownloader(cookies),
        "kuaishou": lambda: KuaishouDownloader(cookies),
        "local": lambda: LocalVideoHandler(),
    }
    factory = downloaders.get(platform)
    if not factory:
        raise ValueError(f"Unsupported platform: {platform}")
    return factory()


def check_ffmpeg() -> dict:
    """Check if FFmpeg is available and return version info."""
    try:
        result = run_media_process(
            [FFMPEG_PATH, "-version"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            version_line = result.stdout.split("\n")[0] if result.stdout else "unknown"
            return {"available": True, "version": version_line, "path": FFMPEG_PATH}
        return {"available": False, "error": "FFmpeg version check failed"}
    except FileNotFoundError:
        return {"available": False, "error": "FFmpeg not found in PATH"}
    except Exception:
        return {"available": False, "error": "Version check unavailable"}


def check_ytdlp() -> dict:
    """Check if yt-dlp is available."""
    try:
        return {"available": True, "version": yt_dlp.version.__version__}
    except Exception:
        return {"available": False, "error": "Version check unavailable"}
