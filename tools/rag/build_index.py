"""Rebuilds the Chroma index of the mini RAG.

Call from the repo root:

    .venv\\Scripts\\python.exe -m tools.rag.build_index

Reads ``data/catalog.json`` and ``data/stories/``, splits each story into sections of 2–3
paragraphs and writes them with the metadata ``domain``, ``book_series_id``, ``book_id``,
``section`` and ``title`` to ``tools/rag/index/``. An existing collection is only replaced
if the catalogue or the stories have changed (or with ``--force``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .common import (
    COLLECTION_NAME,
    INDEX_DIR,
    build_sections,
    chroma_client,
    embedding_function,
)


def _data_hash(sections) -> str:
    h = hashlib.sha256()
    for s in sections:
        h.update(json.dumps([s.doc_id, s.metadata(), s.text], sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def build_index(index_dir: Path = INDEX_DIR, force: bool = False) -> tuple[int, bool]:
    """Builds the index if the data has changed (or with ``force``).

    Returns: (number of sections, whether it was rebuilt). When a collection is deleted, Chroma
    leaves the old segment folder behind; therefore it is only rebuilt on changes.
    """
    sections = build_sections()
    data_hash = _data_hash(sections)
    client = chroma_client(index_dir)
    try:
        existing = client.get_collection(COLLECTION_NAME)
    except Exception:  # collection does not exist yet
        existing = None
    if existing is not None:
        if not force and (existing.metadata or {}).get("data_hash") == data_hash:
            return existing.count(), False
        client.delete_collection(COLLECTION_NAME)
    collection = client.create_collection(
        name=COLLECTION_NAME,
        embedding_function=embedding_function(),
        metadata={"hnsw:space": "cosine", "data_hash": data_hash},
    )
    collection.add(
        ids=[s.doc_id for s in sections],
        documents=[s.text for s in sections],
        metadatas=[s.metadata() for s in sections],
    )
    # Neuer Index: zwischengespeicherte Sammlung in search.py verwerfen.
    from .search import reset_cache

    reset_cache()
    return len(sections), True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chroma-Index der Mini-RAG bauen")
    parser.add_argument("--force", action="store_true", help="auch ohne Datenänderung neu bauen")
    args = parser.parse_args(argv)
    count, rebuilt = build_index(force=args.force)
    where = INDEX_DIR.relative_to(INDEX_DIR.parents[2])
    if rebuilt:
        print(f"Index gebaut: {count} Abschnitte in {where}")
    else:
        print(f"Index aktuell: {count} Abschnitte in {where}, nichts zu tun (--force baut neu)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
