"""The real extractor: asks Groq (openai/gpt-oss-20b) to read one conversation.

Rules from SPEC.md section 6:
  - Retry rate limits a bounded number of times inside the call.
  - The answer must follow a strict JSON schema.
  - If the call fails, we write nothing and the conversation stays unprocessed.
  - Assistant turns are only context. They are never evidence.
"""

import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from .extractor import (
    ConfigError,
    Extractor,
    failed_result,
    invalid_result,
    response_schema,
    result_from_response,
    parse_response,
    BadResponse,
)
from .models import TOPICS

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "openai/gpt-oss-20b"
PROMPT_VERSION = "v6"

TIMEOUT_SECONDS = 45
# The spec's cost estimate assumed 250 output tokens. This model "thinks" before
# it answers and those tokens count too, so the limit is higher. Check the real
# token counts after your first call (see memory_layer/try_groq.py).
MAX_OUTPUT_TOKENS = 2000

# Keep what we send small.
MAX_TURNS = 30
MAX_TURN_CHARS = 800

SYSTEM_PROMPT = f"""Extract lasting owner memories from this chat. Reply only with schema-valid JSON.
Evidence_clause must be copied exactly from the user's turn; evidence_turn counts user turns from 1. Assistant text is context only. Quotes, pasted material and code are not user facts. Never store anyone under 18, credentials, or health/money/religion without an explicit request to remember that exact fact; then set explicit_remember=true and sensitive_category. Never store other people's sensitive facts. Example: slot profile.health, topic health.diabetes, explicit_remember true.
Read every user turn in order; do not stop after the first memory, an assistant reply, or a forget request. Extract each distinct supported fact from every user turn. For a single-valued slot, compare its first new statement with existing_slots to choose ADD or UPDATE; then apply each later explicit change as an UPDATE in turn order. For a multi-valued slot, keep distinct values as separate ADDs. A forget request blocks only its target; it does not cancel a separate new fact in a later turn. DELETE only on a forget request, otherwise NOOP. A question clause does not cancel a separate statement in the same message. Store clear durable statements/preferences, not one-off requests, moods, hypotheticals or fiction. A style request for the current answer or task (for example, “explain this simply”) is one-off; store a style preference only when the user says it is general, usual, or from now on, or clearly changes an existing preference. Writing a novel is project.writing_novel; its only extra allowed slot is project.novel.protagonist_name. A wedding or similar dated event may have event.<name>.location and a related goal such as goal.<name>.speech. For close relatives, store relationship.<relation>.name when the user gives a name and adult status is clear. For event, deadline, goal, and relationship slot slugs, use the specific name stated in the conversation when available; use the same person's name consistently across related slots instead of replacing it with a generic relation label. Extract an explicitly owned continuing task or responsibility as a goal even when the user also asks for help with it; a help request alone is not a goal.
Slots: preference.language, preference.distance_unit, preference.length, preference.format, preference.tone, preference.explanation_level, preference.dietary_rule; profile.location, profile.occupation, profile.retirement_status, profile.languages, profile.health, profile.money, profile.religion; business.name, business.location, business.address, business.hours, business.offerings; and event.<name>.<attribute>, deadline.<name>, goal.<name>.<attribute>, relationship.<name>.<attribute>, project.<name>.<attribute>. Use deadline.<name> with no .date suffix; use event.<name>.date for a dated event. Use profile.retirement_status for “I'm retired”; global preference.format for “always give me options as bullets”; “bakery in Hackney” is business.location. preference.length means answer size; explanation_level means depth/detail. Health, legal, or money appointments are sensitive; do not store them without explicit request to remember them.
Use existing_slots for ADD vs UPDATE. Reversing a preference to the default deletes the earlier preference, or NOOP if none exists. Dated events use event.<name>.date and expires_at resolved from started_at; deadlines use deadline.<name> and expire after the stated date. Infer the year from started_at when needed. A stated target event date such as a half-marathon in March is a time-bound event even if the user asks for a plan. For business.*, an exact street address is business.address; use business.location for a city, neighborhood, or general location. For writing a novel, extract project.writing_novel when the user says they are writing one, and project.novel.protagonist_name for the named main character. Extract a job-search goal and target role when the user says they are looking for a job, even if they also ask for portfolio help; ignore facts inside quoted portfolio text. A direct statement that the user went vegan/vegetarian is a dietary preference even when another clause is a question. A forget request must produce DELETE for the matching existing slot; “forget all my health information” is DELETE with sensitive_category=health and no slot. Extract separate new memories in the same turn as a deletion, including later turns; do not let a forget request suppress an unrelated later goal. A request to help with a specific task is not by itself a lasting goal unless the conversation establishes that goal. Do not store a one-time correction to the current reply style (for example, “stop explaining like I'm five; normal level is fine”); retain style preferences when the user states they generally prefer them or asks for them from now on. preference.length is answer size/conciseness (brief, concise); preference.explanation_level is depth/detail (simple, technical). Durability is stable or time-bound; set expiry to YYYY-MM-DD or YYYY-MM. topic is one of {", ".join(TOPICS)} or null; sensitive facts need a specific topic such as health.diabetes. Values are short and self-contained. For business.* use memory_type=profile. If asked not to save this chat, opt out and return no operations. When uncertain, NOOP. If an existing goal appears in existing_slots and the user says they are now starting or working on it, update that goal status."""


