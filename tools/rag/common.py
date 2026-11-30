"""Gemeinsame Teile der Mini-RAG: Pfade, Katalog, Abschnittsbildung, Embedding, Chroma-Client.

Telemetrie von Chroma ist immer aus. Das Embedding-Modell (all-MiniLM-L6-v2 als ONNX, von
Chroma mitgeliefert) läuft lokal; beim ersten Aufruf wird es nach ``tools/rag/models/``
geladen (per httpx). Bei einem TLS-Fehler durch einen HTTPS-Scanner hilft ``SSL_CERT_FILE``
auf ein lokales CA-Bundle.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

# Vor dem Import von chromadb setzen, damit keine Telemetrie gesendet wird.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

RAG_DIR = Path(__file__).resolve().parent
REPO_ROOT = RAG_DIR.parent.parent
DATA_DIR = REPO_ROOT / "data"
CATALOG_PATH = DATA_DIR / "catalog.json"
INDEX_DIR = RAG_DIR / "index"
MODEL_DIR = RAG_DIR / "models" / "all-MiniLM-L6-v2"

COLLECTION_NAME = "sections"
MAX_SECTION_CHARS = 800  # Grenze je Abschnitt (tools/PROTOCOL.md, Abschnitt 6)
MAX_K = 2  # höchstens 2 Abschnitte je Aufruf
MAX_QUERY_CHARS = 200


class RagError(Exception):
    """Fachlicher Fehler mit Code aus tools/PROTOCOL.md, Abschnitt 5."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Section:
    domain: str
    book_series_id: str
    book_id: str
    section: int  # laufende Nummer im Buch, ab 1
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
    """Liest eine Geschichte: Titelzeile ``# …``, dann Absätze, getrennt durch Leerzeilen."""
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    blocks = [b.strip() for b in raw.split("\n\n") if b.strip()]
    title = ""
    if blocks and blocks[0].startswith("#"):
        title = blocks.pop(0).lstrip("#").strip()
    paragraphs = [" ".join(b.split()) for b in blocks]  # Zeilenumbrüche im Absatz glätten
    return title, paragraphs


def group_paragraphs(paragraphs: list[str], max_chars: int = MAX_SECTION_CHARS) -> list[list[str]]:
    """Teilt Absätze in Gruppen à 2–3 Absätze.

    Gewählt wird die Aufteilung mit den wenigsten Gruppen über ``max_chars``, bei Gleichstand
    die mit den wenigsten Gruppen, danach die mit größeren Gruppen vorn (5 Absätze: 3 + 2).
    Eine Gruppe mit nur einem Absatz gibt es nur bei einem einzigen Absatz.
    """
    n = len(paragraphs)
    if n <= 1:
        return [paragraphs] if paragraphs else []

    def length(i: int, j: int) -> int:
        return len("\n\n".join(paragraphs[i:j]))

    # best[i] = (Gruppen über der Grenze, Gruppenzahl, Größen) für paragraphs[i:]
    best: dict[int, tuple[int, int, list[int]] | None] = {n: (0, 0, [])}
    for i in range(n - 1, -1, -1):
        options = []
        for size in (3, 2):  # bei Gleichstand gewinnt die erste Option, also 3 vor 2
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
    """Erzeugt alle Abschnitte aus Katalog und Geschichten."""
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
    """Kürzt am Wortende auf höchstens ``max_chars`` Zeichen (inkl. Auslassungszeichen)."""
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip() + "…"


def embedding_function():
    """Lokales Embedding-Modell (ONNX, ohne torch); Ablage unter tools/rag/models/."""
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    ef = ONNXMiniLM_L6_V2()
    ef.DOWNLOAD_PATH = MODEL_DIR  # Instanzattribut überdeckt den Standard-Cache im Home-Verzeichnis
    return ef


def chroma_client(index_dir: Path = INDEX_DIR):
    import chromadb
    from chromadb.config import Settings

    index_dir.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(
        path=str(index_dir), settings=Settings(anonymized_telemetry=False)
    )
