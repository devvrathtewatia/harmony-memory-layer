"""The offline extractor: replays an answer that was recorded from a real run.

Each fixture is a file named after the conversation ID, like c01.json:

    {"provenance": {...}, "response": {"conversation_opt_out": ..., "operations": [...]}}

It never makes a network call and needs no API key. The recorded answer goes
through the same shape check as a live one.
"""

import json
import re
import os
import tempfile
from datetime import datetime
from pathlib import Path

from .extractor import Extractor, failed_result, invalid_result, result_from_response
from .paths import FIXTURE_DIR
from .providers import PROMPT_VERSION

# Conversation IDs become file names, so only plain characters are allowed.
# This stops an ID like "../secret" from reading some other file.
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROVENANCE_FIELDS = {"provider", "model", "prompt_version", "captured_at", "case_id"}


def record_fixture(folder, conversation_id, result, *, provider, model,
                   prompt_version, captured_at):
    """Write a successful provider result without persisting the conversation.

    This records structured operations only. Callers must pass a timestamp
    from the provider run; this helper never fabricates provider provenance.
    """
    if not _SAFE_ID.fullmatch(conversation_id):
        raise ValueError("invalid fixture case ID")
    if result.conversation_id != conversation_id or result.status != "ok":
        raise ValueError("only a successful result for this case can be recorded")
    values = (provider, model, prompt_version, captured_at)
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("fixture provenance fields must be non-empty strings")
    try:
        parsed_time = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("captured_at must be an ISO 8601 timestamp") from error
    if parsed_time.tzinfo is None:
        raise ValueError("captured_at must include a timezone")

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{conversation_id}.json"
    record = {
        "provenance": {
            "provider": provider,
            "model": model,
            "prompt_version": prompt_version,
            "captured_at": captured_at,
            "case_id": conversation_id,
            "mode": result.provenance_mode,
        },
        "response": {
            "conversation_opt_out": result.conversation_opt_out,
            "operations": [operation.__dict__ for operation in result.operations],
        },
    }
    fd, temporary = tempfile.mkstemp(prefix=f".{conversation_id}-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


class FixtureExtractor(Extractor):
    name = "fixture"

    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else FIXTURE_DIR

    def extract(self, conversation, existing_slot_summaries, config):
        conversation_id = conversation.conversation_id
        if not _SAFE_ID.match(conversation_id):
            return failed_result(conversation, "no_fixture")
        path = self.folder / f"{conversation_id}.json"
        if not path.is_file():
            return failed_result(conversation, "no_fixture")

        try:
            recorded = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(recorded, dict) or set(recorded) != {"provenance", "response"}:
                raise ValueError
            provenance = recorded["provenance"]
            if (not isinstance(provenance, dict)
                    or set(provenance) not in (_PROVENANCE_FIELDS, _PROVENANCE_FIELDS | {"mode"})
                    or provenance.get("case_id") != conversation_id
                    or any(not isinstance(provenance.get(key), str) or not provenance[key]
                           for key in _PROVENANCE_FIELDS)):
                raise ValueError
            capture_time = datetime.fromisoformat(provenance["captured_at"].replace("Z", "+00:00"))
            if capture_time.tzinfo is None:
                raise ValueError
            answer = recorded["response"]
            if provenance["prompt_version"] != PROMPT_VERSION:
                return failed_result(conversation, "stale_fixture_re_record_required")
        except (OSError, ValueError, KeyError, TypeError):
            return invalid_result(conversation, "bad_fixture")

        return result_from_response(conversation, answer)
