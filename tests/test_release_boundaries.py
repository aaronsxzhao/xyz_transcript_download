"""Release boundary properties with synthetic accounts and no external services."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('cloud,keys', [(False, None), (True, None), (True, {'keys': []})])
async def test_startup_does_not_admit_interrupted_legacy_attempts(monkeypatch, cloud, keys):
    import api.main as app

    # The fixture owns its lifecycle, including the pools that shutdown closes.
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(app.app, 'state', NS())
    monkeypatch.setattr(app, '_podcast_check_task', None)
    monkeypatch.setattr(app, '_generated_media_cleanup_task', None)
    monkeypatch.setattr(app.processing, 'PROCESSING_EXECUTOR', ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr(app.video_notes, 'VIDEO_EXECUTOR', ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr('config.USE_SUPABASE', cloud)
    monkeypatch.setattr('config.SUPABASE_JWT_SECRET', '')
    monkeypatch.setattr('logger.notify_discord', Mock())
    monkeypatch.setattr('execution_store.enabled', lambda: False)
    monkeypatch.setattr(app.processing, 'jobs', {})
    monkeypatch.setattr(app.processing, 'set_main_loop', Mock())
    monkeypatch.setattr('api.auth._get_cached_jwks', lambda: keys)
    monkeypatch.setattr(
        'api.job_persistence.restore_jobs',
        lambda: [
            dict(job_id='abandoned', user_id='account', status='pending'),
            dict(job_id='finished', user_id='account', status='completed'),
        ],
    )
    save = Mock()
    monkeypatch.setattr('api.job_persistence.reconcile_video_jobs', Mock())
    monkeypatch.setattr('api.job_persistence.save_job', save)
    for path in [
        'api.main.check_podcasts_for_updates',
        'api.main.cleanup_generated_media_loop',
        'api.media.backfill_previews',
        'api.covers.backfill_covers',
    ]:
        monkeypatch.setattr(path, AsyncMock())
    await app.startup_event()
    try:
        assert app.processing.jobs['abandoned'].status == 'failed'
        assert app.processing.jobs['finished'].status == 'completed'
        save.assert_called_once()
    finally:
        await app.shutdown_event()


@pytest.mark.parametrize('mode', ['ok', 'already_in_page', 'read_failed', 'save_failed'])
def test_selected_episode_survives_page_failure(monkeypatch, db_interface, mode):
    from api.routers import processing
    from tests.test_release_properties import ep

    client = Mock()
    episode = ep(5)
    client.get_episode_by_share_url.return_value = episode
    client.get_podcast.return_value = NS(
        title='Fixture', pid='show', author='Test', cover_url='', description=''
    )
    page = [ep(1), ep(2)]
    if mode == 'read_failed':
        client.get_episodes_from_page.side_effect = TimeoutError
    if mode == 'already_in_page':
        page.append(episode)
    if mode == 'save_failed':
        page.append(ep(4, None))
    client.get_episodes_from_page.return_value = page
    monkeypatch.setattr('xyz_client.get_client', lambda: client)
    monkeypatch.setattr('api.user_settings.get_user_settings', lambda _: {})
    monkeypatch.setattr(processing, 'get_db', lambda _: db_interface)
    monkeypatch.setattr(processing, 'is_job_cancelled', Mock(side_effect=[False, True]))
    monkeypatch.setattr(processing, 'mark_job_cancelled', Mock())
    monkeypatch.setattr(processing, 'update_job_status', Mock())
    monkeypatch.setattr(db_interface, 'copy_shared_transcript', Mock(return_value=None))
    monkeypatch.setattr('downloader.get_downloader', Mock(side_effect=AssertionError))
    processing.process_episode_sync('admission', 'https://fixture.invalid/episode/5', transcribe_only=True)
    expected = {'1', '2', '5'} if mode in ['ok', 'already_in_page'] else {'5'}
    assert {x.eid for x in db_interface.get_episodes_by_podcast('show')} == expected
    assert db_interface.saved_feed_ids([]) == set()
    processing.mark_job_cancelled.assert_called_once_with('admission')


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['apple', 'spotify'])
async def test_refresh_distinguishes_total_and_new_count(monkeypatch, db_interface, platform):
    from tests.test_release_properties import ep
    from api.routers import podcasts

    key = db_interface.add_podcast(
        'show', 'Fixture', platform=platform, feed_url='https://fixture.invalid/feed'
    )
    db_interface.add_feed_episodes(key, 'show', [ep(1)])
    monkeypatch.setattr('apple_podcasts_client.get_episodes_from_feed', lambda *args, **kwargs: [ep(1), ep(2)])
    monkeypatch.setattr(podcasts, 'get_db', lambda _: db_interface)
    for count in [1, 0]:
        result = await podcasts.refresh_podcast_episodes('show', user=None)
        assert result['total'] == 2 and result['new_episodes'] == count


def test_no_unowned_feed_read_or_write_and_only_authorized_ids():
    from api.db import DatabaseInterface
    from api.supabase_db import SupabaseDatabase
    from tests.test_release_properties import ep

    db = DatabaseInterface(None)
    db.use_supabase = True
    db._db = SupabaseDatabase.__new__(SupabaseDatabase)
    client = db.db.client = Mock()
    with pytest.raises(ValueError):
        db.add_feed_episodes(1, 'show', [ep(1)])
    with pytest.raises(ValueError):
        db.add_feed_episodes(1, 'other', [ep(1)])
    with pytest.raises(RuntimeError):
        db.saved_feed_ids(['1'])
    with pytest.raises(RuntimeError):
        db.db.insert_feed_rows(None, [{'eid': '1'}], prechecked=True)
    client.table.assert_not_called()
    eq = client.table.return_value.select.return_value.eq
    eq.return_value.in_.return_value.execute.return_value.data = [{'eid': '1'}]
    db.user_id = 'owner'
    assert db.saved_feed_ids(['1', '2']) == {'1'}
    eq.assert_called_once_with('user_id', 'owner')


def test_non_recoverable_or_ambiguous_receipts():
    from starlette.datastructures import Headers
    from api.static_assets import accepts_gzip
    from coverage_ledger import _positive_support
    from model_execution import model_context_capacity_failure
    from summary_errors import SummaryOutputError

    for value in ('nan', 'inf', '-1', '1.1', 'bad', ''):
        assert not accepts_gzip(Headers({'Accept-Encoding': f'gzip;q={value}, *;q=1'}))
    for invalid in (None, [], {}, [{}], [True], [{'paragraph_id': None}]):
        assert not _positive_support(
            dict(item_id='A', status='covered', grounded=True, duplicate=False, support=invalid), 'A'
        )
    for code in ('capacity', 'quality', 'invalid'):
        assert model_context_capacity_failure(SummaryOutputError(code)) == (code == 'capacity')


def test_recovery_consults_latest_before_acting_on_missing_or_stale_hints(monkeypatch):
    from api.worker import Worker, _may_recover_video
    from api.routers import processing
    from execution_store import Store
    from datetime import datetime, timezone

    for timestamp in (123, datetime.fromtimestamp(123, timezone.utc).isoformat()):
        for state in ('queued', 'running', 'completed', 'failed', 'cancelled'):
            for t in [122, 123, 124]:
                task = dict(status='pending', updated_at=t)
                assert _may_recover_video(task, None)
                assert _may_recover_video(task, dict(state=state, updated_at=timestamp)) == (
                    t > 123 and state not in ['queued', 'running']
                )
    client = Mock()
    store = Store(client=client)
    result = client.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value
    result.order.return_value.order.return_value.limit.return_value.execute.return_value.data = [
        dict(state='running')
    ]
    assert store.latest('owner', 'video', 'one')['state'] == 'running'
    monkeypatch.setattr(store, 'recovery_records', lambda *a: {})
    monkeypatch.setattr(store, 'enqueue', Mock())
    monkeypatch.setattr('config.USE_SUPABASE', False)
    monkeypatch.setattr(processing, 'jobs', {})
    db = Mock()
    db.list_tasks.return_value = [dict(user_id='owner', id='one', status='pending', updated_at=42)]
    monkeypatch.setattr('video_task_db.get_video_task_db', lambda: db)
    worker = Worker(store=store)
    try:
        worker.adopt()
        store.enqueue.assert_not_called()
    finally:
        worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('episode,parent', [(None, None), ('', None), ('id', 'wrong'), ('id', None)])
async def test_invalid_episode_identity_cannot_create_a_subscription(monkeypatch, episode, parent):
    from api.routers.podcasts import _add_xyz_podcast
    from fastapi import HTTPException

    client, db = Mock(), Mock()
    client.get_episode_by_share_url.return_value = NS(eid=episode, pid='show') if episode is not None else None
    client.get_podcast.return_value = NS(pid=parent) if parent else None
    monkeypatch.setattr('xyz_client.get_client', lambda: client)
    with pytest.raises(HTTPException) as problem:
        await _add_xyz_podcast('https://fixture.invalid/episode/id', db)
    assert problem.value.status_code == 404
    db.add_podcast.assert_not_called()


@pytest.mark.asyncio
async def test_gzip_does_not_intercept_socket_or_lifespan_protocols():
    from api.static_assets import NegotiatedGZipMiddleware

    for kind in ('websocket', 'lifespan'):
        upstream, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
        handler = NegotiatedGZipMiddleware(upstream)
        scope = {'type': kind}
        await handler(scope, receive, send)
        upstream.assert_awaited_once_with(scope, receive, send)


def test_saved_items_not_rewritten_and_ownerless_hint_never_queries_database():
    from api.supabase_db import SupabaseDatabase
    from execution_store import Store

    client = Mock()
    db = SupabaseDatabase.__new__(SupabaseDatabase)
    db.client = client
    assert Store(client=client).recovery_records('video', [(None, 'one')]) == {}
    client.table.assert_not_called()
    table = client.table.return_value
    table.select.return_value.eq.return_value.in_.return_value.execute.return_value.data = [dict(eid='one')]
    assert db.insert_feed_rows('user', [dict(eid='one')], prechecked=False) == set()
    table.upsert.assert_not_called()


def test_cancelling_an_orphan_does_not_enqueue_it(monkeypatch):
    from api.worker import Worker
    from api.routers import processing

    monkeypatch.setattr('config.USE_SUPABASE', False)
    monkeypatch.setattr(processing, 'jobs', {})
    db = Mock()
    db.list_tasks.return_value = [dict(user_id='owner', id='one', status='cancelling', updated_at=42)]
    monkeypatch.setattr('video_task_db.get_video_task_db', lambda: db)
    store = Mock()
    store.latest.return_value = None
    store.recovery_records.return_value = {}
    worker = Worker(store=store)
    try:
        worker.adopt()
        db.update_task.assert_called_once_with('one', {'status': 'cancelled', 'message': 'Cancelled'})
        store.enqueue.assert_not_called()
    finally:
        worker.stop()


def test_unusable_positive_support_and_failed_source_inventory_are_not_reused(monkeypatch):
    from tests.test_summary_throughput_quality import passage_fixture, covered
    from coverage_ledger import efficient_audit, coverage_acceptable

    source, lines, sections, inventory = passage_fixture(1)
    engine = NS(quality_coverage_threshold=0.9)
    response = Mock(return_value={'matches': [covered('C0', 'P0')]})
    monkeypatch.setattr('coverage_ledger.request', response)

    def match():
        return efficient_audit(
            engine, lines, sections, prepared_inventory=inventory, reuse_unchanged_support=True
        )

    assert coverage_acceptable(match())
    engine._coverage_support_snapshot['support'] = None
    assert match()['reused_covered_receipts'] == 0
    assert response.call_count == 2
    inventory[0]['inventory_failed_batches'] = 1
    assert not coverage_acceptable(match())
    assert engine._coverage_support_snapshot is None


def test_oversize_checkpoint_leaves_last_good_receipt_untouched(tmp_path):
    from execution_store import Store, CHECKPOINT_MAX_BYTES

    store = Store(path=tmp_path / 'queue.sqlite')
    key = ('owner', 'source', 'phase', 'hash')
    store.put_checkpoint(*key, 'small')
    store.put_checkpoint(*key, '词' * (CHECKPOINT_MAX_BYTES // 3 + 1))
    assert store.get_checkpoint(*key) == 'small'


@pytest.mark.parametrize(
    'code', ['context_length_exceeded', 'max_context_length_exceeded', 'context_window_exceeded']
)
def test_capacity_error_is_classified_without_dispatching_twice(monkeypatch, code):
    from summary_errors import SummaryOutputError
    from transcript_reading import call_json

    error = RuntimeError('fixture')
    error.code = code
    call = Mock(side_effect=error)
    monkeypatch.setattr('reading_editor.call_editor', call)
    with pytest.raises(SummaryOutputError) as problem:
        call_json(NS(client=Mock(), model='test'), 'system', '{}', 120)
    assert problem.value.code == 'capacity'
    call.assert_called_once()
