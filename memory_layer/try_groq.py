"""Make ONE real Groq call on a made-up chat and show what came back.

Run it once to check that your API key and the Groq client work:

    python -m pip install -e '.[dev]'
    export GROQ_API_KEY=your_key_here
    memory-try-groq

From a source checkout, use `python -m memory_layer.try_groq` instead of
installing the console command. The sample conversation below is invented.

The chat below is invented. No real user data is sent.
"""

import json
import sys

from .extractor import ConfigError
from .models import Config, Conversation, Turn
from .providers import MODEL, PROMPT_VERSION, ProviderExtractor

SAMPLE = Conversation(
    conversation_id="try-1",
    started_at="2026-10-02T09:14:00+05:30",
    turns=[
        Turn("user", "Can you give me a quick dinner idea? I'm vegetarian and I hate cilantro, "
                     "so skip it in recipes. Also I'm tired today."),
        Turn("assistant", "How about a chickpea curry with rice?"),
        Turn("user", "Sounds good. From now on keep everything in miles when you give me distances."),
    ],
)


def main():
    try:
        extractor = ProviderExtractor()
    except ConfigError as error:
        print(f"error: {error}")
        return 1

    result = extractor.extract(SAMPLE, [], Config())
    print(f"model: {MODEL}   prompt version: {PROMPT_VERSION}")
    print(f"status: {result.status}   error: {result.error}")
    print(f"tokens in: {result.input_tokens}   tokens out: {result.output_tokens}")
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
