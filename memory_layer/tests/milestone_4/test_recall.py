"""Tests for recall.py: topics, the sensitive gate, expiry, scoring, budget and speed."""

import socket
import time
import uuid

import pytest

from memory_layer import db
from memory_layer.recall import detect_topics, estimate_tokens, recall


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def store(conn, value, slot, user_id="u2", memory_type="preference", scope="global",
          topic=None, sensitive_category=None, expires_at=None, updated_at="2026-11-01T00:00:00+00:00"):
    """Put one memory straight into the database and return its ID."""
    # Test rows use c00 as provenance, so keep the schema's FK valid.
    if not db.is_processed(conn, "c00"):
        db.mark_processed(conn, "c00")
    memory_id = str(uuid.uuid4())
    sensitive = sensitive_category is not None
    db.insert_memory(conn, {
        "memory_id": memory_id, "user_id": user_id, "slot": slot, "value": value,
        "value_key": value.lower() if slot == "preference.dietary_rule" else "",
        "memory_type": memory_type, "subject_kind": "owner", "scope": scope, "topic": topic,
        "sensitive_category": sensitive_category, "sensitive": 1 if sensitive else 0,
        "consent": "explicit" if sensitive else "none",
        "durability": "time-bound" if expires_at else "stable", "expires_at": expires_at,
        "source_conversation_id": "c00", "source_started_at": "2026-10-01T00:00:00+00:00",
        "created_at": updated_at, "updated_at": updated_at,
    })
    return memory_id


def recalled(conn, message, user_id="u2", **options):
    return recall(conn, user_id, message, as_of="2026-11-30", **options).context.splitlines()


@pytest.fixture
def runner(conn):
    """u2 from the dataset: running unit, a diabetes memory and a race."""
    store(conn, "Use miles for distances", "preference.distance_unit", topic="running",
          scope="topic-scoped")
    store(conn, "Has type 2 diabetes", "profile.health", memory_type="profile",
          scope="topic-scoped", topic="health.diabetes", sensitive_category="health")
    store(conn, "Half marathon in March 2027", "event.half_marathon.date", memory_type="event",
          topic="running", expires_at="2027-03")
    return conn


# ---- Topics ----

@pytest.mark.parametrize("message, expected", [
    ("What should I eat before my long run?", {"food", "running"}),
    ("fuel for my long run with diabetes", {"running", "health.diabetes"}),
    ("Any coworking spaces near Baner?", {"location"}),
    ("Can you help me plan my week?", set()),
    ("Is my BLOOD   SUGAR ok?", {"health.diabetes"}),
])
def test_topics_come_from_the_word_list(message, expected):
    assert set(detect_topics(message)) == expected


def test_no_stemming_and_whole_words_only():
    assert "running" not in detect_topics("I was rerunning the tests")
    assert "running" not in detect_topics("I need to run the tests")
    assert "running" in detect_topics("I run five miles")
    assert "work" not in detect_topics("What role does water play in this reaction?")
    assert "food" not in detect_topics("eating out")  # "eat" is listed, "eating" is not


def test_polysemous_where_does_not_mark_a_novel_question_as_location():
    topics = detect_topics("Where did we leave off with the novel?")
    assert "writing" in topics
    assert "location" not in topics


# ---- The sensitive gate ----

def test_diabetes_is_used_only_when_the_message_names_it(runner):
    with_it = recalled(runner, "What should I eat before my long run? I have diabetes.")
    without_it = recalled(runner, "What should I eat before my long run?")
    assert "- Has type 2 diabetes" in with_it
    assert "- Has type 2 diabetes" not in without_it
    assert "- Use miles for distances" in with_it and "- Use miles for distances" in without_it


def test_the_general_word_health_does_not_open_a_specific_health_memory(runner):
    assert "- Has type 2 diabetes" not in recalled(runner, "Any general health tips?")


# ---- Relevance ----

def test_nothing_comes_up_out_of_nowhere(runner):
    store(runner, "Lives in Pune", "profile.location", memory_type="profile",
          scope="topic-scoped", topic="location")
    assert recalled(runner, "Can you help me write a thank-you note?") == []


def test_a_location_shows_up_for_a_place_question(runner):
    store(runner, "Lives in Pune", "profile.location", memory_type="profile",
          scope="topic-scoped", topic="location")
    assert recalled(runner, "Any coworking spaces near Baner?") == ["- Lives in Pune"]


def test_a_reply_language_applies_to_every_answer(conn):
    store(conn, "Reply in Spanish", "preference.language")
    assert recalled(conn, "Ideas for chapter 3?") == ["- Reply in Spanish"]


def test_format_preference_only_when_options_are_asked_for(conn):
    store(conn, "Give options as bullet points", "preference.format")
    assert recalled(conn, "Give me three name ideas for a loaf") == ["- Give options as bullet points"]
    assert recalled(conn, "What time is it in London?") == []


def test_a_named_event_is_found_by_its_name(conn):
    store(conn, "Sister Kavya's wedding in Udaipur on 2026-12-12", "event.kavya_wedding.date",
          user_id="u1", memory_type="event", expires_at="2026-12-12")
    assert recalled(conn, "help me with the speech for Kavya", user_id="u1") == [
        "- Sister Kavya's wedding in Udaipur on 2026-12-12"]


def test_users_never_see_each_others_memories(conn):
    store(conn, "Reply in Spanish", "preference.language", user_id="u4")
    assert recalled(conn, "hello", user_id="u2") == []


