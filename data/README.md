# Data for the mini RAG

All data in this folder is **synthetic and AI-generated**. People, places, names and events are
entirely invented. The facts are deliberately not derivable from world knowledge, so that answers can
only be supported by the RAG.

## Structure

- `catalog.json`: domains, book series (`S-…`) and books (`B-…`) with title, short description and
  file path relative to this folder. Book IDs are unique only within a series.
- `stories/<book_series_id>/<book_id>.md`: one story per book, in English, 150–250 words. The first
  line is the title (`# …`), followed by paragraphs separated by an empty line.

## Rules for the texts

- No angle brackets, so that sections can stand unchanged in `<RESULTS>`
  (`tools/PROTOCOL.md`, section 3).
- Every book contains a core fact that occurs only in this book. The tests under `tools/rag/tests/`
  check that the test questions find the right book.

The index is built from these files with `tools/rag/build_index.py` (see `tools/rag/README.md`).
