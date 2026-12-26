"""Executable properties of public delivery, bounded recovery and owner-scoped writes."""
import copy
import gzip
import itertools
import sqlite3
import random
import re
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from api.db import DatabaseInterface
from api.frontend import public_document
from api.supabase_db import SupabaseDatabase
from api.upload_chunks import expected_chunk_size, publish_upload_part, validated_upload_parts
from coverage_ledger import (
    coverage_acceptable, coverage_ratio, efficient_audit, invalidate_support, inventory_response,
)
from execution_store import Store
from fastapi import HTTPException
from source_coverage import split_source
from tests.test_summary_throughput_quality import covered, passage_fixture
from transcript_reading import source_lines, source_work_batches, validate_review


def _items(states):
    return [{'id': str(n), 'status': state, 'paragraph_ids': [str(n)]} for n, state in enumerate(states)]


def test_delivery_truth_table_includes_rounding_gaps_withdrawals_and_hard_failures():
    # #186, #189, #193, #249, #263, #267, #274, #276
    reasons = ('failed_batches', 'inventory_failed_batches', 'inventory_validation_failed_batches',
               'ignored_boundary_items', 'terminal_provider_failure')
    for count in (0, 1, 9, 10, 11, 99, 100, 137, 151, 208):
        for excluded in (0, 1, 30):
            for good in range(count + 1):
                states = ['covered'] * good + ['missing'] * (count-good) + ['context_only'] * excluded
                ledger = {'items': _items(states)}
                expected = count > 0 and good * 10 >= count * 9
                assert coverage_acceptable(ledger) is expected
                assert coverage_acceptable({'items': ledger['items'][::-1]}) is expected
                if not expected:
                    continue
                for key in reasons:
                    assert not coverage_acceptable(dict(ledger, **{key: 1}))
                for state in ('contradicted', 'unverified', 'unknown'):
                    assert not coverage_acceptable({'items': _items(states+[state])})
                assert not coverage_acceptable({'items': ledger['items'] + ledger['items'][:1]})
                ledger['coverage_ratio'] = coverage_ratio(ledger)
                invalidate_support(ledger, ['0'])
                assert not coverage_acceptable(ledger)
                assert ledger['coverage_ratio'] == (good - 1) / count
                before = copy.deepcopy(ledger)
                invalidate_support(ledger, ['0'])
                assert ledger == before


@pytest.mark.parametrize('damage', ['source', 'model', 'endpoint', 'options', 'statement', 'range',
                                    'heading', 'neighbor', 'overview', 'grounded', 'status', 'duplicate',
                                    'support', 'corrupt', 'none'])
def test_a_hit_requires_an_identical_obligation_and_its_complete_support_scope(damage):
    # #266, #267, #274, #276, #281
    _, lines, sections, inventory = passage_fixture(3)
    sections[0]['paragraphs'].append(sections.pop(1)['paragraphs'][0])
    owner = SimpleNamespace(quality_coverage_threshold=.9, model='base', client=SimpleNamespace(base_url='test', options={}))
    seen = []
    def match(_engine, _system, query, _validate):
        ids = [item['id'] for item in query['items']]
        seen.extend(ids)
        return {'matches': [covered(ident, 'P'+ident[1:]) for ident in ids]}
    with patch('coverage_ledger.request', side_effect=match):
        efficient_audit(owner, lines, sections, prepared_inventory=inventory)
        seen.clear()
        row = owner._coverage_support_snapshot['receipts']['C0']['row']
        if damage == 'source':
            lines = [type(line)(line.id, line.text+'!', line.time) for line in lines]
        elif damage == 'model':
            owner.model = 'different'
        elif damage == 'endpoint':
            owner.client.base_url = 'changed'
        elif damage == 'options':
            owner.client.options = {'temperature': 0.3}
        elif damage == 'statement':
            inventory[1][0]['statement'] += ' Changed.'
        elif damage == 'range':
            inventory[1][0]['source_ranges'][0]['end'] = lines[-1].id
        elif damage == 'heading':
            sections[0]['heading'] += ' Changed.'
        elif damage == 'neighbor':
            sections[0]['paragraphs'][1]['text'] += ' Qualification.'
        elif damage == 'grounded':
            row['grounded'] = 1
        elif damage == 'status':
            row['status'] = 'contradicted'
        elif damage == 'duplicate':
            row['duplicate'] = True
        elif damage == 'support':
            row['support'] = [{'paragraph_id':'absent'}]
        elif damage == 'corrupt':
            owner._coverage_support_snapshot['receipts'] = None
        report = efficient_audit(owner, lines, sections, 'Changed.' if damage == 'overview' else '',
                                 prepared_inventory=inventory, reuse_unchanged_support=True)
    assert ('C0' in seen) == (damage != 'none')
    assert len(set(seen)) == len(seen) == 3-report['reused_covered_receipts']
    assert coverage_acceptable(report)


