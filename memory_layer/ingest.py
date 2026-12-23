"""Reading finished conversations and saving what the rules allow.

For each conversation (SPEC.md section 7, "ingest"):

  1. If the user asked us not to save this chat, stop. Write nothing at all,
     not even the conversation ID.
  2. If we already processed this conversation, skip it.
  3. Ask the extractor what it would remember.
  4. If the extractor failed, stop. Nothing is written, so the conversation
     can be tried again later.
  5. In ONE transaction: check every proposed change with the validator,
     apply the ones that pass, remove expired memories, and write the
     conversation ID to the ledger. If anything breaks, none of it is saved.

Conversations are handled oldest first, by started_at.
"""

import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from . import db
from .models import Config, Conversation, Turn
from .policy import (
    asks_whole_chat_opt_out,
    check_operation,
    is_multi_valued,
    someone_else_on_account,
)

# What can happen to one conversation.
PROCESSED = "processed"
SKIPPED = "skipped"                  # already in the ledger
SKIPPED_OPT_OUT = "skipped_opt_out"  # "don't save this chat"
FAILED = "failed"                    # extractor failed; try again later

# What can happen to one proposed change, when it is not rejected.
APPLIED_WORDS = ("added", "updated", "deleted", "noop")


@dataclass
class Outcome:
    """What happened to one conversation. Counts only, never memory text."""
    conversation_id: str
    status: str = PROCESSED
    error: str | None = None
    counts: Counter = field(default_factory=Counter)    # added, updated, deleted, noop
    rejected: Counter = field(default_factory=Counter)  # reason word -> how many
    applied: list[str] = field(default_factory=list)   # action:slot, never values


# ---------------------------------------------------------------------------
# Reading the input file
# ---------------------------------------------------------------------------

