"""Tests for ingest.py: the ledger, the transaction and the update rules."""

import json
import random

import pytest

from memory_layer import db
from memory_layer.fallback import RuleBasedExtractor
from memory_layer.ingest import (
    FAILED,
    PROCESSED,
    SKIPPED,
    SKIPPED_OPT_OUT,
    ingest_batch,
    ingest_conversation,
    ingest_file,
    load_conversations,
    summarize,
)
from memory_layer.models import Config, Conversation, ExtractorResult, Operation, Turn
from memory_layer.paths import DATASET
from memory_layer.policy import has_credential, mentions_child, sensitive_categories_in


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


class FakeExtractor:
    """Stands in for Groq. Hands back the operations we give it, per conversation ID."""
    name = "fake"

    def __init__(self, answers=None, status="ok"):
        self.answers = answers or {}
        self.status = status
        self.calls = []

    def extract(self, conversation, existing_slot_summaries, config):
        self.calls.append(conversation.conversation_id)
        if self.status != "ok":
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   status=self.status, error="timeout")
        return ExtractorResult(conversation.conversation_id, conversation.started_at,
                               operations=self.answers.get(conversation.conversation_id, []))


def chat(conversation_id, started_at, *user_texts):
    return Conversation(conversation_id, started_at, [Turn("user", t) for t in user_texts])


def location(clause, city, turn=1, op="ADD"):
    return Operation(
        op=op, evidence_turn=turn, evidence_clause=clause, subject_kind="owner",
        slot="profile.location", value=f"Lives in {city}", memory_type="profile",
        scope="topic-scoped", topic="location", durability="stable", confidence=0.9)


def miles(clause, turn=1):
    return Operation(
        op="ADD", evidence_turn=turn, evidence_clause=clause, subject_kind="owner",
        slot="preference.distance_unit", value="Use miles for distances",
        memory_type="preference", scope="global", durability="stable", confidence=0.9)


def values(conn, user_id="u1"):
    return [row["value"] for row in db.list_memories(conn, user_id)]


def ledger(conn):
    rows = conn.execute("SELECT conversation_id FROM processed_conversations").fetchall()
    return [row[0] for row in rows]


# ---- The ledger ----

def test_a_conversation_is_read_once(conn):
    text = "I live in Seattle."
    conversation = chat("x1", "2026-10-01T10:00:00+00:00", text)
    extractor = FakeExtractor({"x1": [location(text, "Seattle")]})

    first = ingest_conversation(conn, "u1", conversation, extractor)
    second = ingest_conversation(conn, "u1", conversation, extractor)

    assert (first.status, first.counts["added"]) == (PROCESSED, 1)
    assert second.status == SKIPPED
    assert extractor.calls == ["x1"]  # no second extractor call
    assert values(conn) == ["Lives in Seattle"]
    assert ledger(conn) == ["x1"]


def test_the_ledger_holds_only_the_conversation_id(conn):
    columns = [row[1] for row in conn.execute("PRAGMA table_info(processed_conversations)")]
    assert columns == ["conversation_id"]


def test_dont_save_this_chat_writes_nothing_at_all(conn):
    text = "ok please don't save anything from this chat. I live in Pune."
    conversation = chat("c16", "2026-10-23T22:30:00+05:30", text)
    extractor = FakeExtractor({"c16": [location("I live in Pune.", "Pune")]})

    outcome = ingest_conversation(conn, "u3", conversation, extractor)

    assert outcome.status == SKIPPED_OPT_OUT
    assert extractor.calls == []  # we never even ask the extractor
    assert values(conn, "u3") == []
    assert ledger(conn) == []  # not even the ID
    # A replay stops at the same place.
    assert ingest_conversation(conn, "u3", conversation, extractor).status == SKIPPED_OPT_OUT


def test_an_opt_out_spotted_by_the_extractor_also_writes_nothing(conn):
    class OptOut(FakeExtractor):
        def extract(self, conversation, summaries, config):
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   conversation_opt_out=True)

    outcome = ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", "hi"),
                                  OptOut())
    assert outcome.status == SKIPPED_OPT_OUT
    assert ledger(conn) == []


@pytest.mark.parametrize("status", ["failed", "invalid"])
def test_a_failed_extraction_writes_nothing_and_can_be_retried(conn, status):
    text = "I live in Seattle."
    conversation = chat("x1", "2026-10-01T10:00:00+00:00", text)

    failed = ingest_conversation(conn, "u1", conversation, FakeExtractor(status=status))
    assert failed.status == FAILED
    assert values(conn) == [] and ledger(conn) == []

    retry = ingest_conversation(conn, "u1", conversation,
                                FakeExtractor({"x1": [location(text, "Seattle")]}))
    assert retry.status == PROCESSED
    assert values(conn) == ["Lives in Seattle"]
    assert ledger(conn) == ["x1"]


