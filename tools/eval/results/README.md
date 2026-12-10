# Ergebnisse der Eval-Skripte

Hier schreiben `compare_models.py`, `continuation_probe.py` und `measure_rounds.py` ihre Ergebnisse
(CSV, JSONL, Tabellen). Sie enthalten Modellantworten und werden nicht versioniert; versioniert ist
nur diese Datei.

## `measure_rounds_*` – S6 ist ein PILOT

- Der S6-Lauf (`measure_rounds.py`, 8 Bedingungen × n=5) ist ein **Pilot**. Seine Daten dienen der
  **Varianzschätzung** und der **Fallzahlplanung** für die spätere Hauptmessung.
- Die Pilotdaten gehen **nicht** in die Hauptmessung ein, auch nicht zusammengelegt oder als
  zusätzliche Läufe.
- Kennzeichnung: In jeder CSV-Zeile steht in der Spalte `studie` der Wert `S6-Pilot`, und die
  Tabelle (`.md`) beginnt mit diesem Hinweis. Die Hauptmessung läuft mit eigenem `--studie`-Wert
  und eigenem `--seed`.
- `measure_rounds_used.txt` listet alle schon gesendeten Fragen. Die Datei bleibt erhalten: Auch die
  Hauptmessung soll keine Pilotfrage wiederholen (Antwort-Cache des Gateways).
