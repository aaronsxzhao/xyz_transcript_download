"""One-time, backed-up repair of the two explicitly reported reading notes.

Generate from saved transcripts only. Private source, old/new notes and provenance
are encrypted for GitHub. Only small completion receipts go to Storage.
No audio download, retranscription, account settings or notifications are changed.
"""
import contextlib
from dataclasses import asdict
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from source_coverage import EDITORIAL_VERSION
from scripts.github_backup import RepairBundle

TARGETS = ((138, "6ad6a22b336a696d21590ba6"), (137, "6ad0a61f0e4e410a05bd5f13"))
BUCKET = "application-backups"
_PHASE = 0


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def note_content(note):
    row = asdict(note)
    return {key: row[key] for key in ("episode_id", "title", "overview", "topics", "takeaways", "key_points")}


def verified_upload(storage, path, value, metadata=None):
    content = encoded(value)
    if isinstance(storage, RepairBundle):
        storage.add(path, content, metadata)
        return
    if not path.endswith('/complete.json') or metadata is not None:
        raise RuntimeError('Only repair completion receipts belong in Storage')
    storage.upload(path, content, file_options={"content-type": "application/json", "upsert": "false"})
    if storage.download(path) != content:
        raise RuntimeError("Repair receipt verification failed")


def archive_audit_failure(storage, path, error):
    """Keep raw editorial diagnostics private; CI receives no model text."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        response = getattr(error, "audit_response", None)
        if isinstance(response, dict):
            feedback = getattr(error, "audit_feedback", {})
            shapes = [{"keys": list(row), "field": row.get("field"), "source_ids": row.get("source_ids")}
                      for row in response.get("edits", []) if isinstance(row, dict)]
            unit_shapes = [{"keys": list(row), "unit": row.get("unit"), "kind": row.get("kind")}
                           for row in response.get("unit_notes", []) if isinstance(row, dict)] if isinstance(response.get("unit_notes"), list) else []
            coverage_refs = [{key: row.get(key) for key in ("unit", "kind", "fields")}
                             for row in response.get("coverage", []) if isinstance(row, dict)]
            def structure(value, depth=0):
                if isinstance(value, dict):
                    return {"type": "object", "keys": list(value),
                            "members": {key: structure(item, depth + 1) for key, item in value.items()} if depth < 2 else {}}
                if isinstance(value, list):
                    return {"type": "array", "count": len(value), "items": [structure(item, depth + 1) for item in value[:10]] if depth < 3 else []}
                return {"type": type(value).__name__, "characters": len(value) if isinstance(value, str) else 0}
            verified_upload(storage, path, {"feedback": feedback, "response": response},
                            metadata={"feedback": feedback, "reference_shapes": shapes, "unit_shapes": unit_shapes,
                                      "response_structure": structure(response), "coverage_refs": coverage_refs})
            return
        error = error.__cause__ or error.__context__


def repair():
    global _PHASE
    from api.supabase_db import SupabaseDatabase
    from api.user_settings import get_user_settings
    from api.llm_settings import resolve_llm_settings
    from summarizer import Summarizer
    from transcriber import Transcript, TranscriptSegment
    db = SupabaseDatabase()
    _PHASE = 1
    bucket = db.client.storage.get_bucket(BUCKET)
    public = bucket.get("public", False) if isinstance(bucket, dict) else getattr(bucket, "public", False)
    if public:
        raise RuntimeError("Repair backup bucket must be private")
    storage = db.client.storage.from_(BUCKET)
    bundle = RepairBundle()
    report = {"operation": "coverage_repair", "editorial_version": EDITORIAL_VERSION, "repaired": 0, "already_repaired": 0, "source_unchanged": 0, "source_characters": 0, "source_segments": 0, "reading_points": 0}
    for summary_id, episode_id in TARGETS:
        rows = db.client.table("summaries").select("user_id").eq("id", summary_id).eq("episode_id", episode_id).execute().data
        if len(rows) != 1:
            raise RuntimeError("Reported note ownership unavailable")
        owner = rows[0]["user_id"]
        original = db.get_summary(owner, episode_id)
        source = db.get_transcript(owner, episode_id)
        if not original or not source:
            raise RuntimeError("Reported source unavailable")
        source_hash = digest(asdict(source))
        prefix = f"reading-repairs/{owner}/{episode_id}/{EDITORIAL_VERSION}-{source_hash}"
        # List by a fixed manifest filename; never mistake a network failure
        # downloading a marker for permission to regenerate.
        objects = storage.list(prefix, {"search": "complete.json", "limit": 10})
        if any(item.get("name") == "complete.json" for item in objects):
            marker = json.loads(storage.download(prefix + "/complete.json"))
            if marker.get("source_hash") != source_hash:
                raise RuntimeError("Repair receipt source mismatch")
            report["already_repaired"] += 1
            continue
        active = (db.client.table("processing_jobs").select("id,payload")
                  .eq("user_id", owner).eq("payload->>episode_id", episode_id)
                  .in_("payload->>status", ["pending", "fetching", "downloading", "transcribing", "summarizing"])
                  .execute().data)
        if active:
            raise RuntimeError("Reported note has an active task; retry maintenance later")
        original_content = note_content(original)
        # Immutable per-run backup is verified BEFORE generating or writing.
        attempt = os.environ.get("GITHUB_RUN_ID", "manual") + "-" + os.environ.get("GITHUB_RUN_ATTEMPT", "1")
        backup_path = prefix + f"/{attempt}-before.json"
        _PHASE = 2
        verified_upload(bundle, backup_path, {"source": asdict(source), "summary": asdict(original), "source_hash": source_hash})
        settings = resolve_llm_settings(get_user_settings(owner))
        engine = Summarizer(**settings)
        transcript = Transcript(source.episode_id, source.language, source.duration, source.text,
                                [TranscriptSegment(s["start"], s["end"], s["text"]) for s in source.segments])
        _PHASE = 3
        try:
            candidate = engine.summarize(transcript, episode_title=original.title, existing_topics=original.topics)
        except Exception as error:
            try:
                archive_audit_failure(bundle, prefix + f"/{attempt}-audit-failure.json", error)
            except Exception:
                pass  # Keep the original generation error and existing note.
            raise
        if not candidate or not candidate.key_points:
            raise RuntimeError("Source-reviewed generation did not complete")
        candidate_content = note_content(candidate)
        _PHASE = 4
        verified_upload(bundle, prefix + f"/{attempt}-candidate.json", {
            "summary": candidate_content, "source_hash": source_hash, "editorial_version": EDITORIAL_VERSION,
            "source_revision": os.environ.get("GITHUB_SHA", "manual"), "model": engine.model})
        # Never overwrite an intervening edit or a changed source.
        _PHASE = 5
        if digest(asdict(db.get_transcript(owner, episode_id))) != source_hash:
            raise RuntimeError("Source changed during repair")
        if note_content(db.get_summary(owner, episode_id)) != original_content:
            raise RuntimeError("Note changed during repair")
        _PHASE = 6
        if not db.save_summary(owner, **candidate_content):
            raise RuntimeError("Reviewed note save failed")
        _PHASE = 7
        saved = note_content(db.get_summary(owner, episode_id))
        # JSON-FK ordering is not guaranteed; compare all point bodies/evidence
        # without treating row order as proof of lost information.
        canonical = lambda value: {**value, "key_points": sorted(value["key_points"], key=lambda p: json.dumps(p, sort_keys=True))}
        if canonical(saved) != canonical(candidate_content):
            raise RuntimeError("Reviewed note readback failed; private backup retained")
        _PHASE = 8
        verified_upload(storage, prefix + "/complete.json", {
            "source_hash": source_hash, "note_hash": digest(saved),
            "editorial_version": EDITORIAL_VERSION, "source_revision": os.environ.get("GITHUB_SHA", "manual")})
        report["repaired"] += 1
        report["source_unchanged"] += 1
        report["source_characters"] += len(source.text)
        report["source_segments"] += len(source.segments)
        report["reading_points"] += len(candidate.key_points)
    return report


def main(operation=None):
    from scripts.diagnose_deployment import oci_json
    from scripts.verify_deployment import verify_deployment
    expected = os.environ.get("EXPECTED_REVISION")
    if expected and not verify_deployment(expected, attempts=1):
        raise RuntimeError("Expected release is not live")
    containers = oci_json(["container-instances", "container-instance", "get", "--container-instance-id", os.environ["CONTAINER_INSTANCE_ID"]], 'data.containers[*]."container-id"')
    for container_id in containers or []:
        bindings = oci_json(["container-instances", "container", "get", "--container-id", container_id], 'data."environment-variables"') or {}
        if not bindings.get("SUPABASE_SERVICE_KEY"):
            continue
        # Bindings are used only in memory; never print them or pass via argv.
        os.environ.update({k: v for k, v in bindings.items() if k.startswith("SUPABASE_") or k in {"USE_SUPABASE", "GROQ_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "MODEL_CREDENTIAL_KEY"}})
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            os.environ["XYZ_DATA_DIR"] = directory
            os.environ["WHISPER_MODE"] = "api"
            logging.disable(logging.CRITICAL)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return (operation or repair)()
    raise RuntimeError("Private application bindings unavailable")


def failure_report(error):
    """Diagnose nested model/audit failures without logging response bodies."""
    from summary_errors import SummaryOutputError
    report = {"operation": "coverage_repair", "failed": 1, "phase": _PHASE, "error_type": type(error).__name__}
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, SummaryOutputError):
            report.setdefault("reason", error.code)
            from source_coverage import AUDIT_ISSUES
            issue = getattr(error, "audit_feedback", {}).get("issue")
            if issue in AUDIT_ISSUES:
                report.setdefault("audit_issue", issue)
        status = getattr(error, "status_code", None)
        if type(status) is int and 400 <= status <= 599:
            report["http_status"] = status
        for key in ("code", "type"):
            code = getattr(error, key, None)
            if isinstance(code, str) and code in {"json_validate_failed", "context_length_exceeded", "invalid_request_error", "model_not_found", "rate_limit_exceeded"}:
                report["provider_code"] = code
        trace = error.__traceback__
        audit_line = None
        while trace:
            if Path(trace.tb_frame.f_code.co_filename).name == "source_coverage.py":
                audit_line = trace.tb_lineno
            trace = trace.tb_next
        if audit_line is not None:
            report.setdefault("audit_line", audit_line)
        error = error.__cause__ or error.__context__
    return report


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except Exception as error:
        print(json.dumps(failure_report(error)))
        sys.exit(1)
