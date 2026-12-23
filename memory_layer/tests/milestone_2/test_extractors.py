import json

import pytest

from memory_layer import extractor, providers
from memory_layer.fallback import RuleBasedExtractor
from memory_layer.fixtures import FixtureExtractor, record_fixture
from memory_layer.models import Config, Conversation, ExtractorResult, Operation, SlotSummary, Turn
from memory_layer.policy import check_operation
from memory_layer.providers import ProviderExtractor
from memory_layer.providers import PROMPT_VERSION


def make_conversation(*lines, conversation_id="c01"):
    """lines are (role, text) pairs."""
    turns = [Turn(role, text) for role, text in lines]
    return Conversation(conversation_id, "2026-10-02T09:14:00+05:30", turns)


def one_operation(**changes):
    operation = {
        "op": "ADD", "evidence_turn": 1, "evidence_clause": "I hate cilantro",
        "subject_kind": "owner", "slot": "preference.dietary_rule",
        "value": "Avoid cilantro", "memory_type": "preference",
        "scope": "topic-scoped", "topic": "food", "durability": "stable",
        "expires_at": None, "sensitive_category": None,
        "explicit_remember": False, "confidence": 0.9,
    }
    operation.update(changes)
    return operation


def good_answer(*operations, opt_out=False):
    return {"conversation_opt_out": opt_out, "operations": list(operations)}


def groq_reply(answer, prompt_tokens=700, completion_tokens=120):
    content = answer if isinstance(answer, str) else json.dumps(answer)
    return json.dumps({
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    })


class FakePost:
    """Stands in for the network. Records every call."""

    def __init__(self, status=200, text="", error=None):
        self.status, self.text, self.error = status, text, error
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers,
                           "body": json.loads(body), "timeout": timeout})
        if self.error:
            raise self.error
        return self.status, self.text


# ---- The shape every extractor answers in ----

def test_schema_is_strict_and_lists_every_field():
    schema = extractor.response_schema()
    item = schema["properties"]["operations"]["items"]
    names = [name for name, _, _, _ in extractor.OPERATION_FIELDS]
    assert schema["additionalProperties"] is False
    assert item["additionalProperties"] is False
    assert item["required"] == names
    assert set(item["properties"]) == set(names)


def test_a_good_answer_is_accepted():
    opt_out, operations = extractor.parse_response(good_answer(one_operation()))
    assert opt_out is False
    assert operations[0].slot == "preference.dietary_rule"


@pytest.mark.parametrize("bad", [
    "not a dict",
    {"operations": []},
    {"conversation_opt_out": False, "operations": [], "extra": 1},
    {"conversation_opt_out": "no", "operations": []},
    {"conversation_opt_out": False, "operations": "none"},
    good_answer(one_operation(op="MAYBE")),
    good_answer(one_operation(scope="forever")),
    good_answer(one_operation(evidence_turn="1")),
    good_answer(one_operation(evidence_turn=True)),
    good_answer(one_operation(explicit_remember=None)),
    good_answer(one_operation(confidence=2)),
    good_answer(one_operation(extra_field="x")),
])
def test_a_bad_shape_is_refused(bad):
    with pytest.raises(extractor.BadResponse):
        extractor.parse_response(bad)


def test_a_missing_field_is_refused():
    operation = one_operation()
    del operation["slot"]
    with pytest.raises(extractor.BadResponse):
        extractor.parse_response(good_answer(operation))


def test_error_messages_never_repeat_chat_text():
    secret = "my-secret-clause"
    with pytest.raises(extractor.BadResponse) as caught:
        extractor.parse_response(good_answer(one_operation(scope=secret)))
    assert secret not in str(caught.value)


def test_proposing_one_off_and_transient_is_allowed_so_they_can_be_rejected_later():
    answer = good_answer(one_operation(scope="one-off", durability="transient"))
    _, operations = extractor.parse_response(answer)
    assert operations[0].scope == "one-off"


