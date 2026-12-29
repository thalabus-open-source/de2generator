# Results of the eval scripts

`compare_models.py`, `continuation_probe.py` and `measure_rounds.py` write their results here (CSV,
JSONL, tables). They contain model answers and are not versioned; only this file is versioned.

## `measure_rounds_*` – S6 is a PILOT

- The S6 run (`measure_rounds.py`, 8 conditions × n=5) is a **pilot**. Its data serves the **variance
  estimate** and the **sample size planning** for the later main measurement.
- The pilot data does **not** go into the main measurement, neither pooled nor as additional runs.
- Marking: every CSV line has the value `S6-Pilot` in the column `studie`, and the table (`.md`)
  starts with this note. The main measurement runs with its own `--studie` value and its own `--seed`.
- `measure_rounds_used.txt` lists all questions already sent. The file is kept: the main measurement
  shall not repeat a pilot question either (response cache of the gateway).
