"""InstantRAG tag detection and tag-safe block edges.

Run: pytest src/test/test_instantrag.py
"""

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from detection import ends_inside_tag  # noqa: E402
from instantrag.instantrag import contains_rag_tag  # noqa: E402
from recovery import CheckpointManager  # noqa: E402


def test_rag_tag_detected() -> None:
    assert contains_rag_tag('I must obtain <RAG domain="fiction" query="where"/> now')
    assert contains_rag_tag('<RAG query="x">')


def test_rag_tag_not_detected() -> None:
    assert not contains_rag_tag("no tag here")
    assert not contains_rag_tag('<RAGGED query="x"/>')
    assert not contains_rag_tag('<RAG query="unfinished')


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
