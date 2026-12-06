"""Bounded YouTube verification in the normal account/runtime trust boundary."""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs
from youtube_errors import MESSAGES as FAILURE_MESSAGES, failure_category

DEFAULT_VIDEO = 'https://www.youtube.com/watch?v=BaW_jenozKc'
MAX_SECONDS = 40
SAMPLE_BYTES = 65536

MESSAGES = {
    **FAILURE_MESSAGES,
    'ok': 'Video information and a media sample were downloaded successfully from this server.',
    'timeout': 'Verification exceeded its time limit. Check the server connection and retry later.',
}


def video_url(value):
    value = (value or DEFAULT_VIDEO).strip()
    try:
        parsed = urlparse(value)
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port:
            raise ValueError()
        if parsed.hostname in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}:
            ident = parse_qs(parsed.query).get('v', [''])[0] if parsed.path == '/watch' else parsed.path.split('/')[2] if re.fullmatch(r'/(?:shorts|live|embed)/[^/]+/?', parsed.path) else ''
        elif parsed.hostname == 'youtu.be':
            ident = parsed.path.strip('/')
        else:
            raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', ident): raise ValueError()
        return 'https://www.youtube.com/watch?v=' + ident
    except (ValueError, IndexError):
        raise ValueError('Enter a valid HTTPS YouTube video URL (not a channel or playlist).') from None


def verify_saved_cookie(owner, url):
    """Read only this account's saved cookie; never return or log its value."""
    from cookie_manager import get_cookie_manager
    started = time.monotonic()
    report = {'reference': str(uuid.uuid4()), 'checked_at': datetime.now(timezone.utc).isoformat(),
              'revision': os.environ.get('APP_REVISION', 'unknown'), 'cookie_present': False,
              'metadata_ok': False, 'download_ok': False, 'sample_bytes': 0,
              'stage': 'cookie', 'code': 'extractor_error', 'runtime': {}}
    try:
        cookie = get_cookie_manager(owner).get_cookie('youtube', strict=True)
    except Exception:
        cookie = None
        report['code'] = 'storage_unavailable'
    if cookie is not None:
        report['cookie_present'] = bool(cookie)
        if not cookie:
            report['code'] = 'missing_cookie'
        else:
            try:
                report.update(run_probe(url, cookie, timeout=max(1, min(MAX_SECONDS, 45 - (time.monotonic() - started)))))
            except Exception:
                report.update(code='extractor_error', stage='startup')
    report['elapsed_seconds'] = round(time.monotonic() - started, 2)
    report['message'] = MESSAGES.get(report['code'], MESSAGES['extractor_error'])
    # Whitelisted summary only: no user URL, title, cookie, exception, or media URL.
    from logger import get_logger
    get_logger('youtube_diagnostics').info('YouTube verification %s', json.dumps(report))
    return report


def run_probe(url, cookie, *, timeout=MAX_SECONDS):
    """Kill the probe process group at the deadline, including any JS children."""
    with tempfile.TemporaryDirectory(prefix='youtube-verify-') as directory:
        process = subprocess.Popen([sys.executable, '-m', 'api.youtube_diagnostic_worker'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True, env={**os.environ, 'TMPDIR': directory})
        try:
            stdout, _ = process.communicate(json.dumps({'url': url, 'cookie': cookie}), timeout=timeout)
        except subprocess.TimeoutExpired:
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            stdout, _ = process.communicate()
            result = _last_result(stdout)
            result.update(code='timeout', download_ok=False)
            return result
        result = _last_result(stdout)
        if process.returncode: result.update(code='extractor_error', download_ok=False)
        return result


def _last_result(output):
    result = {'stage': 'startup', 'code': 'extractor_error'}
    for line in output.splitlines():
        try: row = json.loads(line)
        except ValueError: continue
        if isinstance(row, dict) and row.get('youtube_probe') is True:
            result = {key: row[key] for key in ('stage', 'code', 'metadata_ok', 'download_ok', 'sample_bytes', 'runtime') if key in row}
    return result
