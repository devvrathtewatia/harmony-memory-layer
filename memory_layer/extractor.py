"""What every extractor looks like, and the one shape they all answer in.

An extractor reads one conversation and proposes changes to the memory store.
There are three: the Groq one (providers.py), the recorded one (fixtures.py)
and the rule-based one (fallback.py). They all return an ExtractorResult.

This file only checks the SHAPE of an answer. Whether a proposed memory is
allowed is decided later by the validator in policy.py.
"""

from .models import (
    Durability,
    ExtractorResult,
    MemoryType,
    Operation,
    Scope,
    SensitiveCategory,
    SubjectKind,
    TOPICS,
)

# Results from an extractor: how the attempt went.
OK = "ok"
FAILED = "failed"    # the call did not work. The conversation can be tried again.
INVALID = "invalid"  # the answer had the wrong shape. It is not used.

OPS = ("ADD", "UPDATE", "DELETE", "NOOP")
_BARE_FIXED_SLOTS = {"language", "distance_unit", "length", "format", "tone", "explanation_level", "dietary_rule", "location", "occupation", "retirement_status", "languages", "health", "money", "religion", "address", "hours", "offerings"}

# An extractor may propose these so the validator can say no to them.
SCOPES = tuple(item.value for item in Scope) + ("one-off",)
DURABILITIES = tuple(item.value for item in Durability) + ("transient",)
EXTENDED_CATEGORIES = (
    "sexual_orientation", "gender_identity", "political_views", "ethnicity",
    "immigration_status", "criminal_history", "biometric_or_genetic",
)
SENSITIVE_CATEGORIES = tuple(item.value for item in SensitiveCategory) + EXTENDED_CATEGORIES

# Every field of one operation: (name, JSON type, allowed words, may be null).
# The schema we send to Groq and the check we run on answers both come from this.
OPERATION_FIELDS = [
    ("op", "string", OPS, False),
    ("evidence_turn", "integer", None, True),
    ("evidence_clause", "string", None, True),
    ("subject_kind", "string", tuple(item.value for item in SubjectKind), True),
    ("slot", "string", None, True),
    ("value", "string", None, True),
    ("memory_type", "string", tuple(item.value for item in MemoryType), True),
    ("scope", "string", SCOPES, True),
    ("topic", "string", TOPICS, True),
    ("durability", "string", DURABILITIES, True),
    ("expires_at", "string", None, True),
    ("sensitive_category", "string", SENSITIVE_CATEGORIES, True),
    ("explicit_remember", "boolean", None, False),
    ("confidence", "number", None, False),
]


class ConfigError(Exception):
    """Something needed to run is missing, like an API key."""


class BadResponse(Exception):
    """An extractor's answer does not have the right shape."""


class Extractor:
    """The interface. Every extractor has an extract() method."""

    name = "extractor"

    def extract(self, conversation, existing_slot_summaries, config):
        """Read one conversation and return an ExtractorResult."""
        raise NotImplementedError


def response_schema():
    """The JSON schema that an answer must follow."""
    properties = {}
    for name, kind, allowed, may_be_null in OPERATION_FIELDS:
        entry = {"type": [kind, "null"] if may_be_null else kind}
        if allowed and name != "topic":   # an odd topic must not sink the answer
            entry["enum"] = list(allowed) + ([None] if may_be_null else [])
        properties[name] = entry

    operation = {
        "type": "object",
        "properties": properties,
        "required": [name for name, _, _, _ in OPERATION_FIELDS],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "conversation_opt_out": {"type": "boolean"},
            "operations": {"type": "array", "items": operation},
        },
        "required": ["conversation_opt_out", "operations"],
        "additionalProperties": False,
    }


def _has_type(value, kind):
    # In Python, True is also a number, so booleans are checked first.
    if kind == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int)
    if kind == "number":
        return isinstance(value, (int, float))
    return False


def parse_response(raw):
    """Check an answer's shape. Returns (conversation_opt_out, operations).

    Raises BadResponse if anything is off. The message names the field but
    never repeats the value, so no chat text ends up in an error.
    """
    if not isinstance(raw, dict) or set(raw) != {"conversation_opt_out", "operations"}:
        raise BadResponse("the answer does not have the expected top-level fields")
    if not isinstance(raw["conversation_opt_out"], bool):
        raise BadResponse("conversation_opt_out must be true or false")
    if not isinstance(raw["operations"], list):
        raise BadResponse("operations must be a list")

    names = [name for name, _, _, _ in OPERATION_FIELDS]
    operations = []
    for number, item in enumerate(raw["operations"], start=1):
        if not isinstance(item, dict) or set(item) != set(names):
            raise BadResponse(f"operation {number} does not have exactly the expected fields")
        if item["topic"] not in TOPICS:
            item = {**item, "topic": None}
        for name, kind, allowed, may_be_null in OPERATION_FIELDS:
            value = item[name]
            if value is None:
                if not may_be_null:
                    raise BadResponse(f"operation {number}: {name} cannot be null")
                continue
            if not _has_type(value, kind):
                raise BadResponse(f"operation {number}: {name} has the wrong type")
            if allowed and value not in allowed:
                raise BadResponse(f"operation {number}: {name} is not an allowed word")
        if not 0 <= item["confidence"] <= 1:
            raise BadResponse(f"operation {number}: confidence must be between 0 and 1")
        normalized = dict(item)
        if isinstance(normalized.get("slot"), str):
            normalized["slot"] = normalized["slot"].lower()
            bare = normalized["slot"]
            if bare in _BARE_FIXED_SLOTS:
                namespace = ("preference" if bare in {"language", "distance_unit", "length", "format", "tone", "explanation_level", "dietary_rule"}
                             else "business" if bare in {"address", "hours", "offerings"}
                             else "profile")
                normalized["slot"] = f"{namespace}.{bare}"
        operations.append(Operation(**normalized))
    return raw["conversation_opt_out"], operations


def failed_result(conversation, error):
    return ExtractorResult(conversation.conversation_id, conversation.started_at,
                           status=FAILED, error=error)


def invalid_result(conversation, error):
    return ExtractorResult(conversation.conversation_id, conversation.started_at,
                           status=INVALID, error=error)


def result_from_response(conversation, raw, input_tokens=None, output_tokens=None):
    """Turn a raw answer into an ExtractorResult.

    We fill in conversation_id and started_at ourselves. We never ask the
    model for them, so it cannot get them wrong.
    """
    try:
        opt_out, operations = parse_response(raw)
    except BadResponse:
        return invalid_result(conversation, "bad_schema")
    return ExtractorResult(
        conversation.conversation_id, conversation.started_at,
        status=OK, conversation_opt_out=opt_out, operations=operations,
        input_tokens=input_tokens, output_tokens=output_tokens,
    )
