"""Milestone 5: list, delete, forget and the chat turn. Offline, temporary databases."""

import json
import sqlite3
import uuid

import pytest

from memory_layer import cli, db, service
from memory_layer.forget import (
    CLARIFY, DELETED, MULTIPLE, NONE_FOUND, NOTHING_STORED, UNCLEAR,
    handle_forget, parse_requests,
)
from memory_layer.ingest import ingest_conversation
from memory_layer.models import Config, Conversation, ExtractorResult, Operation, Turn

AS_OF = "2026-11-30"


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    yield connection
    connection.close()


def add(conn, user, slot, value, memory_type="preference", scope="global", topic=None,
        category=None, durability="stable", expires_at=None, subject="owner",
        conversation="c00", started="2026-10-01T09:00:00+00:00"):
    """Insert one memory row directly."""
    conn.execute("INSERT OR IGNORE INTO processed_conversations VALUES (?)", (conversation,))
    memory_id = str(uuid.uuid4())
    db.insert_memory(conn, {
        "memory_id": memory_id, "user_id": user, "slot": slot, "value": value,
        "value_key": value.lower() if slot == "preference.dietary_rule" else "",
        "memory_type": memory_type, "subject_kind": subject, "scope": scope, "topic": topic,
        "sensitive_category": category, "sensitive": 1 if category else 0,
        "consent": "explicit" if category else "none", "durability": durability,
        "expires_at": expires_at, "source_conversation_id": conversation,
        "source_started_at": started, "created_at": "2026-10-01T09:00:00+00:00",
        "updated_at": "2026-10-01T09:00:00+00:00",
    })
    return memory_id


def slots(conn, user):
    return sorted(row["slot"] for row in db.list_memories(conn, user))


def seed_u2(conn):
    """The demo user: miles, vegetarian, diabetes, location."""
    return {
        "unit": add(conn, "u2", "preference.distance_unit", "Use miles for distances",
                    topic="running"),
        "veg": add(conn, "u2", "preference.dietary_rule", "Vegetarian", scope="topic-scoped",
                   topic="food"),
        "cil": add(conn, "u2", "preference.dietary_rule", "Avoid cilantro",
                   scope="topic-scoped", topic="food"),
        "dia": add(conn, "u2", "profile.health", "type 2 diabetes", memory_type="profile",
                   scope="topic-scoped", topic="health.diabetes", category="health"),
        "loc": add(conn, "u2", "profile.location", "Lives in Pune", memory_type="profile",
                   scope="topic-scoped", topic="location"),
    }


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

def test_list_shows_every_field_and_the_sensitive_flag(conn):
    seed_u2(conn)
    rows = service.list_memories(conn, "u2", AS_OF)
    assert len(rows) == 5
    diabetes = next(r for r in rows if r["slot"] == "profile.health")
    assert diabetes["sensitive"] is True and diabetes["sensitive_category"] == "health"
    assert diabetes["source_conversation_id"] == "c00"
    assert diabetes["source_started_at"] and diabetes["created_at"]
    assert "user_id" not in diabetes
    # ordered by type, then slot
    assert [(r["memory_type"], r["slot"]) for r in rows] == sorted(
        (r["memory_type"], r["slot"]) for r in rows)


def test_list_is_per_user(conn):
    seed_u2(conn)
    add(conn, "u3", "profile.location", "Lives in Seattle", memory_type="profile")
    assert [r["value"] for r in service.list_memories(conn, "u3", AS_OF)] == ["Lives in Seattle"]
    assert service.list_memories(conn, "nobody", AS_OF) == []


def test_list_purges_expired_first(conn):
    add(conn, "u1", "event.exam.date", "Exam on 2026-10-10", memory_type="event",
        durability="time-bound", expires_at="2026-10-10")
    add(conn, "u1", "deadline.editor", "Editor deadline", memory_type="deadline",
        durability="time-bound", expires_at="2027-01-15")
    assert len(service.list_memories(conn, "u1", "2026-10-10")) == 2   # last day still good
    assert [r["slot"] for r in service.list_memories(conn, "u1", "2026-10-11")] == ["deadline.editor"]
    # really deleted, not just hidden
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1