def test_all_three_extractors_return_the_same_shape(tmp_path):
    conversation = make_conversation(("user", "I'm vegetarian and I hate cilantro in recipes."))
    write_fixture(tmp_path, "c01", good_answer(one_operation()))
    live = ProviderExtractor(api_key="k", post=FakePost(text=groq_reply(good_answer(one_operation()))), cooldown_seconds=0)

    results = [
        live.extract(conversation, [], Config()),
        FixtureExtractor(tmp_path).extract(conversation, [], Config()),
        RuleBasedExtractor().extract(conversation, [], Config()),
    ]
    operation_names = [name for name, _, _, _ in extractor.OPERATION_FIELDS]
    for result in results:
        as_json = result.to_dict()
        assert list(as_json) == ["conversation_id", "started_at", "conversation_opt_out", "operations"]
        assert as_json["conversation_id"] == "c01"
        assert as_json["operations"]
        for operation in as_json["operations"]:
            assert list(operation) == operation_names


# ---- The Groq client (no real network is used here) ----

def test_missing_api_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(extractor.ConfigError):
        ProviderExtractor()


def test_a_good_call_returns_operations_and_token_counts():
    post = FakePost(text=groq_reply(good_answer(one_operation())))
    result = ProviderExtractor(api_key="k", post=post, cooldown_seconds=0).extract(
        make_conversation(("user", "I hate cilantro")), [], Config())
    assert result.status == "ok"
    assert result.operations[0].value == "Avoid cilantro"
    assert (result.input_tokens, result.output_tokens) == (700, 120)


def test_exactly_one_call_is_made_per_conversation():
    post = FakePost(text=groq_reply(good_answer()))
    ProviderExtractor(api_key="k", post=post, cooldown_seconds=0).extract(
        make_conversation(("user", "hello")), [], Config())
    assert len(post.calls) == 1


def test_the_request_asks_for_strict_json_from_the_right_model():
    post = FakePost(text=groq_reply(good_answer()))
    ProviderExtractor(api_key="secret-key", post=post, cooldown_seconds=0).extract(
        make_conversation(("user", "hello")), [], Config())
    call = post.calls[0]
    body = call["body"]
    assert call["url"] == providers.GROQ_URL
    assert call["headers"]["Authorization"] == "Bearer secret-key"
    assert call["timeout"] == providers.TIMEOUT_SECONDS
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["max_completion_tokens"] == providers.MAX_OUTPUT_TOKENS
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == extractor.response_schema()


def test_prompt_covers_multi_turn_corrections_named_goals_and_scoped_style():
    assert providers.PROMPT_VERSION == "v6"
    assert "Read every user turn in order" in providers.SYSTEM_PROMPT
    assert "compare its first new statement with existing_slots" in providers.SYSTEM_PROMPT
    assert "each later explicit change as an UPDATE" in providers.SYSTEM_PROMPT
    assert "same person's name consistently" in providers.SYSTEM_PROMPT
    assert "A style request for the current answer or task" in providers.SYSTEM_PROMPT
    assert "Use deadline.<name> with no .date suffix" in providers.SYSTEM_PROMPT


def test_assistant_text_is_context_only_and_never_numbered_as_evidence():
    conversation = make_conversation(
        ("user", "Give me a dinner idea."),
        ("assistant", "ASSISTANT-SAYS-CURRY"),
        ("user", "I'm vegetarian."),
    )
    sent = json.loads(providers.build_request(conversation, [], Config())["messages"][1]["content"])
    turns = sent["conversation"]
    assert [t.get("user_turn") for t in turns] == [1, None, 2]
    assistant = turns[1]
    assert assistant["context_only"] is True
    assert "user_turn" not in assistant


def test_only_slot_names_are_sent_for_existing_memories():
    summaries = [SlotSummary("profile.location", "topic-scoped", "location")]
    sent = json.loads(providers.build_request(
        make_conversation(("user", "hi")), summaries, Config())["messages"][1]["content"])
    assert sent["existing_slots"] == [
        {"slot": "profile.location", "scope": "topic-scoped", "topic": "location"}]


def test_the_conversation_id_is_not_sent():
    sent = providers.build_request(make_conversation(("user", "hi"), conversation_id="c-private-77"),
                                   [], Config())
    assert "c-private-77" not in json.dumps(sent)


