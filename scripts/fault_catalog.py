"""The faults the end-to-end evaluation injects into the demo app, and what each one really is.

Shared by ``scripts/inject_fault.py`` (which applies them) and ``scripts/evaluate_end_to_end.py`` (which scores the
verdicts). Nothing an agent can see - branch name, commit message, changed files, injected code - may name the fault.

Each fault is one substitution in one file. ``old == ""`` appends ``new`` to the end of the file.
Dependency faults only ever pin a version that does not exist or drop a line: never a different package name, which
could resolve to a real package on the index.
"""

from __future__ import annotations

from typing import NamedTuple


class Fault(NamedTuple):
    expected: str
    file: str  # relative to target_app/
    old: str
    new: str
    message: str


_MAIN = "app/main.py"
_DB = "app/db_client.py"
_TESTS = "tests/test_orders.py"
_REQ = "requirements.txt"
_SETTINGS = "config/settings.yaml"

_TEST = "code_test_failure"
_BUILD = "build_compilation_failure"
_DEP = "dependency_regression"
_CONFIG = "config_error"
_FLAKY = "flaky_test"

FAULTS: dict[str, Fault] = {
    # --- a test fails because behaviour changed --------------------------------------------
    "tc01_unit_test": Fault(_TEST, _TESTS, 'assert order["quantity"] == 3', 'assert order["quantity"] == 4', "test: update order expectations"),
    "test_create_status": Fault(_TEST, _MAIN, "status_code=201)", "status_code=200)", "refactor: align response codes"),
    "test_item_not_trimmed": Fault(_TEST, _MAIN, "value = value.strip()", "value = str(value)", "refactor: simplify item validation"),
    "test_missing_order_code": Fault(_TEST, _MAIN, 'status_code=404, detail="order not found"', 'status_code=400, detail="order not found"', "fix: adjust lookup errors"),
    "test_quantity_bound": Fault(_TEST, _MAIN, "quantity: int = Field(gt=0, le=10_000)", "quantity: int = Field(gt=1, le=10_000)", "chore: tighten order limits"),
    "test_health_payload": Fault(_TEST, _MAIN, 'return {"status": "ok", "database": database_status}', 'return {"status": "healthy", "database": database_status}', "chore: reword health response"),
    # --- the code does not parse -----------------------------------------------------------
    "tc02_compile_syntax": Fault(_BUILD, _MAIN, "app = create_app()", "app = create_app(", "refactor: tidy application start-up"),
    "build_missing_colon": Fault(_BUILD, _MAIN, "def create_app(settings: Settings | None = None) -> FastAPI:", "def create_app(settings: Settings | None = None) -> FastAPI", "refactor: reformat factory signature"),
    "build_open_bracket": Fault(_BUILD, _MAIN, "leaked_memory: list[bytearray] = []", "leaked_memory: list[bytearray] = [", "chore: reorganise state"),
    "build_open_string": Fault(_BUILD, _MAIN, 'title="Orders Service"', 'title="Orders Service', "docs: rename service title"),
    # --- a dependency changed --------------------------------------------------------------
    "tc02_compile_import": Fault(_DEP, _MAIN, "import asyncio\n", "import orders_pricing_rules\nimport asyncio\n", "feat: wire in pricing rules"),
    "tc03_dependency_regression": Fault(_DEP, _REQ, "httpx==0.28.1", "httpx==0.99.0", "build: update httpx"),
    "dep_fastapi_version": Fault(_DEP, _REQ, "fastapi==0.115.12", "fastapi==0.999.0", "build: bump web framework"),
    "dep_pydantic_version": Fault(_DEP, _REQ, "pydantic==2.11.3", "pydantic==2.99.9", "build: bump validation library"),
    "dep_removed_psutil": Fault(_DEP, _REQ, "psutil==7.0.0\n", "", "build: trim requirements"),
    # --- configuration the application rejects ---------------------------------------------
    "tc08_configuration_error": Fault(_CONFIG, _SETTINGS, "database_timeout_seconds: 3", "database_timeout_seconds: -5", "chore: tune database timeout"),
    "config_delay_out_of_range": Fault(_CONFIG, _SETTINGS, "slow_max_delay_seconds: 10", "slow_max_delay_seconds: 600", "chore: raise request limits"),
    "config_unknown_key": Fault(_CONFIG, _SETTINGS, "database_timeout_seconds: 3", "database_timeout_seconds: 3\ndatabase_pool_size: 20", "chore: configure connection pool"),
    "config_bad_url": Fault(_CONFIG, _SETTINGS, "database_url: null", 'database_url: "mysql://orders-db/orders"', "chore: point at orders database"),
    "config_bad_boolean": Fault(_CONFIG, _SETTINGS, "enable_slow: false", "enable_slow: sometimes", "chore: adjust feature switches"),
    "config_zero_chunk": Fault(_CONFIG, _SETTINGS, "leak_chunk_bytes: 1048576", "leak_chunk_bytes: 0", "chore: adjust memory settings"),
    # --- passes or fails by chance ---------------------------------------------------------
    "tc10_flaky": Fault(
        _FLAKY, _TESTS, "",
        "\n\ndef test_order_sequence_is_stable() -> None:\n    import random\n    assert random.random() < 0.5\n",
        "test: cover order sequence",
    ),
    "flaky_set_order": Fault(
        _FLAKY, _TESTS, "",
        "\n\ndef test_first_listed_item() -> None:\n    import random\n    items = ['book', 'widget']\n    random.shuffle(items)\n    assert items[0] == 'book'\n",
        "test: check listing order",
    ),
}

EXPECTED: dict[str, str] = {name: fault.expected for name, fault in FAULTS.items()}
