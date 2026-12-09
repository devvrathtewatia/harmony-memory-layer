"""A careful extractor that uses plain patterns instead of AI.

It only acts on clear first-person statements, and it stays quiet when unsure.
It does not try dates, because a date with no year needs tense judgement
(SPEC.md section 5), and guessing is worse than skipping.

Its proposals go through the same validator as the Groq ones.
"""

import re

from .extractor import Extractor
from .models import ExtractorResult, Operation
from .policy import asks_whole_chat_opt_out, split_clauses

CONFIDENCE = 0.6  # for information only, it is never used to decide anything

LANGUAGES = {
    "english", "spanish", "french", "german", "hindi", "italian", "portuguese",
    "japanese", "chinese", "mandarin", "korean", "arabic", "bengali", "tamil",
    "telugu", "marathi", "urdu", "russian",
}
UNITS = {"miles": "miles", "kilometres": "kilometres", "kilometers": "kilometres",
         "km": "kilometres"}
UNIT_WORDS = "miles|kilometres|kilometers|km"

# These forms do not assert a fact. Hedges such as "I think", "maybe", and
# "probably" are intentionally absent: POLICY.md says they do not by themselves
# cancel an otherwise clear assertion.
NOT_A_STATEMENT = re.compile(
    r"\b(?:if i|what if|someday|thinking about)\b",
    re.IGNORECASE,
)
QUOTE_MARKS = '"\u201c\u201d'


# ---- One small function per kind of statement ----
# Each one looks at a single clause. It returns the fields of a memory, or None.

def _rule(slot, value, memory_type, scope, topic=None, many=False):
    return {"slot": slot, "value": value, "memory_type": memory_type,
            "scope": scope, "topic": topic, "many": many}


def distance_unit(clause):
    patterns = [
        rf"\bi prefer ({UNIT_WORDS})\b",
        rf"\b(?:always|from now on|going forward)\b.*\b(?:in|use) ({UNIT_WORDS})\b",
        rf"\bkeep everything in ({UNIT_WORDS})\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, clause, re.IGNORECASE)
        if match:
            unit = UNITS[match.group(1).lower()]
            return _rule("preference.distance_unit", f"Use {unit} for distances",
                         "preference", "global")
    return None


def answer_length(clause):
    match = re.search(
        r"\bi (?:prefer|like|want) (short|brief|concise|detailed|long) "
        r"(?:answers|replies|responses)\b", clause, re.IGNORECASE)
    if not match:
        return None
    word = "short" if match.group(1).lower() in ("short", "brief", "concise") else "detailed"
    return _rule("preference.length", f"Prefer {word} answers", "preference", "global")


def reply_language(clause):
    match = re.search(
        r"\bfrom now on,? (?:please )?(?:answer|reply|respond|write|speak)"
        r"(?: to me)? in (\w+)", clause, re.IGNORECASE)
    if not match or match.group(1).lower() not in LANGUAGES:
        return None
    return _rule("preference.language", f"Reply in {match.group(1).capitalize()}",
                 "preference", "global")


def diet(clause):
    match = re.search(
        r"\bi(?:'m| am| went| have gone| became)\s+(?:a\s+)?(vegan|vegetarian)\b",
        clause, re.IGNORECASE)
    if match:
        return _rule("preference.dietary_rule", match.group(1).capitalize(),
                     "preference", "topic-scoped", "food", many=True)
    match = re.search(
        r"\bi (?:hate|can't stand|cannot stand|dislike) (\w+)\b.*"
        r"\b(?:recipe|recipes|cook|cooking|meal|meals|food)\b",
        clause, re.IGNORECASE)
    if match:
        return _rule("preference.dietary_rule", f"Avoid {match.group(1).lower()}",
                     "preference", "topic-scoped", "food", many=True)
    return None


def location(clause):
    match = re.search(
        r"\b[Ii](?: live in|(?:'ve| have)? moved to| am based in|'m based in) "
        r"([A-Z][A-Za-z]+(?: [A-Z][A-Za-z]+)*)", clause)
    if not match:
        return None
    return _rule("profile.location", f"Lives in {match.group(1)}",
                 "profile", "topic-scoped", "location")


def retirement(clause):
    if re.search(r"\bi(?:'m| am) retired\b", clause, re.IGNORECASE):
        return _rule("profile.retirement_status", "Retired", "profile", "global")
    return None


RULES = [distance_unit, answer_length, reply_language, diet, location, retirement]

FORGET = re.compile(
    r"\b(?:forget|delete|remove|erase)(?: about)? (?:my|the) ([a-z ]+?)(?:[.!?,;]|$)",
    re.IGNORECASE,
)


def _slot_words(slot):
    """The words in the last part of a slot: profile.location -> {location}."""
    return set(slot.split(".")[-1].replace("_", " ").split())


def forget_target(clause, existing_slots):
    """The one stored slot a "forget my ..." clause points at, or None."""
    match = FORGET.search(clause)
    if not match:
        return None
    words = set(match.group(1).lower().split())
    found = [slot for slot in existing_slots if _slot_words(slot) <= words]
    return found[0] if len(found) == 1 else None


class RuleBasedExtractor(Extractor):
    name = "rules"

    def extract(self, conversation, existing_slot_summaries, config):
        user_turns = conversation.user_turns()
        if any(asks_whole_chat_opt_out(text) for text in user_turns):
            return ExtractorResult(conversation.conversation_id, conversation.started_at,
                                   conversation_opt_out=True)

        existing = {summary.slot for summary in existing_slot_summaries}
        operations = []
        for turn_number, text in enumerate(user_turns, start=1):
            for clause in split_clauses(text):
                if "?" in clause or NOT_A_STATEMENT.search(clause):
                    continue
                if any(mark in clause for mark in QUOTE_MARKS):
                    continue
                # Treat a curly apostrophe like a straight one when matching.
                plain = clause.replace("\u2019", "'")
                operations.extend(self._from_clause(turn_number, clause, plain, existing))

        return ExtractorResult(conversation.conversation_id, conversation.started_at,
                               operations=operations)

    def _from_clause(self, turn_number, clause, plain, existing):
        slot = forget_target(plain, existing)
        if slot:
            return [Operation(
                op="DELETE", evidence_turn=turn_number, evidence_clause=clause,
                subject_kind="owner", slot=slot, confidence=CONFIDENCE)]

        found = []
        for rule in RULES:
            fields = rule(plain)
            if not fields:
                continue
            many = fields.pop("many")
            found.append(Operation(
                op="UPDATE" if fields["slot"] in existing and not many else "ADD",
                evidence_turn=turn_number, evidence_clause=clause,
                subject_kind="owner", durability="stable",
                confidence=CONFIDENCE, **fields))
        return found
