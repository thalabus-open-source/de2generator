"""Dependency references of mode v2.2 (tools/PROTOCOL.md section 12): parser, numbering and
planning, the dependency graph and how a failed input travels on. Mode v2.1 stays as before.
No network, no LLM."""

import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from instantrag.calls import (  # noqa: E402
    dep_value_kind, ends_in_open_call, find_calls, is_placeholder,
)

SUM = '<ADD x1="<DEP-1>" x2="<DEP-2>"/>'


# ── parser (section 12.2) ────────────────────────────────────────────────────


def test_references_are_values_of_a_call_in_v22_only():
    (call,) = find_calls(f"Then I must obtain {SUM}.", mode="v2.2")
    assert (call.name, call.args, call.problem) == ("ADD", {"x1": "<DEP-1>", "x2": "<DEP-2>"}, "")
    assert find_calls(f"Then I must obtain {SUM}.") == [], "v2.1: no value of section 2, no call"
    (square,) = find_calls('<MUL x1="<DEP-1>" x2="<DEP-1>"/>', mode="v2.2")
    assert square.args == {"x1": "<DEP-1>", "x2": "<DEP-1>"}


@pytest.mark.parametrize("value, kind", [
    ("12", "plain"), ("<DEP-1>", "reference"), ("<DEP-12>", "reference"), ("<DEP>", "old"),
    ("<DEP-0>", "invalid"), ("<DEP-01>", "invalid"), ("<DEP-x>", "invalid"), ("<dep-1>", "invalid"),
    ("2*<DEP-1>", "invalid"), ("<DEP-1> ", "invalid"), ("a>b", "invalid"),
])
def test_value_kinds(value, kind):
    assert dep_value_kind(value) == kind


@pytest.mark.parametrize("raw", [
    '<ADD x1="<DEP-0>" x2="1"/>', '<ADD x1="<DEP-01>" x2="1"/>', '<ADD x1="<dep-1>" x2="1"/>',
    '<ADD x1="2*<DEP-1>" x2="1"/>', '<ADD x1="<DEP>" x2="1"/>', '<RAG domain="fiction" query="<DEP-1>"/>',
])
def test_broken_references_stay_attempted_calls_in_v22(raw):
    """D13: a call with another form in angle brackets is an attempted call (invalid_arguments)."""
    (call,) = find_calls(f"I must obtain {raw} now.", mode="v2.2")
    assert call.raw == raw and call.problem == "" and not is_placeholder(call)


def test_tags_that_were_no_calls_stay_no_calls_in_v22():
    for text in ('<ADD x1="1" x2="2">', '<ADD x1="1" x2="2"></ADD>', '<add x1="<DEP-1>" x2="1"/>',
                 '<SQRT x1="<DEP-1>"/>', '<ADD id="add-1"/>'):
        assert find_calls(text, mode="v2.2") == [], text
    (bare,) = find_calls("<RAG …/>", mode="v2.2")
    assert is_placeholder(bare)
    (placeholder,) = find_calls('<ADD x1="..." x2="<DEP-1>"/>', mode="v2.2")
    assert is_placeholder(placeholder), "x1 is a placeholder; a reference is not"


@pytest.mark.parametrize("text, v21, v22", [
    ('I must obtain <ADD x1="<DEP-1', False, True),
    ('I must obtain <ADD x1="<DEP-1>" x2="', False, True),
    ('I must obtain <ADD x1="<DEP-1>" x2="2"/>', False, False),
    ('I must obtain <ADD x1="1" x2="', True, True),
    ("plain text <", True, True),
])
def test_an_open_call_may_hold_a_reference_in_v22(text, v21, v22):
    """Q6 with section 12.2: the window waits while a reference is still being written."""
    assert (ends_in_open_call(text), ends_in_open_call(text, mode="v2.2")) == (v21, v22)
