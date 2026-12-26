"""One encrypted temporary bundle. Never publish a release or store plaintext in Git."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit
import zipfile

import requests

REPO = 'aaronsxzhao/xyz_transcript_download'
TAG = 'xyz-private-temporary'
TITLE = 'Temporary encrypted recovery data (never publish)'
ASSET = re.compile(r'xyz-backup-([a-f0-9]{64})\.zip\.age')
API = f'https://api.github.com/repos/{REPO}/releases'
UPLOAD = f'https://uploads.github.com/repos/{REPO}/releases'
CHUNK = 1024 * 1024


def require_main():
    if os.getenv('GITHUB_REPOSITORY') != REPO or os.getenv('GITHUB_REF') != 'refs/heads/main':
        raise RuntimeError('Only trusted main may manage temporary backups')


def recipient():
    from pyrage import x25519
    require_main()
    if os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch' or os.getenv('CONFIRM_BACKUP') != 'true':
        raise RuntimeError('Manual backup authorization required')
    return x25519.Recipient.from_str(os.environ['BACKUP_AGE_RECIPIENT'])


def request(method, path='', *, binary=False, upload=False, **options):
    require_main()
    token = os.environ['BACKUP_GITHUB_TOKEN']
    if not token:
        raise RuntimeError('Missing backup access')
    headers = {'Authorization': 'Bearer ' + token,
               'Accept': 'application/octet-stream' if binary else 'application/vnd.github+json'}
    if upload:
        headers['Content-Type'] = 'application/octet-stream'
    result = requests.request(method, (UPLOAD if upload else API) + path, headers=headers,
                              allow_redirects=False, stream=binary, timeout=(10, 120), **options)
    if binary and result.status_code == 302:
        # GitHub also serves direct 200 responses. Never forward the token to a CDN.
        location = result.headers['Location']
        result.close()
        url = urlsplit(location)
        if url.scheme != 'https' or not (url.hostname or '').endswith('.githubusercontent.com'):
            raise RuntimeError('Unexpected asset redirect')
        result = requests.get(location, stream=True, allow_redirects=False, timeout=(10, 120))
    expected = {'POST': 201, 'GET': 200, 'DELETE': 204}[method]
    if result.status_code != expected:
        result.close()
        raise RuntimeError(f'GitHub backup HTTP {result.status_code}')
    if binary:
        return result
    with result:
        return result.json() if method != 'DELETE' else None


def pages(path):
    page = 1
    while True:
        rows = request('GET', path, params={'page': page, 'per_page': 100})
        if not isinstance(rows, list):
            raise RuntimeError('Invalid release listing')
        yield from rows
        if len(rows) < 100:
            return
        page += 1


def check_draft(row):
    if (row['draft'] is not True or row['tag_name'] != TAG or row['name'] != TITLE
            or row['author']['login'] != 'github-actions[bot]'):
        raise RuntimeError('Backup draft identity changed')
    return int(row['id'])


def draft(create=False):
    rows = [r for r in pages('') if r['tag_name'] == TAG or r['name'] == TITLE]
    if not rows:
        if not create:
            return None
        rows = [request('POST', json={'draft': True, 'tag_name': TAG, 'name': TITLE,
                                     'target_commitish': 'main'})]
    if len(rows) != 1:
        raise RuntimeError('Ambiguous backup destination')
    return check_draft(rows[0])


def inventory(release):
    if check_draft(request('GET', f'/{release}')) != release:
        raise RuntimeError('Unexpected draft')
    rows = [r for r in pages(f'/{release}/assets') if ASSET.fullmatch(r['name'])]
    if any(r['state'] != 'uploaded' or r['uploader']['login'] != 'github-actions[bot]'
           or r['size'] <= 0 for r in rows):
        raise RuntimeError('Unverified backup in draft')
    # GitHub increments download_count during verification. Compare stable fields only.
    rows = [{k: row[k] for k in ('name', 'id', 'created_at', 'size')} for row in rows]
    return sorted(rows, key=lambda r: (datetime.fromisoformat(r['created_at'].replace('Z', '+00:00')),
                                       int(r['id'])), reverse=True)


def verify(asset):
    expected = ASSET.fullmatch(asset['name'])[1]
    digest = hashlib.sha256()
    size = 0
    with request('GET', f"/assets/{int(asset['id'])}", binary=True) as response:
        for data in response.iter_content(CHUNK):
            digest.update(data)
            size += len(data)
    if digest.hexdigest() != expected or size != asset['size']:
        raise RuntimeError('Backup readback failed')


def retain_latest(release, new_name=None):
    if release is None:
        return 0
    rows = inventory(release)
    if new_name and (not rows or rows[0]['name'] != new_name):
        raise RuntimeError('New backup missing or superseded')
    if new_name or len(rows) > 1:
        verify(rows[0])
    if len(rows) < 2:
        return 0
    # The verified copy must still exist before retiring each older copy.
    for i, old in enumerate(rows[1:], start=1):
        if inventory(release) != rows[:1] + rows[i:]:
            raise RuntimeError('Backup inventory changed')
        request('DELETE', f"/assets/{int(old['id'])}")
    if inventory(release) != rows[:1]:
        raise RuntimeError('Backup retention verification failed')
    return len(rows) - 1


def store(archive):
    import pyrage
    key = recipient()
    with tempfile.TemporaryDirectory() as directory:
        encrypted = Path(directory) / 'encrypted.age'
        pyrage.encrypt_file(str(archive), str(encrypted), [key])
        with encrypted.open('rb') as content:
            digest = hashlib.file_digest(content, 'sha256').hexdigest()
        name = f'xyz-backup-{digest}.zip.age'
        release = draft(create=True)
        inventory(release)
        with encrypted.open('rb') as content:
            uploaded = request('POST', f'/{release}/assets', upload=True,
                               params={'name': name}, data=content)
        if uploaded['name'] != name or uploaded['state'] != 'uploaded':
            raise RuntimeError('Backup upload failed')
        retain_latest(release, name)


class RepairBundle:
    """Every replacement includes all recovery material from this invocation."""

    def __init__(self):
        self.entries = {}

    def add(self, path, data, metadata=None):
        if path.startswith('/') or '..' in path.split('/') or path in self.entries:
            raise RuntimeError('Invalid repair entry')
        self.entries[path] = data
        if metadata is not None:
            self.entries[path + '.meta'] = json.dumps(metadata).encode()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'repair.zip'
            with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
                for key, value in self.entries.items():
                    archive.writestr(key, value)
            with zipfile.ZipFile(target) as archive:
                if archive.testzip() or any(archive.read(k) != v for k, v in self.entries.items()):
                    raise RuntimeError('Invalid repair bundle')
            store(target)


if __name__ == '__main__':
    try:
        require_main()
        if os.getenv('GITHUB_EVENT_NAME') not in ('workflow_dispatch', 'schedule'):
            raise RuntimeError('Unsupported event')
        print(json.dumps({'removed': retain_latest(draft()), 'verified': 1}))
    except Exception:
        raise SystemExit('Temporary backup retention failed. Check the private draft.')
