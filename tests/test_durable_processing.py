"""Behavioral tests for interrupted/reclaimed work, checkpoints and model options."""
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from execution_store import Store
from processing_execution import Execution, ProcessingPaused, bind, checkpoint_call, parallel_map, assert_lease
from model_execution import configure, request_options, capabilities


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path/'work.sqlite')


def enqueue(store,owner='alice',task='one',payload=None):
    return store.enqueue(owner,'podcast',task,'source',payload or {'episode_url':'https://example.org/one'})


def test_simultaneous_admission_creates_only_one_attempt(store):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids=list(pool.map(lambda _:enqueue(store),range(8)))
    assert len(set(ids))==1
    assert store.claim('worker')['id']==ids[0]
    assert store.claim('other') is None


def test_expired_lease_is_reclaimed_and_old_worker_cannot_commit(store):
    ident=enqueue(store)
    store.claim('old')
    with store.connection() as db: db.execute('update processing_work set lease_until=0 where id=?',(ident,))
    row=store.claim('new')
    assert row['attempts']==2
    assert store.heartbeat(ident,'old',{}) is None
    assert not store.finish(ident,'old','completed',{})
    execution=Execution('alice','source',store,queue_id=ident,lease_owner='old')
    with bind(execution),pytest.raises(ProcessingPaused): assert_lease()
    assert store.finish(ident,'new','completed',{})


def test_repeated_process_deaths_stop_automatic_retries(store):
    ident=enqueue(store)
    for count in range(3):
        row=store.claim(str(count));assert row['state']=='running'
        with store.connection() as db: db.execute('update processing_work set lease_until=0 where id=?',(ident,))
    assert store.claim('fourth')['state']=='failed'
    assert store.claim('fifth') is None


def test_cancellation_is_owned_and_persisted(store):
    ident=enqueue(store)
    store.cancel('bob','podcast','one')
    assert store.latest('alice','podcast','one')['state']=='queued'
    store.claim('worker')
    store.cancel('alice','podcast','one',deleted=True)
    row=store.heartbeat(ident,'worker',{})
    assert row['cancel_requested'] and row['payload']['deleted']


def test_completed_segment_survives_pause_and_new_execution(store):
    first=Execution('alice','source',store)
    first.pause_requested=True
    generate=Mock(return_value={'text':'complete source section'})
    with bind(first),pytest.raises(ProcessingPaused):
        checkpoint_call('summary',{'model':'one'},generate)
    with bind(Execution('alice','source',store)):
        assert checkpoint_call('summary',{'model':'one'},generate)['text']=='complete source section'
    assert generate.call_count==1
    with bind(Execution('alice','source',store)):
        checkpoint_call('summary',{'model':'changed'},generate)
    with bind(Execution('bob','source',store)):
        checkpoint_call('summary',{'model':'one'},generate)
    assert generate.call_count==3


def test_failed_responses_are_not_checkpointed(store):
    call=Mock(side_effect=[RuntimeError('temporary'),{'text':'fixed'}])
    with bind(Execution('alice','source',store)):
        with pytest.raises(RuntimeError): checkpoint_call('summary','one',call)
        assert checkpoint_call('summary','one',call)=={'text':'fixed'}
    assert call.call_count==2


def test_parallel_segments_retain_context_and_source_order(store):
    barrier=threading.Barrier(2)
    def one(index):
        barrier.wait(timeout=3)
        return checkpoint_call('segment',index,lambda:index)
    execution=Execution('alice','source',store)
    with bind(execution): assert parallel_map(one,[0,1])==[0,1]
    with bind(Execution('alice','source',store)):
        assert checkpoint_call('segment',0,lambda:99)==0


def test_selected_model_options_reach_editor_clones_and_override_legacy_defaults():
    raw=Mock();raw.with_options.return_value=raw
    client=configure(raw,{'reasoning_effort':'high','service_tier':'priority'})
    client.with_options(timeout=10).chat.completions.create(model='selected',reasoning_effort='low')
    assert raw.chat.completions.create.call_args.kwargs=={'model':'selected','reasoning_effort':'high','service_tier':'priority'}


def test_provider_defaults_send_no_options_and_known_model_rejects_bad_value():
    assert request_options({},'https://api.groq.com/openai/v1','openai/gpt-oss-120b')=={}
    from api.custom_models import ModelConfigurationError
    with pytest.raises(ModelConfigurationError):
        request_options({'llm_reasoning_effort':'xhigh'},'https://api.groq.com/openai/v1','openai/gpt-oss-120b')
    assert not capabilities('https://custom.example/v1','gpt-6.1-sol')['known']