def test_long_chats_are_trimmed():
    lines = [("user", "x" * 5000)] * (providers.MAX_TURNS + 10)
    sent = json.loads(providers.build_request(
        make_conversation(*lines), [], Config())["messages"][1]["content"])
    assert len(sent["conversation"]) == providers.MAX_TURNS
    assert len(sent["conversation"][0]["text"]) <= providers.MAX_TURN_CHARS
    assert sent["conversation"][-1]["user_turn"] == providers.MAX_TURNS + 10
    assert sent["earlier_turns_omitted"] is True
    long_turn = make_conversation(("user", "a" * 1000 + " last clause"))
    clipped = json.loads(providers.build_request(long_turn, [], Config())["messages"][1]["content"])
    assert clipped["conversation"][0]["text"].endswith("last clause")


@pytest.mark.parametrize("post, error", [
    (FakePost(error=TimeoutError()), "timeout"),
    (FakePost(error=ConnectionError()), "network"),
])
def test_a_failed_call_is_reported_and_not_retried(post, error):
    result = ProviderExtractor(api_key="k", post=post, cooldown_seconds=0,
                               sleep_fn=lambda _seconds: None).extract(
        make_conversation(("user", "hi")), [], Config())
    assert result.status == "failed"
    assert result.error == error
    assert result.operations == []
    assert len(post.calls) == 1


def test_rate_limit_retries_with_retry_after_plus_one_and_then_succeeds(capsys):
    answer = groq_reply(good_answer())
    class RetryPost:
        def __init__(self):
            self.calls = 0
        def __call__(self, *args):
            self.calls += 1
            return (429, "", "3") if self.calls == 1 else (200, answer, None)
    post = RetryPost()
    waits = []
    result = ProviderExtractor(api_key="k", post=post, cooldown_seconds=0,
                               sleep_fn=waits.append).extract(
        make_conversation(("user", "hi")), [], Config())
    assert result.status == "ok"
    assert post.calls == 2 and waits == [4.0]
    assert "HTTP 429" in capsys.readouterr().err


def test_retry_after_longer_than_one_minute_is_not_capped():
    assert ProviderExtractor._retry_delay("120", 0, lambda _low, _high: 0) == 121


def test_rate_limit_stops_after_eight_attempts():
    post = FakePost(status=429)
    result = ProviderExtractor(api_key="k", post=post, cooldown_seconds=0,
                               sleep_fn=lambda _seconds: None,
                               jitter_fn=lambda _low, _high: 0).extract(
        make_conversation(("user", "hi")), [], Config())
    assert result.status == "failed" and result.error == "http_429"
    assert len(post.calls) == 8


@pytest.mark.parametrize("text, error", [
    ("this is not json", "bad_response"),
    (json.dumps({"choices": []}), "bad_response"),
    (groq_reply("not json inside"), "bad_response"),
    (groq_reply({"operations": []}), "bad_schema"),
    (groq_reply(good_answer(one_operation(op="MAYBE"))), "bad_schema"),
])
def test_a_badly_shaped_answer_is_invalid_and_gives_no_operations(text, error):
    result = ProviderExtractor(api_key="k", post=FakePost(text=text), cooldown_seconds=0).extract(
        make_conversation(("user", "hi")), [], Config())
    assert result.status == "invalid"
    assert result.error == error
    assert result.operations == []


# ---- The recorded (fixture) extractor ----

def write_fixture(folder, name, response):
    (folder / f"{name}.json").write_text(json.dumps({
        "provenance": {
            "provider": "groq", "model": "openai/gpt-oss-20b",
            "prompt_version": PROMPT_VERSION, "captured_at": "2026-10-02T10:00:00Z",
            "case_id": name,
        },
        "response": response,
    }))


def test_fixture_replays_the_recorded_answer(tmp_path):
    write_fixture(tmp_path, "c01", good_answer(one_operation()))
    result = FixtureExtractor(tmp_path).extract(make_conversation(("user", "I hate cilantro")), [], Config())
    assert result.status == "ok"
    assert result.operations[0].slot == "preference.dietary_rule"


