"""SemanticProgressDetector shutdown: open checks are reported, verdicts stay untouched.

The verifier HTTP call is replaced by a fake that can be held back, so no model and
no network are involved.

Run: pytest src/test/test_semantic_detector.py
"""

import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import detection.semantic as semantic_module  # noqa: E402
from detection import SemanticProgressDetector  # noqa: E402

BLOCK = "The keeper checked the tide tables, the fuel reserve and the relay schedule twice."
HEALTHY_VERDICT = "\n".join(f"{category}:NO_PROBLEM" for category in (
    "CHARACTER_REPETITION", "WORD_REPETITION", "PHRASE_REPETITION",
    "SEMANTIC_STAGNATION", "POOR_STRUCTURE", "INCOHERENCE"))


class FakeVerifier:
    """Stands in for httpx.Client; each answer waits until ``gate`` is open."""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

    def __call__(self, *args, **kwargs) -> "FakeVerifier":
        return self

    def __enter__(self) -> "FakeVerifier":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def post(self, url, json=None) -> "FakeVerifier":
        self.gate.wait(5)
        return self

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"choices": [{"message": {"content": HEALTHY_VERDICT}}]}


def _patched_verifier(gate: threading.Event):
    return (
        patch.object(semantic_module.httpx, "Client", FakeVerifier(gate)),
        patch.object(semantic_module, "_semantic_llm_tracker",
                     semantic_module.SemanticLLMAvailabilityTracker()),
        patch.object(semantic_module, "SEMANTIC_MIN_BLOCK_CHARS", 20),
    )


def test_shutdown_reports_open_checks_without_touching_verdicts() -> None:
    gate = threading.Event()
    calls: list = []

    def record(request_id, ui_idx, verdict, reason="", full_response=""):
        calls.append((ui_idx, verdict, reason))

    patches = _patched_verifier(gate)
    for patcher in patches:
        patcher.start()
    detector = SemanticProgressDetector("semantic-shutdown-test")
    try:
        # two checks run (and wait at the gate), one is queued, one is too short to check
        for local_idx, ui_idx in enumerate((3, 5, 7)):
            detector.submit(local_idx, BLOCK, "", ui_idx, record)
        detector.submit(3, "short", "", 9, record)
        detector.shutdown()
        detector.shutdown()  # a second call changes nothing
    finally:
        gate.set()
        detector._executor.shutdown(wait=True)  # let the held checks finish
        for patcher in reversed(patches):
            patcher.stop()

    assert calls == [
        (3, "pending", ""), (5, "pending", ""), (7, "pending", ""),
        (9, "unclear", "block too short"),
        (3, "unclear", "aborted"), (5, "unclear", "aborted"), (7, "unclear", "aborted"),
    ], "late verdicts after shutdown are dropped; nothing is reported twice"
    # Strike bookkeeping is unchanged: open checks keep no verdict, no rollback
    assert [detector.get_result(i) for i in range(4)] == [None, None, None, "unclear"]
    assert detector.rollback_triggered is False


def test_shutdown_leaves_finished_checks_alone() -> None:
    gate = threading.Event()
    gate.set()  # the verifier answers at once
    calls: list = []

    def record(request_id, ui_idx, verdict, reason="", full_response=""):
        calls.append((ui_idx, verdict, reason))

    patches = _patched_verifier(gate)
    for patcher in patches:
        patcher.start()
    try:
        detector = SemanticProgressDetector("semantic-finished-test")
        detector.submit(0, BLOCK, "", 4, record)
        deadline = time.time() + 5
        while (4, "yes", "") not in calls and time.time() < deadline:
            time.sleep(0.01)
        detector.shutdown()
    finally:
        for patcher in reversed(patches):
            patcher.stop()

    assert calls == [(4, "pending", ""), (4, "yes", "")]
    assert detector.get_result(0) == "yes"
