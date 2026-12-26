"""No network. Exercise real encryption, readback and scoped release rotation."""
from contextlib import closing
import hashlib
from io import BytesIO
from unittest.mock import Mock
import zipfile

import pyrage
import pytest
from scripts import github_backup as gh


@pytest.fixture
def draft(monkeypatch):
    identity = pyrage.x25519.Identity.generate()
    monkeypatch.setenv('BACKUP_AGE_RECIPIENT', str(identity.to_public()))
    monkeypatch.setenv('GITHUB_REPOSITORY', gh.REPO)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('CONFIRM_BACKUP', 'true')
    bot = {'login': 'github-actions[bot]'}
    row = dict(tag_name=gh.TAG, draft=True, name=gh.TITLE, author=bot, id=7)
    objects = {}
    calls = []

    def request(method, path='', **options):
        calls.append((method, path))
        if method == 'GET' and not path:
            return [dict(row)] if row else []
        if path == '/7':
            return dict(row)
        if path == '/7/assets':
            if method == 'GET':
                return [dict(id=k, name=name, state='uploaded', created_at='2026-10-20T07:00:00Z',
                             size=len(data), uploader=bot, download_count=len(calls))
                        for k, (name, data) in objects.items()]
            assert method == 'POST' and options['upload']
            content = options['data'].read()
            name = options['params']['name']
            assert name == 'xyz-backup-' + hashlib.sha256(content).hexdigest() + '.zip.age'
            objects[max(objects, default=0) + 1] = name, content
            return dict(name=name, state='uploaded')
        assert path.startswith('/assets/')
        key = int(path.split('/')[-1])
        if method == 'GET':
            assert options['binary']
            return closing(Mock(iter_content=lambda _: [objects[key][1]]))
        assert method == 'DELETE'
        del objects[key]

    monkeypatch.setattr(gh, 'request', request)
    return identity, objects, calls, row


def test_new_encrypted_bundle_replaces_only_its_predecessor_after_verified_readback(draft):
    identity, objects, calls, _ = draft
    objects[3] = ('other-release-file', b'untouched')
    bundle = gh.RepairBundle()
    bundle.add('private/one-before.json', b'private fixture')
    calls.clear()
    bundle.add('private/two-before.json', b'additional fixture', {'reason': 'test'})
    assert set(objects) == {3, 5}
    assert calls.index(('GET', '/assets/5')) < calls.index(('DELETE', '/assets/4'))
    encrypted = objects[5][1]
    assert b'private fixture' not in encrypted
    with zipfile.ZipFile(BytesIO(pyrage.decrypt(encrypted, [identity]))) as restored:
        assert restored.testzip() is None
        assert restored.read('private/one-before.json') == b'private fixture'
        assert restored.read('private/two-before.json') == b'additional fixture'
        assert 'private/two-before.json.meta' in restored.namelist()
    with pytest.raises(pyrage.DecryptError):
        pyrage.decrypt(encrypted, [pyrage.x25519.Identity.generate()])


def test_empty_or_single_copy_never_writes_or_creates_draft(draft):
    _, objects, calls, row = draft
    assert gh.retain_latest(gh.draft()) == 0
    objects[1] = ('xyz-backup-' + '0' * 64 + '.zip.age', b'existing')
    assert gh.retain_latest(gh.draft()) == 0
    row.clear()
    assert gh.retain_latest(gh.draft()) == 0
    assert all(method == 'GET' for method, _ in calls)


def test_scheduled_pruning_keeps_only_latest_and_never_creates_a_backup(draft, monkeypatch):
    _, objects, calls, _ = draft
    for k in [9, 11, 2]:
        data = str(k).encode()
        objects[k] = ('xyz-backup-' + hashlib.sha256(data).hexdigest() + '.zip.age', data)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    with pytest.raises(RuntimeError):
        gh.recipient()
    assert gh.retain_latest(gh.draft()) == 2
    assert list(objects) == [11]
    assert gh.retain_latest(gh.draft()) == 0
    assert not any(method == 'POST' for method, _ in calls)


def test_corrupted_copy_never_retires_previously_good_backup(draft):
    _, objects, calls, _ = draft
    gh.RepairBundle().add('one.json', b'private')
    objects[2] = ('xyz-backup-' + '0' * 64 + '.zip.age', b'bad')
    with pytest.raises(RuntimeError, match='readback'):
        gh.retain_latest(gh.draft())
    assert set(objects) == {1, 2}
    assert not any(method == 'DELETE' for method, _ in calls)


@pytest.mark.parametrize('field,value', [('draft', False), ('author', {'login': 'other'}), ('name', 'public')])
def test_non_private_or_unrelated_destination_blocks_writes(draft, field, value):
    _, _, calls, row = draft
    row[field] = value
    with pytest.raises(RuntimeError, match='identity'):
        gh.draft(create=True)
    assert calls == [('GET', '')]


def test_download_redirect_has_no_github_token(monkeypatch):
    monkeypatch.setenv('GITHUB_REPOSITORY', gh.REPO)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('BACKUP_GITHUB_TOKEN', 'synthetic')
    response = Mock(status_code=302, headers={'Location': 'https://release-assets.githubusercontent.com/blob'})
    monkeypatch.setattr(gh.requests, 'request', Mock(return_value=response))
    download = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(gh.requests, 'get', download)
    gh.request('GET', '/assets/1', binary=True)
    assert 'headers' not in download.call_args.kwargs
    assert download.call_args.kwargs['allow_redirects'] is False
    response.headers['Location'] = 'https://githubusercontent.com.example.org/private'
    with pytest.raises(RuntimeError, match='redirect'):
        gh.request('GET', '/assets/1', binary=True)
    assert download.call_count == 1
