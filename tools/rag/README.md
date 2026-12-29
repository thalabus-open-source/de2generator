# Mini RAG

Search over the synthetic stories in `data/` for the tool `RAG` (`tools/PROTOCOL.md`). Chroma with a
persistent index under `tools/rag/index/` and the local embedding model all-MiniLM-L6-v2 (ONNX,
shipped with Chroma, without torch). Chroma telemetry is off.

## Setup

All commands in the repository root, in the `.venv`:

```powershell
.venv\Scripts\python.exe -m pip install -r tools\rag\requirements.txt
.venv\Scripts\python.exe -m tools.rag.build_index
```

On the first build Chroma downloads the embedding model (about 80 MB, with SHA256 check) to
`tools/rag/models/`. Index and model are not versioned (`tools/rag/.gitignore`). If an HTTPS scanner
inspects the traffic with its own certificate, pip and the model download fail the TLS check. Then
set `SSL_CERT_FILE` (and for pip `PIP_CERT`) to a local CA bundle for this shell only; the TLS check
stays active.

`build_index` rebuilds only if catalogue or stories have changed; `--force` always rebuilds.

## Sections

Every story is split into sections of 2–3 paragraphs, preferably at most 800 characters, with larger
groups first on a tie. Metadata per section: `domain`, `book_series_id`, `book_id`, `section`
(from 1), `title`.

## Interface

```python
from tools.rag import RagError, search

search(domain: str, query: str, book_series_id: str | None = None,
       book_id: str | None = None, k: int = 2) -> list[dict]
# -> [{"source": "fiction/S-bob_the_cat/B-2", "text": "…"}, …]  best result first
```

- Texts at most about 800 characters, longer ones are cut at a word end.
- Empty strings for `book_series_id` and `book_id` count as not set.
- Errors as `RagError` with `code` and `message`:

| Code | Case |
|---|---|
| `invalid_arguments` | `domain` or `query` missing, `query` over 200 characters, `k` not 1–2, `book_id` without `book_series_id` |
| `no_results` | unknown domain, series or book; no hit |
| `tool_unavailable` | index missing or Chroma error |

There is no minimum similarity: a question outside the stories still returns the nearest sections.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tools\rag\tests
```

The tests build the index if needed and check data, sectioning, filters, error codes and the four test
questions (expected source among the hits, core fact in the delivered text).
