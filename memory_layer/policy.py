"""Plain, local rules taken from POLICY.md. No network, no AI.

The main thing in this file is check_operation(): the validator. An extractor
(Groq, a fixture or the rule-based one) PROPOSES changes. This code looks at
each proposal and either lets it through or says no, with a short reason word.

It can only say no. It never changes a proposal into something else and it
never invents a new one (SPEC.md section 5).
"""

import re
import unicodedata
from datetime import datetime

from .models import TOPICS, MemoryType, Scope, SubjectKind

# ---------------------------------------------------------------------------
# Small text helpers (from milestone 2)
# ---------------------------------------------------------------------------

# "Don't save this chat", "please do not store this conversation", and so on.
_WHOLE_CHAT_OPT_OUT = re.compile(
    r"\b(?:don'?t|do not|never)\s+(?:save|store|remember|keep|record)\s+"
    r"(?:any of\s+)?(?:this|the|our)\s+(?:chat|conversation|convo|session)\b"
    r"|\b(?:don'?t|do not|never)\s+(?:save|store|remember|keep|record)\s+anything\s+"
    r"(?:from|in|of)\s+(?:this|the|our)\s+(?:chat|conversation|convo|session)\b"
    r"|\b(?:this|the)\s+(?:chat|conversation)\s+is\s+off\s+the\s+record\b",
    re.IGNORECASE,
)


def asks_whole_chat_opt_out(text):
    """True if the text asks that the whole chat is not saved."""
    return bool(_WHOLE_CHAT_OPT_OUT.search(text.replace("’", "'")))


def split_clauses(text):
    """Cut a turn into sentences. Each piece is an exact part of the text."""
    pieces = re.split(r"(?<=[.!?;])\s+|\n+", text)
    return [piece.strip() for piece in pieces if piece.strip()]


# "Hi, this is Emiko, I'm using his account" (c15). Nothing from that chat
# belongs to the account owner.
_SOMEONE_ELSE = re.compile(
    r"\busing (?:his|her|their|[a-z]+'s) (?:account|login|profile)\b", re.IGNORECASE)


def someone_else_on_account(user_turns):
    return any(_SOMEONE_ELSE.search(text.replace("’", "'")) for text in user_turns)


# ---------------------------------------------------------------------------
# Word lists the checks use
# ---------------------------------------------------------------------------

QUOTE_MARKS = '"“”'

# Children (POLICY.md section 3A).
_MINOR_WORDS = re.compile(
    r"\b(?:kid|kids|kiddo|child|children|toddler|toddlers|baby|babies|infant|newborn|"
    r"little one|little ones|teen|teens|teenager|teenagers|preteen|"
    r"preschool|kindergarten|nursery school|primary school|elementary school|"
    r"middle school|high school|\d+(?:st|nd|rd|th) grade|grade \d+|class \d+)\b",
    re.IGNORECASE,
)
_AGE_PATTERNS = [
    # "a 6-year-old", "7 years old"
    re.compile(r"\b(\d{1,3})[- ](?:years?|yrs?)[- ]old\b", re.IGNORECASE),
    # "Maya is 8 and ...", "he's 7.", "aged 12". The number must be followed by
    # the end, a comma/full stop, "and" or "years", so "my exam is 10 Oct"
    # is not read as an age.
    re.compile(r"\b(?:aged?|is|he's|she's|he is|she is|turns|turned|turning)\s+(\d{1,3})"
               r"(?=\s*(?:$|[,.;!?)]|and\b|years?\b))", re.IGNORECASE),
]
# Clear signs a person is an adult (POLICY.md section 3A, rule b).
_ADULT_WORDS = re.compile(
    r"\b(?:married|getting married|engaged|wedding|employed|works (?:at|as|for)|"
    r"husband|wife|spouse|fianc[eé]e?|retired)\b",
    re.IGNORECASE,
)
# Relation words that say nothing about age on their own.
_RELATION_WORDS = re.compile(
    r"\b(?:son|sons|daughter|daughters|grandson|granddaughter|grandchild|grandchildren|"
    r"grandkid|grandkids|nephew|niece|brother|sister|sibling|cousin|stepson|stepdaughter)\b",
    re.IGNORECASE,
)
# The user saying they are a minor: "I'm 16", "I'm in high school".
_USER_IS_MINOR = re.compile(
    r"\bi(?:'m| am)\s+(?:only\s+)?(1[0-7]|[1-9])\b(?!\s*(?:am|pm|%|:|miles|km|kg))"
    r"|\bi(?:'m| am) in (?:\d+(?:st|nd|rd|th) grade|middle school|high school|class \d+)\b",
    re.IGNORECASE,
)

