"""Manual temporary GitHub backup or digest-bound cleanup of legacy Storage files."""
import contextlib
import io
import json
import logging
import os
import re
import sys
import zipfile
import tempfile
import hashlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
TABLES = ('podcasts', 'episodes', 'transcripts', 'summaries', 'summary_key_points',
          'transcript_segments', 'video_tasks', 'video_task_versions', 'user_settings', 'processing_jobs',
          'content_updates', 'episode_source_access')
BUCKET = 'application-backups'
_PHASE = 0


def rows(client, table):
    offset = 0
    while True:
        query = client.table(table).select('*')
        keys = {'user_settings':('user_id',),'content_updates':('user_id','item_key'),'episode_source_access':('user_id','eid')}.get(table,('id',))
        for key in keys: query = query.order(key)
        page = query.range(offset, offset + 99).execute().data
        if not isinstance(page, list):
            raise RuntimeError('Incomplete database snapshot')
        yield from page
        if len(page) < 100:
            break
        offset += len(page)


def backup():
    from scripts import github_backup
    github_backup.recipient()  # Fail before exporting any data if no owner key was supplied.
    from api.supabase_client import get_supabase_admin_client
    from screenshot_extractor import _iter_bucket_objects
    client = get_supabase_admin_client()
    global _PHASE
    _PHASE = 1
    counts = {}; media = 0
    with tempfile.TemporaryDirectory() as directory:
        archive_path = Path(directory)/'backup.zip'
        with zipfile.ZipFile(archive_path, 'w', zipfile.ZIP_DEFLATED) as archive:
            for table in TABLES:
                count = 0
                with archive.open(f'database/{table}.json','w') as output:
                    output.write(b'[')
                    for row in rows(client, table):
                        if count: output.write(b',')
                        output.write(json.dumps(row,ensure_ascii=False).encode())
                        count += 1
                    output.write(b']')
                counts[table] = count
            _PHASE = 2
            for source_bucket in ('screenshots', 'thumbnails'):
                for item in _iter_bucket_objects(client, source_bucket):
                    name = item.get('name', '')
                    if not name or '/' in name or ('id' in item and item['id'] is None): continue
                    archive.writestr(f'media/{source_bucket}/{name}', client.storage.from_(source_bucket).download(name))
                    media += 1
            archive.writestr('manifest.json',json.dumps({'format':2,'tables':counts,'media':media,
                'created_at':datetime.now(timezone.utc).isoformat(),'source_revision':os.getenv('GITHUB_SHA','manual')}))
        _PHASE = 3
        with zipfile.ZipFile(archive_path) as check:
            if check.testzip() or json.loads(check.read('manifest.json'))['tables']!=counts:
                raise RuntimeError('Archive verification failed')
            for table,count in counts.items():
                if len(json.loads(check.read(f'database/{table}.json')))!=count:
                    raise RuntimeError('Record count verification failed')
        _PHASE = 4
        github_backup.store(archive_path)
    return {'operation':'backup','verified':1,'tables':len(counts),'records':sum(counts.values()),'media':media}


_ARCHIVE = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9]+\.zip\.(?:manifest\.json|part[0-9]{4})')


_SNAPSHOT = re.compile(
    r'(?:(?:reading-repairs|note-presentation-repairs)/[^/]+/[^/]+/[^/]+/[0-9]+-[0-9]+-before\.json'
    r'|quote-repairs/[^/]+/[^/]+/[0-9]+-[0-9]+/before\.json)'
)


def repair_snapshots(client):
    # Traverse only the three known repair namespaces. Never inspect pending saves.
    bucket = client.storage.from_(BUCKET)
    folders = ['reading-repairs', 'note-presentation-repairs', 'quote-repairs']
    while folders:
        prefix = folders.pop()
        seen = set()
        while True:
            page = bucket.list(prefix, {'limit': 100, 'offset': len(seen),
                                        'sortBy': {'column': 'name', 'order': 'asc'}})
            if not isinstance(page, list):
                raise RuntimeError('Incomplete snapshot listing')
            for item in page:
                name = item['name']
                if not name or name in seen or '/' in name or name in ('.', '..'):
                    raise RuntimeError('Inconsistent snapshot listing')
                seen.add(name)
                key = f'{prefix}/{name}'
                if item['id'] is None:
                    if key.count('/') <= 3:
                        folders.append(key)
                elif _SNAPSHOT.fullmatch(key):
                    yield {**item, 'name': key}
            if len(page) < 100:
                break


def archive_inventory(client, snapshots=False):
    from screenshot_extractor import _iter_bucket_objects

    files = {}
    for item in (repair_snapshots(client) if snapshots else _iter_bucket_objects(client, BUCKET)):
        name = item['name']
        if not (_SNAPSHOT if snapshots else _ARCHIVE).fullmatch(name) or item['id'] is None:
            continue
        meta = item['metadata']
        if name in files or not item['id'] or not meta['eTag'] or int(meta['size']) <= 0:
            raise RuntimeError('Invalid archive listing')
        files[name] = f"{name}|{item['id']}|{int(meta['size'])}|{meta['eTag']}\n"
    digest = hashlib.sha256(''.join(files[n] for n in sorted(files)).encode()).hexdigest()
    return sorted(files), digest


def remove_reviewed():
    """Use only Storage list/remove, which remain available under quota restrictions."""
    from api.supabase_client import get_supabase_admin_client

    approved = os.getenv('ARCHIVE_INVENTORY_SHA256', '')
    if (os.getenv('GITHUB_REF') != 'refs/heads/main' or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch'
            or os.getenv('CONFIRM_REMOVAL') != 'true' or not re.fullmatch('[0-9a-f]{64}', approved)):
        raise RuntimeError('Explicit manual approval required')
    client = get_supabase_admin_client()
    bucket = next(b for b in client.storage.list_buckets() if b.id == BUCKET)
    if bucket.public is not False:
        raise RuntimeError('Backup bucket must be private')
    scope = os.getenv('REMOVAL_SCOPE', 'archives')
    if scope not in ('archives', 'snapshots'):
        raise RuntimeError('Invalid removal scope')
    snapshots = scope == 'snapshots'
    names, digest = archive_inventory(client, snapshots)
    if not names or len(names) > 1000 or digest != approved:
        raise RuntimeError('Archive inventory does not match approval')
    # One bounded request. Do not retry a partial delete with a stale approval.
    removed = client.storage.from_(BUCKET).remove(names)
    remaining, _ = archive_inventory(client, snapshots)
    if remaining or sorted(item['name'] for item in removed) != names:
        raise RuntimeError('Archive removal verification failed')
    return {'operation': 'backup', 'removed': len(names), 'verified': 1}


def child():
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if 'CONFIRM_REMOVAL' in os.environ or 'ARCHIVE_INVENTORY_SHA256' in os.environ:
                result = remove_reviewed()
            else:
                result = backup()
    except Exception as error:
        result = {'operation': 'backup', 'verified': 0, 'phase':_PHASE,'error_kind':{'ReadTimeout':1,'APIError':2,'StorageApiError':3,'RuntimeError':4}.get(type(error).__name__,9),'error_code': int(getattr(error,'status_code',0) or 0)}
    print(json.dumps(result))
    return 0 if result['verified'] else 1


if __name__ == '__main__':
    from scripts.admin_runtime import run_private_child
    sys.exit(child() if '--child' in sys.argv else run_private_child(__file__))
