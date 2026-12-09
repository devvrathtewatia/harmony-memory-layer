"""Where things live in the project.

Every path here is built from the location of this file, not from the folder
you happen to run a command in. So these paths are right whether you run
from harmony-memory-layer/, from tests/ or from scripts/.

    harmony-memory-layer/        <- PROJECT_ROOT
        memory_layer/            <- this file is in here
        tests/
        scripts/
        conversations.jsonl
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_DB = PROJECT_ROOT / "memory.db"
DATASET = PROJECT_ROOT / "conversations.jsonl"

TESTS_DIR = PROJECT_ROOT / "tests"
FIXTURE_DIR = TESTS_DIR / "fixtures" / "provider"
EXPECTED_MEMORIES = TESTS_DIR / "expected_memories.json"
NEW_CASES = TESTS_DIR / "new_cases.json"