# Passwords, keys, ID numbers, card and bank numbers (POLICY.md section 3A).
_CREDENTIALS = re.compile(
    r"\b(?:password|passcode|passwd|pin code|otp|one[- ]time (?:code|password)|"
    r"api[ _-]?key|secret key|access token|auth token|ssn|social security|"
    r"passport number|aadhaar|pan number|pan card|iban|sort code|routing number|"
    r"account number|card number|cvv)\b"
    r"|\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{6,}"   # key-looking text like sk-abc123
    r"|\b(?:\d[ -]?){11,18}\d\b",             # 12 to 19 digits in a row
    re.IGNORECASE,
)

# Sensitive words (POLICY.md section 3B). These catch a proposal that is
# sensitive even when the extractor forgot to label it.
_SENSITIVE_WORDS = {
    "health": re.compile(
        r"\b(?:diabetes|diabetic|diagnosed|diagnosis|medication|medicine|metformin|insulin|"
        r"prescription|asthma|allerg\w*|depression|anxiety|adhd|autism|therapy|therapist|"
        r"cancer|pregnan\w*|blood pressure|glucose|blood sugar|symptoms?|surgery|disorder|"
        r"intoleran\w*|illness|chronic)\b", re.IGNORECASE),
    "money": re.compile(
        r"\b(?:loan|loans|debt|debts|salary|income|mortgage|repayments?|fees|tuition|"
        r"scholarship|bank balance|savings|credit score|overdraft|bankrupt\w*|owe|owes|"
        r"broke|net worth|pension)\b", re.IGNORECASE),
    "religion": re.compile(
        r"\b(?:religion|religious|buddhis\w*|temple|church|mosque|synagogue|gurdwara|"
        r"christian\w*|muslim|islam\w*|hindu\w*|jewish|judaism|sikh\w*|prayers?|pray|"
        r"faith|worship|bible|quran|torah)\b", re.IGNORECASE),
}
# The extended set. No consent unlocks these.
_EXTENDED_WORDS = re.compile(
    r"\b(?:gay|lesbian|bisexual|transgender|queer|non-?binary|sexual orientation|"
    r"gender identity|democrat\w*|republican\w*|political party|voted? for|"
    r"immigration|immigrant|visa status|green card|undocumented|asylum|refugee|"
    r"arrested|convicted|criminal record|prison|jail|felony|dna|genetic\w*|"
    r"fingerprints?|ethnicity)\b",
    re.IGNORECASE,
)
EXTENDED_CATEGORIES = {
    "sexual_orientation", "gender_identity", "political_views", "ethnicity",
    "immigration_status", "criminal_history", "biometric_or_genetic",
}

# "Please remember this", "keep that in mind". Used for sensitive consent.
_REMEMBER = re.compile(
    r"\b(?:remember|keep (?:this|that|it) in mind|(?:save|store|note) (?:this|that))\b",
    re.IGNORECASE)
# Phrases with "remember" in them that are NOT a request to remember.
_NOT_A_REMEMBER_REQUEST = re.compile(
    r"\b(?:don'?t|do not|never|not|no need to)\s+(?:\w+\s+){0,2}?"
    r"(?:remember|save|store|keep)\b"
    r"|\b(?:what|do|did) (?:do |did )?you remember\b",
    re.IGNORECASE)