def test_one_failure_does_not_stop_the_rest_of_the_batch(conn):
    class FailsOnX1(FakeExtractor):
        def extract(self, conversation, summaries, config):
            if conversation.conversation_id == "x1":
                return ExtractorResult("x1", conversation.started_at, status="failed",
                                       error="timeout")
            return super().extract(conversation, summaries, config)

    text = "I live in Pune."
    items = [("u1", chat("x1", "2026-10-01T10:00:00+00:00", "hello")),
             ("u1", chat("x2", "2026-10-02T10:00:00+00:00", text))]
    report = summarize(ingest_batch(conn, items, FailsOnX1({"x2": [location(text, "Pune")]})))
    assert report["failed"] == ["x1"]
    assert report["processed"] == 1
    assert report["added"] == 1


def test_if_saving_breaks_nothing_is_kept(conn, monkeypatch):
    def broken(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "mark_processed", broken)
    text = "I live in Seattle."
    with pytest.raises(RuntimeError):
        ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", text),
                            FakeExtractor({"x1": [location(text, "Seattle")]}))
    assert values(conn) == []
    assert ledger(conn) == []


# ---- Updates and order ----

def test_a_new_value_replaces_the_old_one(conn):
    first, second = "I live in Seattle.", "update: I moved to Pune last week!"
    extractor = FakeExtractor({
        "x1": [location(first, "Seattle")],
        "x2": [location("I moved to Pune last week!", "Pune", op="UPDATE")],
    })
    items = [("u1", chat("x1", "2026-10-01T10:00:00+00:00", first)),
             ("u1", chat("x2", "2026-11-02T08:50:00+05:30", second))]
    outcomes = ingest_batch(conn, items, extractor)

    assert outcomes[1].counts["updated"] == 1
    assert values(conn) == ["Lives in Pune"]  # Seattle is gone, not archived


def test_the_last_statement_in_one_chat_wins(conn):
    text = "I live in Seattle. Actually, I moved to Portland yesterday."
    extractor = FakeExtractor({"x1": [
        location("I live in Seattle.", "Seattle"),
        location("Actually, I moved to Portland yesterday.", "Portland", op="UPDATE"),
    ]})
    ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", text), extractor)
    assert values(conn) == ["Lives in Portland"]


def test_an_old_conversation_arriving_late_cannot_overwrite_a_newer_value(conn):
    new_text, old_text = "I moved to Pune.", "I live in Seattle."
    extractor = FakeExtractor({
        "new": [location(new_text, "Pune")],
        "old": [location(old_text, "Seattle")],
    })
    ingest_conversation(conn, "u1", chat("new", "2026-11-02T10:00:00+00:00", new_text), extractor)
    late = ingest_conversation(conn, "u1", chat("old", "2026-10-01T10:00:00+00:00", old_text),
                               extractor)
    assert late.rejected["stale"] == 1
    assert values(conn) == ["Lives in Pune"]


def test_batch_order_in_the_file_does_not_matter(conn):
    texts = {"a": "I live in Delhi.", "b": "I moved to Pune.", "c": "I moved to Goa."}
    times = {"a": "2026-10-01T10:00:00+00:00", "b": "2026-10-05T10:00:00+00:00",
             "c": "2026-10-03T10:00:00+05:30"}
    answers = {key: [location(text, text.split()[-1].rstrip("."))] for key, text in texts.items()}
    items = [("u1", chat(key, times[key], texts[key])) for key in texts]
    random.Random(7).shuffle(items)

    ingest_batch(conn, items, FakeExtractor(answers))
    assert values(conn) == ["Lives in Pune"]  # b is the newest


def test_list_slots_keep_every_distinct_value(conn):
    def rule(clause, value):
        return Operation(op="ADD", evidence_turn=1, evidence_clause=clause, subject_kind="owner",
                         slot="preference.dietary_rule", value=value, memory_type="preference",
                         scope="topic-scoped", topic="food", durability="stable")

    text = "I'm vegetarian. I hate cilantro in recipes. I'm vegetarian."
    extractor = FakeExtractor({"x1": [rule("I'm vegetarian.", "Vegetarian"),
                                      rule("I hate cilantro in recipes.", "Avoid cilantro"),
                                      rule("I'm vegetarian.", "vegetarian")]})
    outcome = ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", text),
                                  extractor)
    assert sorted(values(conn)) == ["Avoid cilantro", "Vegetarian"]
    assert outcome.counts["noop"] == 1  # the repeat


