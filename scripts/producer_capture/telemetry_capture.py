"""pytest plugin: route each test's agent telemetry into its own capture file.

Tests that set AGENT_TELEMETRY_FILE themselves (unit tests of the emitter) keep
their own path; every other test that exercises a Trace writes to
$CAPTURE_DIR/<test id>.jsonl. Nothing in the producer code is patched.
"""

import os
import re
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    folder = Path(os.environ["CAPTURE_DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", item.nodeid)[:180]
    os.environ["AGENT_TELEMETRY_FILE"] = str(folder / f"{name}.jsonl")


def pytest_runtest_teardown(item):
    os.environ.pop("AGENT_TELEMETRY_FILE", None)
