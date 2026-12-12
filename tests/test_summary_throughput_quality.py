import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from coverage_ledger import _audit, coverage_acceptable, efficient_audit
from processing_execution import Execution, bind
from reading_delivery import accept_edition, candidate_checkpoint, save_candidate
from scripts.validate_parallel_processing import Store
from summary_errors import SummaryOutputError
from tests.test_reading_delivery import candidate
from transcript_reading import generate, source_lines, validate_sections


@pytest.mark.parametrize("bad_half", [False, True])
def test_inventory_context_rejection_recovers_each_source_line_in_two_bounded_halves(bad_half):
    _, lines = source_lines("".join(f"Source premise {i}.\n" for i in range(8)))
    engine = SimpleNamespace(quality_coverage_threshold=.9)
    seen = []
    context = []

    class ContextRejected(Exception):
        code = "context_length_exceeded"
        status_code = 400

    def reply(_engine, _system, payload, _validate):
        ids = [line["id"] for line in payload["primary_source"]]
        seen.append(ids)
        context.append([line["id"] for line in payload["boundary_context"]])
        if len(ids) > 4:
            raise ContextRejected()
        return {
            "checked_source_ids": ids[:-1] if bad_half and len(seen) == 3 else ids,
            "items": [
                {"kind": "claim", "statement": f"Premise {line['id']} is material.",
                 "source_ranges": [{"start": line["id"], "end": line["id"]}]}
                for line in payload["primary_source"]
            ],
        }

    with patch("coverage_ledger.request", side_effect=reply):
        report, items = _audit(engine, lines, [], inventory_only=True)

    ids = [line.id for line in lines]
    assert seen == [ids, ids[:4], ids[4:]]
    assert context == [[], ids[4:], ids[:4]]
    assert report["inventory_failed_batches"] == int(bad_half)
    if bad_half:
        assert not items
        assert not coverage_acceptable(report)
    else:
        assert [item["source_ranges"][0]["start"] for item in items] == ids


def test_final_review_keeps_the_confirmed_partition_plan_across_a_correction():
    engine, edition = candidate(10)
    engine.generation_mode = "single"
    engine._quality_inventory = ({}, [])
    engine.generation_report.pop("grounded_draft_identity")
    calls = []
    rejected = False

    def review(_engine, _system, payload, _timeout):
        nonlocal rejected
        request = json.loads(payload)
        ids = [row["id"] for row in request["primary_source"]]
        calls.append(ids)
        if len(ids) == 2:
            raise SummaryOutputError("capacity")
        flag = not rejected and ids[0] == edition["lines"][0].id
        if flag:
            rejected = True
        return {
            "checked_source_ids": ids, "complete": True, "grounded": not flag,
            "unsupported_paragraph_ids": ["P1"] if flag else [], "additions": [],
        }

    def correct(_engine, _lines, sections, _ids):
        sections[0]["paragraphs"][0]["text"] = "Correction grounded in the source."

    with (
        patch("transcript_reading.batches", return_value=[[line] for line in edition["lines"]]),
        patch("transcript_reading.call_json", side_effect=review),
        patch("reading_delivery.repair_unsupported", side_effect=correct),
        patch("coverage_ledger.efficient_audit", return_value=engine.generation_report["coverage_ledger"]),
    ):
        accept_edition(engine, edition, "Title", "Source", [], 0)
    ids = [line.id for line in edition["lines"]]
    assert calls.count(ids) == 1
    assert sorted(calls[1:]) == sorted([[ident] for ident in ids] * 2)
    assert engine.generation_report["delivery"]["status"] == "accepted"


def passage_fixture(count):
    source = "".join(f"Independent condition {i}.\n" for i in range(count))
    _, lines = source_lines(source)
    spans = [[{"start": line.id, "end": line.id}] for line in lines]
    sections, _ = validate_sections({"sections": [
        {"heading": f"Condition {i}", "paragraphs": [{"text": line.text.strip(), "source_ranges": spans[i]}]}
        for i, line in enumerate(lines)
    ]}, lines)
    for i, section in enumerate(sections):
        section["paragraphs"][0]["id"] = f"P{i}"
    items = [{"id": f"C{i}", "kind": "condition", "statement": line.text.strip(), "source_ranges": spans[i]}
             for i, line in enumerate(lines)]
    report = {"failed_batches": 0, "inventory_failed_batches": 0, "terminal_provider_failure": False}
    return source, lines, sections, (report, items)