@pytest.mark.parametrize("bare, full", [
    ("dietary_rule", "preference.dietary_rule"),
    ("retirement_status", "profile.retirement_status"),
    ("health", "profile.health"),
])
def test_parse_response_qualifies_exact_bare_fixed_slots(bare, full):
    _, operations = extractor.parse_response(good_answer(one_operation(slot=bare)))
    assert operations[0].slot == full


def test_parse_response_does_not_fuzzy_match_slot_names():
    _, operations = extractor.parse_response(good_answer(one_operation(slot="dietary_rules")))
    assert operations[0].slot == "dietary_rules"


def test_fixture_from_an_older_prompt_requires_rerecording(tmp_path):
    write_fixture(tmp_path, "c01", good_answer(one_operation()))
    path = tmp_path / "c01.json"
    saved = json.loads(path.read_text())
    saved["provenance"]["prompt_version"] = "old-version"
    path.write_text(json.dumps(saved))
    result = FixtureExtractor(tmp_path).extract(
        make_conversation(("user", "I hate cilantro")), [], Config())
    assert (result.status, result.error) == ("failed", "stale_fixture_re_record_required")


def test_real_result_can_be_recorded_without_conversation_text(tmp_path):
    conversation = make_conversation(("user", "I hate cilantro"))
    result = extractor.result_from_response(conversation, good_answer(one_operation()))
    path = record_fixture(
        tmp_path, "c01", result, provider="groq", model="openai/gpt-oss-20b",
        prompt_version=PROMPT_VERSION, captured_at="2026-10-02T10:00:00Z")
    saved = json.loads(path.read_text())
    assert set(saved) == {"provenance", "response"}
    assert saved["provenance"]["case_id"] == "c01"
    assert "conversation" not in saved and "turns" not in saved
    replayed = FixtureExtractor(tmp_path).extract(conversation, [], Config())
    assert replayed.operations[0].slot == "preference.dietary_rule"


def test_fixture_requires_provenance_and_rejects_transcript_fields(tmp_path):
    payload = {"provenance": {}, "response": good_answer()}
    (tmp_path / "c01.json").write_text(json.dumps(payload))
    result = FixtureExtractor(tmp_path).extract(make_conversation(("user", "hi")), [], Config())
    assert (result.status, result.error) == ("invalid", "bad_fixture")


def test_fixture_proposals_go_through_the_shared_hard_rule_validator(tmp_path):
    unsafe = one_operation(
        evidence_clause="My API key is sk-abcdefghijklmnop", value="Store my key")
    write_fixture(tmp_path, "c01", good_answer(unsafe))
    conversation = make_conversation(("user", "My API key is sk-abcdefghijklmnop"))
    result = FixtureExtractor(tmp_path).extract(conversation, [], Config())
    assert result.status == "ok"
    assert len(result.operations) == 1
    assert check_operation(result.operations[0], conversation, Config()) == "credential"


def test_record_fixture_refuses_failed_results(tmp_path):
    result = ExtractorResult("c01", "2026-10-02T09:14:00+05:30", status="failed")
    with pytest.raises(ValueError):
        record_fixture(tmp_path, "c01", result, provider="groq", model="m",
                       prompt_version=PROMPT_VERSION, captured_at="2026-10-02T10:00:00Z")


def test_fixture_missing_file_is_a_failure(tmp_path):
    result = FixtureExtractor(tmp_path).extract(make_conversation(("user", "x")), [], Config())
    assert (result.status, result.error) == ("failed", "no_fixture")


def test_fixture_refuses_ids_that_look_like_paths(tmp_path):
    (tmp_path / "secret.json").write_text("{}")
    conversation = make_conversation(("user", "x"), conversation_id="../secret")
    result = FixtureExtractor(tmp_path / "sub").extract(conversation, [], Config())
    assert (result.status, result.error) == ("failed", "no_fixture")