def test_list_requires_a_user(conn):
    with pytest.raises(ValueError):
        service.list_memories(conn, "  ")


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def test_delete_one_by_id(conn):
    ids = seed_u2(conn)
    assert service.delete_memory(conn, "u2", ids["loc"]) == 1
    assert "profile.location" not in slots(conn, "u2")
    assert len(slots(conn, "u2")) == 4


def test_delete_cannot_touch_another_users_memory(conn):
    ids = seed_u2(conn)
    assert service.delete_memory(conn, "u3", ids["loc"]) == 0
    assert "profile.location" in slots(conn, "u2")


def test_delete_unknown_id_is_zero(conn):
    seed_u2(conn)
    assert service.delete_memory(conn, "u2", "does-not-exist") == 0


def test_delete_all_only_for_that_user_and_keeps_ledger(conn):
    seed_u2(conn)
    add(conn, "u3", "profile.location", "Lives in Seattle", memory_type="profile",
        conversation="c22")
    assert service.delete_all_memories(conn, "u2") == 5
    assert slots(conn, "u2") == []
    assert slots(conn, "u3") == ["profile.location"]
    assert db.is_processed(conn, "c00")          # the ledger is not touched
    assert service.delete_all_memories(conn, "u2") == 0


def test_delete_leaves_no_trace_in_the_database_file(tmp_path):
    path = tmp_path / "scrub.db"
    connection = db.connect(path)
    add(connection, "u1", "profile.location", "Lives in Zxqvillage", memory_type="profile")
    service.delete_all_memories(connection, "u1")
    connection.close()
    for file in tmp_path.glob("scrub.db*"):
        assert b"Zxqvillage" not in file.read_bytes()


def test_delete_rolls_back_and_does_not_claim_success(conn, monkeypatch):
    ids = seed_u2(conn)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("simulated failure")

    monkeypatch.setattr(db, "delete_memory_for_user", boom)
    with pytest.raises(sqlite3.OperationalError):
        service.delete_memory(conn, "u2", ids["loc"])
    assert "profile.location" in slots(conn, "u2")
    assert not conn.in_transaction


def test_forget_rolls_back_when_delete_fails_midway(conn, monkeypatch):
    seed_u2(conn)
    real = db.delete_memory_for_user
    calls = []

    def flaky(connection, user_id, memory_id):
        calls.append(memory_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("simulated failure")
        return real(connection, user_id, memory_id)

    monkeypatch.setattr(db, "delete_memory_for_user", flaky)
    with pytest.raises(sqlite3.OperationalError):
        handle_forget(conn, "u2", "forget everything about food")   # two dietary rows
    assert len(slots(conn, "u2")) == 5      # the first delete was rolled back too


# ---------------------------------------------------------------------------
# Finding requests (what is and is not a forget request)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "forget my running unit", "Forget that", "please forget my diabetes",
    "Can you forget my location?", "I want you to forget my city",
    "delete everything about me", "Forget everything", "forget all my health information",
    "delete everything about food", "delete all my health information", "delete my location",
    "don't remember that", "Don\u2019t remember that please", "stop remembering my location",
    "clear my memory", "wipe out what you know about me", "forget about my old city",
    "Forget that I volunteer at the temple. I don't want that stored.",
])
def test_these_are_forget_requests(text):
    assert parse_requests(text)


@pytest.mark.parametrize("text", [
    "don't forget my running unit", "do not forget that I am vegan", "never forget this",
    "I always forget my keys", "I forgot my password", "you forget things sometimes",
    "did you forget my city?", "forget it", "oh forget about it", "forget to call mom",
    "I don't remember what I ate", "you don't remember me",
    "Please remove the cilantro from this recipe", "delete the last paragraph",
    "clear the table", "how do I forget someone", "what is a good dinner",
    "don't save this chat",
])
def test_these_are_not_forget_requests(text):
    assert parse_requests(text) == []


