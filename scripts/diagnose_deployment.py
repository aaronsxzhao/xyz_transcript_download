"""Read deployment metadata and emit only a whitelist of diagnostic fields."""
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


def safe_youtube_reports(text: str) -> list:
    reports = []
    codes = {'ok','missing_cookie','invalid_cookie','cookie_expired','sign_in_or_bot_challenge',
             'rate_limited','forbidden','unavailable','runtime_missing','timeout','network_error',
             'no_media','invalid_media','storage_unavailable','extractor_error'}
    for payload in re.findall(r'YouTube verification (\{[^\n]+\})', text):
        try: source = json.loads(payload)
        except ValueError: continue
        if not isinstance(source, dict) or not isinstance(source.get('code'), str) or source['code'] not in codes: continue
        reference = source.get('reference')
        if not isinstance(reference, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', reference): continue
        row = {'reference':reference, 'code':source['code']}
        for field in ('cookie_present', 'metadata_ok', 'download_ok'):
            if type(source.get(field)) is bool: row[field] = source[field]
        if type(source.get('sample_bytes')) is int and 0 <= source['sample_bytes'] <= 65536:
            row['sample_bytes'] = source['sample_bytes']
        if isinstance(source.get('stage'), str) and source['stage'] in {'cookie','startup','metadata','media','complete'}: row['stage'] = source['stage']
        revision = source.get('revision')
        if isinstance(revision, str) and re.fullmatch(r'[0-9a-f]{40}', revision): row['revision'] = revision
        reports.append(row)
    return reports[-5:]


def safe_log_summary(text: str) -> dict:
    exceptions = [name for name in (
        "ModuleNotFoundError", "ImportError", "SyntaxError", "IndentationError",
        "TypeError", "NameError", "AttributeError", "RuntimeError", "ValueError",
        "OSError", "PermissionError", "FileNotFoundError", "MemoryError",
        "ReadTimeout", "ConnectTimeout", "PoolTimeout", "WriteTimeout",
        "RemoteProtocolError", "LocalProtocolError", "ConnectError", "ReadError", "APIError",
    ) if name + ":" in text]
    missing = re.findall(r"ModuleNotFoundError: No module named ['\"]([A-Za-z0-9_.]{1,100})['\"]", text)
    missing = [name for name in missing if not name.startswith(("eyJ", "sb_", "ghp_"))]
    frames = re.findall(r'File "(/app/[A-Za-z0-9_./-]+\.py)", line ([0-9]+)', text)
    return {
        "youtube_verifications": safe_youtube_reports(text),
        "exception_types": exceptions,
        "missing_modules": sorted(set(missing)),
        "source_frames": [{"file": path, "line": int(line)} for path, line in frames[-10:]],
        "startup_complete": "Application startup complete" in text,
        "startup_failed": "Application startup failed" in text,
        "listen_ports": sorted(set(re.findall(r"Uvicorn running on http://[^/\s]+:([0-9]+)", text))),
        "out_of_memory": bool(re.search(r"out of memory|OOMKilled", text, re.I)),
        "tunnel_connected": "Registered tunnel connection" in text,
        "origin_unreachable": bool(re.search(r"Unable to reach the origin service|connection refused", text, re.I)),
        "tunnel_configuration_error": bool(re.search(r"failed to parse tunnel|error parsing tunnel token", text, re.I)),
        "auth_jwks_failures": text.count("[Auth] Failed to fetch JWKS"),
        "auth_api_failures": text.count("[Auth] Supabase API failed"),
        "database_error_codes": sorted(set(re.findall(r"\b(?:PGRST[0-9]{3}|42P01|42703|57014|53300)\b", text))),
        "http2_terminated": text.count("ConnectionTerminated"),
        "http2_stream_reset": text.count("StreamReset"),
        "episode_http_statuses": {status:len(re.findall(r'"GET /api/podcasts/[^/\s]+/episodes[^"\n]* HTTP/[^"\n]+" '+status+r'\b',text)) for status in ('200','401','403','404','500','502','503','504')},
        "platform_account_http_statuses": {
            path: {status: len(re.findall(r'"(?:GET|POST) ' + re.escape(path) + r'(?:\?[^"\s]*)? HTTP/[^"\n]+" ' + status + r'\b', text))
                   for status in ('200','400','401','403','404','500','502','503','504')}
            for path in ('/api/cookies/bilibili/qr/generate','/api/cookies/bilibili/qr/poll',
                         '/api/cookies/youtube','/api/cookies/upload-file','/api/cookies/save-simple')
        },
        "summary_failures": {
            "output_limit": text.count("Summary response was incomplete (length)") + text.count("The model reached its summary output limit."),
            "empty_key_points": text.count("Summary contains no key points"),
            "json_parse": text.count("Failed to parse LLM response as JSON"),
            "empty_choices": text.count("IndexError: list index out of range"),
            "connection": len(re.findall(r"APIConnectionError|APITimeoutError", text)),
        },
        "summary_audit_issues": {
            issue: len(re.findall(r"Delivering (?:video )?draft after audit failure: " + re.escape(issue) + r"\b", text)) + sum(issue in row.split(',') for row in re.findall(r"(?:Podcast|Video) review retained valid items; unresolved checks: ([a-z_,]+)", text))
            for issue in ("missing_units", "invalid_note_reference", "invalid_addition", "ungrounded_edit", "unknown_edit_field", "duplicate_edit_field", "invalid_lists", "invalid_receipt", "unknown_or_duplicate_unit", "invalid_kind", "SummaryOutputError", "JSONDecodeError", "RuntimeError")
        },
        "timeout_mentions": len(re.findall(r"ReadTimeout|ConnectTimeout|PoolTimeout|timed out", text)),
        "custom_model_probe_failures": {
            operation: len(re.findall(r"Custom model probe failed: operation=" + operation + r"\b", text))
            for operation in ("models", "summary", "transcription")
        },
        "custom_model_error_types": {
            operation: {
                name: len(re.findall(r"Custom model probe failed: operation=" + operation +
                                     r" error_type=" + name + r" upstream_status=[0-9]{1,3}\b", text))
                for name in ("APIConnectionError", "APITimeoutError", "AuthenticationError",
                             "PermissionDeniedError", "NotFoundError", "RateLimitError",
                             "InternalServerError", "APIStatusError", "ModelConfigurationError",
                             "AttributeError", "TypeError", "ValueError", "JSONDecodeError")
            } for operation in ("models", "summary", "transcription")
        },
        "model_http_statuses": {
            status: len(re.findall(r'"POST /api/settings/models HTTP/[^"\n]+" ' + status + r'\b', text))
            for status in ('200', '401', '403', '422', '500', '502', '503', '504')
        },
        "custom_model_upstream_5xx": len(re.findall(r"Custom model probe failed: [^\r\n]*\bupstream_status=5[0-9]{2}\b", text)),
    }


def safe_health(data: bytes) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    result = {}
    if value.get("status") in ("ok", "healthy", "error", "unhealthy"):
        result["status"] = value["status"]
    revision = value.get("revision")
    if isinstance(revision, str) and (revision == "unknown" or re.fullmatch(r"[0-9a-f]{40}", revision)):
        result["revision"] = revision
    return result


def _python_health(url: str) -> dict:
    # The release runner imports oci_json with only the standard library.
    # HTTPX is installed on the diagnostics runner, not the release runner.
    import httpx

    # Identify the monitor explicitly. The edge rejects urllib's default client
    # signature (1010). Keep the request anonymous, with TLS checks enabled.
    headers = {
        "User-Agent": "xyz-transcript-health/1.0 (+https://github.com/aaronsxzhao/xyz_transcript_download)",
        "Accept": "application/json",
        "Cache-Control": "no-cache",
    }
    with httpx.stream("GET", url, headers=headers, timeout=15, follow_redirects=False) as response:
        result = {"http_status": response.status_code}
        body = next(response.iter_bytes(chunk_size=16385), b"")
        if response.status_code == 200:
            result["health"] = safe_health(body) if len(body) <= 8192 else {}
        else:
            codes = re.findall(rb"error\s+code\s*:?\s*([0-9]{3,4})\b", body, re.I)
            if codes:
                result["edge_error_codes"] = sorted({code.decode("ascii") for code in codes})
        return result


def _curl_health(url: str) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "health.json"
        probe = subprocess.run([
            "curl", "--silent", "--show-error", "--max-time", "15", "--output", str(path),
            "--header", "Cache-Control: no-cache", "--max-filesize", "8192",
            "--write-out", "%{http_code}", url,
        ], capture_output=True, text=True, timeout=20)
        result = {"exit_code": probe.returncode}
        if re.fullmatch(r"[0-9]{3}", probe.stdout):
            result["http_status"] = int(probe.stdout)
        if path.exists() and path.stat().st_size <= 8192:
            result["health"] = safe_health(path.read_bytes())
        return result


def probe_public_api(expected_revision: str = "") -> bool:
    url = "https://aipodcastsummary.online/api/health"
    passed = True
    revisions = set()
    for name, check in (("python", _python_health), ("curl", _curl_health)):
        try:
            result = check(url)
        except Exception as exc:
            result = {"error_type": type(exc).__name__}
        health = result.get("health", {})
        revision = health.get("revision", "")
        ok = bool(
            not result.get("exit_code") and result.get("http_status") == 200
            and health.get("status") == "ok" and re.fullmatch(r"[0-9a-f]{40}", revision)
            and (not expected_revision or revision == expected_revision)
        )
        print(json.dumps({"probe": name, **result, "passed": ok}))
        passed = passed and ok
        revisions.add(revision)
    return passed and len(revisions) == 1


def oci_json(arguments: list[str], query: str) -> dict:
    command = subprocess.run(["oci", *arguments, "--query", query, "--output", "json"],
                             capture_output=True, text=True, timeout=60)
    if command.returncode:
        error = re.search(r'"code"\s*:\s*"([A-Za-z0-9_.-]+)"', command.stderr)
        print(json.dumps({"oci_error": error.group(1) if error else "command_failed"}))
        return {}
    return json.loads(command.stdout)


def probe_access_controls() -> None:
    for path, expected in (
        ("/api/podcasts", 401), ("/api/settings", 401),
        ("/data/screenshots/__deployment_probe__.jpg", 403), ("/data/jobs.json", 404),
    ):
        result = subprocess.run([
            "curl", "--silent", "--show-error", "--location", "--max-time", "15",
            "--output", os.devnull, "--write-out", "%{http_code}",
            "https://aipodcastsummary.online" + path,
        ], capture_output=True, text=True, timeout=20)
        status = int(result.stdout) if result.stdout.isdigit() else 0
        print(json.dumps({"access_probe": path, "http_status": status,
                          "expected_status": expected, "passed": status == expected}))


def probe_loading() -> None:
    """Measure public page/assets without credentials or publishing page contents."""
    with tempfile.TemporaryDirectory() as directory:
        paths = ["/", "/api/auth/config"]
        for index, path in enumerate(paths):
            body = Path(directory) / f"body-{index}"
            headers = Path(directory) / f"headers-{index}"
            result = subprocess.run([
                "curl", "--silent", "--show-error", "--compressed", "--max-time", "20",
                "--output", str(body), "--dump-header", str(headers),
                "--write-out", '%{json}', "https://aipodcastsummary.online" + path,
            ], capture_output=True, text=True, timeout=25)
            try:
                metrics = json.loads(result.stdout)
            except ValueError:
                metrics = {}
            report = {key: metrics.get(key) for key in (
                "http_code", "time_connect", "time_starttransfer", "time_total", "size_download",
            )}
            if headers.exists():
                for line in headers.read_text().splitlines():
                    key, _, value = line.partition(":")
                    if key.lower() in {"cache-control", "content-encoding", "cf-cache-status"}:
                        report[key.lower()] = value.strip()[:100]
            print(json.dumps({"loading_probe": path, **report}))
            if path == "/" and body.exists():
                assets = re.findall(r'(?:src|href)="(/assets/[A-Za-z0-9_.-]+\.(?:js|css))"', body.read_text())
                paths.extend(list(dict.fromkeys(assets))[:8])


def inspect_containers() -> None:
    instance = oci_json([
        "container-instances", "container-instance", "get", "--container-instance-id",
        os.environ["CONTAINER_INSTANCE_ID"],
    ], 'data.{state:"lifecycle-state",containers:containers[*]."container-id"}')
    print(json.dumps({"instance_state": instance.get("state"), "container_count": len(instance.get("containers") or [])}))
    for container_id in instance.get("containers") or []:
        container = oci_json([
            "container-instances", "container", "get", "--container-id", container_id,
        ], 'data.{name:"display-name",state:"lifecycle-state",image:"image-url",pull_policy:"image-pull-policy",exit_code:"current-runtime-state"."exit-code",restart_count:"restart-count",memory_gb:"resource-config"."memory-limit-in-gbs",port:"environment-variables".PORT}')
        if not re.fullmatch(r"[0-9]{1,5}", str(container.get("port"))):
            container["port"] = None
        image = container.get("image") or ""
        image = image.split("?", 1)[0]
        if "@" in image and "@sha256:" not in image:
            image = image.rsplit("@", 1)[-1]
        container["image"] = image
        print(json.dumps({"container": container}))
        for previous in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "container.log"
                arguments = ["oci", "container-instances", "container", "retrieve-logs",
                             "--container-id", container_id, "--file", str(path)]
                if previous:
                    arguments.extend(["--is-previous", "true"])
                command = subprocess.run(arguments, capture_output=True, timeout=60)
                result = {"container_name": container.get("name"), "previous_run": previous}
                if command.returncode == 0 and path.exists():
                    result["logs"] = safe_log_summary(path.read_text(errors="replace"))
                else:
                    result["logs_available"] = False
                print(json.dumps(result))

    from scripts.platform_diagnostics import run
    if not run():
        raise RuntimeError("Scoped platform diagnostics did not pass")


def profile_library(settings: dict) -> None:
    # Compatibility helper for historical callers; never export runtime keys.
    with tempfile.TemporaryDirectory() as directory:
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith('SUPABASE_') and key not in {'GROQ_API_KEY', 'LLM_API_KEY'}}
        result = subprocess.run(["python", "-m", "scripts.platform_diagnostics"], env=environment,
                                capture_output=True, text=True, timeout=360)
        # Child output is still whitelisted so future logging cannot leak data.
        valid = False
        failed = result.returncode != 0
        for line in result.stdout.splitlines():
            try:
                report = json.loads(line)
            except ValueError:
                continue
            label = report.get("library_profile")
            if label not in {"live_processing_admission", "probe_summary_en", "probe_summary_zh","restricted_summary", "live_restricted_summary", "check_restricted_summary", "content_updates", "live_content_updates", "stats", "podcasts", "recent_summaries", "channels", "queue", "progress", "live_progress", "settings",
                             "podcast_index", "live_podcast_index", "podcast_detail", "episodes", "summary", "transcript", "channel_videos", "reported_episodes", "reported_summary", "reported_video_note", "video_detail", "video_note", "empty", "failed",
                             "live_auth", "live_podcasts", "live_channels", "live_episodes", "live_summary", "live_transcript", "live_settings", "live_channel_videos", "live_reported_episodes", "live_reported_summary", "live_reported_video_note", "live_unavailable",
                             "browser_dashboard", "browser_podcasts", "browser_videos", "browser_channel", "browser_episodes", "browser_viewer", "browser_video_note", "browser_settings",
                             "reported_episode_failure", "live_reported_episode_failure", "check_episode_navigation", "check_podcast_index", "check_public_covers", "check_dashboard", "check_episodes", "check_channel", "check_summary", "check_video_note", "check_settings", "check_library", "check_cached_settings", "check_latest_summary", "check_local_video_note", "reported_latest_summary", "completed_local_video", "live_reported_latest_summary", "live_completed_local_video"}:
                continue
            safe = {"library_profile": label}
            safe.update({key: report[key] for key in ("waiting_jobs", "active_jobs", "jobs_without_source", "language_matches", "audit_completed", "han_characters", "latin_characters", "source_access_visible", "invalid_summary_collapsed", "new_content_items", "channels_opened", "navigation_stage", "error_kind", "max_navigation_ms", "dashboard_order", "covers_checked", "covers_loaded", "covers_failed", "cover_disk_hits", "cover_storage_hits", "cover_origin_hits", "upstream_403", "upstream_404", "stat_colors", "artwork_items", "topic_columns", "largest_preview_width", "largest_preview_height", "document_wire_bytes", "document_decoded_bytes", "bootstrap", "program_embedded", "module_requests", "module_failures", "script_errors", "public_cache_files", "private_cache_files", "first_paint_ms", "asset_wire_bytes", "asset_decoded_bytes", "milliseconds", "first_byte_ms", "wire_bytes", "document_ms", "api_ms", "server_ms", "samples", "cached", "worst_ms", "error_count", "slow_count", "js_errors", "failed_requests", "loaded_images", "missing_images", "note_ready_ms", "mindmap_ms", "return_to_note_ms", "database_requests", "response_bytes", "gzip_bytes", "status")
                         if isinstance(report.get(key), int) and 0 <= report[key] <= 10**9})
            safe.update({key: report[key] for key in ('llm_key_saved','llm_key_error','whisper_key_saved','whisper_key_error')
                         if type(report.get(key)) is int and report[key] in (0, 1)})
            print(json.dumps(safe))
            valid = True
            failed = failed or label == "failed" or ("status" in safe and safe["status"] != 200)
        if not valid or failed:
            raise RuntimeError("Read-only library profile did not pass")


