# Daten für die Mini-RAG

Alle Daten in diesem Ordner sind **synthetisch und mit KI erstellt**. Personen, Orte, Namen und
Ereignisse sind frei erfunden. Die Fakten sind absichtlich nicht aus Weltwissen ableitbar, damit
sich Antworten nur über die RAG belegen lassen.

## Aufbau

- `catalog.json`: Domänen, Buchreihen (`S-…`) und Bücher (`B-…`) mit Titel, Kurzbeschreibung und
  Dateipfad relativ zu diesem Ordner. Buch-IDs sind nur innerhalb einer Reihe eindeutig.
- `stories/<book_series_id>/<book_id>.md`: eine Geschichte pro Buch, auf Englisch,
  150–250 Wörter. Die erste Zeile ist der Titel (`# …`), danach folgen Absätze, getrennt durch
  eine Leerzeile.

## Regeln für die Texte

- Keine spitzen Klammern, damit Abschnitte unverändert in `<RESULTS>` stehen können
  (`tools/PROTOCOL.md`, Abschnitt 3).
- Jedes Buch enthält einen Kernfakt, der nur in diesem Buch vorkommt. Die Tests unter
  `tools/rag/tests/` prüfen, dass die Testfragen das richtige Buch finden.

Der Index wird mit `tools/rag/build_index.py` aus diesen Dateien gebaut (siehe
`tools/rag/README.md`).
