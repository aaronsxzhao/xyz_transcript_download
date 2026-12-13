"""Production diagnostics must not publish arbitrary log or health contents."""
from scripts.diagnose_deployment import safe_health, safe_log_summary


def test_custom_probe_failures_are_counted_without_returning_private_messages():
    report=safe_log_summary('Custom model probe failed: operation=summary error_type=APIStatusError upstream_status=502\nCustom model probe failed: operation=models error_type=APIConnectionError upstream_status=0\nsecret-key private endpoint')
    assert report['custom_model_probe_failures']=={'models':1,'summary':1,'transcription':0}
    assert report['custom_model_upstream_5xx']==1
    assert 'secret-key' not in str(report) and 'private endpoint' not in str(report)


def test_diagnostics_whitelist_startup_failures():
    text = '''Authorization: Bearer super-secret-value
  File "/app/api/main.py", line 17, in <module>
ModuleNotFoundError: No module named 'missing_dependency'
ValueError: password=do-not-publish
'''
    summary = safe_log_summary(text)
    assert summary["missing_modules"] == ["missing_dependency"]
    assert summary["source_frames"] == [{"file": "/app/api/main.py", "line": 17}]
    assert "ValueError" in summary["exception_types"]
    assert "super-secret-value" not in str(summary)
    assert "do-not-publish" not in str(summary)


def test_diagnostics_only_report_public_health_fields():
    assert safe_health(b'{"status":"ok","revision":"unknown","token":"secret"}') == {"status":"ok", "revision":"unknown"}
    assert safe_health(b'{"revision":"private-value","password":"secret"}') == {}
    assert safe_health(b'invalid json') == {}


def test_library_profile_never_logs_credentials_or_arbitrary_child_output(capsys):
    import json
    from types import SimpleNamespace
    from unittest.mock import patch
    from scripts.diagnose_deployment import profile_library
    output = json.dumps({"library_profile": "video_note", "status": 200, "milliseconds": 12,
                         "api_key": "secret-value", "content": "private-note"})
    with patch("scripts.diagnose_deployment.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=output)):
        profile_library({"SUPABASE_SERVICE_KEY": "secret-value", "UNRELATED_SECRET": "private-note"})
    text = capsys.readouterr().out
    assert "secret-value" not in text and "private-note" not in text
    assert json.loads(text) == {"library_profile": "video_note", "status": 200, "milliseconds": 12}


def test_public_probes_only_get_and_keep_credentials_out_of_arguments(monkeypatch):
    import json
    from types import SimpleNamespace
    from scripts.profile_library import profile_public_routes
    calls = []
    monkeypatch.setenv("PLATFORM_TEST_TOKEN", "ptt_private-test-token")
    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[-1].endswith('/api/jobs'):
            return SimpleNamespace(returncode=0,stdout=json.dumps({'jobs':[
                {'status':'pending','episode_title':'private-title','source_url':''},
                {'status':'transcribing','source_url':'https://private.example/episode'},
                {'status':'completed','source_url':''},
            ]}))
        return SimpleNamespace(stdout=json.dumps({"http_code": 200, "time_total": .25,
                                                  "time_starttransfer": .2, "size_download": 123}))
    monkeypatch.setattr("scripts.profile_library.subprocess.run", run)
    reports = profile_public_routes("private-owner", [("podcasts", "/api/podcasts"), ("settings", "/api/settings")])
    assert [r["library_profile"] for r in reports] == ["live_processing_admission", "live_auth", "live_podcasts", "live_settings"]
    assert reports[0]=={'library_profile':'live_processing_admission','status':200,'waiting_jobs':1,'active_jobs':2,'jobs_without_source':1}
    assert all(r["status"] == 200 and r["milliseconds"] == 250 for r in reports[1:])
    assert 'private-title' not in str(reports) and 'private.example' not in str(reports)
    for command, kwargs in calls:
        assert "--data" not in command and "--request" not in command
        assert command[-1].startswith("https://aipodcastsummary.online/api/")
        assert "Bearer" not in str(command) and "private-signing-secret" not in str(command)
        assert kwargs["input"].startswith("Authorization: Bearer ")
    assert "private-owner" not in str(reports) and "Bearer" not in str(reports)


def test_summary_failure_diagnostics_emit_only_counts():
    report = safe_log_summary('Summary response was incomplete (length). secret-key private content\nIndexError: list index out of range')
    assert report['summary_failures']['output_limit'] == 1
    assert report['summary_failures']['empty_choices'] == 1
    assert 'secret-key' not in str(report)


def test_audit_issue_counts_do_not_include_private_source_or_unknown_labels():
    report=safe_log_summary('Delivering video draft after audit failure: invalid_note_reference\nDelivering draft after audit failure: missing_units\nDelivering draft after audit failure: secret-token')
    assert report['summary_audit_issues']['invalid_note_reference']==1
    assert report['summary_audit_issues']['missing_units']==1
    assert 'secret-token' not in str(report)


def test_partial_review_diagnostics_count_only_whitelisted_reasons():
    report=safe_log_summary('Video review retained valid items; unresolved checks: invalid_addition,missing_units\nPodcast review retained valid items; unresolved checks: missing_units\nprivate source and secret-token')
    assert report['summary_audit_issues']['missing_units']==2
    assert report['summary_audit_issues']['invalid_addition']==1
    assert 'private source' not in str(report)
    assert 'secret-token' not in str(report)


def test_platform_account_diagnostics_count_statuses_without_login_keys():
    text = '\n'.join([
        '"GET /api/cookies/bilibili/qr/generate HTTP/1.1" 502 Bad Gateway',
        '"GET /api/cookies/bilibili/qr/poll?qrcode_key=private-key HTTP/1.1" 200 OK',
        '"POST /api/cookies/upload-file HTTP/1.1" 200 OK',
        'Cookie: SID=private-value',
    ])
    report=safe_log_summary(text)
    counts=report['platform_account_http_statuses']
    assert counts['/api/cookies/bilibili/qr/generate']['502']==1
    assert counts['/api/cookies/bilibili/qr/poll']['200']==1
    assert counts['/api/cookies/upload-file']['200']==1
    assert 'private-' not in str(report)


def test_youtube_verification_reports_are_whitelisted_and_bounded():
    import json
    payload={'reference':'550e8400-e29b-41d4-a716-446655440000','code':'forbidden','stage':'media','cookie_present':True,'metadata_ok':True,'download_ok':False,'sample_bytes':0,'revision':'a'*40,'message':'secret-cookie','url':'https://private.example','runtime':{'key':'secret-key'}}
    report=safe_log_summary(('YouTube verification '+json.dumps(payload)+'\n')*8)
    assert len(report['youtube_verifications'])==5
    assert report['youtube_verifications'][0]['code']=='forbidden'
    assert 'secret' not in json.dumps(report) and 'private.example' not in json.dumps(report)
    payload.update(code='secret-token')
    assert safe_log_summary('YouTube verification '+json.dumps(payload))['youtube_verifications']==[]


def test_model_error_types_are_fixed_labels_only():
    report = safe_log_summary("Custom model probe failed: operation=models error_type=AttributeError upstream_status=0\n"
                              "Custom model probe failed: operation=models error_type=secret-value upstream_status=0\n"
                              '\"POST /api/settings/models HTTP/1.1\" 502 Bad Gateway')
    assert report['custom_model_error_types']['models']['AttributeError'] == 1
    assert report['model_http_statuses']['502'] == 1
    assert 'secret-value' not in str(report)


def test_release_helpers_import_without_cloud_or_application_packages():
    import subprocess
    import sys
    from pathlib import Path

    # run_path uses a non-main name, so neither drain nor health I/O can run.
    subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import runpy; runpy.run_path('scripts/drain_processing.py'); "
         "runpy.run_path('scripts/verify_deployment.py')"],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=15,
    )


