"""The `memory` command line.

Commands: init, ingest, list, delete, forget, turn, eval, record-fixtures, demo.

The CLI trusts the --user it is given. A real system gets the user ID from
whatever signed the person in (SPEC.md section 1), so this is a demo tool and
not a security boundary on its own.
"""

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import db, service
from .evaluation import (evaluate, fixture_extractor, make_provider,
                         record_provider_fixtures, run_demo as execute_demo)
from .extractor import ConfigError
from .fallback import RuleBasedExtractor
from .ingest import FAILED, ingest_file, summarize
from .paths import DATASET, EXPECTED_MEMORIES, FIXTURE_DIR, NEW_CASES

DEFAULT_DB = str(db.DEFAULT_DB)


def _as_of_date(text):
    """argparse type for --as-of: a real date like 2026-11-30."""
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError("must be a date like 2026-11-30") from None
    return text


def _plural(count):
    return "memory" if count == 1 else "memories"


def run_init(args):
    is_new = not Path(args.db).exists() if args.db != ":memory:" else True
    conn = db.connect(args.db)
    # connect() creates the schema when it opens a new database.
    conn.close()
    if is_new:
        print(f"Created a new database at {args.db}")
    else:
        print(f"Database at {args.db} is already set up. Nothing changed.")
    return 0


# ---- list ----

def format_memory(number, memory):
    if memory["sensitive_category"]:
        flag = f"sensitive ({memory['sensitive_category']}, consent: {memory['consent']})"
    else:
        flag = "not sensitive"
    where = memory["scope"] + (f"/{memory['topic']}" if memory["topic"] else "")
    lines = [
        f"[{number}] {memory['value']}",
        f"    id: {memory['memory_id']}",
        f"    type: {memory['memory_type']}   slot: {memory['slot']}   scope: {where}",
        f"    about: {memory['subject_kind']}   {memory['durability']}"
        + (f", until {memory['expires_at']}" if memory["expires_at"] else ""),
        f"    stored: {memory['created_at']}   updated: {memory['updated_at']}",
        f"    source: conversation {memory['source_conversation_id']}"
        f" (started {memory['source_started_at']})",
        f"    {flag}",
    ]
    return "\n".join(lines)


def run_list(args):
    conn = db.connect(args.db)
    try:
        memories = service.list_memories(conn, args.user, args.as_of)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(memories, indent=2, ensure_ascii=False))
    elif not memories:
        print("No memories are stored for this user.")
    else:
        print(f"{len(memories)} {_plural(len(memories))} stored:\n")
        print("\n\n".join(format_memory(n, m) for n, m in enumerate(memories, start=1)))
    return 0


# ---- delete ----

def run_delete(args):
    conn = db.connect(args.db)
    try:
        if args.all:
            count = service.delete_all_memories(conn, args.user)
            if count:
                print(f"Deleted all {count} {_plural(count)} for this user.")
            else:
                print("Nothing to delete: no memories are stored for this user.")
            return 0
        count = service.delete_memory(conn, args.user, args.memory_id)
    finally:
        conn.close()
    if not count:
        print("error: this user has no memory with that ID. Nothing was deleted.",
              file=sys.stderr)
        return 1
    print("Deleted 1 memory.")
    return 0


# ---- forget ----

def run_forget(args):
    if not args.text.strip():
        print("error: --text is empty. Say what to forget.", file=sys.stderr)
        return 1
    conn = db.connect(args.db)
    try:
        result = service.forget(conn, args.user, args.text, args.conversation)
    finally:
        conn.close()
    # A question back to the user is a normal outcome, so the exit code is 0.
    print(result.message)
    return 0


# ---- turn ----

def run_turn(args):
    conn = db.connect(args.db)
    try:
        result = service.prepare_turn(
            conn, args.user, args.text, args.conversation,
            prior_turn_refs=args.ref or (), as_of=args.as_of)
    finally:
        conn.close()
    if result.forget:
        print(f"Forget: {result.message}")
    if result.opt_out:
        print("Opt-out: this conversation will not be saved.")
    count = len(result.memory_ids)
    print(f"Context ({count} {_plural(count)}, about {result.tokens} tokens):")
    print(result.context if result.context else "(nothing relevant)")
    return 0


def _selected_extractor(name):
    if name == "groq":
        return make_provider()
    if name == "fixture":
        return fixture_extractor()
    return RuleBasedExtractor()


def run_ingest(args):
    conn = db.connect(args.db)
    try:
        outcomes = ingest_file(conn, args.file, _selected_extractor(args.extractor),
                               as_of=args.as_of, only_user=args.user)
    finally:
        conn.close()
    # Counts and conversation IDs only, never memory text.
    print(json.dumps(summarize(outcomes), sort_keys=True))
    return 1 if any(outcome.status == FAILED for outcome in outcomes) else 0


def run_eval(args):
    result = evaluate(_selected_extractor(args.extractor), dataset=args.dataset,
                      new_cases=args.new_cases, expected=args.expected, as_of=args.as_of,
                      details=args.details)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("passed") else 1


