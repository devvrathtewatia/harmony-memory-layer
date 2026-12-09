"""The SQLite database: the two tables and the small queries the rest of the code uses.

There are only two tables (SPEC.md section 3):
  memories                 - one row per thing we remember
  processed_conversations  - just the IDs of conversations we already read

Nothing else is stored. No chat text, no extractor answers, no history of
deleted values.
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from .models import SlotSummary
from .paths import DEFAULT_DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    memory_id              TEXT PRIMARY KEY,
    user_id                TEXT NOT NULL,
    slot                   TEXT NOT NULL,
    value                  TEXT NOT NULL,
    -- '' for slots that hold one value (like location).
    -- The lowercased value for slots that hold a list (like dietary rules).
    value_key              TEXT NOT NULL,
    memory_type            TEXT NOT NULL CHECK (memory_type IN
                               ('preference', 'profile', 'relationship', 'project',
                                'goal', 'event', 'deadline')),
    subject_kind           TEXT NOT NULL CHECK (subject_kind IN
                               ('owner', 'adult_close_person', 'task_contact', 'project_entity')),
    scope                  TEXT NOT NULL CHECK (scope IN
                               ('global', 'topic-scoped', 'project-scoped')),
    topic                  TEXT,
    sensitive_category     TEXT CHECK (sensitive_category IN ('health', 'money', 'religion')),
    sensitive              INTEGER NOT NULL DEFAULT 0,
    consent                TEXT NOT NULL DEFAULT 'none' CHECK (consent IN ('none', 'explicit')),
    durability             TEXT NOT NULL CHECK (durability IN ('stable', 'time-bound')),
    expires_at             TEXT,
    source_conversation_id TEXT NOT NULL,
    source_started_at      TEXT NOT NULL,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    -- A sensitive memory must have a category and explicit consent.
    -- A normal memory must have neither.
    CHECK (
        (sensitive = 0 AND sensitive_category IS NULL AND consent = 'none')
        OR (sensitive = 1 AND sensitive_category IS NOT NULL AND consent = 'explicit'
            AND subject_kind = 'owner' AND topic IS NOT NULL)
    ),
    CHECK (durability != 'time-bound' OR expires_at IS NOT NULL),
    FOREIGN KEY (source_conversation_id) REFERENCES processed_conversations (conversation_id)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX IF NOT EXISTS memories_by_user ON memories (user_id, slot);
CREATE UNIQUE INDEX IF NOT EXISTS one_row_per_slot
    ON memories (user_id, slot, scope, COALESCE(topic, ''), value_key);
CREATE INDEX IF NOT EXISTS memories_by_expiry ON memories (expires_at);

CREATE TABLE IF NOT EXISTS processed_conversations (
    conversation_id TEXT PRIMARY KEY
);
"""