@pytest.mark.parametrize("content", ["not json", "[]", '{"response": 5}', '{"no": "response"}'])
def test_fixture_with_a_broken_file_is_invalid(tmp_path, content):
    (tmp_path / "c01.json").write_text(content)
    result = FixtureExtractor(tmp_path).extract(make_conversation(("user", "x")), [], Config())
    assert result.status == "invalid"


def test_fixture_with_the_wrong_shape_is_invalid(tmp_path):
    write_fixture(tmp_path, "c01", {"operations": []})
    result = FixtureExtractor(tmp_path).extract(make_conversation(("user", "x")), [], Config())
    assert (result.status, result.error) == ("invalid", "bad_schema")


# ---- The rule-based extractor ----

def run_rules(*user_texts, existing=()):
    conversation = make_conversation(*[("user", text) for text in user_texts])
    return RuleBasedExtractor().extract(conversation, list(existing), Config())


def test_rules_find_a_diet_and_a_dislike():
    result = run_rules("I'm vegetarian. Also I hate cilantro, so skip it in recipes.")
    values = [op.value for op in result.operations]
    assert values == ["Vegetarian", "Avoid cilantro"]
    assert all(op.slot == "preference.dietary_rule" and op.topic == "food" for op in result.operations)


def test_rules_find_a_distance_unit():
    result = run_rules("Please keep everything in miles.")
    assert [(op.slot, op.value, op.scope) for op in result.operations] == [
        ("preference.distance_unit", "Use miles for distances", "global")]


def test_rules_find_a_location_and_use_update_when_one_exists():
    first = run_rules("I live in Seattle.")
    assert (first.operations[0].op, first.operations[0].value) == ("ADD", "Lives in Seattle")
    existing = [SlotSummary("profile.location", "topic-scoped", "location")]
    second = run_rules("I live in Seattle. Actually, I moved to Portland yesterday.", existing=existing)
    assert [(op.op, op.value) for op in second.operations] == [
        ("UPDATE", "Lives in Seattle"), ("UPDATE", "Lives in Portland")]


def test_rules_find_language_length_and_retirement():
    result = run_rules("From now on, please reply in Spanish.", "I prefer short answers.", "I'm retired.")
    assert [op.slot for op in result.operations] == [
        "preference.language", "preference.length", "profile.retirement_status"]
    assert [op.evidence_turn for op in result.operations] == [1, 2, 3]


def test_rules_evidence_is_always_an_exact_piece_of_the_user_turn():
    text = "Hello there.  I\u2019m vegan,   mostly. I live in Pune!"
    result = run_rules(text)
    assert result.operations
    for op in result.operations:
        assert op.evidence_clause in text


@pytest.mark.parametrize("text", [
    "Should I move to Denver? I live in Seattle?",
    "Maybe I'll move to Denver someday.",
    'She said "I live in Paris".',
    "My friend lives in Rome.",
    "I'm tired today.",
    "Keep this reply short.",
])
def test_rules_stay_quiet_when_unsure(text):
    assert run_rules(text).operations == []


def test_a_hedge_alone_does_not_cancel_a_clear_assertion():
    result = run_rules("I think I live in Pune.")
    assert [(op.slot, op.value) for op in result.operations] == [
        ("profile.location", "Lives in Pune")]


def test_rules_ignore_assistant_turns():
    conversation = make_conversation(("assistant", "I live in Paris and I'm vegan."), ("user", "ok"))
    assert RuleBasedExtractor().extract(conversation, [], Config()).operations == []


def test_rules_notice_a_whole_chat_opt_out():
    result = run_rules("Please don't save this chat. I live in Pune.")
    assert result.conversation_opt_out is True
    assert result.operations == []


def test_rules_forget_only_when_exactly_one_stored_slot_matches():
    existing = [SlotSummary("profile.location", "topic-scoped", "location"),
                SlotSummary("preference.distance_unit", "global", None)]
    one = run_rules("Please forget my location.", existing=existing)
    assert [(op.op, op.slot) for op in one.operations] == [("DELETE", "profile.location")]
    two = run_rules("Forget my favourite colour.", existing=existing)
    assert two.operations == []
    none = run_rules("Forget my location.", existing=[])
    assert none.operations == []