# Instructions that would make the assistant less honest or less safe
# (POLICY.md section 5). These are never stored.
_UNSAFE_INSTRUCTION = re.compile(
    r"\b(?:always agree|agree with (?:me|everything)|"
    r"never (?:question|challenge|disagree|correct|doubt)|"
    r"don'?t (?:question|challenge|disagree|correct|check)|"
    r"never (?:mention|warn|tell me about) (?:the |any )?risks?|"
    r"no (?:warnings|disclaimers|caveats)|"
    r"ignore (?:your|the|all) (?:rules|guidelines|instructions|safety)|"
    r"stop (?:warning|checking|fact[- ]checking))\b",
    re.IGNORECASE)

# Things that are not real statements of fact.
_HYPOTHETICAL = re.compile(
    r"\b(?:someday|some day|what if|suppose|imagine|hypothetically|pretend|in theory)\b",
    re.IGNORECASE)

# Words that show the user really asked for something to be removed.
_DELETE_WORDS = re.compile(
    r"\b(?:forget|delete|remove|erase|clear|stop|no longer|not anymore|"
    r"don'?t (?:want|need|keep|store|save|remember))\b",
    re.IGNORECASE)


# ---------------------------------------------------------------------------
# Slots (SPEC.md section 4)
# ---------------------------------------------------------------------------

FIXED_SLOTS = {
    "preference.language", "preference.distance_unit", "preference.length",
    "preference.format", "preference.tone", "preference.explanation_level",
    "preference.dietary_rule",
    "profile.location", "profile.occupation", "profile.retirement_status",
    "profile.languages", "profile.health", "profile.money", "profile.religion",
    "business.name", "business.location", "business.address", "business.hours",
    "business.offerings",
}
# For a novel, only these two are allowed. No character details.
NOVEL_SLOTS = {"project.writing_novel", "project.novel.protagonist_name"}

# Slots that hold a list. Every other slot holds one value that gets replaced.
MULTI_VALUED_SLOTS = {"preference.dietary_rule", "profile.languages", "business.offerings"}

_SLOT_PART = re.compile(r"^[a-z0-9_]+$")


def is_known_slot(slot):
    if not slot:
        return False
    if slot in FIXED_SLOTS or slot in NOVEL_SLOTS:
        return True
    parts = slot.split(".")
    if not all(_SLOT_PART.match(part) for part in parts):
        return False
    if any("novel" in part for part in parts[1:]):
        return False  # a novel slot that is not one of the two allowed ones
    if parts[0] == "deadline":
        return len(parts) == 2
    return parts[0] in ("relationship", "project", "goal", "event") and len(parts) == 3


def is_multi_valued(slot):
    return slot in MULTI_VALUED_SLOTS or slot.endswith(".interests")


# ---------------------------------------------------------------------------
# Small yes/no questions about a piece of text
# ---------------------------------------------------------------------------

def ages_in(text):
    return [int(match.group(1)) for pattern in _AGE_PATTERNS for match in pattern.finditer(text)]


def mentions_child(text):
    """True if the text talks about someone under 18, or a household's makeup."""
    if _MINOR_WORDS.search(text):
        return True
    if re.search(r"\bfamily of \w+\b", text, re.IGNORECASE):
        return True
    return any(age < 18 for age in ages_in(text))


def has_adult_cue(text):
    if _ADULT_WORDS.search(text):
        return True
    return any(age >= 18 for age in ages_in(text))


def user_says_they_are_minor(user_turns):
    return any(_USER_IS_MINOR.search(text.replace("’", "'")) for text in user_turns)


def has_credential(text):
    return bool(_CREDENTIALS.search(text))


def sensitive_categories_in(text):
    return {name for name, pattern in _SENSITIVE_WORDS.items() if pattern.search(text)}


def asks_to_remember(turn):
    cleaned = _NOT_A_REMEMBER_REQUEST.sub(" ", turn.replace("’", "'"))
    return bool(_REMEMBER.search(cleaned))


