"""The kinds of values a memory can hold, and the memory record itself.

The words here match SPEC.md section 3. The database checks the same words.
"""

from dataclasses import asdict, dataclass, field
from enum import StrEnum


class MemoryType(StrEnum):
    PREFERENCE = "preference"
    PROFILE = "profile"
    RELATIONSHIP = "relationship"
    PROJECT = "project"
    GOAL = "goal"
    EVENT = "event"
    DEADLINE = "deadline"


class SubjectKind(StrEnum):
    OWNER = "owner"
    ADULT_CLOSE_PERSON = "adult_close_person"
    TASK_CONTACT = "task_contact"
    PROJECT_ENTITY = "project_entity"


class Scope(StrEnum):
    # "one-off" is never saved, so it is not listed here.
    GLOBAL = "global"
    TOPIC = "topic-scoped"
    PROJECT = "project-scoped"


class Durability(StrEnum):
    # "transient" is never saved, so it is not listed here.
    STABLE = "stable"
    TIME_BOUND = "time-bound"


class SensitiveCategory(StrEnum):
    # Only these three can be saved (with consent). The other sensitive
    # categories in POLICY.md section 3B are always rejected.
    HEALTH = "health"
    MONEY = "money"
    RELIGION = "religion"


class Consent(StrEnum):
    NONE = "none"
    EXPLICIT = "explicit"


@dataclass
class Memory:
    memory_id: str
    user_id: str
    slot: str
    value: str
    memory_type: MemoryType
    subject_kind: SubjectKind
    scope: Scope
    durability: Durability
    source_conversation_id: str
    source_started_at: str
    created_at: str
    updated_at: str
    topic: str | None = None
    sensitive_category: SensitiveCategory | None = None
    sensitive: bool = False
    consent: Consent = Consent.NONE
    expires_at: str | None = None


# ---- Topics ----
# The fixed list of topic tags a memory can carry. Recall matches these
# against the words in the user's message (SPEC.md section 8).
TOPICS = (
    "food", "running", "health", "health.diabetes", "health.medication",
    "health.allergy", "money", "money.loan", "money.income", "religion",
    "religion.buddhism", "religion.christianity", "religion.islam", "work",
    "writing", "travel", "location", "units",
)


# ---- Records used while reading a chat ----

@dataclass
class Turn:
    role: str  # "user" or "assistant"
    text: str


@dataclass
class Conversation:
    conversation_id: str
    started_at: str
    turns: list[Turn]

    def user_turns(self):
        """The text of the user's turns only, in order."""
        return [turn.text for turn in self.turns if turn.role == "user"]


@dataclass
class SlotSummary:
    """The least we tell an extractor about what is already stored."""
    slot: str
    scope: str
    topic: str | None


@dataclass
class Config:
    sensitive_consent: bool = True


@dataclass
class Operation:
    """One change an extractor proposes. The validator decides if it is kept.

    The words in op, scope, durability and so on are plain text here because an
    extractor may propose things we will refuse (like "one-off" or "transient").
    """
    op: str  # ADD, UPDATE, DELETE or NOOP
    evidence_turn: int | None = None  # counts user turns only, starting at 1
    evidence_clause: str | None = None
    subject_kind: str | None = None
    slot: str | None = None
    value: str | None = None
    memory_type: str | None = None
    scope: str | None = None
    topic: str | None = None
    durability: str | None = None
    expires_at: str | None = None
    sensitive_category: str | None = None
    explicit_remember: bool = False
    confidence: float = 0.0


@dataclass
class ExtractorResult:
    conversation_id: str
    started_at: str
    # "ok"      - we have operations to check
    # "failed"  - the call did not work. Try the conversation again later.
    # "invalid" - the answer came back in the wrong shape. Do not use it.
    status: str = "ok"
    error: str | None = None  # a short category word, never any chat text
    conversation_opt_out: bool = False
    operations: list[Operation] = field(default_factory=list)
    input_tokens: int | None = None
    output_tokens: int | None = None
    provenance_mode: str = "json_schema"
    # Content-free reasons for proposals removed by deterministic validation.
    # This is diagnostics only; it is not part of the extractor JSON contract.
    rejected_categories: list[str] = field(default_factory=list)

    def to_dict(self):
        """The JSON shape from SPEC.md section 6."""
        return {
            "conversation_id": self.conversation_id,
            "started_at": self.started_at,
            "conversation_opt_out": self.conversation_opt_out,
            "operations": [asdict(op) for op in self.operations],
        }
