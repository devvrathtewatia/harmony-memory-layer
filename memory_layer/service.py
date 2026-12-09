"""The user controls and the chat turn, as plain functions.

The CLI calls these, and so would any UI. None of them make a network call or
use an AI model (SPEC.md section 2).

  list_memories        show everything stored for one user
  delete_memory        delete one memory by ID
  delete_all_memories  delete all of one user's memories
  forget               "forget my running unit"
  prepare_turn         for one chat message: handle forget/opt-out, then pick the
                       memories to give the assistant

Every function needs a user_id from the caller and only ever touches that
user's rows.
"""

from dataclasses import dataclass, field

from . import db
from .forget import CLARIFY, DELETED, ForgetResult, handle_forget
from .policy import asks_whole_chat_opt_out
from .recall import DEFAULT_TOKEN_BUDGET, RecallResult, estimate_tokens, recall, today


def _require_user(user_id):
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("a user ID is required")
    return user_id.strip()


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

# What `list` shows. Every stored field except the user ID (the caller already
# knows it) and value_key (just a lowercase copy of the value used for matching).
LIST_FIELDS = (
    "memory_id", "value", "slot", "memory_type", "subject_kind", "scope", "topic",
    "sensitive", "sensitive_category", "consent", "durability", "expires_at",
    "source_conversation_id", "source_started_at", "created_at", "updated_at",
)


def list_memories(conn, user_id, as_of=None):
    """Every active memory of this user, ordered by type, slot, then creation time.

    Expired memories are deleted first, so they are never shown (and are gone,
    not just hidden). Ledger IDs and rejected candidates are never included.
    """
    user_id = _require_user(user_id)
    as_of = as_of or today()
    with db.transaction(conn):
        purged = db.purge_expired(conn, as_of)
        rows = db.list_memories(conn, user_id)
    if purged:
        db.scrub(conn)
    return [{name: row[name] for name in LIST_FIELDS} | {"sensitive": bool(row["sensitive"])}
            for row in rows]


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def delete_memory(conn, user_id, memory_id):
    """Delete one memory. Returns 1 if it was deleted, 0 if this user has no such ID."""
    user_id = _require_user(user_id)
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("a memory ID is required")
    with db.transaction(conn):
        count = db.delete_memory_for_user(conn, user_id, memory_id.strip())
    if count:
        db.scrub(conn)
    return count


def delete_all_memories(conn, user_id):
    """Delete every memory of this user. Returns how many rows were deleted."""
    user_id = _require_user(user_id)
    with db.transaction(conn):
        count = db.delete_all(conn, user_id)
    if count:
        db.scrub(conn)
    return count


# ---------------------------------------------------------------------------
# One conversation's temporary state (kept in memory only)
# ---------------------------------------------------------------------------

@dataclass
class ConversationState:
    """What we remember about a conversation while it is open. Never saved.

    opted_out: the user said "don't save this chat". Later turns must not be extracted.
    forgotten: slots/categories forgotten in this chat. Pass this to
               ingest_conversation(forgotten_in_chat=...) so the same chat
               cannot add them back when it is ingested.
    """
    opted_out: bool = False
    forgotten: set = field(default_factory=set)


_OPEN_CONVERSATIONS = {}


def conversation_state(conversation_id):
    """The state of an open conversation. Without an ID you get a throwaway one."""
    if not conversation_id:
        return ConversationState()
    return _OPEN_CONVERSATIONS.setdefault(conversation_id, ConversationState())


def end_conversation(conversation_id):
    """Close a conversation. Its state is thrown away. Returns the final state, if any."""
    return _OPEN_CONVERSATIONS.pop(conversation_id, None)


# ---------------------------------------------------------------------------
# forget
# ---------------------------------------------------------------------------

def forget(conn, user_id, text, conversation_id=None, prior_turn_refs=(), as_of=None):
    """The `memory forget` command: the whole text is what to forget.

    Always returns a ForgetResult. Asking which memory is meant is a normal
    outcome (status "clarify"), not an error.
    """
    user_id = _require_user(user_id)
    result = handle_forget(conn, user_id, text, prior_turn_refs, as_of, assume_request=True)
    if result is None:
        raise ValueError("there is nothing to forget in that text")
    if result.status == DELETED:
        conversation_state(conversation_id).forgotten |= result.blocked
    return result


# ---------------------------------------------------------------------------
# One chat turn
# ---------------------------------------------------------------------------

@dataclass
class TurnResult:
    """What the chat layer gets back for one user message."""
    context: str = ""                                # memory text to put in the prompt
    memory_ids: list = field(default_factory=list)   # for our own tracing only
    topics: list = field(default_factory=list)
    tokens: int = 0
    forget: ForgetResult | None = None               # set if the message asked to forget
    opt_out: bool = False                            # this conversation must not be saved

    @property
    def message(self):
        """Text to show the user about a forget request, or None."""
        return self.forget.message if self.forget else None

    @property
    def needs_clarification(self):
        return bool(self.forget and self.forget.status == CLARIFY)


def _without(result, excluded):
    """Take some memories out of a RecallResult. Recall's context has one line per ID."""
    if not excluded or not excluded & set(result.memory_ids):
        return result
    lines = result.context.split("\n") if result.context else []
    if len(lines) != len(result.memory_ids):
        # Cannot match lines to IDs safely. Giving less is better than giving a
        # memory the user just asked us to forget.
        return RecallResult(topics=result.topics)
    kept = [(line, memory_id) for line, memory_id in zip(lines, result.memory_ids)
            if memory_id not in excluded]
    return RecallResult(
        context="\n".join(line for line, _ in kept),
        memory_ids=[memory_id for _, memory_id in kept],
        topics=result.topics,
        tokens=sum(estimate_tokens(line) for line, _ in kept),
    )


def prepare_turn(conn, user_id, message, conversation_id=None, prior_turn_refs=(),
                 as_of=None, token_budget=DEFAULT_TOKEN_BUDGET, state=None):
    """Get one chat message ready for the assistant (SPEC.md section 7, "chat turn").

      1. Forget and opt-out phrases are checked first, with plain patterns.
         A forget that is clear is carried out now. An unclear one deletes
         nothing and comes back as a question to ask the user.
      2. Then the memories that help with this message are picked
         (recall.py: one SQLite query, no network, no AI).

    prior_turn_refs: IDs of memories used or shown in the previous turn. They
    are what "forget that" refers to.

    It never answers the user's message. The caller shows result.message (if
    any) and puts result.context in the prompt.
    """
    user_id = _require_user(user_id)
    as_of = as_of or today()
    state = state or conversation_state(conversation_id)

    if asks_whole_chat_opt_out(message):
        state.opted_out = True

    forget_result = handle_forget(conn, user_id, message, prior_turn_refs, as_of)
    if forget_result and forget_result.status == DELETED:
        state.forgotten |= forget_result.blocked

    recalled = recall(conn, user_id, message, as_of=as_of, token_budget=token_budget)

    # The user just asked us to forget something we were not sure about. Do not
    # use the memories that might be it while that is open.
    if forget_result and forget_result.status == CLARIFY:
        recalled = _without(recalled, {item.memory_id for item in forget_result.candidates})

    return TurnResult(
        context=recalled.context,
        memory_ids=recalled.memory_ids,
        topics=recalled.topics,
        tokens=recalled.tokens,
        forget=forget_result,
        opt_out=state.opted_out,
    )