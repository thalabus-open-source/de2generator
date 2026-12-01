"""Optional InstantRAG module: spots <RAG .../> tags in a block. Active only with --instantrag.

Mockup: a tool call for the Bob the Cat series is answered from its existing story file instead
of a real retrieval. Every other call is ignored.
"""

import re
from pathlib import Path
from typing import Optional

_RAG_TAG = re.compile(r"<RAG\b[^<>]*>")
# A call carries arguments (query=...); a reference like <RAG id="rag-1"/> does not.
_RAG_CALL = re.compile(r'<RAG\b[^<>]*\bquery="[^"<>]*"[^<>]*/>')

MOCK_FILE = Path(__file__).resolve().parents[2] / "data" / "stories" / "S-bob_the_cat" / "B-1.md"
MOCK_SOURCE = "fiction/S-bob_the_cat/B-1"
MOCK_ID = "rag-1"

_enabled: bool = False


def set_instantrag_enabled(enabled: bool) -> None:
    """Switch the module on for the lifetime of the process."""
    global _enabled
    _enabled = enabled


def instantrag_enabled() -> bool:
    return _enabled


def contains_rag_tag(text: str) -> bool:
    """True when the block holds a complete <RAG ...> or <RAG .../> tag."""
    return bool(_RAG_TAG.search(text))


def find_rag_call(text: str) -> Optional[str]:
    """The first complete <RAG .../> call (not a reference) in the text, or None."""
    match = _RAG_CALL.search(text)
    return match.group(0) if match else None


def mock_rag_results(call: str) -> Optional[str]:
    """The <RESULTS> message for a supported call, or None when the mockup has no answer."""
    results: Optional[str] = None
    if "bob" in call.lower() and MOCK_FILE.is_file():
        passage = MOCK_FILE.read_text(encoding="utf-8").strip()
        passage = passage.replace("<", "(").replace(">", ")").replace('"', "'")
        results = f'<RESULTS><RAG id="{MOCK_ID}" source="{MOCK_SOURCE}">{passage}</RAG></RESULTS>'
    return results