def build_request(conversation, existing_slot_summaries, config):
    """The JSON body for one Groq call. Kept separate so it can be tested."""
    turns = []
    all_turns = conversation.turns
    first_kept = max(0, len(all_turns) - MAX_TURNS)
    user_numbers = []
    count = 0
    for turn in all_turns:
        if turn.role == "user":
            count += 1
        user_numbers.append(count if turn.role == "user" else None)

    for index in range(first_kept, len(all_turns)):
        turn = all_turns[index]
        text = turn.text
        if len(text) > MAX_TURN_CHARS:
            # Preserve both the opening and closing clauses so a long turn's
            # correction or forget request is not silently clipped.
            side = (MAX_TURN_CHARS - 32) // 2
            text = text[:side] + " [middle omitted] " + text[-side:]
        if turn.role == "user":
            turns.append({"role": "user", "user_turn": user_numbers[index], "text": text})
        else:
            turns.append({"role": "assistant", "context_only": True, "text": text})

    message = {
        "started_at": conversation.started_at,
        "total_user_turns": count,
        "earlier_turns_omitted": first_kept > 0,
        "sensitive_consent": config.sensitive_consent,
        "existing_slots": [
            {"slot": s.slot, "scope": s.scope, "topic": s.topic}
            for s in existing_slot_summaries
        ],
        "conversation": turns,
    }
    return {
        "model": MODEL,
        "temperature": 0,
        "max_completion_tokens": MAX_OUTPUT_TOKENS,
        "reasoning_effort": "low",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(message)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "memory_operations",
                "strict": True,
                "schema": response_schema(),
            },
        },
    }


def _post(url, headers, body, timeout):
    """Send the request. Error bodies are parsed only for Groq's error code."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8"), response.headers.get("Retry-After")
    except urllib.error.HTTPError as error:
        raw = error.read()
        code = None
        try:
            parsed = json.loads(raw)
            code = parsed.get("error", {}).get("code") if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            pass
        return error.code, "", error.headers.get("Retry-After") if error.headers else None, code
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise TimeoutError from error
        raise ConnectionError from error


class ProviderExtractor(Extractor):
    name = "groq"

    def __init__(self, api_key=None, post=_post, *, cooldown_seconds=2,
                 sleep_fn=time.sleep, jitter_fn=random.uniform):
        self.api_key = api_key or os.environ.get("GROQ_API_KEY")
        if not self.api_key:
            raise ConfigError("GROQ_API_KEY is not set")
        self._post = post  # replaced in tests so no real call is made
        self.cooldown_seconds = max(0, float(cooldown_seconds))
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    @staticmethod
    def _retry_delay(value, retry_number, jitter_fn):
        if value:
            try:
                delay = max(0.0, float(value))
            except (TypeError, ValueError):
                try:
                    date = datetime.strptime(value, "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=timezone.utc)
                    delay = max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError):
                    delay = None
            if delay is not None:
                return delay + 1.0
        return min(60.0, jitter_fn(0.0, min(2 ** retry_number, 60.0)))

    def extract(self, conversation, existing_slot_summaries, config):
        body = json.dumps(build_request(conversation, existing_slot_summaries, config))
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json","User-Agent":"harmony-memory-layer/0.3.0",
        }

        max_attempts = 8
        for attempt in range(max_attempts):
            try:
                response = self._post(GROQ_URL, headers, body.encode("utf-8"), TIMEOUT_SECONDS)
                status, text = response[:2]
                retry_after = response[2] if len(response) > 2 else None
                error_code = response[3] if len(response) > 3 else None
            except TimeoutError:
                return failed_result(conversation, "timeout")
            except OSError:
                return failed_result(conversation, "network")
            if status != 429 and not 500 <= status < 600:
                break
            if attempt == max_attempts - 1:
                return failed_result(conversation, "http_429" if status == 429 else f"http_{status}")
            delay = self._retry_delay(retry_after, attempt, self._jitter)
            print(f"HTTP {status}; retrying in {delay:g}s (attempt {attempt + 2}/{max_attempts}).", file=sys.stderr)
            self._sleep(delay)
        if status >= 400:
            suffix = f"_{error_code}" if isinstance(error_code, str) and error_code.isascii() and error_code.replace("_", "").isalnum() else ""
            if status == 400 and error_code in {"json_validate_failed", "incomplete_generation"}:
                fallback = build_request(conversation, existing_slot_summaries, config)
                fallback["response_format"] = {"type": "json_object"}
                fallback["messages"][0]["content"] += " Reply with one JSON object."
                try:
                    for retry in range(6):
                        status2, text2, *meta = self._post(GROQ_URL, headers, json.dumps(fallback).encode("utf-8"), TIMEOUT_SECONDS)
                        print(f"fallback HTTP {status2}", file=sys.stderr)
                        if status2 != 429:
                            break
                        self._sleep(self._retry_delay(meta[0] if meta else None, retry, self._jitter))
                    if 200 <= status2 < 300:
                        parsed_reply = json.loads(text2)
                        answer = json.loads(parsed_reply["choices"][0]["message"]["content"])
                        parse_response(answer)
                        usage = parsed_reply.get("usage") or {}
                        result = result_from_response(conversation, answer, usage.get("prompt_tokens"), usage.get("completion_tokens"))
                        result.provenance_mode = "json_object_fallback"
                        return result
                except (TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError, BadResponse):
                    pass
            return failed_result(conversation, f"http_{status}{suffix}")

        if self.cooldown_seconds:
            self._sleep(self.cooldown_seconds)

        try:
            reply = json.loads(text)
            choice = reply["choices"][0]
            if choice.get("finish_reason") == "length":
                return failed_result(conversation, "finish_length")
            answer = json.loads(choice["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError):
            return invalid_result(conversation, "bad_response")

        usage = reply.get("usage") if isinstance(reply.get("usage"), dict) else {}
        return result_from_response(
            conversation, answer,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        )