def test_drain_blocks_old_embedded_workers_but_not_new_or_external(store):
    import time
    enqueue(store)
    with store.connection() as db:
        db.execute('insert into processing_controls values(?,?,?)',('drain_embedded','new',time.time()+30))
    assert store.claim('old','embedded','old') is None
    assert store.claim('new','embedded','new') is not None
    enqueue(store,task='two')
    assert store.claim('external','worker','old') is not None


def test_source_order_and_timestamps_survive_parallel_audio_completion(store,tmp_path,monkeypatch):
    from transcriber import APITranscriber, Transcript, TranscriptSegment
    audio=tmp_path/'input.mp3';audio.write_bytes(b'audio')
    api=APITranscriber.__new__(APITranscriber);api.max_size=10;api.last_error=''
    api._get_audio_duration=lambda path:1200 if path==audio else 600
    def extract(source,target,start,duration,cancel_check):target.write_bytes(b'chunk');return True
    api._extract_chunk=extract
    barrier=threading.Barrier(2)
    def transcribe(path,eid,language,callback):
        index=int(eid.rsplit('_',1)[1]);barrier.wait(timeout=3)
        return Transcript(eid,'en',600,str(index),[TranscriptSegment(5,10,str(index))])
    api._transcribe_file=transcribe
    with bind(Execution('alice','source',store)):
        result=api._transcribe_large_file(audio,'episode','')
    assert result.text=='0 1'
    assert [segment.start for segment in result.segments]==[5,605]


def test_streamed_podcast_result_is_checkpointed_without_sdk_only_methods(store):
    from processing_execution import model_checkpoint
    class Provider:
        model='selected';base_url='https://example.org/v1';calls=0
        @model_checkpoint('podcast.model')
        def generate(self,prompt,progress_callback=None):
            self.calls+=1
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"overview":"source"}'))])
    provider=Provider()
    with bind(Execution('alice','source',store)):
        first=provider.generate('same',lambda _:None)
    with bind(Execution('alice','source',store)):
        second=provider.generate('same',lambda _:None)
    assert first.choices[0].message.content==second.choices[0].message.content
    assert provider.calls==1


def test_planned_deploy_pauses_do_not_consume_crash_budget(store):
    ident=enqueue(store)
    for _ in range(5):
        assert store.claim('worker')['state']=='running'
        assert store.finish(ident,'worker','queued',{})
    assert store.latest('alice','podcast','one')['attempts']==0


def test_pause_concurrent_with_cancel_cannot_resurrect_queue(store):
    ident=enqueue(store);store.claim('worker')
    store.cancel('alice','podcast','one')
    assert store.finish(ident,'worker','queued',{})
    assert store.latest('alice','podcast','one')['state']=='cancelled'
    assert store.claim('new') is None


def test_worker_completes_persisted_job_and_preserves_checkpoint_on_pause(store,monkeypatch):
    from api.worker import Worker
    from api.routers import processing
    from api.schemas import ProcessingStatus
    ident=enqueue(store,payload={'episode_url':'https://example.org/one','user_id':'alice'})
    job=ProcessingStatus(job_id='one',user_id='alice',status='pending')
    monkeypatch.setattr(processing,'jobs',{'one':job})
    calls=[]
    def process(*args,**kwargs):
        checkpoint_call('test','one',lambda:calls.append(1) or {'complete':True})
        job.status='completed'
    monkeypatch.setattr(processing,'process_episode_sync',process)
    worker=Worker(store=store)
    row=store.claim(worker.ident)
    execution=Execution('alice','source',store,queue_id=ident,lease_owner=worker.ident)
    execution.pause_requested=True
    worker.run(row,execution)
    assert store.latest('alice','podcast','one')['state']=='queued'
    row=store.claim(worker.ident)
    worker.run(row,Execution('alice','source',store,queue_id=ident,lease_owner=worker.ident))
    assert store.latest('alice','podcast','one')['state']=='completed'
    assert calls==[1]
    worker.stop()


def test_summary_settings_resolve_options_without_changing_credentials(monkeypatch):
    from api import llm_settings
    monkeypatch.setattr(llm_settings,'GROQ_API_KEY','test-key')
    result=llm_settings.resolve_llm_settings({'llm_provider':'groq','llm_model':'openai/gpt-oss-120b','llm_reasoning_effort':'low','llm_service_tier':'performance'})
    assert result['api_key']=='test-key'
    assert result['model_options']=={'reasoning_effort':'low','service_tier':'performance'}


