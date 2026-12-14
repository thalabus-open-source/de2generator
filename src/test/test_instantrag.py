"""InstantRAG tag detection and tag-safe block edges.

Run: pytest src/test/test_instantrag.py
"""

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from detection import ends_inside_tag  # noqa: E402
from instantrag.calls import find_calls  # noqa: E402
from recovery import CheckpointManager  # noqa: E402


def test_rag_call_detected() -> None:
    """The tool layer (instantrag.calls) finds a complete RAG call in the text."""
    (call,) = find_calls('I must obtain <RAG domain="fiction" query="where"/> now')
    assert (call.name, call.args) == ("RAG", {"domain": "fiction", "query": "where"})


def test_rag_call_not_detected() -> None:
    """No call without "/>" (PROTOCOL.md section 2); the prototype's contains_rag_tag counted an
    open <RAG ...> tag as a tag, the proxy mode never runs it."""
    assert find_calls("no tag here") == []
    assert find_calls('<RAGGED query="x"/>') == []
    assert find_calls('<RAG query="unfinished') == []
    assert find_calls('<RAG query="x">') == []


def test_ends_inside_tag() -> None:
    assert ends_inside_tag('text <RAG query="a')
    assert ends_inside_tag("text </p")
    assert not ends_inside_tag('text <RAG query="a"/>')
    assert not ends_inside_tag("a < b")
    assert not ends_inside_tag("plain")


def test_checkpoint_waits_for_tag_to_close() -> None:
    manager = CheckpointManager()
    first = "Some reasoning about the question.\n\n<RAG domain=\"fiction\" query=\"where"
    assert manager.should_checkpoint(first, first, 10, 0, 0) is False
    done = first + '"/>'
    assert manager.should_checkpoint(done, '"/>', 12, 0, 0) is True
    # The deferral is consumed by the checkpoint
    assert manager.should_checkpoint(done + " x", " x", 13, 12, len(done)) is False