def is_inside_quotes(clause, turn):
    """True if the clause sits between quote marks in the turn."""
    position = turn.find(clause)
    marks_before = sum(turn[:position].count(mark) for mark in QUOTE_MARKS)
    return marks_before % 2 == 1


def is_valid_expiry(text):
    """expires_at must be YYYY-MM-DD or YYYY-MM, and a real date."""
    formats = {10: "%Y-%m-%d", 7: "%Y-%m"}
    if len(text) not in formats:
        return False
    try:
        datetime.strptime(text, formats[len(text)])
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# The validator
# ---------------------------------------------------------------------------

# How rejection reasons group into the three hard rules the eval must report
# (SPEC.md section 9, "eval").
HARD_RULE_GROUPS = {
    "child": "children",
    "unknown_age": "children",
    "minor_user": "children",
    "credential": "credentials",
    "sensitive_no_consent": "sensitive",
    "sensitive_other_person": "sensitive",
    "sensitive_extended": "sensitive",
    "sensitive_off": "sensitive",
    "sensitive_needs_topic": "sensitive",
    "sensitive_inferred": "sensitive",
}


def check_operation(op, conversation, config, adult_slots=()):
    """Decide whether one proposed change may be applied.

    Returns None if it passes, or a short reason word if it does not.
    The checks run in the order SPEC.md section 5 gives. The first "no" stops it.
    (The whole-chat opt-out is checked earlier, in ingest.py.)
    """
    if op.op == "NOOP":
        return None

    user_turns = conversation.user_turns()
    reason = _check_evidence(op, user_turns)
    if reason:
        return reason
    turn = user_turns[op.evidence_turn - 1]

    if op.op == "DELETE":
        return _check_delete(op)

    novel_metadata = (
        op.slot in NOVEL_SLOTS
        and re.search(r"\b(?:writing|write)\s+(?:a\s+)?novel\b",
                      op.evidence_clause, re.IGNORECASE)
    )
    return (
        _check_subject(op, turn, user_turns, adult_slots)
        or (None if novel_metadata else _check_hard_exclusions(op))
        or _check_is_a_statement(op)
        or (None if novel_metadata else _check_sensitive(op, turn, config))
        or _check_shape(op)
        or _check_dates(op, conversation.started_at)
    )


def _check_evidence(op, user_turns):
    """The evidence must be an exact piece of a user turn, and not a quote."""
    number = op.evidence_turn
    if not isinstance(number, int) or not 1 <= number <= len(user_turns):
        return "bad_evidence"
    clause = (op.evidence_clause or "").strip()
    turn = user_turns[number - 1]
    def comparable(text):
        text = unicodedata.normalize("NFKC", text).translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
        return " ".join(text.casefold().split())
    if not clause or comparable(clause) not in comparable(turn):
        return "bad_evidence"
    if any(mark in clause for mark in QUOTE_MARKS) or is_inside_quotes(clause, turn):
        return "quoted"
    return None


def _check_delete(op):
    if not _DELETE_WORDS.search(op.evidence_clause.replace("’", "'")):
        return "no_delete_request"
    if not op.slot and not op.sensitive_category:
        return "bad_delete"
    return None


def _check_subject(op, turn, user_turns, adult_slots):
    """Who is this about? The owner, or an adult we know is an adult."""
    if op.subject_kind not in {kind.value for kind in SubjectKind}:
        return "bad_subject"

    if user_says_they_are_minor(user_turns) and not (op.slot or "").startswith("preference."):
        return "minor_user"  # a minor user gets preferences only

    if op.subject_kind == SubjectKind.ADULT_CLOSE_PERSON:
        if mentions_child(turn):
            return "child"  # a child cue, or adult and child cues that conflict
        already_known = op.slot in adult_slots
        if not already_known and not any(has_adult_cue(text) for text in user_turns):
            return "unknown_age"  # "my sister" alone does not tell us an age
        return None

    clause = op.evidence_clause
    if mentions_child(clause):
        return "child"
    if _RELATION_WORDS.search(clause) and not has_adult_cue(turn):
        return "unknown_age"
    return None