def to_utc(timestamp):
    """Turn an ISO time like 2026-10-02T09:14:00+05:30 into UTC, for sorting."""
    moment = datetime.fromisoformat(timestamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def load_conversations(path):
    """Read a .jsonl file. Returns a list of (user_id, Conversation), oldest first.

    Raises ValueError on a bad line. The message gives the line number only,
    never the line's text.
    """
    items = []
    with open(path, encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                conversation = Conversation(
                    conversation_id=str(record["conversation_id"]),
                    started_at=str(record["started_at"]),
                    turns=[Turn(m["role"], m["content"]) for m in record["messages"]],
                )
                user_id = str(record["user_id"])
                to_utc(conversation.started_at)  # check the time can be read
            except (ValueError, KeyError, TypeError) as error:
                raise ValueError(f"line {line_number} of the input is not valid") from error
            items.append((user_id, conversation))
    return sort_oldest_first(items)


def sort_oldest_first(items):
    """Sort by started_at (in UTC), then by conversation ID if two times match."""
    return sorted(items, key=lambda item: (to_utc(item[1].started_at), item[1].conversation_id))


def today():
    return datetime.now(timezone.utc).date().isoformat()


# ---------------------------------------------------------------------------
# Ingesting
# ---------------------------------------------------------------------------

def ingest_file(conn, path, extractor, config=None, as_of=None, only_user=None):
    items = load_conversations(path)
    if only_user:
        items = [item for item in items if item[0] == only_user]
    return ingest_batch(conn, items, extractor, config, as_of)


def ingest_batch(conn, items, extractor, config=None, as_of=None):
    """Ingest many (user_id, Conversation) pairs, oldest first.

    One failed conversation does not stop the others.
    """
    return [ingest_conversation(conn, user_id, conversation, extractor, config, as_of)
            for user_id, conversation in sort_oldest_first(items)]


def ingest_conversation(conn, user_id, conversation, extractor, config=None, as_of=None,
                        forgotten_in_chat=None):
    """Ingest one finished conversation.

    forgotten_in_chat: slots/categories the user already forgot in THIS chat
    through `prepare_turn` (ConversationState.forgotten). They start out
    blocked, so a statement made earlier in the same chat cannot bring them
    back when the chat is ingested. Nothing about this is stored.
    """
    config = config or Config()
    as_of = as_of or today()
    conversation_id = conversation.conversation_id
    outcome = Outcome(conversation_id)
    user_turns = conversation.user_turns()

    # Step 1. "Don't save this chat": no writes at all, not even the ledger.
    # This check is plain code, so a replay of this chat always stops here too.
    if any(asks_whole_chat_opt_out(text) for text in user_turns):
        outcome.status = SKIPPED_OPT_OUT
        return outcome

    # Step 2. Already done.
    if db.is_processed(conn, conversation_id):
        outcome.status = SKIPPED
        return outcome

    # Step 3. Ask the extractor. It only sees slot names, never stored values.
    result = extractor.extract(conversation, db.slot_summaries(conn, user_id), config)

    # Step 4. A failed or badly shaped answer: write nothing, try again later.
    if result.status != "ok":
        outcome.status = FAILED
        outcome.error = result.error or result.status
        return outcome
    if result.conversation_opt_out:
        outcome.status = SKIPPED_OPT_OUT
        return outcome

    # Step 5. Check and apply everything in one transaction.
    different_person = someone_else_on_account(user_turns)
    adult_slots = db.adult_slots(conn, user_id)

    purged = 0
    with db.transaction(conn):
        # Check the ledger again inside the transaction, in case another run
        # finished this conversation while we were waiting for the extractor.
        if db.is_processed(conn, conversation_id):
            outcome.status = SKIPPED
            return outcome

        # Slots the user asked us to forget in THIS chat. Later turns of the
        # same chat cannot add them back. This set is thrown away at the end.
        forgotten = set(forgotten_in_chat or ())

        for op in in_source_order(result.operations):
            if different_person and op.op != "NOOP":
                reason = "different_person"
            else:
                reason = check_operation(op, conversation, config, adult_slots)

            if reason is None:
                op = widen_delete(op)
                word = apply_operation(conn, user_id, conversation, op, forgotten)
            else:
                word = reason

            if word in APPLIED_WORDS:
                outcome.counts[word] += 1
                if word in ("added", "updated", "deleted"):
                    slot = op.slot or (f"sensitive.{op.sensitive_category}"
                                       if op.sensitive_category else "-")
                    outcome.applied.append(f"{word.upper()}:{slot}")
            else:
                outcome.rejected[word] += 1

        purged = db.purge_expired(conn, as_of)
        db.mark_processed(conn, conversation_id)

    # A committed replacement/delete or expiry purge can leave old page
    # contents in the WAL. Checkpoint only after the write transaction ends.
    if purged or outcome.counts["deleted"] or outcome.counts["updated"]:
        db.scrub(conn)

    return outcome


def widen_delete(op):
    """"Forget all my health information" must clear the category, not one slot."""
    if op.op == "DELETE":
        wanted = re.search(r"\b(?:all|everything)(?: (?:of|about))?(?: (?:my|the))? (health|money|religion)\b",
                           (op.evidence_clause or "").lower())
        if wanted:
            return replace(op, slot=None, sensitive_category=wanted.group(1))
    return op


def in_source_order(operations):
    """Apply changes in the order the user said them, so the last statement wins.

    sorted() keeps the original order for changes from the same turn.
    """
    return sorted(operations, key=lambda op: op.evidence_turn or 0)


# ---------------------------------------------------------------------------
# Applying one checked change
# ---------------------------------------------------------------------------

def apply_operation(conn, user_id, conversation, op, forgotten):
    """Apply one change that already passed the validator.

    Returns "added", "updated", "deleted" or "noop", or a reason word if the
    change cannot be applied after all ("stale", "blocked_by_forget").
    """
    if op.op == "NOOP":
        return "noop"
    # "Normal is fine" resets to the default: drop the old preference, store nothing.
    if (op.op in ("ADD", "UPDATE") and op.slot == "preference.explanation_level"
            and str(op.value).strip().lower() in ("normal", "default")):
        return delete_operation(conn, user_id, replace(op, op="DELETE"), set())
    if op.op == "DELETE":
        return delete_operation(conn, user_id, op, forgotten)

    # ADD and UPDATE are handled the same way: put this value in the slot.
    if op.slot in forgotten or op.sensitive_category in forgotten:
        return "blocked_by_forget"

    many = is_multi_valued(op.slot)
    value_key = normalize(op.value) if many else ""
    existing = db.find_memory(conn, user_id, op.slot, value_key, op.scope, op.topic)

    if existing and many:
        return "noop"  # this exact value is already in the list

    if existing:
        # A conversation that happened BEFORE the stored value cannot replace it.
        # This matters when an old conversation arrives late.
        if to_utc(existing["source_started_at"]) > to_utc(conversation.started_at):
            return "stale"
        # Replace: the old value is deleted, not archived.
        db.delete_memory(conn, existing["memory_id"])

    db.insert_memory(conn, new_row(user_id, conversation, op, value_key))
    return "updated" if existing else "added"


def delete_operation(conn, user_id, op, forgotten):
    if op.slot:
        if is_multi_valued(op.slot) and op.value:
            count = db.delete_slot(conn, user_id, op.slot, normalize(op.value), op.scope, op.topic)
        else:
            count = db.delete_slot(conn, user_id, op.slot, scope=op.scope, topic=op.topic)
        forgotten.add(op.slot)
    else:
        # "Forget all my health information"
        count = db.delete_category(conn, user_id, op.sensitive_category)
        forgotten.add(op.sensitive_category)
    return "deleted" if count else "noop"


def normalize(value):
    """Lowercase and single spaces, so "Avoid  Cilantro" matches "avoid cilantro"."""
    return " ".join(value.lower().split())


def new_row(user_id, conversation, op, value_key):
    now = db.now_utc()
    sensitive = op.sensitive_category is not None
    return {
        "memory_id": str(uuid.uuid4()),
        "user_id": user_id,
        "slot": op.slot,
        "value": op.value.strip(),
        "value_key": value_key,
        "memory_type": op.memory_type,
        "subject_kind": op.subject_kind,
        "scope": op.scope,
        "topic": op.topic,
        "sensitive_category": op.sensitive_category,
        "sensitive": 1 if sensitive else 0,
        "consent": "explicit" if sensitive else "none",
        "durability": op.durability,
        "expires_at": op.expires_at,
        "source_conversation_id": conversation.conversation_id,
        "source_started_at": conversation.started_at,
        "created_at": now,
        "updated_at": now,
    }


# ---------------------------------------------------------------------------
# A short report
# ---------------------------------------------------------------------------

def summarize(outcomes):
    """Totals for printing. Counts and conversation IDs only, never memory text."""
    statuses = Counter(outcome.status for outcome in outcomes)
    counts = Counter()
    rejected = Counter()
    for outcome in outcomes:
        counts.update(outcome.counts)
        rejected.update(outcome.rejected)
    return {
        "processed": statuses[PROCESSED],
        "skipped": statuses[SKIPPED],
        "skipped_opt_out": statuses[SKIPPED_OPT_OUT],
        "failed": [outcome.conversation_id for outcome in outcomes if outcome.status == FAILED],
        "added": counts["added"],
        "updated": counts["updated"],
        "deleted": counts["deleted"],
        "noop": counts["noop"],
        "rejected": dict(sorted(rejected.items())),
    }