def test_source_ownership_and_old_partition_boundaries_hold_for_arbitrary_tails():
    # #177, #182, #183, #209, #261, #276
    rng = random.Random(101)
    for _ in range(180):
        limit = rng.choice([1, 2, 9, 47, 227, 600, 8000])
        text = ''.join(rng.choices('abc。？！?! .\n\t\r😀é中', k=rng.randrange(2, 1700))) + '尾'
        chunks = split_source(text, limit)
        assert ''.join(chunks) == text
        pos = 0
        for chunk in chunks:
            assert 0 < len(chunk) <= limit
            window = text[pos:pos+limit]
            ends = [m.end() for m in re.finditer(r'[。！？!?\n]|\.\s', window) if m.end() >= limit//2]
            assert len(chunk) == (ends[-1] if pos + limit < len(text) and ends else len(window))
            pos += len(chunk)
    for count in (1, 127, 128, 129, 500, 2170):
        text = ''.join(f'[{i//60:02}:{i%60:02}] Fact {i} 🐋\r\n' for i in range(count))
        for compact, limit in itertools.product([True, False], [1, 128, 12000]):
            _, lines = source_lines(text, compact=compact)
            groups = list(source_work_batches(lines, limit))
            flat = [line for group in groups for line in group]
            assert flat == lines and len({line.id for line in flat}) == len(lines)
            assert ''.join(line.text for line in flat) == text


def test_every_missing_source_id_or_illegal_range_invalidates_whole_receipt():
    _, lines = source_lines(''.join(f'Fact {n}\n' for n in range(7)))
    ids = [line.id for line in lines]
    for size in range(len(ids)):
        for partial in itertools.combinations(ids, size):
            with pytest.raises(ValueError):
                validate_review({'checked_source_ids':list(partial), 'grounded':True, 'complete':True,
                                 'unsupported_paragraph_ids':[]}, lines, set(ids), set())
    for first, last in itertools.product(range(7), repeat=2):
        data = {'checked_source_ids':ids, 'items':[{
            'kind':'claim','statement':'One statement.',
            'source_ranges':[{'start':ids[first], 'end':ids[last]}]}]}
        if first <= last:
            assert inventory_response(data, lines) == data['items']
        else:
            from summary_errors import SummaryOutputError
            with pytest.raises(SummaryOutputError):
                inventory_response(data, lines)


@pytest.mark.asyncio
async def test_public_document_negotiation_and_revalidation_are_representation_specific(client):
    public_document.cache_clear()
    variants = {}
    with patch('api.frontend.gzip.compress', wraps=gzip.compress) as compress:
        for encoding in ('gzip', 'identity', 'br, gzip', 'gzip;q=0', 'gzip ; q=0, *;q=1', 'GZIP', 'xgzip'):
            request = {'Accept-Encoding':encoding}
            response = await client.get('/', headers=request)
            encoded = encoding in ('gzip', 'br, gzip', 'GZIP')
            assert response.status_code == 200
            assert (response.headers.get('content-encoding') == 'gzip') == encoded
            assert 'accept-encoding' in response.headers['vary'].lower()
            assert 'set-cookie' not in response.headers
            tag = response.headers['etag']
            assert tag == variants.setdefault(encoded, tag)
            repeated = await client.get('/', headers={**request, 'If-None-Match':'"old", W/'+tag})
            assert repeated.status_code == 304 and not repeated.content
            assert repeated.headers['etag'] == tag
            if not encoded:
                assert (await client.get('/', headers={**request, 'If-None-Match':variants[True]})).status_code == 200
        assert compress.call_count == 1
    assert len(set(variants.values())) == 2


def ep(eid, title='Fixture'):
    return SimpleNamespace(eid=str(eid), pid='show', title=title, description='', duration=1, pub_date='', audio_url='')


def test_feed_import_is_ordered_idempotent_and_transactional(db_interface):
    key = db_interface.add_podcast('show','Fixture')
    for order in itertools.permutations([ep(1), ep(2), ep(1, 'Changed')]):
        saved = db_interface.add_feed_episodes(key, 'show', order)
        assert [x.eid for x in saved] in (['1','2'], [])
        assert not db_interface.add_feed_episodes(key, 'show', order, prechecked=True)
        assert db_interface.get_episode('1').title == 'Fixture'
    with pytest.raises(sqlite3.IntegrityError, match='NOT NULL'):
        db_interface.add_feed_episodes(key, 'show', [ep(3),ep(4,None)])
    assert db_interface.get_episode('3') is None


def test_feed_cloud_duplicates_use_only_confirmed_receipts_and_never_replace_existing_rows():
    client = Mock()
    db = DatabaseInterface('A')
    db.use_supabase = True
    db._db = SupabaseDatabase.__new__(SupabaseDatabase)
    db._db.client = client
    table = client.table.return_value
    table.select.return_value.eq.return_value.in_.return_value.execute.return_value.data = [{'eid':'1'}]
    # A concurrent writer gets item 2 between SELECT and INSERT.
    table.upsert.return_value.select.return_value.execute.return_value.data = [{'eid':'3'}]
    assert [e.eid for e in db.add_feed_episodes(7, 'show', [ep(1),ep(2),ep(3),ep(3)])] == ['3']
    table.select.return_value.eq.assert_called_once_with('user_id','A')
    assert table.upsert.call_args.kwargs == {'on_conflict':'user_id,eid','ignore_duplicates':True}
    assert [(row['user_id'],row['eid']) for row in table.upsert.call_args.args[0]] == [('A','2'),('A','3')]
    table.upsert.return_value.select.assert_called_once_with('eid')
    table.reset_mock()
    db.add_feed_episodes(7, 'show', [ep(i) for i in range(50)], prechecked=True)
    table.select.assert_not_called()
    assert table.upsert.call_count == 1


def test_recovery_queries_are_bounded_by_owner_and_batch_not_by_queue_length():
    store = Store(client=Mock())
    table = store.client.table.return_value
    query = table.select.return_value.eq.return_value.eq.return_value.in_.return_value
    query.order.return_value.order.return_value.limit.return_value.execute.return_value.data = [
        {'task_id':'first','state':'running','updated_at':10}, {'task_id':'first','state':'failed','updated_at':1}]
    keys = [('a', 'first')]+[('a', str(i)) for i in range(499)]+[('b','first')]
    states = store.recovery_records('video', keys)
    assert table.select.call_count == 6
    assert table.select.call_args.args == ('task_id,state,updated_at',)
    assert states['a','first']['state'] == states['b','first']['state'] == 'running'
    assert ('b','0') not in states


def test_missing_page_rows_are_rechecked_before_recovery(tmp_path,monkeypatch):
    from api.worker import Worker
    from api.schemas import ProcessingStatus
    from api.routers import processing
    store = Store(path=tmp_path/'queue.db')
    jobs = {'one':ProcessingStatus(job_id='one',user_id='owner',status='pending',source_url='fixture')}
    monkeypatch.setattr(processing,'jobs',jobs)
    store.enqueue('owner','podcast','one','source',{})
    other = store.claim('worker')
    assert store.finish(other['id'],'worker','completed',{})
    monkeypatch.setattr(store,'recovery_records',lambda *args:{})
    monkeypatch.setattr('video_task_db.get_video_task_db',lambda:SimpleNamespace(list_tasks=lambda:[]))
    worker = Worker(store=store)
    try:
        worker.adopt()
        assert store.latest('owner','podcast','one')['state'] == 'completed'
        assert store.claim('second') is None
    finally:
        worker.stop()


def test_replaying_parts_in_any_order_keeps_one_copy_of_every_byte(tmp_path):
    # #279
    for n in (1, 2, 3, 4):
        for order in itertools.permutations(range(n)):
            folder=tmp_path/str(n)
            folder.mkdir(exist_ok=True)
            meta={'size':(n-1)*5+2,'total_chunks':n,'chunk_size':5}
            for i in (*order,*reversed(order)):
                size=expected_chunk_size(meta,i)
                path=folder/f'{i:06d}.part'
                temp=folder/'new'
                temp.write_bytes(bytes([i])*size)
                meta=publish_upload_part(temp,path,i,size,meta)
            assert meta['received_bytes']==meta['size']
            assert meta['received_chunks']==list(range(n))
            assert sum(p.stat().st_size for p in validated_upload_parts(folder,n,meta['size']))==meta['size']
            (folder/'000000.part').unlink()
            with pytest.raises(HTTPException):
                validated_upload_parts(folder,n,meta['size'])


def test_x_article_gif_video_variants_cannot_turn_an_animation_into_audio():
    # #283
    import social_content as social
    for marker in ({'__typename':'ApiGif'}, {'type':'animated_gif'}, {'type':'gif'}):
        for rates in itertools.permutations([64,128,512]):
            variants=[{'url':f'https://video.twimg.com/{n}.mp4','bitrate':n} for n in rates]
            for data in ({'variants':variants},{'video_info':{'variants':variants}}):
                media={'media_info':dict(data, **marker)}
                target, markdown=social._twitter_article_embed(media, 'https://x.com/i/status/123')
                assert target.endswith('/512.mp4') and markdown == f'[Animation]({target})'



def test_recovery_eventually_reaches_every_active_id_without_a_second_full_scan(monkeypatch):
    from api.worker import Worker
    from api.routers import processing
    store = Mock()
    client = Mock()
    query = client.table.return_value.select.return_value.in_.return_value
    query.gt.return_value = query
    page = query.order.return_value.limit.return_value.execute
    tasks = [dict(id=str(i).zfill(4), user_id='fixture', status='pending') for i in range(1001)]
    page.side_effect = [SimpleNamespace(data=rows) for rows in (tasks[:500], tasks[500:1000], tasks[1000:], tasks[:500])]
    seen = []

    def already_running(kind, keys):
        keys = list(keys)
        if kind == 'video':
            seen.append(keys)
        return {key: {'state': 'running'} for key in keys}

    store.recovery_records.side_effect = already_running
    monkeypatch.setattr('config.USE_SUPABASE', True)
    restore = Mock(return_value=[])
    monkeypatch.setattr('api.job_persistence.restore_jobs', restore)
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client', lambda: client)
    monkeypatch.setattr(processing, 'jobs', {})
    worker = Worker(store=store)
    try:
        for _ in range(4):
            worker.adopt()
        assert restore.call_count == 4
        assert all(call.kwargs == {'active_only': True} for call in restore.call_args_list)
        assert [q.args for q in query.gt.call_args_list] == [('id', '0499'), ('id', '0999')]
        assert [key[1] for group in seen[:3] for key in group] == [row['id'] for row in tasks]
        assert seen[3] == seen[0] and page.call_count == 4
        store.enqueue.assert_not_called()
        store.latest.assert_not_called()
    finally:
        worker.stop()


def test_cloud_write_conflict_and_identity_are_transmitted_by_the_actual_postgrest_client():
    import httpx
    import json
    from postgrest import SyncPostgrestClient

    pages = []

    def respond(request):
        rows = json.loads(request.content)
        assert request.method == 'POST' and request.url.path == '/episodes'
        assert request.url.params['on_conflict'] == 'user_id,eid'
        assert request.url.params['select'] == 'eid'
        assert 'resolution=ignore-duplicates' in request.headers['prefer']
        assert 'return=representation' in request.headers['prefer']
        assert all(row['user_id'] == 'owner' for row in rows)
        pages.append(len(rows))
        return httpx.Response(201, json=[{'eid': row['eid']} for row in rows if row['eid'] != '0'])

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        db = SupabaseDatabase.__new__(SupabaseDatabase)
        db.client = SyncPostgrestClient('https://fixture.invalid', http_client=transport)
        rows = [{'eid': str(i), 'user_id': 'old'} for i in range(129)]
        assert db.insert_feed_rows('owner', rows, prechecked=True) == {str(i) for i in range(1, 129)}
        assert pages == [64, 64, 1]


@pytest.mark.parametrize('damage', ['extra_text', 'wrong_draft', 'truncated', 'unverified', 'unchecked', 'not_grounded'])
def test_cached_delivery_requires_the_reviewed_draft_and_complete_inventory(damage):
    from processing_execution import Execution, bind
    from reading_delivery import draft_identity
    from scripts.validate_parallel_processing import Store as MemoryStore
    from transcript_reading import generate

    source, lines, sections, inventory = passage_fixture(10)
    ledger = {'items': [dict(id=item['id'], status='covered', paragraph_ids=[f'P{i}'])
                        for i, item in enumerate(inventory[1])]}
    report = {'coverage_ledger': ledger, 'grounded_draft_identity': draft_identity(sections, ''),
              'delivery': {'status': 'accepted', 'grounded': damage != 'not_grounded'}}
    edition = {'sections': sections, 'overview': '', 'markdown': 'Unreviewed extra text'}
    if damage == 'wrong_draft':
        sections[0]['paragraphs'][0]['text'] += ' Modified.'
    elif damage == 'truncated':
        ledger['items'].pop()
    elif damage == 'unverified':
        ledger['items'][0]['status'] = 'unverified'
    elif damage == 'unchecked':
        ledger['items'] = [None]
    saved = dict(inventory=inventory, report=report, edition=edition, attempt=0)
    engine = SimpleNamespace(quality_coverage_threshold=.9)
    execution = Execution('owner', 'source', MemoryStore())
    with bind(execution), patch('reading_delivery.candidate_checkpoint', return_value=(execution,'key',saved)), \
            patch('reading_delivery.accept_edition', side_effect=RuntimeError('Review required')) as review:
        if damage == 'extra_text':
            result = generate(engine, source, 'Title')
            assert 'Unreviewed extra text' not in result['markdown']
            assert all(line.text.strip() in result['markdown'] for line in lines)
            review.assert_not_called()
        else:
            with pytest.raises(RuntimeError, match='Review required'):
                generate(engine, source, 'Title')
            review.assert_called_once()


@pytest.mark.asyncio
async def test_server_startup_overlaps_independent_reads_without_warming_keys_in_local_mode(monkeypatch):
    import threading
    from api.main import _startup_reads
    barrier = threading.Barrier(2, timeout=5)

    def concurrent(result):
        barrier.wait()
        return result

    jobs, keys = [{'id':'one'}], {'keys':[]}
    read = Mock(side_effect=lambda: concurrent(jobs))
    warm = Mock(side_effect=lambda: concurrent(keys))
    monkeypatch.setattr('api.job_persistence.restore_jobs', read)
    monkeypatch.setattr('api.auth._get_cached_jwks', warm)
    restored, cached = await _startup_reads(True)
    assert (restored, cached) == (jobs, keys)
    read.side_effect = lambda: jobs
    assert await _startup_reads(False) == (jobs, None)
    warm.assert_called_once_with()
    read.side_effect = RuntimeError('storage')
    warm.side_effect = lambda: keys
    with pytest.raises(RuntimeError, match='storage'):
        await _startup_reads(True)


def _page_client(ids):
    import xyz_client
    client = xyz_client.XyzClient.__new__(xyz_client.XyzClient)
    client.session = Mock()
    client.session.get.return_value.content = ''.join(f'<a href="/episode/{eid}">Item</a>' for eid in ids).encode()
    client.get_episode_by_share_url = Mock(side_effect=lambda url: ep(url.rsplit('/',1)[1]))
    return client


def test_subscription_refresh_never_downloads_known_details_or_moves_the_page_boundary():
    # Duplicate anchors and all membership subsets. Keep the selected episode even when absent from the feed.
    ids = [str(i) for i in range(6)]
    for count in range(7):
        for group in itertools.combinations(ids, count):
            known = set(group)
            for order in (ids, ids[::-1]):
                client = _page_client([x for eid in order for x in (eid, eid)])
                for limit in (0, 1, 3, 6):
                    client.get_episode_by_share_url.reset_mock()
                    records, total = client.scan_episode_page('show', limit, existing_ids=known.intersection)
                    expected = [eid for eid in order[:limit] if eid not in known]
                    assert total == limit
                    assert [x.eid for x in records] == expected
                    assert client.get_episode_by_share_url.call_count == len(expected)
    client = _page_client(ids)
    chosen = ep(2, 'Selected')
    assert client.get_episodes_from_page('show', selected=chosen)[2] is chosen
    assert client.get_episode_by_share_url.call_count == len(ids) - 1


@pytest.mark.parametrize('error', ['missing','invalid','wrong_show','wrong_episode'])
def test_a_failed_detail_lookup_does_not_become_an_empty_subscription(error):
    from xyz_client import SubscriptionSourceError
    client = _page_client(['1','2'])
    invalid = None if error == 'missing' else ep({'invalid':'','wrong_episode':'9'}.get(error,'2'))
    if error == 'wrong_show':
        invalid.pid = 'elsewhere'
    client.get_episode_by_share_url.side_effect = lambda url: invalid
    with pytest.raises(SubscriptionSourceError):
        client.scan_episode_page('show', 2, existing_ids=lambda ids: {'1'})
    assert client.get_episode_by_share_url.call_count == 1
    if error == 'wrong_show':
        assert invalid.pid == 'elsewhere'
    assert _page_client([]).scan_episode_page('show', 2) == ([],0)


@pytest.mark.asyncio
async def test_manual_then_scheduled_refresh_only_fetches_new_items(db_interface, client, monkeypatch):
    from api.main import _scan_podcasts_for_new_episodes
    key = db_interface.add_podcast('show', 'Show', cover_url='https://fixture.invalid/cover.jpg')
    db_interface.add_feed_episodes(key, 'show', [ep(i) for i in range(48)])
    page = _page_client(list(range(50)))
    monkeypatch.setattr('xyz_client.get_client', lambda: page)
    response = await client.post('/api/podcasts/show/refresh')
    assert response.status_code == 200
    assert response.json()['total'] == 50 and response.json()['new_episodes'] == 2
    assert page.get_episode_by_share_url.call_count == 2
    assert await _scan_podcasts_for_new_episodes(db_interface) == (0,[])
    assert page.get_episode_by_share_url.call_count == 2
    assert len(db_interface.get_episodes_by_podcast('show')) == 50
