"""Picking which memories to hand to the assistant for one message.

This runs while the user waits for a reply, so it must be fast and local:
one SQLite query, then plain Python. No network, no AI (SPEC.md section 8).

The steps:
  1. Find the topics in the user's message with a fixed word list.
  2. Load the user's memories and drop the ones that cannot be used:
     expired ones, and sensitive ones the message is not about.
  3. Give each memory a score. Keep the ones that score 3 or more.
  4. Drop stored preferences the current message overrides ("answer in km").
  5. Keep the best ones that fit in the token budget.

Recall only reads. It never changes or deletes anything.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Topic word list (SPEC.md section 8). Whole words or phrases only, no stemming.
# ---------------------------------------------------------------------------

TOPIC_KEYWORDS = {
    "food": ["food", "meal", "recipe", "cook", "dinner", "lunch", "breakfast", "ingredient",
             "vegan", "vegetarian", "allergy", "eat"],
    "running": ["running", "runner", "marathon", "race", "long run", "miles",
                "kilometres", "pace", "training"],
    "health": ["health", "diagnosis", "diagnosed", "symptom", "doctor", "treatment"],
    "health.diabetes": ["diabetes", "diabetic", "glucose", "blood sugar", "sugar crash",
                        "glycemic"],
    "health.medication": ["medication", "medicine", "prescription", "dose", "dosage",
                          "metformin"],
    "health.allergy": ["allergy", "allergic", "allergen", "anaphylaxis"],
    "money": ["money", "income", "salary", "loan", "debt", "repayment", "balance", "fee",
              "cost", "financial"],
    "money.loan": ["loan", "debt", "repayment", "lender"],
    "money.income": ["income", "salary", "wages", "earnings"],
    "religion": ["religion", "religious", "faith", "prayer"],
    "religion.buddhism": ["buddhist", "buddhism", "buddhist temple"],
    "religion.christianity": ["christian", "christianity", "church"],
    "religion.islam": ["muslim", "islam", "mosque"],
    "work": ["job", "hiring", "employer", "career", "interview", "workplace", "position"],
    "writing": ["write", "writing", "draft", "novel", "chapter", "speech", "editor", "story"],
    "travel": ["trip", "travel", "flight", "hotel", "pack", "destination"],
    "location": ["live", "moved", "address", "near", "weather", "neighborhood", "city",
                 "nearest", "nearby", "located"],
    "units": ["unit", "miles", "km", "kilometres", "kilograms", "pounds", "temperature",
              "celsius", "fahrenheit"],
}

# Scores (SPEC.md section 8, step 2).
TOPIC_MATCH = 5
SLOT_MATCH = 4
WORD_OVERLAP = 1          # per shared word
WORD_OVERLAP_MAX = 4
PREFERENCE_APPLIES = 3
TASK_MATCH = 3
UNRELATED_TOPIC = -5
MIN_SCORE = 3

DEFAULT_TOKEN_BUDGET = 400

TASK_TYPES = {"project", "goal", "event", "deadline"}

# Common words that should not count as "the message and the memory share a word".
STOP_WORDS = {
    "the", "and", "for", "with", "you", "your", "are", "was", "this", "that", "use",
    "uses", "have", "has", "from", "into", "about", "what", "can", "give", "user",
    "prefer", "prefers", "lives", "avoid", "reply", "answers", "always", "only",
}

# Words that show the user wants a list of choices (for the format preference).
LIST_WORDS = {"options", "ideas", "list", "suggestions", "names", "steps", "tips",
              "choices", "caption", "captions"}

_REQUESTED_FOOD = re.compile(
    r"\b(?:include|add|use|with|serve|make|cook|suggest|recommend|i want|i'd like)\b"
    r".{0,30}\b(chicken|beef|pork|fish|seafood|lamb|turkey|meat)\b", re.I,
)
_AVOIDED_FOOD_REQUEST = re.compile(
    r"\b(?:no|without|avoid|don't|do not|never)\b.{0,25}\b"
    r"(chicken|beef|pork|fish|seafood|lamb|turkey|meat)\b", re.I,
)
_POSITIVE_INGREDIENT = re.compile(r"\b(?:include|add|use|with|serve|make|cook)\b", re.I)
_NEGATIVE_INGREDIENT = re.compile(r"\b(?:no|without|avoid|don't|do not|never)\b", re.I)

# The current message can override a stored preference for this one turn
# (POLICY.md section 8). If it says "in km", the stored "use miles" is left out.
CURRENT_OVERRIDES = {
    "preference.language": re.compile(
        r"\b(?:in|reply in|answer in|respond in) (?:english|spanish|french|german|hindi|"
        r"italian|portuguese|japanese|chinese|mandarin|korean|arabic|bengali|tamil|telugu|"
        r"marathi|urdu|russian)\b"),
    "preference.distance_unit": re.compile(
        r"\b(?:in|use|using) (?:miles|km|kms|kilometres|kilometers)\b"),
    "preference.length": re.compile(
        r"\b(?:keep (?:it|this) (?:short|brief|concise|detailed)|be (?:brief|concise|"
        r"short|shorter|detailed|more detailed|longer)|in (?:more )?detail|detailed answer|"
        r"more detailed|longer answer|explain fully|one[- ]sentence answer)\b"),
    "preference.format": re.compile(
        r"\b(?:as a table|in a table|as bullets|bullet points|as a paragraph|in prose|"
        r"in json|as json|numbered list|markdown)\b"),
    "preference.tone": re.compile(
        r"\b(?:be|sound|make (?:it|this)|use a)\s+(?:casual|formal|friendly|professional|"
        r"warm|direct|playful|neutral|empathetic|businesslike)\b"),
    "preference.explanation_level": re.compile(
        r"\b(?:explain(?: this| it)? (?:simply|briefly|in depth|technically)|"
        r"assume (?:i am|i'm) a beginner|"
        r"skip the basics|give me the basics|high[- ]level overview|walk me through)\b"),
}


@dataclass
class RecallResult:
    """What recall hands to the assistant for one message."""
    context: str = ""                                # the text to add to the prompt
    memory_ids: list = field(default_factory=list)   # for our own tracing only
    topics: list = field(default_factory=list)       # topics found in the message
    tokens: int = 0


# ---------------------------------------------------------------------------
# Reading the message
# ---------------------------------------------------------------------------

def words_in(text):
    """Lowercase words, with accents and odd characters made plain first."""
    plain = unicodedata.normalize("NFKC", text).lower().replace("’", "'")
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", plain)


def detect_topics(message):
    """The topics a message is about. Only the message is read, never memories."""
    padded = " " + " ".join(words_in(message)) + " "
    found = []
    for topic, keywords in TOPIC_KEYWORDS.items():
        # Spaces around both sides make this a whole-word (or whole-phrase) match.
        if any(f" {keyword} " in padded for keyword in keywords):
            found.append(topic)
    return found


# ---------------------------------------------------------------------------
# Which memories may be used at all
# ---------------------------------------------------------------------------

def is_expired(row, as_of):
    """Same rule as db.purge_expired: good on its last day, gone the day after."""
    expires_at = row["expires_at"]
    return bool(expires_at) and expires_at < as_of[:len(expires_at)]


def sensitive_gate_open(row, topics):
    """A sensitive memory is used only if the message names its exact topic.

    "diabetes" opens health.diabetes. The general word "health" does not, and
    a food question does not either.
    """
    topic = row["topic"] or ""
    return "." in topic and topic in topics


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def slot_words(slot):
    """The names inside a slot: event.kavya_wedding.date -> {kavya, wedding, date}.
    The first part (event, profile, ...) is left out because it says nothing."""
    words = set()
    for part in slot.split(".")[1:]:
        words.update(part.split("_"))
    return {word for word in words if len(word) >= 3 and word not in STOP_WORDS}


def meaningful_words(text):
    return {word for word in words_in(text) if len(word) >= 3 and word not in STOP_WORDS}


def preference_applies(slot, topics, message_words):
    """Does a stored preference matter for this kind of answer? (SPEC.md section 8)"""
    if slot in ("preference.language", "preference.length", "preference.tone",
                "preference.explanation_level"):
        return True  # every answer has a language, a length and a tone
    if slot == "preference.format":
        return bool(LIST_WORDS & message_words)
    if slot == "preference.distance_unit":
        return bool({"running", "units", "travel"} & set(topics))
    if slot == "preference.dietary_rule":
        return "food" in topics
    return False


def score(row, topics, message_words, slot_word_cache):
    """Add up the points for one memory. Each rule is one line, easy to explain."""
    points = 0
    topic = row["topic"]
    slot = row["slot"]

    applies = (slot.startswith("preference.") and
               preference_applies(slot, topics, message_words))
    if topic and topic in topics:
        points += TOPIC_MATCH
    elif topic and topic not in topics and not applies:
        points += UNRELATED_TOPIC

    slot_terms = slot_word_cache.get(slot)
    if slot_terms is None:
        slot_terms = slot_word_cache[slot] = slot_words(slot)
    named_in_slot = bool(slot_terms & message_words)
    if named_in_slot:
        points += SLOT_MATCH

    shared = len(meaningful_words(row["value"]) & message_words)
    points += min(shared, WORD_OVERLAP_MAX) * WORD_OVERLAP

    if applies:
        points += PREFERENCE_APPLIES

    if row["memory_type"] in TASK_TYPES and (named_in_slot or (topic and topic in topics)):
        points += TASK_MATCH

    return points


def override_context(message, message_words):
    """Precompute current-turn override cues once for all candidate rows."""
    normalized = " ".join(words_in(message))
    return {
        "normalized": normalized,
        "message_words": message_words,
        "requested_food": bool(_REQUESTED_FOOD.search(message)),
        "avoided_food": bool(_AVOIDED_FOOD_REQUEST.search(message)),
        "positive_ingredient": bool(_POSITIVE_INGREDIENT.search(message)),
        "negative_ingredient": bool(_NEGATIVE_INGREDIENT.search(message)),
    }


def overridden_now(row, context):
    pattern = CURRENT_OVERRIDES.get(row["slot"])
    if pattern and pattern.search(context["normalized"]):
        return True

    if row["slot"] != "preference.dietary_rule":
        return False

    value_words = set(words_in(row["value"]))
    if value_words & {"vegan", "vegetarian"}:
        return context["requested_food"] and not context["avoided_food"]

    restriction_words = value_words - {"avoid", "no", "without", "don't", "do", "not", "never"}
    if not restriction_words or not context["positive_ingredient"]:
        return False
    if context["negative_ingredient"]:
        return False
    return bool(restriction_words & context["message_words"])


# ---------------------------------------------------------------------------
# Putting it together
# ---------------------------------------------------------------------------

def estimate_tokens(text):
    """Return a safe tokenizer-free upper bound for a byte-level BPE tokenizer.

    Every token represents at least one UTF-8 byte, so byte count cannot
    undercount such a tokenizer. This intentionally spends the budget
    conservatively rather than risk exceeding the prompt cap for Unicode text.
    """
    return len(text.encode("utf-8")) + 1  # reserve one byte/token for a line break


def today():
    return datetime.now(timezone.utc).date().isoformat()


def recall(conn, user_id, message, as_of=None, token_budget=DEFAULT_TOKEN_BUDGET):
    """Choose the memories that help answer this message.

    as_of is the date used to skip expired memories ("2026-11-30"). Leave it
    out to use today's date. token_budget can only be lowered, never raised.
    """
    as_of = as_of or today()
    token_budget = min(token_budget, DEFAULT_TOKEN_BUDGET)
    topics = detect_topics(message)
    message_words = meaningful_words(message)
    overrides = override_context(message, message_words)

    # One indexed query. user_id is always part of it, so one user can never
    # see another user's memories.
    rows = conn.execute("SELECT * FROM memories WHERE user_id = ?", (user_id,)).fetchall()

    candidates = []
    slot_word_cache = {}
    for row in rows:
        if is_expired(row, as_of):
            continue
        if row["sensitive"] and not sensitive_gate_open(row, topics):
            continue
        points = score(row, topics, message_words, slot_word_cache)
        if points < MIN_SCORE:
            continue
        if overridden_now(row, overrides):
            continue  # what the user asks for right now wins
        candidates.append((points, row))

    # Best first: highest score, then most recently updated, then memory_id.
    # Python's sort keeps earlier order on ties, so we sort by the last rule first.
    candidates.sort(key=lambda item: item[1]["memory_id"])
    candidates.sort(key=lambda item: item[1]["updated_at"], reverse=True)
    candidates.sort(key=lambda item: item[0], reverse=True)

    # Keep only a prefix of the ranked rows. Once the next row overflows, it
    # and every lower-ranked row are dropped; do not backfill with lower scores.
    lines = []
    memory_ids = []
    total_tokens = 0
    for _, row in candidates:
        line = f"- {row['value']}"
        cost = estimate_tokens(line)
        if total_tokens + cost > token_budget:
            break
        lines.append(line)
        memory_ids.append(row["memory_id"])
        total_tokens += cost

    return RecallResult(
        context="\n".join(lines),
        memory_ids=memory_ids,
        topics=topics,
        tokens=total_tokens,
    )
