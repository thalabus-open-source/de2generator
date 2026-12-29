"""Search in the mini RAG.

Entry point for the tool service (``POST /rag``, tools/PROTOCOL.md, section 8):

    from tools.rag import RagError, search

    try:
        sections = search(domain, query, book_series_id=..., book_id=...)
        return {"sections": sections}
    except RagError as e:
        return {"error": e.code, "message": e.message}

The index must have been built before with ``python -m tools.rag.build_index``.
"""

from __future__ import annotations

import threading

from .common import (
    COLLECTION_NAME,
    INDEX_DIR,
    MAX_K,
    MAX_QUERY_CHARS,
    RagError,
    chroma_client,
    embedding_function,
    load_catalog,
    truncate,
)

_lock = threading.Lock()
_collection = None
_catalog_ids: dict[str, dict[str, set[str]]] | None = None


def reset_cache() -> None:
    """Drops collection and catalogue in memory, e.g. after the index has been rebuilt."""
    global _collection, _catalog_ids
    with _lock:
        _collection = None
        _catalog_ids = None


def _get_catalog_ids() -> dict[str, dict[str, set[str]]]:
    """domain -> book_series_id -> {book_id}"""
    global _catalog_ids
    with _lock:
        if _catalog_ids is None:
            cat = load_catalog()
            _catalog_ids = {
                d["domain"]: {
                    s["book_series_id"]: {b["book_id"] for b in s["books"]}
                    for s in d["book_series"]
                }
                for d in cat["domains"]
            }
        return _catalog_ids


def _get_collection():
    global _collection
    with _lock:
        if _collection is None:
            try:
                client = chroma_client(INDEX_DIR)
                _collection = client.get_collection(
                    COLLECTION_NAME, embedding_function=embedding_function()
                )
            except Exception as e:
                raise RagError(
                    "tool_unavailable",
                    "index not available, run python -m tools.rag.build_index",
                ) from e
        return _collection


def _validate(domain, query, book_series_id, book_id, k) -> str:
    if not isinstance(domain, str) or not domain:
        raise RagError("invalid_arguments", "domain is required")
    if not isinstance(query, str) or not query.strip():
        raise RagError("invalid_arguments", "query is required")
    query = query.strip()
    if len(query) > MAX_QUERY_CHARS:
        raise RagError("invalid_arguments", f"query longer than {MAX_QUERY_CHARS} characters")
    if book_id and not book_series_id:
        raise RagError("invalid_arguments", "book_id requires book_series_id")
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_K:
        raise RagError("invalid_arguments", f"k must be between 1 and {MAX_K}")

    ids = _get_catalog_ids()
    if domain not in ids:
        raise RagError("no_results", f"unknown domain {domain}")
    if book_series_id and book_series_id not in ids[domain]:
        raise RagError("no_results", f"unknown book_series_id {book_series_id}")
    if book_id and book_id not in ids[domain][book_series_id]:
        raise RagError("no_results", f"unknown book_id {book_id} in {book_series_id}")
    return query


def search(
    domain: str,
    query: str,
    book_series_id: str | None = None,
    book_id: str | None = None,
    k: int = 2,
) -> list[dict]:
    """Returns the ``k`` best matching sections, best result first.

    Returns: ``[{"source": "fiction/S-…/B-…", "text": "…"}, …]``, each text at most about
    800 characters (cut at a word end). Empty strings for ``book_series_id`` and ``book_id``
    count as not set.

    Errors as ``RagError`` with ``code``:
    ``invalid_arguments`` (missing or impermissible arguments, ``book_id`` without
    ``book_series_id``, ``k`` outside 1–2, ``query`` over 200 characters),
    ``no_results`` (unknown domain, series or book; no hit),
    ``tool_unavailable`` (index missing or Chroma error).
    """
    book_series_id = book_series_id or None
    book_id = book_id or None
    query = _validate(domain, query, book_series_id, book_id, k)

    conditions = [{"domain": domain}]
    if book_series_id:
        conditions.append({"book_series_id": book_series_id})
    if book_id:
        conditions.append({"book_id": book_id})
    where = conditions[0] if len(conditions) == 1 else {"$and": conditions}

    collection = _get_collection()
    try:
        res = collection.query(
            query_texts=[query],
            n_results=k,
            where=where,
            include=["documents", "metadatas"],
        )
    except Exception as e:
        raise RagError("tool_unavailable", "search failed") from e

    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    if not docs:
        raise RagError("no_results", "no matching section")
    return [
        {
            "source": f"{m['domain']}/{m['book_series_id']}/{m['book_id']}",
            "text": truncate(doc),
        }
        for doc, m in zip(docs, metas)
    ]


RAG_ARGS = ("domain", "query", "book_series_id", "book_id")


def handle_request(payload: dict) -> dict:
    """Adapter for ``set_rag_handler`` in the tool service: attributes of the call -> response dict.

    Success: ``{"sections": [...]}``; domain error: ``{"error": code, "message": ...}``.
    """
    extra = sorted(str(key) for key in payload if key not in RAG_ARGS)
    if extra:
        return {"error": "invalid_arguments", "message": f"unexpected argument {extra[0]}"}
    for key, value in payload.items():
        if not isinstance(value, str):
            return {"error": "invalid_arguments", "message": f"{key} must be a string"}
    try:
        return {"sections": search(**payload)}
    except TypeError:  # domain or query missing
        missing = next(name for name in ("domain", "query") if name not in payload)
        return {"error": "invalid_arguments", "message": f"missing argument {missing}"}
    except RagError as e:
        return {"error": e.code, "message": e.message}


def warm_up() -> None:
    """Loads index and embedding model in advance, so that the first call does not wait."""
    try:
        search("fiction", "warm up", k=1)
    except RagError:
        pass  # e.g. index missing: the call reports that later as tool_unavailable
