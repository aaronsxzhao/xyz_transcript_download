"""Only exact reviewed root-level archive objects can be removed."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from scripts import backup_application as app


@pytest.fixture
def reviewed(monkeypatch):
    base = '20260102T120000Z-123.zip'
    targets = [base + f'.part{i:04d}' for i in range(110)] + [base + '.manifest.json']
    protected = ['pending-v2', 'reading-repairs', 'quote-repairs', 'recovery-123.json',
                 'note-presentation-repairs', 'media-repair', 'manual.zip.part0000',
                 'nested/' + targets[0], targets[0] + '.tmp']
    files = {name: dict(name=name, id='object-' + name, metadata={'size': 42, 'eTag': 'version'})
             for name in targets + protected}
    bucket = Mock()

    def listing(prefix, options):
        assert prefix == ''
        offset = options['offset']
        return list(files.values())[offset:offset + options['limit']]

    bucket.list.side_effect = listing
    bucket.remove.side_effect = lambda names: [files.pop(n) for n in names]
    client = Mock()
    client.storage.list_buckets.return_value = [SimpleNamespace(id=app.BUCKET, public=False)]
    client.storage.from_.side_effect = lambda name: {app.BUCKET: bucket}[name]
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client', lambda: client)
    digest = hashlib.sha256(''.join(f'{n}|object-{n}|42|version\n' for n in sorted(targets)).encode())
    monkeypatch.setenv('ARCHIVE_INVENTORY_SHA256', digest.hexdigest())
    monkeypatch.setenv('CONFIRM_REMOVAL', 'true')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    return bucket, files, targets, protected


def test_archive_removal_is_exact_and_not_replayable(reviewed, capsys):
    bucket, files, targets, protected = reviewed
    assert app.child() == 0
    assert json.loads(capsys.readouterr().out) == dict(operation='backup', removed=len(targets), verified=1)
    assert set(files) == set(protected)
    assert app.child() == 1
    bucket.remove.assert_called_once_with(sorted(targets))
    bucket.download.assert_not_called()
    bucket.upload.assert_not_called()


@pytest.mark.parametrize('key,value', [('GITHUB_REF', 'refs/heads/test'), ('GITHUB_EVENT_NAME', 'schedule'),
                                       ('CONFIRM_REMOVAL', 'false'), ('ARCHIVE_INVENTORY_SHA256', ''),
                                       ('ARCHIVE_INVENTORY_SHA256', '0' * 64)])
def test_removal_requires_manual_approved_inventory(reviewed, monkeypatch, key, value):
    bucket, *_ = reviewed
    monkeypatch.setenv(key, value)
    assert app.child() == 1
    bucket.remove.assert_not_called()
    bucket.upload.assert_not_called()


def test_replaced_object_requires_new_review(reviewed):
    bucket, files, targets, _ = reviewed
    files[targets[0]]['metadata']['eTag'] = 'changed'
    assert app.child() == 1
    bucket.remove.assert_not_called()


def test_partial_removal_is_detected_without_replay(reviewed):
    bucket, files, *_ = reviewed
    bucket.remove.side_effect = lambda names: [files[n] for n in names]
    assert app.child() == 1
    assert bucket.remove.call_count == 1


def test_removal_is_off_by_default_and_excludes_recovery():
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/backup-and-recovery.yml').read_text())
    assert workflow[True]['workflow_dispatch']['inputs']['remove_archives']['default'] is False
    jobs = workflow['jobs']
    assert "github.ref == 'refs/heads/main'" in jobs['backup']['if']
    assert '!inputs.remove_archives' in jobs['recover']['if']
    create, remove = jobs['backup']['steps'][-2:]
    assert '!inputs.remove_archives' in create['if']
    assert '!inputs.recover_images' in remove['env']['CONFIRM_REMOVAL']