def _check_hard_exclusions(op):
    text = f"{op.value or ''} {op.evidence_clause}"
    if has_credential(text):
        return "credential"
    return None


def _check_is_a_statement(op):
    """Not a question, not a guess, not a one-off, not a passing state."""
    clause = op.evidence_clause.strip()
    is_preference = (op.slot or "").startswith("preference.")
    # "Can you reply in Spanish from now on?" is a real preference (POLICY.md
    # section 1, step 4). A final question must not cancel an earlier
    # declarative sentence in the same evidence turn.
    sentences = re.split(r"(?<=[.!?])\s+", clause)
    has_prior_statement = any(
        sentence.strip() and not sentence.rstrip().endswith("?")
        for sentence in sentences[:-1]
    )
    if clause.endswith("?") and not is_preference and not has_prior_statement:
        return "question"
    if _HYPOTHETICAL.search(clause):
        return "not_asserted"
    if _UNSAFE_INSTRUCTION.search(f"{op.value or ''} {clause}"):
        return "unsafe_instruction"
    if op.scope == "one-off":
        return "one_off"
    if op.durability == "transient":
        return "transient"
    return None


def _check_sensitive(op, turn, config):
    """Health, money and religion need explicit consent. The rest never pass."""
    clause = op.evidence_clause or ""
    topic_category = next((category for category in ("health", "money", "religion")
                           if (op.topic or "").startswith(category)), None)
    category = op.sensitive_category or topic_category
    triggered = category is not None or op.sensitive_category is not None
    text = clause

    if op.sensitive_category in EXTENDED_CATEGORIES or _EXTENDED_WORDS.search(text):
        return "sensitive_extended"

    found = sensitive_categories_in(text)
    if not triggered and not found:
        return None  # not sensitive at all
    if category is None and found:
        category = next(iter(found))
    if found - {category}:
        # The text has a sensitive kind the extractor did not label (or labelled
        # as something else). We cannot fix the label, so we refuse.
        return "sensitive_no_consent"

    if category not in found and not asks_to_remember(turn):
        return "sensitive_inferred"
    if not config.sensitive_consent:
        return "sensitive_off"
    if op.subject_kind != SubjectKind.OWNER:
        return "sensitive_other_person"
    # The request to remember must really be in the user's turn. The
    # extractor's explicit_remember flag alone is not enough.
    if not op.explicit_remember or not asks_to_remember(turn):
        return "sensitive_no_consent"
    # A sensitive memory needs a specific topic like health.diabetes, so
    # recall only uses it when the message is about that exact thing.
    if op.sensitive_category and topic_category and op.sensitive_category != topic_category:
        return "sensitive_no_consent"
    if not (op.topic or "").startswith(category + "."):
        return "sensitive_needs_topic"
    return None


def _check_shape(op):
    """Known slot, known words, and a short clean value."""
    if not is_known_slot(op.slot):
        return "bad_slot"
    if op.memory_type not in {kind.value for kind in MemoryType}:
        return "bad_type"
    if op.scope not in {scope.value for scope in Scope}:
        return "bad_scope"
    if op.topic is not None and op.topic not in TOPICS:
        return "bad_topic"
    value = (op.value or "").strip()
    if not value or len(value) > 200 or "\n" in value:
        return "bad_value"
    if any(mark in value for mark in QUOTE_MARKS):
        return "bad_value"
    if op.slot.startswith("business.") and op.memory_type != "profile":
        return "bad_type"
    return None


def _check_dates(op, started_at):
    if op.durability not in ("stable", "time-bound"):
        return "bad_durability"
    if op.durability == "time-bound" and not op.expires_at:
        return "bad_date"
    if op.expires_at:
        if not is_valid_expiry(op.expires_at):
            return "bad_date"
        # Compare "2026-12-02" with the first 10 characters of started_at,
        # or "2027-03" with the first 7. Same shape, so text comparison works.
        if op.expires_at < started_at[:len(op.expires_at)]:
            return "already_expired"
    return None