# ---- Forgetting inside a conversation ----

def test_forgotten_in_a_chat_cannot_come_back_in_the_same_chat(conn):
    ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", "Keep everything in miles."),
                        FakeExtractor({"x1": [miles("Keep everything in miles.")]}))

    text_1, text_2 = "Forget my distance unit.", "Keep everything in miles."
    delete = Operation(op="DELETE", evidence_turn=1, evidence_clause=text_1,
                       subject_kind="owner", slot="preference.distance_unit")
    outcome = ingest_conversation(
        conn, "u1", chat("x2", "2026-10-05T10:00:00+00:00", text_1, text_2),
        FakeExtractor({"x2": [miles(text_2, turn=2), delete]}))  # out of order on purpose

    assert outcome.counts["deleted"] == 1
    assert outcome.rejected["blocked_by_forget"] == 1
    assert values(conn) == []


def test_a_replay_cannot_bring_back_a_deleted_memory_but_a_new_chat_can(conn):
    """SPEC N10."""
    text = "Keep everything in miles."
    x1 = chat("x1", "2026-10-01T10:00:00+00:00", text)
    extractor = FakeExtractor({"x1": [miles(text)], "x2": [miles("I use miles now.")]})

    ingest_conversation(conn, "u1", x1, extractor)
    db.delete_slot(conn, "u1", "preference.distance_unit")

    assert ingest_conversation(conn, "u1", x1, extractor).status == SKIPPED
    assert values(conn) == []

    ingest_conversation(conn, "u1", chat("x2", "2026-11-01T10:00:00+00:00", "I use miles now."),
                        extractor)
    assert values(conn) == ["Use miles for distances"]


def test_forget_all_health_information(conn):
    turn = "I have asthma. Please remember this."
    asthma = Operation(op="ADD", evidence_turn=1, evidence_clause="I have asthma.",
                       subject_kind="owner", slot="profile.health", value="Has asthma",
                       memory_type="profile", scope="topic-scoped", topic="health.allergy",
                       durability="stable", sensitive_category="health", explicit_remember=True)
    ingest_conversation(conn, "u1", chat("x1", "2026-10-01T10:00:00+00:00", turn),
                        FakeExtractor({"x1": [asthma]}))
    assert values(conn) == ["Has asthma"]

    text = "Forget all my health information."
    forget = Operation(op="DELETE", evidence_turn=1, evidence_clause=text, subject_kind="owner",
                       sensitive_category="health")
    ingest_conversation(conn, "u1", chat("x2", "2026-10-02T10:00:00+00:00", text),
                        FakeExtractor({"x2": [forget]}))
    assert values(conn) == []


# ---- Rules applied during ingest ----

def test_rejected_proposals_are_counted_and_never_stored(conn):
    text = "My son Adam is 7. My password is hunter2."
    child = location("My son Adam is 7.", "Leeds")
    password = location("My password is hunter2.", "hunter2")
    outcome = ingest_conversation(conn, "u6", chat("x1", "2026-10-01T10:00:00+00:00", text),
                                  FakeExtractor({"x1": [child, password]}))
    assert outcome.rejected == {"child": 1, "credential": 1}
    assert values(conn, "u6") == []
    assert ledger(conn) == ["x1"]  # the chat was still read


def test_nothing_is_kept_from_someone_else_using_the_account(conn):
    text = "Hi, this is Emiko, Kenji's wife, I'm using his account. I live in Osaka."
    outcome = ingest_conversation(conn, "u5", chat("c15", "2026-10-21T09:05:00-07:00", text),
                                  FakeExtractor({"c15": [location("I live in Osaka.", "Osaka")]}))
    assert outcome.rejected == {"different_person": 1}
    assert values(conn, "u5") == []


@pytest.mark.parametrize("switched_on, stored", [(True, ["Has type 2 diabetes"]), (False, [])])
def test_sensitive_consent_setting(conn, switched_on, stored):
    turn = "I was diagnosed with type 2 diabetes last year. Please remember this for future advice."
    op = Operation(op="ADD", evidence_turn=1,
                   evidence_clause="I was diagnosed with type 2 diabetes last year.",
                   subject_kind="owner", slot="profile.health", value="Has type 2 diabetes",
                   memory_type="profile", scope="topic-scoped", topic="health.diabetes",
                   durability="stable", sensitive_category="health", explicit_remember=True)
    ingest_conversation(conn, "u2", chat("c08", "2026-10-09T19:10:00-05:00", turn),
                        FakeExtractor({"c08": [op]}), Config(sensitive_consent=switched_on))

    assert values(conn, "u2") == stored
    if stored:
        row = db.list_memories(conn, "u2")[0]
        assert (row["sensitive"], row["consent"], row["sensitive_category"]) == (1, "explicit", "health")