def test_official_reasoning_models_omit_unsupported_temperature_without_assuming_gateway_behavior():
    raw=Mock();raw.base_url='https://api.openai.com/v1'
    configure(raw,{}).chat.completions.create(model='gpt-5',temperature=0)
    assert raw.chat.completions.create.call_args.kwargs=={'model':'gpt-5'}
    raw.base_url='https://gateway.example/v1'
    configure(raw,{'reasoning_effort':'high'}).chat.completions.create(model='gpt-5',temperature=0)
    assert raw.chat.completions.create.call_args.kwargs['temperature']==0


def test_checkpoint_cleanup_failure_does_not_block_dispatch(store, monkeypatch):
    from api.worker import Worker
    worker=Worker(store=store)
    monkeypatch.setattr(worker,'adopt',Mock())
    monkeypatch.setattr(store,'prune',Mock(side_effect=RuntimeError('Maintenance unavailable')))
    claim=Mock(return_value=None);monkeypatch.setattr(store,'claim',claim)
    monkeypatch.setattr(worker.stop_event,'wait',lambda *_:worker.stop_event.set())
    worker.loop()
    claim.assert_called_once_with(worker.ident,worker.group,worker.revision)
    worker.stop()


def test_cloud_recovery_admits_legacy_file_jobs_and_explains_unrecoverable_sources(store,monkeypatch):
    from api.worker import Worker
    from api.routers import processing
    from api import job_persistence, supabase_client
    from api.schemas import ProcessingStatus
    monkeypatch.setattr('config.USE_SUPABASE',True)
    monkeypatch.setattr(job_persistence,'restore_jobs',lambda:[])
    saved=Mock();monkeypatch.setattr(job_persistence,'save_job',saved)
    client=Mock();client.table.return_value.select.return_value.in_.return_value.order.return_value.limit.return_value.execute.return_value=SimpleNamespace(data=[])
    monkeypatch.setattr(supabase_client,'get_supabase_admin_client',lambda:client)
    job=ProcessingStatus(job_id='legacy',user_id='alice',status='pending',source_url='https://example.org/episode')
    broken=ProcessingStatus(job_id='no-source',user_id='alice',status='pending')
    monkeypatch.setattr(processing,'jobs',{'legacy':job,'no-source':broken,'anonymous':ProcessingStatus(job_id='anonymous',status='pending',source_url='https://example.org/old')})
    monkeypatch.setattr(processing,'_save_jobs_to_file',lambda:None)
    worker=Worker(store=store)
    worker.adopt()
    row=store.latest('alice','podcast','legacy')
    assert row['state']=='queued' and row['payload']['episode_url']==job.source_url
    assert processing.jobs['no-source'].status=='failed'
    assert processing.jobs['anonymous'].status=='failed'
    assert 'no saved source link' in processing.jobs['no-source'].message
    assert store.latest('alice','podcast','no-source') is None
    worker.adopt()
    assert store.claim(worker.ident)['task_id']=='legacy'
    assert store.claim('second') is None
    worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('alive,age,expected',[(False,0,503),(True,130,503),(True,0,200)])
async def test_health_requires_a_live_dispatcher_in_embedded_mode(monkeypatch,alive,age,expected):
    import time
    from fastapi import Response
    from api import main
    monkeypatch.setattr('execution_store.enabled',lambda:True)
    monkeypatch.setattr('execution_store.role',lambda:'embedded')
    monkeypatch.setattr(main.app.state,'processing_worker',SimpleNamespace(thread=SimpleNamespace(is_alive=lambda:alive),last_poll=time.monotonic()-age),raising=False)
    response=Response();body=await main.health_check(response)
    assert response.status_code==expected
    assert body['status']==('ok' if expected==200 else 'processing_unavailable')


def test_adoption_does_not_finalize_cancellation_owned_by_live_workers(store, monkeypatch):
    from api.worker import Worker
    from api.routers import processing
    from api.schemas import ProcessingStatus
    monkeypatch.setattr('config.USE_SUPABASE', False)
    monkeypatch.setattr('api.job_persistence.restore_jobs', lambda: [])
    job = ProcessingStatus(job_id='podcast', user_id='alice', status='cancelling')
    monkeypatch.setattr(processing, 'jobs', {'podcast':job})
    update_job = Mock()
    monkeypatch.setattr(processing, 'update_job_status', update_job)
    db = Mock()
    db.list_tasks.return_value = [{'id':'video', 'user_id':'alice', 'status':'cancelling'}]
    monkeypatch.setattr('video_task_db.get_video_task_db', lambda: db)
    store.enqueue('alice','podcast','podcast','podcast:one',{})
    store.enqueue('alice','video','video','video:one',{})
    worker = Worker(store=store)
    try:
        store.claim(worker.ident)
        store.claim(worker.ident)
        worker.adopt()
    finally:
        worker.stop()
    update_job.assert_not_called()
    db.update_task.assert_not_called()
    assert store.latest('alice','video','video')['state']=='running'
    assert job.status=='cancelling'


