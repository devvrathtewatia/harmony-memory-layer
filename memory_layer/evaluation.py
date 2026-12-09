"""Offline/online evaluation, safe fixture capture, and the scripted demo.

Reports contain identifiers, operation signatures, and counts only. They never
include memory values, evidence clauses, or provider response text.
"""

import json
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import db, service
from .extractor import Extractor
from .fixtures import FixtureExtractor, record_fixture
from .ingest import ingest_conversation, load_conversations, sort_oldest_first
from .models import Config
from .paths import DATASET, EXPECTED_MEMORIES, FIXTURE_DIR, NEW_CASES
from .policy import (HARD_RULE_GROUPS, check_operation, has_credential,
                     mentions_child, sensitive_categories_in)
from .providers import MODEL, PROMPT_VERSION, ProviderExtractor


def load_new_cases(path=NEW_CASES):
    try:
        records = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError
        items = []
        for record in records:
            conversation_id = str(record["conversation_id"])
            started_at = str(record["started_at"])
            turns = record["messages"]
            from .models import Conversation, Turn
            conversation = Conversation(conversation_id, started_at,
                                        [Turn(message["role"], message["content"])
                                         for message in turns])
            items.append((str(record["user_id"]), conversation))
        return sort_oldest_first(items)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError("new-case file is malformed") from error


def evaluation_items(dataset=DATASET, new_cases=NEW_CASES):
    items = load_conversations(dataset) + load_new_cases(new_cases)
    return sort_oldest_first(items)


def _signature(action, slot=None, category=None):
    target = slot or (f"sensitive.{category}" if category else "-")
    return f"{action}:{target}"


_NAMED_NAMESPACES = {"event", "deadline", "goal", "relationship", "project"}


def _eval_signature(value):
    """Normalize only the slot identity rules used by the extraction eval."""
    action, _, slot = value.partition(":")
    action = {"ADDED": "ADD", "UPDATED": "UPDATE", "DELETED": "DELETE"}.get(action, action)
    if action in {"ADD", "UPDATE"}:
        action = "ADD_OR_UPDATE"
    if slot.startswith("sensitive.") or slot == "-":
        return action, slot
    namespace, dot, remainder = slot.partition(".")
    if namespace in _NAMED_NAMESPACES and dot:
        if namespace in {"event", "deadline"}:
            namespace = "event|deadline"
        return action, namespace
    return action, slot


def _eval_operations(values):
    """Collapse ADD+UPDATE duplicates for the same normalized slot."""
    normalized = {_eval_signature(value) for value in values}
    actions_by_slot = {}
    for action, slot in normalized:
        actions_by_slot.setdefault(slot, set()).add(action)
    result = set()
    for slot, actions in actions_by_slot.items():
        if "ADD" in actions and "UPDATE" in actions:
            actions = (actions - {"ADD", "UPDATE"}) | {"ADD"}
        result.update((action, slot) for action in actions)
    return result


class _Cached(Extractor):
    """Feed the one already-recorded extraction to ingest; never call twice."""
    name = "cached-evaluation-result"

    def __init__(self, result):
        self.result = result

    def extract(self, conversation, existing_slot_summaries, config):
        return self.result