def test_the_database_itself_refuses_a_sensitive_row_without_consent(conn):
    row = {
        "memory_id": "m1", "user_id": "u1", "slot": "profile.health", "value": "x",
        "value_key": "", "memory_type": "profile", "subject_kind": "owner",
        "scope": "global", "topic": None, "sensitive_category": "health", "sensitive": 1,
        "consent": "none", "durability": "stable", "expires_at": None,
        "source_conversation_id": "c1", "source_started_at": "2026-10-01T00:00:00+00:00",
        "created_at": "x", "updated_at": "x",
    }
    with pytest.raises(Exception):
        db.insert_memory(conn, row)


def test_expired_memories_are_removed(conn):
    text = "end sems on 2nd Dec"
    exam = Operation(op="ADD", evidence_turn=1, evidence_clause=text, subject_kind="owner",
                     slot="deadline.end_sem_exams", value="End-sem exams on 2026-12-02",
                     memory_type="deadline", scope="global", durability="time-bound",
                     expires_at="2026-12-02")
    ingest_conversation(conn, "u3", chat("c21", "2026-11-06T00:40:00+05:30", text),
                        FakeExtractor({"c21": [exam]}), as_of="2026-11-06")
    assert values(conn, "u3") == ["End-sem exams on 2026-12-02"]

    assert db.purge_expired(conn, "2026-12-02") == 0  # still good on the day itself
    assert db.purge_expired(conn, "2026-12-03") == 1
    assert values(conn, "u3") == []


# ---- Reading the input file ----

def test_conversations_are_sorted_by_real_time_not_by_text(tmp_path):
    path = tmp_path / "in.jsonl"
    lines = [
        # 09:00 in India is 03:30 UTC, so this one is LATER than the next line.
        {"conversation_id": "b", "user_id": "u1", "started_at": "2026-10-02T09:00:00+05:30",
         "messages": [{"role": "user", "content": "hi"}]},
        {"conversation_id": "a", "user_id": "u1", "started_at": "2026-10-02T02:00:00+00:00",
         "messages": [{"role": "user", "content": "hi"}]},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines))
    assert [c.conversation_id for _, c in load_conversations(path)] == ["a", "b"]


def test_a_broken_line_names_the_line_but_not_its_text(tmp_path):
    path = tmp_path / "in.jsonl"
    path.write_text('{"conversation_id": "a", "secret": "my-secret"}\n')
    with pytest.raises(ValueError) as caught:
        load_conversations(path)
    assert "line 1" in str(caught.value)
    assert "my-secret" not in str(caught.value)


# ---- The real dataset, with the offline rule-based extractor ----

@pytest.mark.skipif(not DATASET.exists(), reason="conversations.jsonl is not in the project folder")
def test_the_dataset_stores_no_hard_rule_violations(conn):
    outcomes = ingest_file(conn, DATASET, RuleBasedExtractor(), as_of="2026-10-03")
    report = summarize(outcomes)

    assert report["failed"] == []
    assert "c16" not in ledger(conn)  # opted out: not even the ID
    assert report["skipped_opt_out"] == 1

    rows = conn.execute("SELECT * FROM memories").fetchall()
    assert rows, "the rule-based extractor should store at least a few memories"
    for row in rows:
        text = f"{row['slot']} {row['value']}"
        assert not mentions_child(text)
        assert not has_credential(text)
        if row["sensitive"] == 0:
            assert not sensitive_categories_in(text)
        else:
            assert row["consent"] == "explicit"


@pytest.mark.skipif(not DATASET.exists(), reason="conversations.jsonl is not in the project folder")
def test_running_the_dataset_twice_changes_nothing(conn):
    ingest_file(conn, DATASET, RuleBasedExtractor(), as_of="2026-10-03")
    before = conn.execute("SELECT memory_id, value FROM memories ORDER BY memory_id").fetchall()
    report = summarize(ingest_file(conn, DATASET, RuleBasedExtractor(), as_of="2026-10-03"))
    after = conn.execute("SELECT memory_id, value FROM memories ORDER BY memory_id").fetchall()

    assert [tuple(row) for row in before] == [tuple(row) for row in after]
    assert report["processed"] == 0
