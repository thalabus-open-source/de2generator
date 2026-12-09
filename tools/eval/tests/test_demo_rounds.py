"""Smoke-Test für tools/eval/demo_rounds.py: vier Kombinationen ohne LLM und ohne Netz."""

import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL_DIR))

import demo_rounds  # noqa: E402


def test_vier_kombinationen_runden_und_zeiten():
    runs = {(run.window, run.parallel): run for run in demo_rounds.run_all(delay_ms=80)}
    assert set(runs) == set(demo_rounds.COMBINATIONS)
    for run in runs.values():
        assert run.answer == "27" and run.recovery_attempts == 0
    # Fenster 200: beide ADD in Runde 1 → 3 Anfragen, 2 Runden; Fenster 0: eine Runde je Aufruf
    assert [(len(runs[k].requests), runs[k].rounds) for k in (("200", "1"), ("200", "0"))] == [(3, 2)] * 2
    assert [(len(runs[k].requests), runs[k].rounds) for k in (("0", "1"), ("0", "0"))] == [(4, 3)] * 2
    first_parallel = runs[("200", "1")].batches[0]
    first_serial = runs[("200", "0")].batches[0]
    assert first_parallel["executed"] == first_serial["executed"] == 2
    # gleichzeitig etwa eine Verzögerung, seriell etwa zwei
    assert first_parallel["wall_ms"] < 1.6 * 80
    assert first_serial["wall_ms"] >= 2 * 80 * 0.9
    assert runs[("200", "1")].requests[2]["messages"][-1]["content"].endswith(
        '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>\n')


def test_bericht_und_exit_code(capsys):
    assert demo_rounds.main(["--delay-ms", "1"]) == 0
    out = capsys.readouterr().out
    assert "| BLOCK_WINDOW | PARALLEL |" in out and out.count("| 27 |") == 4
