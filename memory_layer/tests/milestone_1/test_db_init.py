import sqlite3

import pytest

from memory_layer import db


def test_connect_creates_a_clean_schema_with_foreign_keys_on(tmp_path):
    path = tmp_path / "fresh.sqlite"
    conn = db.connect(path)
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        assert tables == {"memories", "processed_conversations"}
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert [row[1] for row in conn.execute(
            "PRAGMA table_info(processed_conversations)")] == ["conversation_id"]
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM processed_conversations").fetchone()[0] == 0
    finally:
        conn.close()


def test_memory_provenance_requires_a_ledger_conversation(tmp_path):
    conn = db.connect(tmp_path / "fresh.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction(conn):
                conn.execute(
                    """INSERT INTO memories (
                        memory_id,user_id,slot,value,value_key,memory_type,subject_kind,
                        scope,durability,source_conversation_id,source_started_at,created_at,updated_at
                    ) VALUES ('m1','u1','profile.location','Lives in Pune','',
                        'profile','owner','topic-scoped','stable','missing','2026-10-01',
                        '2026-10-01','2026-10-01')""")
    finally:
        conn.close()


def test_time_bound_rows_require_expiry_and_expiry_is_enforced(tmp_path):
    conn = db.connect(tmp_path / "fresh.sqlite")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction(conn):
                db.mark_processed(conn, "c1")
                conn.execute(
                    """INSERT INTO memories (
                        memory_id,user_id,slot,value,value_key,memory_type,subject_kind,
                        scope,durability,source_conversation_id,source_started_at,created_at,updated_at
                    ) VALUES ('m1','u1','event.exam','Exam','',
                        'event','owner','global','time-bound','c1','2026-10-01',
                        '2026-10-01','2026-10-01')""")
    finally:
        conn.close()