# ---- What the user says now wins ----

def test_the_current_message_overrides_a_stored_preference(runner):
    lines = recalled(runner, "Plan my long run, but give it in km this time")
    assert "- Use miles for distances" not in lines


def test_overriding_for_one_turn_does_not_change_the_store(runner):
    recalled(runner, "Plan my long run in km")
    assert "- Use miles for distances" in recalled(runner, "Plan my long run")


def test_current_food_request_overrides_stored_dietary_preferences(conn):
    store(conn, "Vegetarian", "preference.dietary_rule", scope="topic-scoped", topic="food")
    assert recalled(conn, "Suggest a chicken dinner this time") == []

    store(conn, "Avoid cilantro", "preference.dietary_rule", scope="topic-scoped", topic="food",
          user_id="u3")
    assert recalled(conn, "Add cilantro to the recipe this time", user_id="u3") == []


@pytest.mark.parametrize("slot, value, message", [
    ("preference.tone", "Use a formal tone", "Make this casual, please"),
    ("preference.explanation_level", "Explain for a beginner", "Explain this technically"),
    ("preference.length", "Prefer short answers", "Please explain this in more detail"),
])
def test_current_style_instruction_overrides_saved_preference(conn, slot, value, message):
    store(conn, value, slot)
    assert recalled(conn, message) == []


# ---- The expiry clock ----

def test_expired_memories_are_skipped_using_the_as_of_date(conn):
    store(conn, "End-sem exams on 2026-12-02", "deadline.end_sems", memory_type="deadline",
          expires_at="2026-12-02", user_id="u3")
    message = "help me revise for end sems"
    assert recall(conn, "u3", message, as_of="2026-12-02").memory_ids  # last day: still used
    assert recall(conn, "u3", message, as_of="2026-12-03").memory_ids == []


def test_recall_only_reads_and_never_deletes(conn):
    store(conn, "End-sem exams on 2026-12-02", "deadline.end_sems", memory_type="deadline",
          expires_at="2026-12-02", user_id="u3")
    recall(conn, "u3", "end sems", as_of="2027-01-01")
    assert len(db.list_memories(conn, "u3")) == 1


# ---- Order and the token budget ----

def test_higher_scores_come_first_then_newer(conn):
    store(conn, "Vegetarian", "preference.dietary_rule", scope="topic-scoped", topic="food",
          updated_at="2026-10-01T00:00:00+00:00")
    store(conn, "Avoid cilantro", "preference.dietary_rule", scope="topic-scoped", topic="food",
          updated_at="2026-10-05T00:00:00+00:00")
    store(conn, "Reply in Spanish", "preference.language")
    assert recalled(conn, "quick vegetarian dinner idea?") == [
        "- Vegetarian", "- Avoid cilantro", "- Reply in Spanish"]


def test_the_budget_drops_whole_memories_never_half_of_one(conn):
    for number in range(30):
        store(conn, f"Reply in Spanish, version {number} " + "x" * 60, "preference.language",
              updated_at=f"2026-10-{number % 28 + 1:02d}T00:00:00+00:00", user_id=f"u{number}")
        store(conn, f"Rule {number} for food " + "y" * 60, f"preference.dietary_rule",
              scope="topic-scoped", topic="food")
    result = recall(conn, "u2", "dinner recipe", as_of="2026-11-30", token_budget=100)
    assert result.tokens <= 100
    assert all(line.endswith("y" * 60) for line in result.context.splitlines())


def test_the_budget_can_only_go_down(conn):
    store(conn, "Reply in Spanish", "preference.language")
    result = recall(conn, "u2", "hi", as_of="2026-11-30", token_budget=10_000)
    assert result.tokens <= 400


def test_budget_drops_lowest_ranked_rows_instead_of_backfilling(conn):
    store(conn, "x" * 200, "preference.dietary_rule", scope="topic-scoped", topic="food")
    store(conn, "Reply in Spanish", "preference.language")
    result = recall(conn, "u2", "quick dinner recipe", as_of="2026-11-30", token_budget=20)
    assert result.context == ""
    assert result.memory_ids == []


def test_token_estimate_counts_non_ascii_conservatively():
    text = "健康"  # three UTF-8 bytes per character; avoid treating it as one ASCII token.
    assert estimate_tokens(text) >= len(text.encode("utf-8"))


# ---- No network, and fast ----

def test_recall_makes_no_network_calls(runner, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("recall tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    assert recall(runner, "u2", "fuel for my long run with diabetes", as_of="2026-11-30").memory_ids


def test_recall_is_fast_with_1000_memories(tmp_path):
    """SPEC.md section 10: p95 <= 25 ms on a warm local database."""
    conn = db.connect(tmp_path / "speed.db")
    with db.transaction(conn):
        for number in range(1000):
            store(conn, f"Food rule number {number}", "preference.dietary_rule",
                  scope="topic-scoped", topic="food")
    recall(conn, "u2", "warm up", as_of="2026-11-30")  # warm the cache

    timings = []
    for _ in range(100):
        start = time.perf_counter()
        recall(conn, "u2", "a quick vegan dinner recipe with my long run in miles",
               as_of="2026-11-30")
        timings.append((time.perf_counter() - start) * 1000)
    timings.sort()
    p95 = timings[94]
    conn.close()
    assert p95 <= 25, f"p95 was {p95:.1f} ms"
