"""Forgetting: from "forget my running unit" to rows that are really gone.

Used by `memory turn` (a chat message) and `memory forget` (the CLI). Both go
through handle_forget(), so they behave the same (SPEC.md sections 7 and 9).

What it does with a message:

  1. Find forget requests in it. This is plain pattern matching, no AI.
  2. Work out which stored memories each request points at. It reads only
     stored slot names, stored values and the memory IDs the caller says were
     just in play ("forget that").
  3. Exactly one thing is meant (or the request is a clear broad one like
     "forget everything about food"): delete it NOW, inside one transaction.
  4. Nothing matches, or it could mean several different things: delete
     NOTHING and ask which one.

The answer text is written only after the transaction has committed, so the
user is never told "deleted" for something that was not.

Nothing here remembers that something was forgotten (POLICY.md section 7).
The result lists the slots that were deleted so the caller can block them for
the rest of THIS conversation. That block lives in memory and is thrown away.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from . import db
from .policy import NOVEL_SLOTS, asks_whole_chat_opt_out, split_clauses
from .recall import is_expired, today

# What can happen to one forget request.
DELETED = "deleted"
NOTHING_STORED = "nothing_stored"  # "forget everything", but nothing was stored
CLARIFY = "clarify"                # nothing deleted; we need the user to say which

# Why we are asking (only when the status is CLARIFY).
NONE_FOUND = "none_found"  # nothing stored matches what they named
MULTIPLE = "multiple"      # more than one different thing matches
UNCLEAR = "unclear"        # we could not tell what they meant ("forget that" with no clue)

MAX_LISTED = 5
CATEGORY_WORDS = {"health", "money", "religion"}


@dataclass
class Candidate:
    memory_id: str
    slot: str
    value: str


@dataclass
class ForgetResult:
    status: str
    message: str                     # what to tell the user
    deleted: int = 0
    slots: list = field(default_factory=list)       # slots that lost a row
    categories: list = field(default_factory=list)  # sensitive categories wiped on purpose
    reason: str | None = None
    candidates: list = field(default_factory=list)  # Candidates we asked about

    @property
    def needs_clarification(self):
        return self.status == CLARIFY

    @property
    def blocked(self):
        """Slots and categories that must not be re-added in this conversation."""
        return set(self.slots) | set(self.categories)


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"[a-z0-9]+")

# Words that never help to find a memory.
_STOP_WORDS = {
    "a", "an", "the", "my", "mine", "our", "your", "me", "i", "im", "ive", "id", "ill",
    "we", "you", "it", "its", "is", "am", "are", "was", "were", "be", "been", "do", "did",
    "to", "of", "in", "on", "at", "for", "from", "and", "or", "with", "about", "regarding",
    "that", "this", "those", "these", "there", "what", "which", "who", "how", "so",
    "all", "any", "some", "every", "everything", "anything", "else", "please", "pls", "now",
    "just", "also", "already", "told", "said", "say", "mention", "mentioned", "tell",
    "know", "knew", "remember", "remembered", "save", "saved", "store", "stored", "keep",
    "kept", "have", "has", "had", "info", "information", "data", "detail", "details",
    "stuff", "thing", "things", "memory", "memories", "memorie", "record", "records",
    "note", "notes", "old", "previous", "former", "earlier", "current", "last", "new",
    "whole", "entire", "other", "own", "use", "avoid", "prefer", "like", "love", "hate",
    "want", "need", "dont", "not",
}
# Words that mean "all of it" ("forget all my memories").
_BROAD = re.compile(r"\b(?:all|everything|anything|every|whole|entire)\b")
_MEMORY_WORD = re.compile(r"\b(?:memory|memories)\b")

# A few words that mean the same thing in a user's message and in our slots.
_SAME_WORD = {
    "religious": "religion", "medical": "health", "financial": "money", "finance": "money",
    "kilometre": "km", "kilometer": "km",
}


def _plain(text):
    """Lowercase, plain quotes, no apostrophes ("don't" -> "dont", "Kavya's" -> "kavyas")."""
    text = unicodedata.normalize("NFKC", text).lower()
    for mark in "'\u2019\u2018\"\u201c\u201d":
        text = text.replace(mark, "")
    return text


def _stem(word):
    """Very light: drop a plural "s", then map a few same-meaning words.

    The same function is used on the user's words and on the stored words, so
    both sides always agree ("miles" and "mile" both become "mile").
    """
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return _SAME_WORD.get(word, word)


_STOP_STEMS = {_stem(word) for word in _STOP_WORDS} | _STOP_WORDS


def content_words(text):
    """The meaningful words of a piece of text, lightly normalised."""
    words = set()
    for raw in _TOKEN.findall(_plain(text)):
        stem = _stem(raw)
        if raw in _STOP_STEMS or stem in _STOP_STEMS:
            continue
        words.add(stem)
    return words


# Extra names a user may call a slot, beyond the words inside the slot itself.
SLOT_ALIASES = {
    "preference.language": {"reply", "response", "answer", "speak"},
    "preference.distance_unit": {"running", "measurement"},
    "preference.length": {"answer", "reply", "response", "brief", "short"},
    "preference.format": {"answer", "reply", "response", "bullet", "table", "list"},
    "preference.tone": {"answer", "reply", "response", "style"},
    "preference.explanation_level": {"explain", "simple", "style"},
    "preference.dietary_rule": {"diet"},
    "profile.location": {"city", "town", "home", "live"},
    "profile.occupation": {"job", "work", "profession", "career"},
    "profile.retirement_status": {"retired", "retire", "retirement"},
    "profile.languages": {"speak", "spoken"},
    "business.hours": {"opening", "open"},
    "business.offerings": {"menu", "product", "service"},
}


def entity_key(slot):
    """Rows that are about the same thing share a key.

    event.kavya_wedding.date and event.kavya_wedding.location are one wedding.
    The two novel slots are one novel.
    """
    if slot in NOVEL_SLOTS:
        return "project.novel"
    parts = slot.split(".")
    return ".".join(parts[:-1]) if len(parts) >= 3 else slot


def _vocabulary(row):
    """(naming words, topic words) of one stored memory.

    Naming words identify the memory itself: the words in its slot, the names
    users give that slot, and the words of its value. Topic words only say what
    area it belongs to: its namespace, topic, sensitive category and type.
    """
    slot = row["slot"]
    parts = slot.split(".")
    naming = content_words(" ".join(part.replace("_", " ") for part in parts[1:]))
    naming |= {_stem(alias) for alias in SLOT_ALIASES.get(slot, ())}
    naming |= content_words(row["value"])

    topical = {_stem(parts[0]), _stem(row["memory_type"])}
    for piece in (row["topic"] or "").split("."):
        if piece:
            topical.add(_stem(piece))
    if row["sensitive_category"]:
        topical.add(row["sensitive_category"])
    return naming, topical


# ---------------------------------------------------------------------------
# Finding forget requests in a message
# ---------------------------------------------------------------------------

@dataclass
class Request:
    kind: str                                  # "targets", "clause" or "pronoun"
    phrases: list = field(default_factory=list)  # what the user named, in their words


_VERB = re.compile(
    r"\b(?:forget|erase|delete|remove|wipe out|wipe|clear|stop remembering|"
    r"dont remember|do not remember)\b")
_WEAK_VERBS = {"erase", "delete", "remove", "wipe out", "wipe", "clear"}

# "delete", "remove" and "clear" are common words. They only count when the
# message is clearly about what we remember.
_MEMORY_CUE = re.compile(
    r"\b(?:memory|memories|remember|remembered|remembering|saved|stored|"
    r"know about me|about me|told you|you know)\b")
_MEMORY_TARGET_WORD = re.compile(
    r"\b(?:health|money|religion|food|diet|running|distance unit|unit|city|location|"
    r"address|language|preference|job search|occupation|retirement|novel|wedding|"
    r"business|birthday|anniversary|interest|miles|kilometres|kilometers|loan|"
    r"diabetes|allergy|allergies)\b")
_BROAD_TARGET = re.compile(r"\b(?:all|everything|anything|every|whole|entire)\b")
_NON_MEMORY_TARGET = re.compile(
    r"^\s*(?:(?:the|my)\s+)?(?:(?:last|first|next|previous)\s+)?"
    r"(?:paragraph|table|file|row|sentence|text|code|document|email|message|"
    r"section|line|column)\b")


def _is_clear_memory_target(after):
    cleaned = _tidy(after)
    if _NON_MEMORY_TARGET.search(cleaned):
        return False
    explicit_target = bool(re.search(r"\b(?:my|our)\b", cleaned))
    return bool(_MEMORY_TARGET_WORD.search(cleaned) and
                (explicit_target or _BROAD_TARGET.search(cleaned)))

# Things before "forget" that show it is NOT a request: "I forget my keys",
# "don't forget", "did you forget".
_DENY_BEFORE = re.compile(
    r"\b(?:i|we|they|he|she|you|always|often|sometimes|usually|never|not|dont|didnt|cant|"
    r"cannot|wont|doesnt|did|will|to|keep|kept|tend|tends)\s*$")
# ...unless it is a polite request: "can you forget", "I want you to forget".
_ALLOW_BEFORE = re.compile(
    r"(?:\b(?:can|could|would|will)\s+you|\b(?:want|like|need|ask|asking|wish|tell|telling)"
    r"\s+(?:you\s+)?to|\bplease|\bpls)\s*$")
_FILLER_ONLY = re.compile(
    r"(?:[\W_]+|please|pls|just|also|and|so|then|now|ok|okay|hey|well|oh|actually|anyway)*")

# A new request or a reason that follows the thing to forget:
# "forget my city, and what is a good dinner" / "forget my job search, I am staying".
_TRAILING = re.compile(
    r"\s*(?:,|;|\s-\s|\band\b|\bthen\b|\bbut\b|\bso\b)\s*(?:and\s+|also\s+|then\s+|but\s+|so\s+)*"
    r"(?:can|could|would|will|please|pls|what|whats|how|why|when|where|who|do|does|is|are|"
    r"give|tell|help|show|write|make|let|lets|now|thanks|thank)\b.*$"
    r"|\s*,\s*(?:and\s+)?(?:i|im|ive|id|ill|we|its|thats)\b.*$"
    r"|\s+(?:because|since|so that|so i|cause|cuz|coz)\b.*$")
_FILLER_END = re.compile(
    r"\s*\b(?:for me|right now|now|immediately|asap|please|pls|thanks|thank you|thx)\s*$")

_PRONOUN = re.compile(
    r"(?:that|this|those|these)(?:\s+(?:one|stuff|thing|info|information))?")
_THAT_CLAUSE = re.compile(r"(?:that|this)\s+((?:i|im|ive|id|my|we|our)\b.+)$")
_WHAT_I_TOLD = re.compile(
    r"(what|everything|anything|all)\s+(?:that\s+)?(?:i|we)\s+(?:\w+\s+){0,4}?"
    r"(?:about|regarding|on)\s+(.+)$")


def _tidy(rest):
    rest = rest.strip()
    rest = _TRAILING.sub("", rest)
    for _ in range(3):
        rest = _FILLER_END.sub("", rest)
    return rest.strip(" ,.;:!?-")


def _parse_rest(rest):
    """Turn the words after the verb into a Request (or None if it is not one)."""
    rest = _tidy(rest)
    rest = re.sub(r"^(?:about|regarding)\s+", "", rest)
    if re.fullmatch(r"it(?:\s+all)?", rest):
        return None  # "forget it": an idiom, not a request
    if re.match(r"(?:to|how|why|whether|if|when|where)\b", rest):
        return None  # "forget how to ...", "forget to ..."
    if not rest or _PRONOUN.fullmatch(rest):
        return Request("pronoun")
    match = _THAT_CLAUSE.match(rest)
    if match:
        return Request("clause", [match.group(1)])
    match = _WHAT_I_TOLD.match(rest)
    if match:
        prefix = "" if match.group(1) == "what" else "everything "
        return Request("targets", [prefix + match.group(2)])
    return Request("targets", [rest])


def _parse_clause(clause, assume_request):
    plain = _plain(clause)
    for match in _VERB.finditer(plain):
        verb = match.group(0)
        before = plain[:match.start()].rstrip()
        after = plain[match.end():]
        if verb in ("dont remember", "do not remember"):
            if not _FILLER_ONLY.fullmatch(before):
                continue  # "I don't remember my password" is not a request
        else:
            if _DENY_BEFORE.search(before) and not _ALLOW_BEFORE.search(before):
                continue
            if (verb in _WEAK_VERBS and not _MEMORY_CUE.search(after)
                    and not _is_clear_memory_target(after)):
                continue
        request = _parse_rest(after)
        if request:
            return request
    if assume_request:
        return _parse_rest(plain)  # `memory forget --text "my running unit"`
    return None


def parse_requests(text, assume_request=False):
    """The forget requests in a message, in order. [] if there are none."""
    requests = []
    for clause in split_clauses(text):
        if asks_whole_chat_opt_out(clause):
            continue  # "don't save this chat" is an opt-out, not a forget
        request = _parse_clause(clause, assume_request)
        if request:
            requests.append(request)
    return requests


def looks_like_forget(text):
    return bool(parse_requests(text))


# ---------------------------------------------------------------------------
# Working out what is meant
# ---------------------------------------------------------------------------

@dataclass
class _Resolution:
    kind: str                                   # "ok", "all", "none", "multiple", "unclear"
    rows: list = field(default_factory=list)
    category: str | None = None


def _resolve_phrase(rows, phrase, clause_form=False):
    """Which stored memories does one phrase point at?"""
    plain = _plain(phrase)
    broad = bool(_BROAD.search(plain))
    words = content_words(plain)

    if not words:
        if broad or _MEMORY_WORD.search(plain):
            return _Resolution("all")  # "everything", "all my memories"
        return _Resolution("unclear")

    if clause_form:
        # "that I hate cilantro": words like "hate" are not in any memory.
        known = set()
        for row in rows:
            naming, topical = _vocabulary(row)
            known |= naming | topical
        words &= known
        if not words:
            return _Resolution("none")

    # "forget my health information": every row of that sensitive category.
    if len(words) == 1 and next(iter(words)) in CATEGORY_WORDS:
        category = next(iter(words))
        matched = [row for row in rows if row["sensitive_category"] == category]
        return _Resolution("ok", matched, category) if matched else _Resolution("none")

    matches = []
    for row in rows:
        naming, topical = _vocabulary(row)
        if words <= naming | topical:
            matches.append((row, naming))
    if not matches:
        return _Resolution("none")

    chosen = [row for row, _ in matches]
    names_it = all(words & naming for _, naming in matches)
    groups = {entity_key(row["slot"]) for row in chosen}

    # A broad word ("everything about X"), a topic-only match ("my food stuff") or one
    # thing (one slot or entity) all mean: delete what matched. Several different
    # things named by their own words ("my location": home and business) means ask.
    if broad or not names_it or len(groups) == 1:
        return _Resolution("ok", chosen)
    return _Resolution("multiple", chosen)


_SPLIT_TARGETS = re.compile(r"\s*(?:,|;|&|\band\b|\bplus\b|\bas well as\b|\bor\b)\s*")


def _resolve_phrases(rows, phrase, clause_form):
    """Try the whole phrase first. If that finds nothing, try "A and B" as two."""
    whole = _resolve_phrase(rows, phrase, clause_form)
    if whole.kind != "none":
        return whole
    parts = [part for part in _SPLIT_TARGETS.split(_plain(phrase)) if part.strip()]
    if len(parts) < 2:
        return whole
    resolved = [_resolve_phrase(rows, part, clause_form) for part in parts]
    for item in resolved:
        if item.kind not in ("ok", "all"):
            return item  # one part failed: ask, delete nothing
    if any(item.kind == "all" for item in resolved):
        return _Resolution("all")
    merged = {}
    for item in resolved:
        for row in item.rows:
            merged[row["memory_id"]] = row
    categories = [item.category for item in resolved if item.category]
    return _Resolution("ok", list(merged.values()), categories[0] if categories else None)


@dataclass
class _Plan:
    rows: dict = field(default_factory=dict)  # memory_id -> row, to delete
    delete_everything: bool = False
    categories: set = field(default_factory=set)
    problem: tuple | None = None              # (reason, candidate rows)


def _plan(requests, every, active, refs):
    """Resolve every request against a snapshot. Stops at the first problem."""
    plan = _Plan()
    by_id = {row["memory_id"]: row for row in active}

    for request in requests:
        if request.kind == "pronoun":
            # "forget that": only the memory that was just in play, and only if
            # there is exactly one.
            candidates = [by_id[ref] for ref in refs if ref in by_id]
            if len(candidates) == 1:
                resolution = _Resolution("ok", candidates)
            elif candidates:
                resolution = _Resolution("multiple", candidates)
            else:
                resolution = _Resolution("unclear")
        else:
            resolution = _resolve_phrases(
                active, request.phrases[0], clause_form=request.kind == "clause")

        if resolution.kind == "all":
            plan.delete_everything = True
            plan.rows.update({row["memory_id"]: row for row in every})
        elif resolution.kind == "ok":
            plan.rows.update({row["memory_id"]: row for row in resolution.rows})
            if resolution.category:
                plan.categories.add(resolution.category)
        else:
            plan.problem = (resolution.kind if resolution.kind != "none" else NONE_FOUND,
                            resolution.rows)
            return plan
    return plan


# ---------------------------------------------------------------------------
# Doing it, and saying so
# ---------------------------------------------------------------------------

def _plural(count):
    return "memory" if count == 1 else "memories"


def _clarify_result(reason, rows):
    candidates = [Candidate(row["memory_id"], row["slot"], row["value"])
                  for row in rows[:MAX_LISTED]]
    if reason == MULTIPLE:
        lines = "\n".join(f"- {item.slot}: {item.value}" for item in candidates)
        more = "" if len(rows) <= MAX_LISTED else f"\n(and {len(rows) - MAX_LISTED} more)"
        message = ("That could mean more than one memory, so I have not deleted anything. "
                   f"Which of these do you mean?\n{lines}{more}")
    elif reason == NONE_FOUND:
        message = ("I do not have anything stored that matches that, so nothing was deleted. "
                   "Tell me what to forget in other words, or ask me to list what I remember.")
    else:
        message = ("I am not sure which memory you mean, so I have not deleted anything. "
                   "Tell me what to forget, for example \"forget my running unit\".")
    return ForgetResult(CLARIFY, message, reason=reason, candidates=candidates)


def handle_forget(conn, user_id, text, prior_turn_refs=(), as_of=None, assume_request=False):
    """Find forget requests in `text` and carry them out.

    Returns None if the text has no forget request. Otherwise a ForgetResult.
    Resolving and deleting happen in ONE transaction, so what we resolve is
    what we delete. If the database raises, nothing is claimed.

    prior_turn_refs: memory IDs that were in play in the last turn. They are
    what "forget that" can point at.
    assume_request: the CLI `forget` command. The whole text is the target,
    even without the word "forget".
    """
    requests = parse_requests(text, assume_request=assume_request)
    if not requests:
        return None
    as_of = as_of or today()
    refs = list(dict.fromkeys(ref for ref in prior_turn_refs if isinstance(ref, str)))

    with db.transaction(conn):
        purged = db.purge_expired(conn, as_of)
        every = db.list_memories(conn, user_id)
        active = [row for row in every if not is_expired(row, as_of)]
        plan = _plan(requests, every, active, refs)
        if plan.problem:
            deleted = 0
        elif plan.delete_everything:
            deleted = db.delete_all(conn, user_id)
        else:
            deleted = db.delete_memories(conn, user_id, list(plan.rows))
    # The transaction has committed. Only now do we say anything about it.

    if deleted or purged:
        db.scrub(conn)

    if plan.problem:
        return _clarify_result(*plan.problem)

    if plan.delete_everything and not deleted:
        return ForgetResult(NOTHING_STORED, "I did not have anything stored for you, "
                                            "so there was nothing to delete.")
    slots = sorted({row["slot"] for row in plan.rows.values()})
    if plan.delete_everything:
        message = f"Done. I deleted everything I had stored ({deleted} {_plural(deleted)})."
    else:
        shown = ", ".join(slots[:MAX_LISTED]) + (", ..." if len(slots) > MAX_LISTED else "")
        message = f"Done. I deleted {deleted} {_plural(deleted)} ({shown}). It is gone now."
    return ForgetResult(DELETED, message, deleted=deleted, slots=slots,
                        categories=sorted(plan.categories))