def test_anonymous_health_clients_require_the_same_live_revision(monkeypatch, capsys):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from contextlib import nullcontext

    import httpx
    from scripts import diagnose_deployment as diagnostics

    revision = "a" * 40
    payload = {"status": "ok", "revision": revision, "token": "private-value"}
    seen = []

    def stream(method, url, **options):
        assert method == "GET" and url.endswith("/api/health")
        assert options["headers"]["User-Agent"].startswith("xyz-transcript-health/")
        assert set(options["headers"]) == {"User-Agent", "Accept", "Cache-Control"}
        assert options["follow_redirects"] is False and options.get("verify", True)
        seen.append("python")
        return nullcontext(httpx.Response(200, json=payload))

    def curl(args, **options):
        assert args[-1].endswith("/api/health") and "--insecure" not in args
        Path(args[args.index("--output") + 1]).write_text(json.dumps(payload))
        seen.append("curl")
        return SimpleNamespace(returncode=0, stdout="200")

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(diagnostics.subprocess, "run", curl)
    assert diagnostics.probe_public_api(revision)
    assert seen == ["python", "curl"]
    assert not diagnostics.probe_public_api("b" * 40)
    assert "private-value" not in capsys.readouterr().out
    monkeypatch.setattr(diagnostics, "_curl_health", lambda _: {
        "http_status": 200, "health": {"status": "ok", "revision": "b" * 40},
    })
    assert not diagnostics.probe_public_api()


def test_python_denial_fails_diagnostics_even_if_curl_passes(monkeypatch, capsys):
    import json
    from contextlib import contextmanager, nullcontext

    import httpx
    from scripts import diagnose_deployment as diagnostics

    revision = "d" * 40
    monkeypatch.setenv("EXPECTED_REVISION", revision)
    others = []
    for name in ("probe_access_controls", "probe_loading", "inspect_containers"):
        monkeypatch.setattr(diagnostics, name, lambda item=name: others.append(item))
    monkeypatch.setattr(diagnostics, "_curl_health", lambda _: {
        "http_status": 200, "health": {"status": "ok", "revision": revision},
    })

    @contextmanager
    def denied(*args, **kwargs):
        yield httpx.Response(403, text="error code: 1010 private-data")

    monkeypatch.setattr(httpx, "stream", denied)
    assert diagnostics.main() == 1
    assert len(others) == 3
    output = capsys.readouterr().out
    assert "private-data" not in output
    assert json.loads(output.splitlines()[0]) == {
        "probe": "python", "http_status": 403, "edge_error_codes": ["1010"], "passed": False,
    }
    for data in (b'{}', b'invalid', b'{"status":"ok","revision":"unknown"}',
                 b'{"status":"error"}', b' ' * 8200):
        monkeypatch.setattr(httpx, "stream", lambda *args, **kw: nullcontext(httpx.Response(200, content=data)))
        assert diagnostics.main() == 1

    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("private-data")

    monkeypatch.setattr(httpx, "stream", timeout)
    assert diagnostics.main() == 1
    assert "private-data" not in capsys.readouterr().out
