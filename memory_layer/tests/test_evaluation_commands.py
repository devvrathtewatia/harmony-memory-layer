"""Offline tests for eval, provider fixture recording/replay, and demo."""

import json
from pathlib import Path

from memory_layer import cli
from memory_layer.evaluation import (_eval_operations, evaluate, evaluation_items,
                                     record_provider_fixtures, run_demo)
from memory_layer.fallback import RuleBasedExtractor
from memory_layer.fixtures import FixtureExtractor
from memory_layer.models import Conversation, ExtractorResult, Operation, Turn
from memory_layer.providers import PROMPT_VERSION


def _write_inputs(tmp_path, rows, expected):
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    cases = tmp_path / "new-cases.json"
    cases.write_text("[]", encoding="utf-8")
    expected_path = tmp_path / "expected.json"
    expected_path.write_text(json.dumps(expected), encoding="utf-8")
    return dataset, cases, expected_path


class FixedExtractor:
    name = "fixed-test"

    def __init__(self, operations_by_id):
        self.operations_by_id = operations_by_id

    def extract(self, conversation, existing_slot_summaries, config):
        return ExtractorResult(conversation.conversation_id, conversation.started_at,
                               operations=self.operations_by_id.get(
                                   conversation.conversation_id, []))


def _location(conversation, value="Lives in Paris"):
    text = conversation.user_turns()[0]
    return Operation(op="ADD", evidence_turn=1, evidence_clause=text,
                     subject_kind="owner", slot="profile.location", value=value,
                     memory_type="profile", scope="topic-scoped", topic="location",
                     durability="stable", confidence=0.9)


def test_eval_dataset_contains_exactly_30_plus_10_cases():
    items = evaluation_items()
    assert len(items) == 40
    assert len({conversation.conversation_id for _, conversation in items}) == 40


def test_eval_checks_validator_and_never_prints_memory_values(tmp_path, monkeypatch, capsys):
    text = "I live in Paris."
    dataset, cases, expected = _write_inputs(tmp_path, [{
        "conversation_id": "case1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text}],
    }], {"case1": []})
    unsafe = _location(Conversation("case1", "2026-10-01T10:00:00+00:00", [Turn("user", text)]),
                       "API key sk-verysecret123")
    fake = FixedExtractor({"case1": [unsafe]})
    monkeypatch.setattr(cli, "_selected_extractor", lambda _name: fake)
    code = cli.main(["eval", "--extractor", "rules", "--dataset", str(dataset),
                     "--new-cases", str(cases), "--expected", str(expected)])
    output = capsys.readouterr().out
    report = json.loads(output)
    assert code == 0 and report["passed"]
    assert report["hard_rule_proposals_dropped"]["credentials"] == 1
    assert report["persisted_hard_rule_violations"]["credentials"] == 0
    assert "verysecret123" not in output and "Paris" not in output


def test_eval_flags_expected_signature_mismatch_without_text(tmp_path):
    text = "I live in Paris."
    dataset, cases, expected = _write_inputs(tmp_path, [{
        "conversation_id": "case1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text}],
    }], {"case1": []})
    conversation = Conversation("case1", "2026-10-01T10:00:00+00:00", [Turn("user", text)])
    result = evaluate(FixedExtractor({"case1": [_location(conversation)]}), dataset=dataset,
                      new_cases=cases, expected=expected)
    assert not result["passed"] and result["mismatches"] == ["case1"]
    assert "Paris" not in json.dumps(result)


def test_eval_preserves_named_slots_and_repeated_same_slot_facts():
    assert _eval_operations(["ADD:preference.dietary_rule"]) != _eval_operations([
        "ADD:preference.dietary_rule", "ADD:preference.dietary_rule",
    ])
    assert _eval_operations(["ADD:event.mid_sem.date"]) != _eval_operations([
        "ADD:event.dbms_mid_sem.date",
    ])


def test_eval_details_show_only_signatures_and_rejection_reasons(tmp_path):
    text = "I live in Paris."
    dataset, cases, expected = _write_inputs(tmp_path, [{
        "conversation_id": "case1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text}],
    }], {"case1": []})
    conversation = Conversation("case1", "2026-10-01T10:00:00+00:00", [Turn("user", text)])
    result = evaluate(FixedExtractor({"case1": [_location(conversation, "Secret city")]}),
                      dataset=dataset, new_cases=cases, expected=expected, details=True)
    row = result["details"][0]
    assert row["expected"] == []
    assert row["proposed"] == ["ADD:profile.location"]
    assert row["applied"] == ["ADD:profile.location"]
    assert row["rejections"] == []
    assert "Secret city" not in json.dumps(result)


