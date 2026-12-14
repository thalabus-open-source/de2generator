"""measure_rounds: Plan, Auswertung eines Traces und Abbruchregeln – ohne LLM, ohne Netz."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import measure_rounds as mr  # noqa: E402


def test_plan_blocks_all_conditions_and_unique_questions():
    runs = mr.plan_runs(5, 7, used={"What is (1000 + 1000) * (1000 + 1000)?"})
    assert len(runs) == 40
    for block in range(1, 6):
        names = sorted(r.condition.name for r in runs if r.block == block)
        assert names == sorted(c.name for c in mr.CONDITIONS)
    assert len({r.question for r in runs}) == 40
    assert runs == mr.plan_runs(5, 7, used={"What is (1000 + 1000) * (1000 + 1000)?"}), "fester Seed"
    assert all(r.expected == mr.expected_value(r.question) for r in runs)
    assert mr.Condition("V2", "continue", 0).overrides() == {
        "resume": "continue", "content_call": "into_think", "block_window": 0, "parallel": 1}


def test_answer_numbers_ignore_separators():
    assert 88894992 in mr.answer_numbers("8,798 × 10,104 = 88,894,992.")
    assert 152 in mr.answer_numbers("(12 + 7) × (3 + 5) = 19 × 8 = 152")


def trace(window=200, resume="continue", content_call="into_think"):
    question = "What is (12 + 7) * (3 + 5)?"
    return [
        {"event": "client_request", "ms": 0.1, "body": {"messages": [
            {"role": "system", "content": "x"}, {"role": "user", "content": question}]}},
        {"event": "instantrag_settings", "ms": 0.2, "resume": resume, "content_call": content_call,
         "block_window": window, "parallel": True, "ignored": []},
        {"event": "upstream_request", "ms": 10.0, "restart": 0, "attempt": 0, "reason": "initial", "client_ms": 0.1},
        {"event": "instantrag_block", "ms": 600.0, "restart": 0, "attempt": 0, "calls": ["a", "b"],
         "cut_ms": 500.0, "pre_tool_ms": 1.0, "window_wait_ms": 100.0},
        {"event": "tool_batch", "ms": 590.0, "restart": 0, "attempt": 0, "wall_ms": 20.0, "sum_ms": 35.0,
         "client_ms": 0.1},
        {"event": "upstream_end", "ms": 520.0, "restart": 0, "attempt": 0, "end": "closed by caller",
         "deltas": {"reasoning": 40, "content": 0}},
        {"event": "decision", "ms": 601.0, "restart": 0, "attempt": 0},
        {"event": "instantrag_resume", "ms": 601.0, "mode": "continue", "content_call": "into_think"},
        {"event": "upstream_request", "ms": 603.0, "restart": 0, "attempt": 1, "reason": "instantrag:continue"},
        {"event": "upstream_end", "ms": 1500.0, "restart": 0, "attempt": 1, "end": "complete",
         "usage": {"prompt_tokens": 100, "completion_tokens": 30}, "deltas": {"reasoning": 20, "content": 9}},
        {"event": "client_response", "ms": 1510.0, "body": {"choices": [{"message": {"content": "19 × 8 = 152"}}],
                                                            "de2generator": {"request_id": "r1",
                                                                             "recovery_attempts": 0}}},
    ]


def test_measure_reads_the_trace():
    row = mr.measure(trace())
    assert (row["korrekt"], row["erwartet"], row["llm_anfragen"], row["runden"]) == (1, 152, 2, 1)
    assert (row["runde1_gebuendelt"], row["calls_je_block"], row["formen"]) == (1, "2", "continue:into_think")
    assert (row["llm_ms"], row["overhead_ms"], row["deltas_reasoning"]) == (490.0 + 897.0, 9.9 + 2.0 + 1.0, 60)
    assert mr.settings_problem(trace(), mr.Condition("P1", "continue", 200)) == ""
    assert "statt" in mr.settings_problem(trace(window=0), mr.Condition("P1", "continue", 200))


def test_run_all_stops_on_a_wrong_condition_and_on_errors(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in trace(window=0)), encoding="utf-8")
    runs = mr.plan_runs(1, 1)
    good = next(r for r in runs if r.condition.window == 0 and r.condition.form == "continue")
    bad = next(r for r in runs if r.condition.window == 200)
    said = []
    for run, result, code in ((good, {"request_id": "r1"}, 0), (bad, {"request_id": "r1"}, 1),
                              (good, {"error": "HTTP 502: x"}, 1)):
        output = mr.Output(f"t{run.index}{code}", tmp_path)
        assert mr.run_all([run], lambda r, p: result, {"P1": "", "V2": ""}, output, max_requests=10,
                          trace_lookup=lambda rid: path, remember=lambda q: None, say=said.append) == code
    rows = [line for path in tmp_path.glob("t*.csv")
            for line in path.read_text(encoding="utf-8").splitlines()[1:]]
    assert rows and all(row.startswith("S6-Pilot,") for row in rows), "jede Zeile als Pilot gekennzeichnet"
    output = mr.Output("budget", tmp_path)
    assert mr.run_all([good], lambda r, p: {}, {}, output, max_requests=3, say=said.append,
                      remember=lambda q: None) == 1
    assert said[-1].startswith("Stopp vor Lauf")
    assert "PILOT" in output.finish() and "Hauptmessung" in output.table_path.read_text(encoding="utf-8")


def test_conditions_can_be_chosen():
    chosen = mr.selected_conditions(["V2-restart-w0", "P1-restart-w200"])
    assert [c.name for c in chosen] == ["P1-restart-w200", "V2-restart-w0"]
    runs = mr.plan_runs(3, 1, conditions=chosen)
    assert len(runs) == 6 and {r.condition for r in runs} == set(chosen)
    assert mr.selected_conditions(None) == mr.CONDITIONS
    try:
        mr.selected_conditions(["P1-continue"])
    except ValueError as exc:
        assert "P1-continue" in str(exc)
    else:
        raise AssertionError("unbekannte Bedingung muss abgelehnt werden")


def test_a_rejected_continuation_violates_the_condition():
    events = trace()
    events.insert(-1, {"event": "instantrag_resume", "ms": 1505.0, "mode": "restart",
                       "fallback": "continuation rejected with HTTP 400"})
    events.insert(-1, {"event": "instantrag_resume", "ms": 1506.0, "mode": "restart", "sticky": True,
                       "fallback": "sticky: continuation rejected with HTTP 400"})
    row = mr.measure(events)
    assert (row["bedingung_verletzt"], row["verletzung"]) == (1, "continuation rejected with HTTP 400")
    assert mr.measure(trace())["bedingung_verletzt"] == 0


def test_table_counts_violated_and_aborted_runs_apart(tmp_path):
    good = {**mr.measure(trace()), "bedingung": "P1-continue-w200", "studie": "S6-Pilot"}
    violated = {**good, "bedingung_verletzt": 1, "verletzung": "continuation rejected with HTTP 400",
                "gesamt_ms": 99000.0}
    aborted = {"studie": "S6-Pilot", "bedingung": "P1-continue-w200", "fehler": "HTTP 400: …"}
    line = next(l for l in mr.table([good, violated, aborted]).splitlines() if l.startswith("| P1-"))
    assert line.startswith("| P1-continue-w200 | 1 | 1 | 1 | 1/1 |"), line
    assert "| 1.5 |" in line, "der verletzte Lauf (99 s) geht nicht in den Median ein"
    # Abgebrochener Lauf wie am 14.12.: bleibt in der CSV, die neu gebaute Tabelle wertet ihn nicht aus
    csv_path = tmp_path / "run.csv"
    output = mr.Output("run", tmp_path)
    output.add(aborted)
    before = csv_path.read_text(encoding="utf-8")
    table = mr.retable(csv_path).read_text(encoding="utf-8")
    assert "PILOT" in table and "| P1-continue-w200 | 0 | 0 | 1 | 0/0 |" in table
    assert csv_path.read_text(encoding="utf-8") == before, "die CSV bleibt unverändert"