def connect(path=DEFAULT_DB):
    """Open the database and create the tables if they are not there yet.

    isolation_level=None means SQLite does not start transactions on its own.
    We start and finish them ourselves with transaction() below, so it is
    always clear what gets saved together.
    """
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # Deleted rows are overwritten with zeros instead of just being marked free,
    # so a forgotten value does not linger inside the database file.
    conn.execute("PRAGMA secure_delete = ON")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn):
    """Everything inside a `with transaction(conn):` block is saved together,
    or not at all if something goes wrong."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- The processed-conversations ledger ----

def is_processed(conn, conversation_id):
    row = conn.execute(
        "SELECT 1 FROM processed_conversations WHERE conversation_id = ?",
        (conversation_id,)).fetchone()
    return row is not None


def mark_processed(conn, conversation_id):
    conn.execute("INSERT INTO processed_conversations (conversation_id) VALUES (?)",
                 (conversation_id,))


# ---- Reading memories ----

def slot_summaries(conn, user_id):
    """Only slot names, never values. This is all we tell the extractor."""
    rows = conn.execute(
        "SELECT DISTINCT slot, scope, topic FROM memories WHERE user_id = ? ORDER BY slot",
        (user_id,)).fetchall()
    return [SlotSummary(row["slot"], row["scope"], row["topic"]) for row in rows]


def adult_slots(conn, user_id):
    """Slots already stored about an adult close person.

    A later chat may update these without repeating why we know the person
    is an adult (for example c25 adds the speech task to Kavya's wedding).
    """
    rows = conn.execute(
        "SELECT slot FROM memories WHERE user_id = ? AND subject_kind = 'adult_close_person'",
        (user_id,)).fetchall()
    return {row["slot"] for row in rows}


def find_memory(conn, user_id, slot, value_key, scope=None, topic=None):
    if scope is None:
        return conn.execute(
            "SELECT * FROM memories WHERE user_id = ? AND slot = ? AND value_key = ?",
            (user_id, slot, value_key)).fetchone()
    return conn.execute(
        "SELECT * FROM memories WHERE user_id = ? AND slot = ? AND value_key = ? "
        "AND scope = ? AND COALESCE(topic, '') = COALESCE(?, '')",
        (user_id, slot, value_key, scope, topic)).fetchone()


def list_memories(conn, user_id):
    rows = conn.execute(
        "SELECT * FROM memories WHERE user_id = ? ORDER BY memory_type, slot, created_at",
        (user_id,)).fetchall()
    return [dict(row) for row in rows]


# ---- Changing memories ----

def insert_memory(conn, row):
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO memories ({columns}) VALUES ({marks})", list(row.values()))


def delete_memory(conn, memory_id):
    return conn.execute("DELETE FROM memories WHERE memory_id = ?", (memory_id,)).rowcount


def delete_slot(conn, user_id, slot, value_key=None, scope=None, topic=None):
    """Delete every row in a slot, or just one value of a list slot."""
    if value_key is None:
        cursor = conn.execute(
            "DELETE FROM memories WHERE user_id = ? AND slot = ? "
            "AND (? IS NULL OR scope = ?) AND (? IS NULL OR COALESCE(topic, '') = COALESCE(?, ''))",
            (user_id, slot, scope, scope, topic, topic))
    else:
        cursor = conn.execute(
            "DELETE FROM memories WHERE user_id = ? AND slot = ? AND value_key = ? "
            "AND (? IS NULL OR scope = ?) AND (? IS NULL OR COALESCE(topic, '') = COALESCE(?, ''))",
            (user_id, slot, value_key, scope, scope, topic, topic))
    return cursor.rowcount


def delete_category(conn, user_id, category):
    """For "forget all my health information"."""
    cursor = conn.execute(
        "DELETE FROM memories WHERE user_id = ? AND sensitive_category = ?",
        (user_id, category))
    return cursor.rowcount


def delete_memory_for_user(conn, user_id, memory_id):
    """Delete one memory, but only if it belongs to this user.

    Returns how many rows were removed (0 or 1). Another user's memory ID
    never matches, so it cannot be deleted by mistake.
    """
    cursor = conn.execute(
        "DELETE FROM memories WHERE user_id = ? AND memory_id = ?", (user_id, memory_id))
    return cursor.rowcount


def delete_memories(conn, user_id, memory_ids):
    """Delete several of this user's memories by ID. Returns the row count."""
    total = 0
    for memory_id in memory_ids:
        total += delete_memory_for_user(conn, user_id, memory_id)
    return total


def delete_all(conn, user_id):
    """Delete every memory of one user. The processed-conversations ledger stays."""
    return conn.execute("DELETE FROM memories WHERE user_id = ?", (user_id,)).rowcount


def scrub(conn):
    """After a committed delete, push the change out of the write-ahead log.

    With WAL mode, the old page can still sit in the -wal file until a
    checkpoint. TRUNCATE copies the new pages into the database file and
    empties the log. A busy checkpoint is an error: callers must not claim
    that the value is gone from storage unless SQLite confirms the scrub.
    """
    try:
        result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        raise
    if result is not None and result[0] != 0:
        raise sqlite3.OperationalError("could not checkpoint the WAL after deletion")


def purge_expired(conn, as_of):
    """Delete memories whose end date has passed.

    as_of is a date like "2026-12-09". expires_at is either a full date
    ("2026-12-02") or a month ("2027-03"). Dates in this shape sort the same
    way as text, so a plain text comparison is enough:
      "2026-12-02" < "2026-12-09"  -> expired
      "2027-03"    < "2026-12"     -> not expired
    A memory is still good on its last day; it goes the day after.
    """
    cursor = conn.execute(
        """
        DELETE FROM memories
        WHERE expires_at IS NOT NULL
          AND ((length(expires_at) = 10 AND expires_at < ?)
            OR (length(expires_at) = 7 AND expires_at < ?))
        """,
        (as_of[:10], as_of[:7]))
    return cursor.rowcount