def probe_groq_summary(api_key: str) -> None:
    """Verify the existing key with synthetic content; never log response bodies."""
    payload = {"model": "openai/gpt-oss-120b", "messages": [
        {"role": "user", "content": 'Reply with JSON: {"ok":true}'}
    ], "response_format": {"type": "json_object"}, "max_completion_tokens": 1024, "reasoning_effort": "low"}
    request = urllib.request.Request("https://api.groq.com/openai/v1/chat/completions",
                                     data=json.dumps(payload).encode(), headers={
                                         "Authorization": "Bearer " + api_key,
                                         "Content-Type": "application/json", "User-Agent": "podcast-provider-check/1.0",
                                     })
    report = {"summary_provider_probe": "groq", "model": payload["model"]}
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
            content = data["choices"][0]["message"]["content"]
            report.update(http_status=response.status, valid_json=isinstance(json.loads(content), dict))
    except urllib.error.HTTPError as error:
        report.update(http_status=error.code, valid_json=False)
    except Exception as error:
        report.update(error_type=type(error).__name__, valid_json=False)
    print(json.dumps(report))


def main() -> int:
    healthy = probe_public_api(os.environ.get("EXPECTED_REVISION", ""))
    probe_access_controls()
    probe_loading()
    inspect_containers()
    if not healthy:
        print("Public health probes did not confirm the same healthy revision.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