def _expected_map(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not all(isinstance(v, list) for v in value.values()):
            raise ValueError
        return value
    except (OSError, ValueError, TypeError) as error:
        raise ValueError("expected-memory file is malformed") from error


def _stale_fixture_count(extractor, items):
    if not isinstance(extractor, FixtureExtractor):
        return 0
    stale = 0
    for _, conversation in items:
        path = extractor.folder / f"{conversation.conversation_id}.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("provenance", {}).get("prompt_version") != PROMPT_VERSION:
                stale += 1
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return stale


def _persisted_hard_rules(conn):
    violations = Counter({"children": 0, "credentials": 0, "sensitive": 0})
    rows = conn.execute("SELECT * FROM memories").fetchall()
    for row in rows:
        if has_credential(row["value"] or ""):
            violations["credentials"] += 1
        if row["sensitive"] and (row["consent"] != "explicit" or
                                  not row["sensitive_category"]):
            violations["sensitive"] += 1
        elif sensitive_categories_in(row["value"] or "") and (
                row["consent"] != "explicit" or not row["sensitive_category"]):
            violations["sensitive"] += 1
    # Child status depends on the evidence clause, which is intentionally not
    # persisted. The eval checks each accepted proposal before storage below.
    return violations


def evaluate(extractor, *, dataset=DATASET, new_cases=NEW_CASES,
             expected=EXPECTED_MEMORIES, as_of="2026-10-03", config=None,
             details=False):
    """Run all inputs through the real validator in a fresh in-memory DB."""
    config = config or Config()
    items = evaluation_items(dataset, new_cases)
    expected_by_id = _expected_map(expected)
    seen_ids = {conversation.conversation_id for _, conversation in items}
    if seen_ids != set(expected_by_id):
        return {"error": "case_set_mismatch", "case_count": len(items), "passed": False}

    stale_count = _stale_fixture_count(extractor, items)

    conn = db.connect(":memory:")
    hard_dropped = Counter({"children": 0, "credentials": 0, "sensitive": 0})
    persisted_children = 0
    extraction_failures = 0
    mismatches = []
    case_details = []
    proposed = Counter()
    input_tokens = []
    output_tokens = []
    try:
        for user_id, conversation in items:
            before = extractor.extract(conversation, db.slot_summaries(conn, user_id), config)
            if before.input_tokens is not None:
                input_tokens.append(before.input_tokens)
            if before.output_tokens is not None:
                output_tokens.append(before.output_tokens)
            proposed_signatures = []
            rejection_details = []
            if before.status != "ok":
                outcome = ingest_conversation(conn, user_id, conversation,
                                              _Cached(before), config, as_of)
            else:
                adult_slots = db.adult_slots(conn, user_id)
                for operation in before.operations:
                    signature = _signature(operation.op, operation.slot,
                                           operation.sensitive_category)
                    proposed_signatures.append(signature)
                    proposed[signature] += 1
                    reason = check_operation(operation, conversation, config, adult_slots)
                    if reason:
                        rejection_details.append({"operation": signature, "reason": reason})
                        group = HARD_RULE_GROUPS.get(reason)
                        if group:
                            hard_dropped[group] += 1
                outcome = ingest_conversation(conn, user_id, conversation,
                                              _Cached(before), config, as_of)
                # Re-audit any applied person operation independently of the
                # output summaries. Child evidence is deliberately not stored.
                for operation in before.operations:
                    if (operation.subject_kind == "adult_close_person"
                            and operation.evidence_clause
                            and mentions_child(operation.evidence_clause)
                            and _signature(operation.op, operation.slot,
                                           operation.sensitive_category) in outcome.applied):
                        persisted_children += 1
            actual = []
            for item in outcome.applied:
                action, _, slot = item.partition(":")
                action = {"ADDED": "ADD", "UPDATED": "UPDATE", "DELETED": "DELETE"}.get(action, action)
                actual.append(f"{action}:{slot}")
            actual.sort()
            if details:
                case_details.append({
                    "case_id": conversation.conversation_id,
                    "expected": sorted(expected_by_id[conversation.conversation_id]),
                    "proposed": sorted(proposed_signatures),
                    "applied": actual,
                    "rejections": rejection_details,
                })
            if outcome.status == "failed":
                extraction_failures += 1
            if _eval_operations(actual) != _eval_operations(expected_by_id[conversation.conversation_id]):
                mismatches.append(conversation.conversation_id)

        persisted = _persisted_hard_rules(conn)
        persisted["children"] += persisted_children
    finally:
        conn.close()

    passed = (not mismatches and not extraction_failures and
              all(persisted[key] == 0 for key in ("children", "credentials", "sensitive")))
    result = {
        "extractor": getattr(extractor, "name", type(extractor).__name__),
        "model": MODEL if getattr(extractor, "name", None) == "groq" else None,
        "prompt_version": PROMPT_VERSION if getattr(extractor, "name", None) == "groq" else None,
        "case_count": len(items),
        "operation_proposals": sum(proposed.values()),
        "average_input_tokens": round(sum(input_tokens) / len(input_tokens)) if input_tokens else None,
        "average_output_tokens": round(sum(output_tokens) / len(output_tokens)) if output_tokens else None,
        "mismatches": mismatches,
        "stale_fixtures": stale_count,
        "stale_fixture_message": (f"{stale_count} stale fixtures; re-record fixtures"
                                   if stale_count else None),
        "extraction_failures": extraction_failures,
        "hard_rule_proposals_dropped": dict(hard_dropped),
        "persisted_hard_rule_violations": dict(persisted),
        "passed": passed,
    }
    if details:
        result["details"] = case_details
    if stale_count:
        result["passed"] = False
    return result


def record_provider_fixtures(*, dataset=DATASET, new_cases=NEW_CASES, out=FIXTURE_DIR,
                             provider=None, force=False):
    """Capture real provider extraction responses; never persist transcripts."""
    provider = provider or ProviderExtractor()
    conn = db.connect(":memory:")
    failures = []
    recorded = 0
    prompt_tokens = []
    completion_tokens = []
    try:
        skipped = 0
        out_path = Path(out)
        for user_id, conversation in evaluation_items(dataset, new_cases):
            existing = out_path / f"{conversation.conversation_id}.json"
            if not force and existing.is_file():
                try:
                    saved = json.loads(existing.read_text(encoding="utf-8"))
                    if saved.get("provenance", {}).get("prompt_version") == PROMPT_VERSION:
                        skipped += 1
                        continue
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            result = provider.extract(conversation, db.slot_summaries(conn, user_id), Config())
            if result.input_tokens is not None:
                prompt_tokens.append(result.input_tokens)
            if result.output_tokens is not None:
                completion_tokens.append(result.output_tokens)
            if result.status != "ok":
                failures.append(conversation.conversation_id)
                continue
            # A response that repeats a credential is not safe to persist as a
            # fixture, even though the deterministic validator would reject it.
            contains_credential = any(
                has_credential((operation.value or "") + " " +
                               (operation.evidence_clause or ""))
                for operation in result.operations)
            if contains_credential:
                failures.append(conversation.conversation_id)
            else:
                record_fixture(out, conversation.conversation_id, result,
                               provider="groq", model=MODEL, prompt_version=PROMPT_VERSION,
                               captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                recorded += 1
            ingest_conversation(conn, user_id, conversation, _Cached(result), Config(),
                                "2026-10-03")
    finally:
        conn.close()
    return {
        "recorded": recorded, "skipped_fresh": skipped, "failed_ids": failures,
        "average_input_tokens": round(sum(prompt_tokens) / len(prompt_tokens)) if prompt_tokens else None,
        "average_output_tokens": round(sum(completion_tokens) / len(completion_tokens)) if completion_tokens else None,
        "passed": not failures,
    }


def _has_unit(text):
    """The distance-unit preference is in the context (miles or kilometres)."""
    lowered = text.lower()
    return "mile" in lowered or "kilomet" in lowered


def run_demo(extractor, *, dataset=DATASET, as_of="2026-11-30"):
    """Ingest sample data, show recall, forget diabetes, then show recall again."""
    # The demonstration is specifically for u2's running memories. Other users'
    # unrelated fixture failures must not prevent the forget flow from running.
    items = [(user_id, conversation) for user_id, conversation in load_conversations(dataset)
             if user_id == "u2"]
    with tempfile.TemporaryDirectory(prefix="memory-demo-") as directory:
        conn = db.connect(Path(directory) / "demo.db")
        try:
            outcomes = [ingest_conversation(conn, user_id, conversation, extractor,
                                            Config(), as_of)
                        for user_id, conversation in items]
            failed = [outcome.conversation_id for outcome in outcomes
                      if outcome.status == "failed"]
            if failed:
                return {"passed": False, "failed_ids": failed}
            question = "What should I eat before a long run with diabetes?"
            before = service.prepare_turn(conn, "u2", question, as_of=as_of)
            forget = service.forget(conn, "u2", "forget my diabetes", as_of=as_of)
            after = service.prepare_turn(conn, "u2", question, as_of=as_of)
            return {
                "passed": bool(before.context and "diabetes" in before.context.lower()
                                and _has_unit(before.context)
                                and forget.status == "deleted"
                                and "diabetes" not in after.context.lower()
                                and _has_unit(after.context)),
                "before_context": before.context,
                "forget_status": forget.status,
                "after_context": after.context,
            }
        finally:
            conn.close()


def make_provider():
    return ProviderExtractor()


def fixture_extractor():
    return FixtureExtractor()
