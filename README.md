# harmony-memory-layer

A small, privacy-first **memory layer** for a chat assistant. It reads finished
conversations, decides what is worth remembering about the user, stores it in
SQLite, and hands the assistant a short list of relevant memories before each
reply. Users can see, delete and forget anything.

The design goal is simple: **the AI proposes, plain code decides.** A language
model suggests what to remember, but every suggestion passes through a
deterministic validator that can only say no. Recall, forgetting and deletion
use no network and no AI at all.

- Full design: [`SPEC.md`](SPEC.md)
- What may and may not be remembered: [`POLICY.md`](POLICY.md)
- Assignment brief: [`brief.pdf`](brief.pdf)
- Sample data: [`conversations.jsonl`](conversations.jsonl)

---

## How it works

```
 finished chat                    chat turn (user waiting)
      |                                  |
      v                                  v
  INGEST                            PREPARE TURN
  1. opt-out?  -> stop, write nothing    1. "forget ..." / opt-out? (patterns)
  2. already processed? -> skip          2. RECALL: one SQLite query + scoring
  3. EXTRACTOR proposes operations       3. return memory text for the prompt
  4. VALIDATOR checks each one
  5. one transaction: apply, purge
     expired, write ledger ID
```

### Extractors (they only propose)

| Extractor | File | Use |
|-----------|------|-----|
| Groq (`openai/gpt-oss-20b`) | `providers.py` | The real extractor. Strict JSON schema, bounded retries on rate limits. |
| Fixture | `fixtures.py` | Replays recorded Groq answers. Offline, no API key, used for tests and the demo. |
| Rules | `fallback.py` | Careful regex patterns. Stays quiet when unsure. No AI. |

All three return the same `ExtractorResult`, and `extractor.py` checks the
shape of every answer. If a call fails, nothing is written and the
conversation can be retried later.

### Validator (it only rejects)

`policy.py` implements `check_operation()`. It never rewrites or invents a
proposal. It rejects, with a short reason word, things such as:

- facts about children, or about someone whose age is unknown
- credentials and other secrets
- health, money and religion unless the user explicitly asked to remember
  that exact fact
- other sensitive categories (always rejected)
- quotes, hypotheticals, questions, one-off requests and bad evidence
- anything from a chat where someone else is using the account

### Recall

`recall.py` is local and fast. It detects topics from a fixed word list,
drops expired and gated sensitive memories, scores the rest, drops stored
preferences that the current message overrides ("answer in km"), and fills a
token budget (400 max) with the best matches.

### Forgetting

`forget.py` turns "forget my running unit" into rows that are actually gone.
One clear match is deleted immediately in a transaction. No match, or
several, deletes nothing and asks which one. The WAL is checkpointed after
deletes so values do not linger on disk. Nothing records *that* something was
forgotten.

---

## Privacy properties

- Only structured memories are stored. **No chat text, no extractor answers,
  no history of deleted values.**
- The ledger (`processed_conversations`) holds conversation IDs only.
- A "don't save this chat" request means no writes at all, not even the ID.
- Extractors see slot names only, never stored values.
- Every query is scoped by `user_id`.
- `secure_delete` is on, deletes are real (no archive), and expired memories
  are purged, not just hidden.
- CLI output for `ingest`, `eval` and `record-fixtures` is content-free:
  counts and IDs only.
- Recorded fixtures contain structured operations only, and a response that
  repeats a credential is never recorded.

---

## Project layout

```
memory_layer/
  cli.py          the `memory` command line
  service.py      list / delete / forget / prepare_turn as plain functions
  ingest.py       finished conversations -> stored memories
  policy.py       the validator and hard rules
  recall.py       choose memories for one message
  forget.py       forget-by-description
  db.py           SQLite schema and small queries
  models.py       memory record, enums, topics
  extractor.py    extractor interface and answer shape check
  providers.py    Groq extractor
  fixtures.py     recorded-answer extractor
  fallback.py     rule-based extractor
  evaluation.py   eval harness, fixture recording, demo
  try_groq.py     one real call to check your API key
  paths.py        project paths
tests/            tests, expected memories, new cases, recorded fixtures
```