# ---------------------------------------------------------------------------
# Resolving and deleting
# ---------------------------------------------------------------------------

def test_exact_slot_phrase_deletes_immediately(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my running unit")
    assert result.status == DELETED and result.deleted == 1
    assert result.slots == ["preference.distance_unit"]
    assert "preference.distance_unit" not in slots(conn, "u2")
    assert len(slots(conn, "u2")) == 4


def test_old_city_deletes_the_location_slot(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my old city")
    assert result.status == DELETED and result.slots == ["profile.location"]


def test_forget_my_diabetes_by_value(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my diabetes")
    assert result.status == DELETED and result.slots == ["profile.health"]
    assert slots(conn, "u2").count("profile.health") == 0
    assert "diabetes" not in result.message          # the answer never repeats values


def test_forget_that_i_am_a_value_clause(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget that I hate cilantro")
    assert result.status == DELETED and result.deleted == 1
    values = [r["value"] for r in db.list_memories(conn, "u2")]
    assert "Avoid cilantro" not in values and "Vegetarian" in values


def test_one_value_of_a_list_slot_leaves_the_other(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my cilantro rule")
    assert result.status == DELETED and result.deleted == 1
    assert [r["value"] for r in db.list_memories(conn, "u2") if r["slot"].endswith("dietary_rule")] \
        == ["Vegetarian"]


def test_whole_list_slot_by_its_name(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my dietary rules")
    assert result.status == DELETED and result.deleted == 2


def test_topic_phrase_deletes_everything_under_the_topic(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget everything about food")
    assert result.status == DELETED and result.deleted == 2
    assert "preference.distance_unit" in slots(conn, "u2")


def test_sensitive_category_phrase_deletes_every_row_of_the_category(conn):
    seed_u2(conn)
    add(conn, "u2", "profile.religion", "Buddhist", memory_type="profile",
        scope="topic-scoped", topic="religion.buddhism", category="religion")
    result = handle_forget(conn, "u2", "Forget all my health information")
    assert result.status == DELETED and result.categories == ["health"]
    assert "profile.health" not in slots(conn, "u2")
    assert "profile.religion" in slots(conn, "u2")         # other categories untouched


def test_forget_everything_clears_only_this_user(conn):
    seed_u2(conn)
    add(conn, "u3", "profile.location", "Lives in Seattle", memory_type="profile")
    result = handle_forget(conn, "u2", "forget everything")
    assert result.status == DELETED and result.deleted == 5
    assert slots(conn, "u2") == [] and slots(conn, "u3") == ["profile.location"]


@pytest.mark.parametrize("text", ["delete all my memories", "forget everything about me",
                                  "forget everything you know about me", "clear my memory"])
def test_other_ways_to_say_forget_everything(conn, text):
    seed_u2(conn)
    assert handle_forget(conn, "u2", text).deleted == 5


def test_forget_everything_with_nothing_stored_says_so(conn):
    result = handle_forget(conn, "u9", "forget everything")
    assert result.status == NOTHING_STORED and result.deleted == 0


def test_entity_phrase_deletes_all_attributes_of_that_entity(conn):
    add(conn, "u1", "event.kavya_wedding.date", "Wedding on 2026-12-12", memory_type="event",
        durability="time-bound", expires_at="2026-12-12")
    add(conn, "u1", "event.kavya_wedding.location", "Wedding in Jaipur", memory_type="event",
        durability="time-bound", expires_at="2026-12-12")
    add(conn, "u1", "event.exam.date", "Exam", memory_type="event", durability="time-bound",
        expires_at="2026-12-20")
    result = handle_forget(conn, "u1", "forget Kavya's wedding", as_of=AS_OF)
    assert result.status == DELETED and result.deleted == 2
    assert slots(conn, "u1") == ["event.exam.date"]


def test_job_search_from_the_dataset_phrase(conn):
    add(conn, "u1", "goal.job_search.status", "Seeking senior product designer roles",
        memory_type="goal", scope="topic-scoped", topic="work")
    add(conn, "u1", "profile.location", "Lives in Leeds", memory_type="profile")
    result = handle_forget(
        conn, "u1", "forget what I told you about my job search, I'm staying at my current company")
    assert result.status == DELETED and result.slots == ["goal.job_search.status"]
    assert slots(conn, "u1") == ["profile.location"]      # no replacement fact is created


def test_novel_slots_count_as_one_thing(conn):
    add(conn, "u1", "project.writing_novel", "Writing a novel", memory_type="project",
        scope="project-scoped")
    add(conn, "u1", "project.novel.protagonist_name", "Protagonist is Lucia",
        memory_type="project", scope="project-scoped")
    assert handle_forget(conn, "u1", "forget my novel").deleted == 2


# ---- ambiguity: delete nothing, ask ----

def test_two_different_locations_are_ambiguous(conn):
    add(conn, "u1", "profile.location", "Lives in Leeds", memory_type="profile")
    add(conn, "u1", "business.location", "Hackney", memory_type="profile")
    result = handle_forget(conn, "u1", "forget my location")
    assert result.status == CLARIFY and result.reason == MULTIPLE
    assert len(result.candidates) == 2 and len(slots(conn, "u1")) == 2
    # naming it more precisely works
    assert handle_forget(conn, "u1", "forget my business location").deleted == 1
    assert slots(conn, "u1") == ["profile.location"]


def test_nothing_matches_is_honest_and_deletes_nothing(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my favourite colour")
    assert result.status == CLARIFY and result.reason == NONE_FOUND
    assert len(slots(conn, "u2")) == 5
    assert "nothing was deleted" in result.message


def test_a_partly_matching_phrase_is_not_enough(conn):
    seed_u2(conn)   # only a home location is stored
    result = handle_forget(conn, "u2", "forget my work location")
    assert result.status == CLARIFY and "profile.location" in slots(conn, "u2")


def test_forget_that_with_no_reference_asks(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget that")
    assert result.status == CLARIFY and result.reason == UNCLEAR
    assert len(slots(conn, "u2")) == 5
    assert "diabetes" not in result.message and "Pune" not in result.message   # no peeking


def test_forget_that_uses_the_one_memory_just_in_play(conn):
    ids = seed_u2(conn)
    result = handle_forget(conn, "u2", "Forget that.", prior_turn_refs=[ids["loc"]])
    assert result.status == DELETED and result.slots == ["profile.location"]
    assert len(slots(conn, "u2")) == 4


def test_forget_that_with_several_in_play_asks(conn):
    ids = seed_u2(conn)
    result = handle_forget(conn, "u2", "forget that", prior_turn_refs=[ids["loc"], ids["unit"]])
    assert result.status == CLARIFY and result.reason == MULTIPLE
    assert len(slots(conn, "u2")) == 5


def test_forget_that_ignores_stale_and_foreign_references(conn):
    ids = seed_u2(conn)
    other = add(conn, "u3", "profile.location", "Lives in Seattle", memory_type="profile")
    result = handle_forget(conn, "u2", "forget that", prior_turn_refs=[other, "gone-id"])
    assert result.status == CLARIFY
    assert slots(conn, "u3") == ["profile.location"]
    assert ids                                                   # u2 untouched
    assert len(slots(conn, "u2")) == 5


def test_two_targets_delete_only_if_both_resolve(conn):
    seed_u2(conn)
    ok = handle_forget(conn, "u2", "forget my location and my running unit")
    assert ok.status == DELETED and ok.deleted == 2
    bad = handle_forget(conn, "u2", "forget my diabetes and my favourite colour")
    assert bad.status == CLARIFY
    assert "profile.health" in slots(conn, "u2")          # nothing deleted at all


def test_a_second_request_in_the_same_message_is_ignored(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "forget my city, and what should I cook tonight?")
    assert result.status == DELETED and result.slots == ["profile.location"]


def test_forget_does_not_see_expired_rows(conn):
    add(conn, "u1", "event.exam.date", "Exam", memory_type="event",
        durability="time-bound", expires_at="2026-10-10")
    result = handle_forget(conn, "u1", "forget my exam", as_of="2026-11-30")
    assert result.status == CLARIFY and result.reason == NONE_FOUND
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0


def test_delete_everything_about_food_resolves_food_memories(conn):
    seed_u2(conn)
    result = handle_forget(conn, "u2", "delete everything about food", as_of=AS_OF)
    assert result.status == DELETED and result.deleted == 2
    assert "profile.health" in slots(conn, "u2")
    assert "preference.dietary_rule" not in slots(conn, "u2")


def test_ingest_delete_scrubs_old_value_from_wal(tmp_path):
    path = tmp_path / "ingest-scrub.db"
    connection = db.connect(path)
    add(connection, "u1", "profile.location", "Lives in Zqvexsecret", memory_type="profile")
    text = "Forget my location."
    conversation = Conversation("delete-location", "2026-11-30T10:00:00+00:00",
                                [Turn("user", text)])

    class DeleteExtractor:
        def extract(self, conversation, existing, config):
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   operations=[Operation(
                                       op="DELETE", evidence_turn=1, evidence_clause=text,
                                       subject_kind="owner", slot="profile.location")])

    outcome = ingest_conversation(connection, "u1", conversation, DeleteExtractor(),
                                   Config(), AS_OF)
    assert outcome.counts["deleted"] == 1
    assert connection.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    connection.close()
    for file in tmp_path.glob("ingest-scrub.db*"):
        assert b"Zqvexsecret" not in file.read_bytes()


def test_forget_is_per_user(conn):
    seed_u2(conn)
    add(conn, "u3", "profile.location", "Lives in Seattle", memory_type="profile")
    handle_forget(conn, "u3", "forget my city")
    assert "profile.location" in slots(conn, "u2")


def test_no_request_means_none_and_no_writes(conn):
    seed_u2(conn)
    assert handle_forget(conn, "u2", "what should I eat before a long run?") is None
    assert len(slots(conn, "u2")) == 5


def test_whole_chat_opt_out_is_not_a_forget(conn):
    seed_u2(conn)
    assert handle_forget(conn, "u2", "Please don't remember this conversation.") is None


# ---------------------------------------------------------------------------
# prepare_turn / turn
# ---------------------------------------------------------------------------

def test_demo_scenario_forget_diabetes_then_recall_again(conn):
    seed_u2(conn)
    question = "What should I eat before a long run with diabetes?"
    before = service.prepare_turn(conn, "u2", question, as_of=AS_OF)
    assert "type 2 diabetes" in before.context

    gone = service.prepare_turn(conn, "u2", "forget my diabetes", as_of=AS_OF)
    assert gone.forget.status == DELETED
    assert "type 2 diabetes" not in gone.context

    after = service.prepare_turn(conn, "u2", question, as_of=AS_OF)
    assert "diabetes" not in after.context.lower()
    assert after.forget is None


def test_forget_and_question_in_one_message(conn):
    seed_u2(conn)
    result = service.prepare_turn(
        conn, "u2", "Forget my city. What pace should I aim for in a 10k race?", as_of=AS_OF)
    assert result.forget.status == DELETED
    assert "Pune" not in result.context
    assert "Use miles for distances" in result.context


def test_turn_without_forget_only_reads(conn):
    seed_u2(conn)
    before = conn.total_changes
    result = service.prepare_turn(conn, "u2", "Plan a vegetarian dinner", as_of=AS_OF)
    assert result.forget is None and "Vegetarian" in result.context
    assert conn.total_changes == before


def test_clarification_keeps_candidates_out_of_the_context(conn):
    add(conn, "u1", "profile.location", "Lives in Leeds", memory_type="profile",
        scope="topic-scoped", topic="location")
    add(conn, "u1", "business.location", "Hackney bakery", memory_type="profile",
        scope="topic-scoped", topic="location")
    result = service.prepare_turn(conn, "u1", "forget my location", as_of=AS_OF)
    assert result.needs_clarification
    assert "Leeds" not in result.context and "Hackney" not in result.context
    assert len(slots(conn, "u1")) == 2


def test_opt_out_sets_conversation_state_and_writes_nothing(conn):
    seed_u2(conn)
    before = conn.total_changes
    first = service.prepare_turn(conn, "u2", "Please don't save this chat.", "conv-1", as_of=AS_OF)
    assert first.opt_out and first.forget is None
    later = service.prepare_turn(conn, "u2", "Plan a vegetarian dinner", "conv-1", as_of=AS_OF)
    assert later.opt_out                                  # it sticks for the rest of the chat
    assert conn.total_changes == before
    assert not conn.execute("SELECT 1 FROM processed_conversations WHERE conversation_id='conv-1'").fetchone()
    service.end_conversation("conv-1")
    fresh = service.prepare_turn(conn, "u2", "Plan a vegetarian dinner", "conv-1", as_of=AS_OF)
    assert not fresh.opt_out                              # state is gone once the chat closes
    service.end_conversation("conv-1")


def test_turn_state_blocks_readding_in_the_same_chat(conn):
    ids = seed_u2(conn)

    class Replay:
        name = "replay"

        def extract(self, conversation, existing, config):
            return ExtractorResult(conversation.conversation_id, conversation.started_at, operations=[
                Operation(op="ADD", evidence_turn=1, evidence_clause="I live in Pune",
                          subject_kind="owner", slot="profile.location", value="Lives in Pune",
                          memory_type="profile", scope="topic-scoped", topic="location",
                          durability="stable", confidence=0.9)])

    service.prepare_turn(conn, "u2", "forget my city", "conv-9", as_of=AS_OF)
    state = service.end_conversation("conv-9")
    assert state.forgotten == {"profile.location"}
    conversation = Conversation("conv-9", "2026-11-30T10:00:00+00:00",
                                [Turn("user", "I live in Pune"), Turn("user", "forget my city")])
    outcome = ingest_conversation(conn, "u2", conversation, Replay(), Config(), AS_OF,
                                  forgotten_in_chat=state.forgotten)
    assert outcome.rejected["blocked_by_forget"] == 1
    assert "profile.location" not in slots(conn, "u2")
    assert ids


def test_a_later_chat_may_state_the_fact_again(conn):
    seed_u2(conn)
    service.prepare_turn(conn, "u2", "forget my city", "conv-a", as_of=AS_OF)
    service.end_conversation("conv-a")
    assert service.conversation_state("conv-b").forgotten == set()
    service.end_conversation("conv-b")


def test_turn_never_touches_the_network(conn, monkeypatch):
    import socket
    import urllib.request

    def refuse(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    seed_u2(conn)
    service.prepare_turn(conn, "u2", "forget my city. what do I eat?", as_of=AS_OF)


def test_turn_requires_a_user(conn):
    with pytest.raises(ValueError):
        service.prepare_turn(conn, "", "hi")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def dbfile(tmp_path):
    path = str(tmp_path / "cli.db")
    connection = db.connect(path)
    ids = seed_u2(connection)
    connection.close()
    return path, ids


def test_cli_list_text_and_json(dbfile, capsys):
    path, _ = dbfile
    code, out, _ = run(capsys, "list", "--user", "u2", "--db", path, "--as-of", AS_OF)
    assert code == 0 and "5 memories stored" in out and "Lives in Pune" in out
    assert "sensitive (health" in out
    code, out, _ = run(capsys, "list", "--user", "u2", "--db", path, "--json", "--as-of", AS_OF)
    data = json.loads(out)
    assert code == 0 and len(data) == 5 and {"memory_id", "value", "slot"} <= set(data[0])
    code, out, _ = run(capsys, "list", "--user", "nobody", "--db", path)
    assert code == 0 and "No memories" in out


def test_cli_delete_by_id_and_unknown_id(dbfile, capsys):
    path, ids = dbfile
    code, out, _ = run(capsys, "delete", "--user", "u2", "--memory-id", ids["loc"], "--db", path)
    assert code == 0 and "Deleted 1 memory" in out and "Pune" not in out
    code, _, err = run(capsys, "delete", "--user", "u2", "--memory-id", ids["loc"], "--db", path)
    assert code == 1 and "no memory with that ID" in err


def test_cli_delete_needs_exactly_one_target(dbfile, capsys):
    path, ids = dbfile
    with pytest.raises(SystemExit) as nothing:
        cli.main(["delete", "--user", "u2", "--db", path])
    assert nothing.value.code == 2
    with pytest.raises(SystemExit) as both:
        cli.main(["delete", "--user", "u2", "--all", "--memory-id", ids["loc"], "--db", path])
    assert both.value.code == 2


def test_cli_delete_all(dbfile, capsys):
    path, _ = dbfile
    code, out, _ = run(capsys, "delete", "--user", "u2", "--all", "--db", path)
    assert code == 0 and "Deleted all 5 memories" in out
    code, out, _ = run(capsys, "delete", "--user", "u2", "--all", "--db", path)
    assert code == 0 and "Nothing to delete" in out


def test_cli_forget_exact_and_ambiguous_are_both_exit_zero(dbfile, capsys):
    path, _ = dbfile
    code, out, _ = run(capsys, "forget", "--user", "u2", "--text", "forget my running unit",
                       "--db", path)
    assert code == 0 and "Done. I deleted 1 memory" in out
    code, out, _ = run(capsys, "forget", "--user", "u2", "--text", "forget that", "--db", path)
    assert code == 0 and "not sure which memory" in out
    code, out, _ = run(capsys, "forget", "--user", "u2", "--text", "my city", "--db", path)
    assert code == 0 and "Done" in out                     # no verb needed on the CLI
    code, _, err = run(capsys, "forget", "--user", "u2", "--text", "  ", "--db", path)
    assert code == 1


def test_cli_turn_prints_forget_and_context(dbfile, capsys):
    path, _ = dbfile
    code, out, _ = run(capsys, "turn", "--user", "u2", "--text",
                       "forget my diabetes", "--db", path, "--as-of", AS_OF)
    assert code == 0 and "Forget: Done." in out
    code, out, _ = run(capsys, "turn", "--user", "u2", "--text",
                       "Fuel for my long run with diabetes?", "--db", path, "--as-of", AS_OF)
    assert "diabetes" not in out.split("Context")[1].lower()
    assert "Use miles for distances" in out


def test_cli_turn_ref_for_forget_that(dbfile, capsys):
    path, ids = dbfile
    code, out, _ = run(capsys, "turn", "--user", "u2", "--text", "forget that",
                       "--ref", ids["loc"], "--db", path)
    assert code == 0 and "Done. I deleted 1 memory (profile.location)" in out


def test_cli_rejects_a_bad_as_of(dbfile):
    path, _ = dbfile
    with pytest.raises(SystemExit):
        cli.main(["list", "--user", "u2", "--db", path, "--as-of", "30-11-2026"])


def test_cli_blank_user_is_an_error(dbfile, capsys):
    path, _ = dbfile
    code, _, err = run(capsys, "list", "--user", " ", "--db", path)
    assert code == 1 and "user ID" in err