def run_record_fixtures(args):
    result = record_provider_fixtures(dataset=args.dataset, new_cases=args.new_cases,
                                      out=args.out, provider=make_provider(), force=args.force)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 1


def run_demo(args):
    result = execute_demo(_selected_extractor(args.extractor), dataset=args.dataset,
                          as_of=args.as_of)
    # This is a deliberate local demo of recall and forgetting. Eval and fixture
    # commands remain content-free.
    if result.get("before_context"):
        print("Recall before forget:")
        print(result["before_context"])
    print(f"Forget result: {result.get('forget_status', 'failed')}")
    print("Recall after forget:")
    print(result.get("after_context", ""))
    if result.get("failed_ids"):
        print("Failed conversation IDs: " + ", ".join(result["failed_ids"]))
    return 0 if result.get("passed") else 1


# ---- the parser ----

def _add_db(command):
    command.add_argument("--db", default=DEFAULT_DB,
                         help=f"database file (default: {DEFAULT_DB})")


def build_parser():
    parser = argparse.ArgumentParser(prog="memory", description="Memory layer")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create the database")
    _add_db(init)
    init.set_defaults(handler=run_init)

    ingest = commands.add_parser("ingest", help="read finished conversations from a .jsonl file")
    ingest.add_argument("file", help="a .jsonl file of conversations")
    ingest.add_argument("--extractor", choices=("groq", "fixture", "rules"), default="groq")
    ingest.add_argument("--user", help="only ingest this user's conversations")
    ingest.add_argument("--as-of", type=_as_of_date,
                        help="date for expiry, YYYY-MM-DD (default: today)")
    _add_db(ingest)
    ingest.set_defaults(handler=run_ingest)

    listing = commands.add_parser("list", help="show everything remembered about a user")
    listing.add_argument("--user", required=True, help="user ID")
    listing.add_argument("--json", action="store_true", help="print JSON")
    listing.add_argument("--as-of", type=_as_of_date, help="date for expiry, YYYY-MM-DD")
    _add_db(listing)
    listing.set_defaults(handler=run_list)

    delete = commands.add_parser("delete", help="delete one memory, or all of them")
    delete.add_argument("--user", required=True, help="user ID")
    which = delete.add_mutually_exclusive_group(required=True)
    which.add_argument("--memory-id", help="the memory to delete (see `memory list`)")
    which.add_argument("--all", action="store_true", help="delete every memory of this user")
    _add_db(delete)
    delete.set_defaults(handler=run_delete)

    forget = commands.add_parser("forget", help='forget by description, like "my running unit"')
    forget.add_argument("--user", required=True, help="user ID")
    forget.add_argument("--text", required=True, help="what to forget")
    forget.add_argument("--conversation", help="conversation ID")
    _add_db(forget)
    forget.set_defaults(handler=run_forget)

    turn = commands.add_parser("turn", help="prepare one chat message: forget + recall")
    turn.add_argument("--user", required=True, help="user ID")
    turn.add_argument("--text", required=True, help="the user's message")
    turn.add_argument("--conversation", help="conversation ID")
    turn.add_argument("--as-of", type=_as_of_date, help="date for expiry, YYYY-MM-DD")
    turn.add_argument("--ref", action="append",
                      help="memory ID used in the previous turn; what 'forget that' points at "
                           "(repeat for several)")
    _add_db(turn)
    turn.set_defaults(handler=run_turn)

    evaluation = commands.add_parser("eval", help="evaluate extraction and hard rules")
    evaluation.add_argument("--extractor", choices=("groq", "fixture", "rules"),
                            default="groq")
    evaluation.add_argument("--dataset", default=str(DATASET))
    evaluation.add_argument("--new-cases", default=str(NEW_CASES))
    evaluation.add_argument("--expected", default=str(EXPECTED_MEMORIES),
                            help=argparse.SUPPRESS)
    evaluation.add_argument("--as-of", type=_as_of_date, default="2026-10-03")
    evaluation.add_argument("--details", action="store_true",
                            help="show content-free operation signatures and rejection reasons")
    evaluation.set_defaults(handler=run_eval)

    record = commands.add_parser("record-fixtures", help="record real provider responses")
    record.add_argument("--provider", choices=("groq",), default="groq")
    record.add_argument("--dataset", default=str(DATASET))
    record.add_argument("--new-cases", default=str(NEW_CASES))
    record.add_argument("--out", default=str(FIXTURE_DIR))
    record.add_argument("--force", action="store_true", help="record even when a current fixture exists")
    record.set_defaults(handler=run_record_fixtures)

    demo = commands.add_parser("demo", help="run the scripted recall and forget demo")
    demo.add_argument("--extractor", choices=("groq", "fixture"), default="fixture")
    demo.add_argument("--dataset", default=str(DATASET))
    demo.add_argument("--as-of", type=_as_of_date, default="2026-11-30")
    demo.set_defaults(handler=run_demo)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except (sqlite3.Error, ValueError, ConfigError, OSError) as error:
        # The messages for these never contain memory text.
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