---

## Setup

Requires Python 3.11+ (the code uses `StrEnum`).

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
```

The Groq extractor needs a key. Fixture and rules modes do not.

```bash
export GROQ_API_KEY=your_key_here
memory-try-groq        # one real call on an invented chat
```

From a source checkout you can use `python -m memory_layer.try_groq` and
`python -m memory_layer.cli` instead of the installed commands.

---

## Usage

Every command accepts `--db PATH` (default: `memory.db` in the project root).
`--as-of YYYY-MM-DD` sets the date used for expiry.

```bash
# create the database
memory init

# ingest finished conversations (extractor: groq | fixture | rules)
memory ingest conversations.jsonl --extractor fixture --as-of 2026-10-03
memory ingest conversations.jsonl --extractor fixture --user u1

# see everything stored for a user
memory list --user u1
memory list --user u1 --json

# delete one memory, or all of a user's memories
memory delete --user u1 --memory-id <id>
memory delete --user u1 --all

# forget by description
memory forget --user u1 --text "my running unit"

# prepare one chat message: forget + recall
memory turn --user u1 --text "Plan my long run, give me distances"
memory turn --user u1 --text "forget that" --ref <memory-id>

# evaluate extraction and the hard rules
memory eval --extractor fixture
memory eval --extractor fixture --details

# record fresh Groq answers as fixtures (needs GROQ_API_KEY)
memory record-fixtures
memory record-fixtures --force

# scripted recall + forget demo
memory demo --extractor fixture
```

The CLI trusts the `--user` it is given. A real system gets the user ID from
whatever signed the person in, so this is a demo tool, not a security
boundary.

### Input format

`conversations.jsonl` has one conversation per line:

```json
{"user_id": "u1", "conversation_id": "c01", "started_at": "2026-10-02T09:14:00+05:30",
 "messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
```

Conversations are processed oldest first (by `started_at` in UTC). A late
conversation cannot overwrite a newer stored value.

### Exit codes

`0` success, `1` failure. `eval` and `record-fixtures` exit `1` when they do
not pass, and `ingest` exits `1` if any conversation failed.

---

## Evaluation and fixtures

`memory eval` runs every case in `conversations.jsonl` and `tests/new_cases.json`
through ingest and compares the applied operations with
`tests/expected_memories.json`. It also checks that no child, credential or
unconsented sensitive data was persisted.

Fixtures in `tests/fixtures/provider/` are real Groq answers recorded per
conversation ID, tagged with the model and `PROMPT_VERSION`. If the prompt
version changes, old fixtures are reported as **stale** and must be re-recorded
with `memory record-fixtures`. Only change `PROMPT_VERSION` when the prompt
text actually changes.

Run the test suite with:

```bash
python -m pytest
```

---

## Design decisions

- **Propose / decide split.** The model is untrusted. Policy lives in
  readable, testable Python.
- **Two tables only.** `memories` and `processed_conversations`.
- **One transaction per conversation.** Apply, expire and mark processed
  together, or not at all.
- **Failure leaves no trace.** A failed extraction writes nothing, so the
  conversation is retried later.
- **Last statement wins.** Operations apply in the order the user said them.
- **Deterministic recall.** Same input, same output, no network.
- **Replace, don't archive.** Updating a slot deletes the old value.

## Known limitations

- Topic detection uses a fixed keyword list with no stemming.
- Recall tokens are estimated by a conservative byte count, not a real
  tokenizer.
- Forget and opt-out detection use patterns and will miss unusual phrasing.
- Extraction quality depends on the model and prompt. See `memory eval
  --details` for current mismatches.
- Conversation state for open chats is held in process memory only.