def covered(item_id, paragraph_id):
    return {"item_id": item_id, "status": "covered", "grounded": True, "duplicate": False,
            "support": [{"paragraph_id": paragraph_id}]}


def interruption_cases():
    for count in (1, 15, 16, 17, 31, 32, 33, 137, 151, 189, 208, 209):
        groups = range((count + 15) // 16)
        for group in groups:
            yield count, {group}, []
        yield count, set(groups[::2]), list(range(0, count, 11))
        yield count, set(groups), []


@pytest.mark.parametrize("count,interrupted,modified", list(interruption_cases()))
def test_durable_retry_rechecks_only_failed_matches_and_still_runs_source_review(count, interrupted, modified):
    source, lines, sections, inventory = passage_fixture(count)
    needed = {i for i in range(count) if i // 16 in interrupted}
    store = Store()
    execution = Execution("owner", "source", store)
    owner = SimpleNamespace(quality_coverage_threshold=.9, model="fixture",
                            client=Mock(base_url="https://model.example", options={}), generation_report={})
    calls = []
    reviewed = []
    recovering = False

    def match(_engine, _system, query, _validate):
        assert query["phase"] == "match"
        ids = [item["id"] for item in query["items"]]
        calls.append(ids)
        if not recovering and any(int(ident[1:]) in needed for ident in ids):
            raise TimeoutError()
        return {"matches": [covered(item_id, "P" + item_id[1:]) for item_id in ids]}

    def review(_engine, _system, payload, _timeout):
        query = json.loads(payload)
        reviewed.extend(row["id"] for row in query["primary_source"])
        return {"checked_source_ids": reviewed, "complete": True, "grounded": True,
                "unsupported_paragraph_ids": [], "additions": []}

    with bind(execution), patch("coverage_ledger.request", side_effect=match):
        initial = efficient_audit(owner, lines, sections, prepared_inventory=inventory, allow_repairs=False)
        assert not coverage_acceptable(initial)
        assert initial["covered_items"] == count - len(needed)
        owner.generation_report.update(coverage_ledger=initial, verification={}, provenance={"screenshots": []},
                                       delivery={"status": "blocked", "reason": "coverage"})
        _, key, _ = candidate_checkpoint(owner, source, "Title", {
            "formats": (), "style": "detailed", "extras": "", "visual_context": "", "tags": (),
            "duration": 0, "mode": "single",
        })
        for i in modified:
            sections[i]["paragraphs"][0]["text"] += " Revised."
        needed.update(modified)
        save_candidate(execution, key, owner, {"sections": sections, "overview": ""})
        calls.clear()
        recovering = True
        resumed = SimpleNamespace(quality_coverage_threshold=.9, model=owner.model, client=owner.client)
        with patch("transcript_reading.call_json", side_effect=review):
            result = generate(resumed, source, "Title")

    assert reviewed == [line.id for line in lines]
    assert len(calls) == (len(needed) + 15) // 16
    assert all(0 < len(group) <= 16 for group in calls)
    assert sorted(int(ident[1:]) for group in calls for ident in group) == sorted(needed)
    assert resumed.generation_report["coverage_ledger"]["reused_covered_receipts"] == count - len(needed)
    if count == 208 and interrupted == {12}:
        assert calls == [[f"C{i}" for i in range(192, 208)]]
    assert resumed.generation_report["delivery"]["coverage_ratio"] == 1
    assert result["markdown"]


def test_optional_coverage_support_cannot_displace_a_large_durable_candidate(tmp_path):
    from execution_store import Store as DurableStore

    store = DurableStore(path=tmp_path / "checkpoints.sqlite")
    execution = Execution("owner", "source", store)
    owner = SimpleNamespace(_quality_inventory=({}, []), generation_report={},
                            _coverage_support_snapshot={"context": "x" * 2048})
    edition = {"overview": "短" * 333_000}
    save_candidate(execution, "identity", owner, edition)

    saved = store.get_checkpoint("owner", "source", "reading.candidate.v1", "identity")
    assert saved == {"edition": edition, "report": {}, "inventory": [{}, []], "attempt": 0}


@pytest.mark.parametrize("contradiction", ["none", "introduced", "existing"])
def test_coverage_addition_keeps_contradictions_visible(contradiction):
    _, lines, sections, (_, items) = passage_fixture(3)
    original = copy.deepcopy(sections)
    engine = SimpleNamespace(quality_coverage_threshold=.9)
    match_count = 0

    def missing(ident):
        return {"item_id": ident, "status": "missing", "grounded": True, "duplicate": False, "support": []}

    def reply(_engine, _system, query, _validate):
        nonlocal match_count
        if query["phase"] == "match":
            match_count += 1
            proposals = query["proposed_paragraph_ids"]
            other = missing("C2")
            if contradiction == "introduced" and proposals:
                other["status"] = "contradicted"
            if contradiction == "existing":
                if proposals:
                    other = covered("C2", "P2")
                else:
                    other.update(status="contradicted", support=[{"paragraph_id": "P2"}])
            return {"matches": [covered("C0", "P0"),
                                covered("C1", proposals[0]) if proposals else missing("C1"), other],
                    "checked_proposed_paragraph_ids": proposals}
        if query["phase"] == "verify_repair_delta":
            return {"paragraphs": [{"id": row["id"], "grounded": True, "adds_material_meaning": True,
                                    "contradicts_existing": contradiction == "introduced"} for row in query["proposed_paragraphs"]]}
        assert query["phase"] == "repair"
        return {"sections": [{"heading": "Conditions", "paragraphs": [
            {"text": "Recovered condition.", "source_ranges": items[1]["source_ranges"]}
        ]}]}

    with patch("coverage_ledger.request", side_effect=reply), patch("coverage_ledger._correct_inventory", return_value=[]):
        report, _ = _audit(engine, lines, sections, inventory=items)
    assert match_count == 2
    assert report["repairs_accepted"] == int(contradiction != "introduced")
    if contradiction == "introduced":
        assert sections == original
    if contradiction == "existing":
        assert report["items"][2]["status"] == "contradicted"
        assert not coverage_acceptable(report)


def test_scattered_changed_supports_are_packed_into_the_existing_match_batch_size():
    _, lines, sections, inventory = passage_fixture(208)
    owner = SimpleNamespace(quality_coverage_threshold=.9)
    calls = []

    def match(_engine, _system, query, _validate):
        assert query["phase"] == "match"
        ids = [item["id"] for item in query["items"]]
        calls.append(ids)
        return {"matches": [covered(item_id, "P" + item_id[1:]) for item_id in ids]}

    with patch("coverage_ledger.request", side_effect=match):
        initial = efficient_audit(owner, lines, sections, prepared_inventory=inventory, allow_repairs=False)
        assert coverage_acceptable(initial)
        assert len(calls) == 13
        calls.clear()
        for i in range(0, 208, 16):
            sections[i]["paragraphs"][0]["text"] += " Equivalent wording."
        revised = efficient_audit(owner, lines, sections, prepared_inventory=inventory,
                                  allow_repairs=False, reuse_unchanged_support=True)

    assert calls == [[f"C{i}" for i in range(0, 208, 16)]]
    assert revised["reused_covered_receipts"] == 195
    assert coverage_acceptable(revised)


def test_http_attempts_include_stream_negotiation_without_counting_a_checkpoint_hit():
    from reading_editor import call_editor

    class StreamUnavailable(Exception):
        status_code = 400
        body = {"param": "stream", "code": "unsupported_parameter"}

    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(content='{"ok": true}'))])
    create = Mock(side_effect=[StreamUnavailable(), response])
    client = SimpleNamespace(base_url="https://model.example", options={},
                             with_options=lambda **_: SimpleNamespace(
                                 chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    execution = Execution("owner", "source", Store())
    with bind(execution):
        for _ in range(2):
            assert call_editor(client, "fixture", "contract", '{"mode":"single"}', 10) == {"ok": True}
    phase = execution.snapshot()["stages"]["model.phase.draft"]
    assert create.call_count == 2
    assert execution.hits == 1
    assert phase["calls"] == 1
    assert phase["http_attempts"] == 2