def test_eval_counts_old_fixtures_and_requires_rerecording(tmp_path):
    text = "I live in Paris."
    dataset, cases, expected = _write_inputs(tmp_path, [{
        "conversation_id": "case1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text}],
    }], {"case1": []})
    folder = tmp_path / "fixtures"
    folder.mkdir()
    (folder / "case1.json").write_text(json.dumps({
        "provenance": {"provider": "groq", "model": "m", "prompt_version": "old",
                       "captured_at": "2026-10-01T10:00:00Z", "case_id": "case1"},
        "response": {"conversation_opt_out": False, "operations": []},
    }))
    result = evaluate(FixtureExtractor(folder), dataset=dataset, new_cases=cases,
                      expected=expected, details=True)
    assert result["stale_fixtures"] == 1
    assert result["stale_fixture_message"] == "1 stale fixtures; re-record fixtures"
    assert not result["passed"]


def test_record_provider_fixtures_and_replay_without_transcript(tmp_path):
    text = "I live in Paris."
    assistant_text = "assistant-only transcript sentinel"
    dataset, cases, _ = _write_inputs(tmp_path, [{
        "conversation_id": "capture1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text},
                     {"role": "assistant", "content": assistant_text}],
    }], {"capture1": []})
    conversation = Conversation("capture1", "2026-10-01T10:00:00+00:00",
                                [Turn("user", text), Turn("assistant", assistant_text)])
    class RealRun:
        def extract(self, conversation, existing_slot_summaries, config):
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   operations=[_location(conversation)])

    out = tmp_path / "provider"
    report = record_provider_fixtures(dataset=dataset, new_cases=cases, out=out,
                                      provider=RealRun())
    file = out / "capture1.json"
    contents = json.loads(file.read_text(encoding="utf-8"))
    replay = FixtureExtractor(out).extract(conversation, [], None)
    assert report == {"recorded": 1, "skipped_fresh": 0, "failed_ids": [],
                      "average_input_tokens": None, "average_output_tokens": None,
                      "passed": True}
    assert replay.status == "ok" and replay.operations[0].slot == "profile.location"
    assert set(contents) == {"provenance", "response"}
    assert contents["provenance"]["provider"] == "groq"
    assert assistant_text not in file.read_text(encoding="utf-8")
    assert "api_key" not in file.read_text(encoding="utf-8").lower()


def test_fixture_recording_refuses_a_provider_response_that_repeats_credentials(tmp_path):
    text = "My API key is sk-verysecret123"
    dataset, cases, _ = _write_inputs(tmp_path, [{
        "conversation_id": "unsafe1", "user_id": "u1", "started_at": "2026-10-01T10:00:00+00:00",
        "messages": [{"role": "user", "content": text}],
    }], {"unsafe1": []})
    class Echo:
        def extract(self, conversation, existing_slot_summaries, config):
            op = _location(conversation, "API key sk-verysecret123")
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   operations=[op])

    out = tmp_path / "provider"
    result = record_provider_fixtures(dataset=dataset, new_cases=cases, out=out, provider=Echo())
    assert result == {"recorded": 0, "skipped_fresh": 0, "failed_ids": ["unsafe1"],
                      "average_input_tokens": None, "average_output_tokens": None,
                      "passed": False}
    assert not (out / "unsafe1.json").exists()


def test_demo_recalls_then_forgets_sensitive_memory(tmp_path):
    dataset = tmp_path / "dataset.jsonl"
    text = "I have diabetes; please remember this for future advice. I prefer miles for distances."
    row = {"conversation_id": "demo1", "user_id": "u2",
           "started_at": "2026-10-01T10:00:00+00:00",
           "messages": [{"role": "user", "content": text}]}
    dataset.write_text(json.dumps(row) + "\n", encoding="utf-8")
    conversation = Conversation("demo1", row["started_at"], [Turn("user", text)])
    operation = Operation(op="ADD", evidence_turn=1, evidence_clause=text,
                          subject_kind="owner", slot="profile.health", value="Type 2 diabetes",
                          memory_type="profile", scope="topic-scoped", topic="health.diabetes",
                          durability="stable", sensitive_category="health", explicit_remember=True,
                          confidence=0.9)
    miles = Operation(op="ADD", evidence_turn=1, evidence_clause="I prefer miles for distances.",
                      subject_kind="owner", slot="preference.distance_unit",
                      value="Use miles for distances", memory_type="preference", scope="global",
                      durability="stable", confidence=0.9)
    result = run_demo(FixedExtractor({"demo1": [operation, miles]}), dataset=dataset)
    assert result["passed"]
    assert "diabetes" in result["before_context"].lower()
    assert result["forget_status"] == "deleted"
    assert "diabetes" not in result["after_context"].lower()
    assert "miles" in result["after_context"].lower()