@pytest.mark.parametrize('active', [False, True])
def test_dispatcher_backs_off_only_on_consecutive_idle_failures(active, monkeypatch):
    from api.worker import Worker
    store = Mock(cloud=True)
    poll = store.control if active else store.claim
    poll.side_effect = [RuntimeError('402')] * 7 + [None, RuntimeError('402')]
    store.claim.return_value = None
    worker = Worker(store=store)
    worker.idle_wake = threading.Event()
    worker.adopt = Mock()
    if active:
        future = Mock()
        future.done.return_value = False
        worker.active['job'] = (future, Mock())
        store.heartbeat.return_value = {}
    worker.last_poll = 0
    delays = []

    def observe(delay):
        delays.append(delay)
        if len(delays) <= 7:
            assert worker.last_poll == 0
        if len(delays) == 9:
            worker.stop_event.set()

    monkeypatch.setattr(worker.stop_event if active else worker.idle_wake, 'wait', observe)
    try:
        worker.loop()
        assert delays == ([3] * 9 if active else [3, 6, 12, 24, 48, 60, 60, 15, 3])
        assert worker.last_poll > 0
        assert store.heartbeat.call_count == int(active)
        assert store.control.call_count == (9 if active else 0)
        assert store.claim.call_count == (1 if active else 9)
    finally:
        worker.stop()


def test_cloud_admission_wakes_idle_worker_across_store_instances(monkeypatch):
    from api.worker import Worker
    import execution_store
    signal = threading.Event()
    monkeypatch.setattr(execution_store, 'embedded_work_available', signal)
    monkeypatch.setattr('api.worker.embedded_work_available', signal)
    client = Mock()
    request = client.rpc.return_value.execute
    request.side_effect = RuntimeError('unavailable')
    api_store = Store(client=client)
    with pytest.raises(RuntimeError):
        enqueue(api_store)
    assert not signal.is_set()
    request.side_effect = None
    request.return_value.data = 'queued-id'
    store = Store(client=Mock())
    worker = Worker(store=store)
    worker.adopt = Mock()
    store.prune = Mock()
    store.claim = Mock(return_value=None)
    store.control = Mock()
    waiting, resumed = threading.Event(), threading.Event()
    real_wait = signal.wait
    delays = []

    def wait(delay):
        delays.append(delay)
        (waiting if len(delays) == 1 else resumed).set()
        return real_wait(delay)

    monkeypatch.setattr(signal, 'wait', wait)
    worker.start()
    try:
        assert waiting.wait(2)
        assert enqueue(api_store) == 'queued-id'
        assert resumed.wait(2)
        assert delays == [15, 15]
        assert store.claim.call_count == 2
        store.control.assert_not_called()
    finally:
        worker.stop()
    assert not worker.thread.is_alive()


def test_standalone_worker_keeps_cross_process_poll_interval(monkeypatch):
    from api.worker import Worker
    store = Mock(cloud=True)
    store.claim.return_value = None
    worker = Worker(store=store, group='worker')
    worker.adopt = Mock()
    wait = Mock(side_effect=lambda delay: worker.stop_event.set())
    monkeypatch.setattr(worker.stop_event, 'wait', wait)
    try:
        worker.loop()
        wait.assert_called_once_with(3)
        store.claim.assert_called_once_with(worker.ident, 'worker', worker.revision)
    finally:
        worker.stop()


def test_recovery_respects_cloud_completion_of_pending_local_job(monkeypatch):
    from api.worker import Worker
    from api.routers import processing
    from api.schemas import ProcessingStatus
    monkeypatch.setattr('config.USE_SUPABASE', True)
    job = ProcessingStatus(job_id='stale', user_id='owner', status='pending')
    monkeypatch.setattr(processing, 'jobs', {'stale': job})
    restore = Mock(return_value=[dict(job.model_dump(), status='completed')])
    monkeypatch.setattr('api.job_persistence.restore_jobs', restore)
    client = Mock()
    query = client.table.return_value.select.return_value.in_.return_value
    query.order.return_value.limit.return_value.execute.return_value.data = []
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client', lambda: client)
    store = Mock()
    store.recovery_records.return_value = {}
    worker = Worker(store=store)
    try:
        worker.adopt()
        restore.assert_called_once_with()
        store.latest.assert_not_called()
        store.enqueue.assert_not_called()
    finally:
        worker.stop()
