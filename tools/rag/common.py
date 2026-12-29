"""Shared parts of the mini RAG: paths, catalogue, sectioning, embedding, Chroma client.

Chroma's telemetry is always off. The embedding model (all-MiniLM-L6-v2 as ONNX, shipped by
Chroma) runs locally; on the first call it is downloaded to ``tools/rag/models/`` (via
httpx). For a TLS error caused by an HTTPS scanner, ``SSL_CERT_FILE`` pointing to a local CA
bundle helps.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

# Set before importing chromadb, so that no telemetry is sent.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

RAG_DIR = Path(__file__).resolve().parent
REPO_ROOT = RAG_DIR.parent.parent
DATA_DIR = REPO_ROOT / "data"
CATALOG_PATH = DATA_DIR / "catalog.json"
INDEX_DIR = RAG_DIR / "index"
MODEL_DIR = RAG_DIR / "models" / "all-MiniLM-L6-v2"

COLLECTION_NAME = "sections"
MAX_SECTION_CHARS = 800  # limit per section (tools/PROTOCOL.md, section 6)
MAX_K = 2  # at most 2 sections per call
MAX_QUERY_CHARS = 200


class RagError(Exception):
    """Domain error with a code from tools/PROTOCOL.md, section 5."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Section:
    domain: str
    book_series_id: str
    book_id: str
    section: int  # running number within the book, from 1
    title: str
    text: str

    @property
    def source(self) -> str:
        return f"{self.domain}/{self.book_series_id}/{self.book_id}"

    @property
    def doc_id(self) -> str:
        return f"{self.source}#{self.section}"

    def metadata(self) -> dict:
        return {
            "domain": self.domain,
            "book_series_id": self.book_series_id,
            "book_id": self.book_id,
            "section": self.section,
            "title": self.title,
        }


def load_catalog(path: Path = CATALOG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def read_story(path: Path) -> tuple[str, list[str]]:
    """Reads a story: title line ``# …``, then paragraphs separated by empty lines."""
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    blocks = [b.strip() for b in raw.split("\n\n") if b.strip()]
    title = ""
    if blocks and blocks[0].startswith("#"):
        title = blocks.pop(0).lstrip("#").strip()
    paragraphs = [" ".join(b.split()) for b in blocks]  # smooth line breaks within the paragraph
    return title, paragraphs


def group_paragraphs(paragraphs: list[str], max_chars: int = MAX_SECTION_CHARS) -> list[list[str]]:
    """Splits paragraphs into groups of 2–3 paragraphs.

    The split with the fewest groups above ``max_chars`` is chosen, on a tie the one with the
    fewest groups, then the one with the larger groups first (5 paragraphs: 3 + 2).
    A group with only one paragraph exists only if there is just one paragraph.
    """
    n = len(paragraphs)
    if n <= 1:
        return [paragraphs] if paragraphs else []

    def length(i: int, j: int) -> int:
        return len("\n\n".join(paragraphs[i:j]))

    # best[i] = (groups above the limit, number of groups, sizes) for paragraphs[i:]
    best: dict[int, tuple[int, int, list[int]] | None] = {n: (0, 0, [])}
    for i in range(n - 1, -1, -1):
        options = []
        for size in (3, 2):  # on a tie the first option wins, i.e. 3 before 2
            j = i + size
            if j > n or best.get(j) is None:
                continue
            over, count, sizes = best[j]
            options.append((over + (length(i, j) > max_chars), count + 1, [size] + sizes))
        best[i] = min(options, key=lambda o: (o[0], o[1])) if options else None

    groups, i = [], 0
    for size in best[0][2]:
        groups.append(paragraphs[i : i + size])
        i += size
    return groups


def build_sections(catalog: dict | None = None, data_dir: Path = DATA_DIR) -> list[Section]:
    """Creates all sections from catalogue and stories."""
    catalog = catalog if catalog is not None else load_catalog(data_dir / "catalog.json")
    sections: list[Section] = []
    for dom in catalog["domains"]:
        for series in dom["book_series"]:
            for book in series["books"]:
                title, paragraphs = read_story(data_dir / book["file"])
                for no, group in enumerate(group_paragraphs(paragraphs), start=1):
                    sections.append(
                        Section(
                            domain=dom["domain"],
                            book_series_id=series["book_series_id"],
                            book_id=book["book_id"],
                            section=no,
                            title=book.get("title") or title,
                            text="\n\n".join(group),
                        )
                    )
    return sections


def truncate(text: str, max_chars: int = MAX_SECTION_CHARS) -> str:
    """Cuts at a word end to at most ``max_chars`` characters (incl. the ellipsis)."""
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip() + "…"


def embedding_function():
    """Local embedding model (ONNX, without torch); stored under tools/rag/models/."""
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    ef = ONNXMiniLM_L6_V2()
    ef.DOWNLOAD_PATH = MODEL_DIR  # instance attribute overrides the default cache in the home directory
    return ef


def chroma_client(index_dir: Path = INDEX_DIR):
    import chromadb
    from chromadb.config import Settings

    index_dir.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(
        path=str(index_dir), settings=Settings(anonymized_telemetry=False)
    )
