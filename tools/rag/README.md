# Mini-RAG

Suche über die synthetischen Geschichten in `data/` für das Tool `RAG`
(`tools/PROTOCOL.md`). Chroma mit persistentem Index unter `tools/rag/index/` und lokalem
Embedding-Modell all-MiniLM-L6-v2 (ONNX, von Chroma mitgeliefert, ohne torch). Die Telemetrie
von Chroma ist aus.

## Einrichtung

Alle Befehle im Repo-Root, in der `.venv`:

```powershell
.venv\Scripts\python.exe -m pip install -r tools\rag\requirements.txt
.venv\Scripts\python.exe -m tools.rag.build_index
```

Beim ersten Bau lädt Chroma das Embedding-Modell (ca. 80 MB, mit SHA256-Prüfung) nach
`tools/rag/models/`. Index und Modell sind nicht versioniert (`tools/rag/.gitignore`).
Prüft ein HTTPS-Scanner den Verkehr mit eigenem Zertifikat, scheitern pip und der
Modell-Download an der TLS-Prüfung. Dann `SSL_CERT_FILE` (und für pip `PIP_CERT`) nur für diese
Shell auf ein lokales CA-Bundle setzen; die TLS-Prüfung bleibt aktiv.

`build_index` baut nur neu, wenn sich Katalog oder Geschichten geändert haben; `--force` baut
immer neu.

## Abschnitte

Jede Geschichte wird in Abschnitte à 2–3 Absätze geteilt, möglichst höchstens 800 Zeichen, bei
Gleichstand größere Gruppen vorn. Metadaten je Abschnitt: `domain`, `book_series_id`,
`book_id`, `section` (ab 1), `title`.

## Schnittstelle

```python
from tools.rag import RagError, search

search(domain: str, query: str, book_series_id: str | None = None,
       book_id: str | None = None, k: int = 2) -> list[dict]
# -> [{"source": "fiction/S-bob_the_cat/B-2", "text": "…"}, …]  bestes Ergebnis zuerst
```

- Texte höchstens ca. 800 Zeichen, längere werden am Wortende gekürzt.
- Leere Strings bei `book_series_id` und `book_id` gelten als nicht gesetzt.
- Fehler als `RagError` mit `code` und `message`:

| Code | Fall |
|---|---|
| `invalid_arguments` | `domain` oder `query` fehlt, `query` über 200 Zeichen, `k` nicht 1–2, `book_id` ohne `book_series_id` |
| `no_results` | unbekannte Domäne, Reihe oder Buch; kein Treffer |
| `tool_unavailable` | Index fehlt oder Chroma-Fehler |

Es gibt keine Mindest-Ähnlichkeit: Eine Frage außerhalb der Geschichten liefert trotzdem die
nächsten Abschnitte.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tools\rag\tests
```

Die Tests bauen den Index bei Bedarf und prüfen Daten, Abschnittsbildung, Filter, Fehlercodes
und die vier Testfragen (erwartete Quelle unter den Treffern, Kernfakt im gelieferten Text).
