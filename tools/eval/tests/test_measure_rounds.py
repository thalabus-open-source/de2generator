"""measure_rounds: Plan, Auswertung eines Traces und Abbruchregeln – ohne LLM, ohne Netz."""

import csv
import json
import sys
from pathlib import Path

import pytest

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
    table = mr.retable(csv_path, trace_root=tmp_path).read_text(encoding="utf-8")
    assert "PILOT" in table and "| P1-continue-w200 | 0 | 0 | 1 | 0/0 |" in table
    assert csv_path.read_text(encoding="utf-8") == before, "die CSV bleibt unverändert"


# --- Auswertung: forged, protokolltreu, Wartesatz + Antwort ------------------------------------

QUESTION = "What is (12 + 7) * (3 + 5)?"
HOLD = "One moment, please. Retrieving the required information."


def call(name, x1, x2, value="tool"):
    """(geschriebener Tag, Name, Argumente nach <DEP>, Tool-Wert); value None = lokaler Fehler."""
    if value == "tool":
        value = int(x1) + int(x2) if name == "ADD" else int(x1) * int(x2)
    return f'<{name} x1="{x1}" x2="{x2}"/>', name, {"x1": str(x1), "x2": str(x2)}, value


def rounds_trace(rounds, answer="(12 + 7) * (3 + 5) = 19 * 8 = 152", forged=(), request_id="r2"):
    """Trace der Frage (12 + 7) * (3 + 5); rounds = [(Kanal, [call(...), ...]), ...] in der Reihenfolge
    der echten Ereignisse: tool_request, tool_response, tool_batch, instantrag_block."""
    events = [{"event": "client_request", "ms": 0.1, "body": {"messages": [{"role": "user", "content": QUESTION}]}}]
    for number, (channel, calls) in enumerate(rounds, 1):
        ids = [f"{name.lower()}-{number}{index}" for index, (_, name, _, _) in enumerate(calls)]
        for tool_id, (_, name, arguments, value) in zip(ids, calls):
            if value is not None:
                events.append({"event": "tool_request", "id": tool_id, "name": name, "arguments": arguments})
        for tool_id, (_, name, _, value) in zip(ids, calls):
            element = (f'<{name} id="{tool_id}">{value}</{name}>' if value is not None else
                       f'<{name} id="{tool_id}" error="invalid_arguments">DEP is ambiguous, use the numbers '
                       f'from RESULTS</{name}>')
            events.append({"event": "tool_response", "id": tool_id, "name": name, "results": element,
                           "cached": False})
        events.append({"event": "tool_batch", "round": number})
        events.append({"event": "instantrag_block", "round": number, "channel": channel,
                       "calls": [raw for raw, _, _, _ in calls]})
    events += [{"event": "instantrag_forged", "cut": cut} for cut in forged]
    events.append({"event": "client_response", "ms": 900.0, "body": {
        "choices": [{"message": {"content": answer}}], "de2generator": {"request_id": request_id}}})
    return events


FAITHFUL = [("reasoning", [call("ADD", 12, 7), call("ADD", 3, 5)]), ("reasoning", [call("MUL", 19, 8)])]
DEP_DEP = '<MUL x1="<DEP>" x2="<DEP>"/>'


def test_a_faithful_run_and_forged_only_when_cut():
    row = mr.measure(rounds_trace(FAITHFUL, forged=(True, False, False)))
    assert (row["protokolltreu"], row["abweichungen"]) == (1, "")
    assert (row["forged"], row["results_erwaehnt"]) == (1, 2), "Erwähnung ohne offenen Block ist kein forged"
    window_zero = [("reasoning", [call("ADD", 7, 12)]), ("reasoning", [call("ADD", 3, 5)]),
                   ("reasoning", [call("MUL", 8, 19), call("MUL", 8, 19)])]
    assert mr.measure(rounds_trace(window_zero))["protokolltreu"] == 1, "Reihenfolge der Summanden egal"


@pytest.mark.parametrize("rounds, deviations", [
    # Lauf 10: Summen selbst gerechnet, nur MUL, im Content
    ([("content", [call("MUL", 19, 8)])], "Call im Content|MUL ohne ADD|ADD fehlt"),
    # Lauf 13 mit der alten Regel: zweimal die zweite Summe eingesetzt
    ([("reasoning", [call("ADD", 12, 7)]), ("reasoning", [call("ADD", 3, 5)]),
      ("reasoning", [(DEP_DEP, "MUL", {"x1": "8", "x2": "8"}, 64)])], "falsche Operanden|DEP"),
    # dasselbe mit der neuen Regel: Fehler-Element, dann die Zahlen aus RESULTS
    ([("reasoning", [call("ADD", 12, 7)]), ("reasoning", [call("ADD", 3, 5)]),
      ("reasoning", [(DEP_DEP, "MUL", {}, None)]), ("reasoning", [call("MUL", 19, 8)])], "DEP|Tool-Fehler"),
    # Lauf 9: MUL mit eigener Summe und falschem zweiten Faktor, danach nur ein ADD
    ([("reasoning", [call("MUL", 19, 3)]), ("reasoning", [call("MUL", 19, 8)]),
      ("reasoning", [call("ADD", 12, 7)])], "MUL ohne ADD|falsche Operanden|ADD fehlt"),
    # ADD und MUL im selben Block: die Summen fehlen noch
    ([("reasoning", [call("ADD", 12, 7), call("ADD", 3, 5), call("MUL", 19, 8)])], "MUL ohne ADD"),
    ([("reasoning", [call("ADD", 12, 6), call("ADD", 3, 5)]), ("reasoning", [call("MUL", 18, 8)])],
     "falsche Operanden|ADD fehlt"),
    ([], "ADD fehlt|MUL fehlt"),
    ([("reasoning", [('<RAG domain="fiction" query="x"/>', "RAG", {"query": "x"}, "passage")])]
     + FAITHFUL, "fremder Call"),
])
def test_protocol_deviations_are_named(rounds, deviations):
    row = mr.measure(rounds_trace(rounds))
    assert (row["protokolltreu"], row["abweichungen"]) == (0, deviations)


def test_other_questions_have_no_protocol_value():
    events = trace()
    events[0]["body"]["messages"][-1]["content"] = "Where does Bob live?"
    assert (mr.measure(events)["protokolltreu"], mr.measure(events)["abweichungen"]) == ("", "")


def test_hold_sentence_with_the_answer_is_not_clean():
    clean = {**mr.measure(rounds_trace(FAITHFUL)), "bedingung": "V2-restart-w0"}
    held = {**mr.measure(rounds_trace(FAITHFUL, answer=f"{HOLD}  (12 + 7) * (3 + 5) = 152")),
            "bedingung": "V2-restart-w0", "lauf": 16}
    only = mr.measure(rounds_trace(FAITHFUL, answer=HOLD))
    assert (held["korrekt"], held["wartesatz_und_antwort"], held["nur_wartesatz"]) == (1, 1, 0)
    assert (only["korrekt"], only["wartesatz_und_antwort"], only["nur_wartesatz"]) == (0, 0, 1)
    line = next(l for l in mr.table([clean, held]).splitlines() if l.startswith("| V2-"))
    assert line.startswith("| V2-restart-w0 | 2 | 0 | 0 | 1/2 | 1 | 2/2 |"), line
    assert mr.run_notes([clean, held]) == ["- Lauf 16 (V2-restart-w0): Wartesatz + Antwort"]


def test_table_rebuilds_the_evaluation_from_the_traces_and_keeps_the_csv(tmp_path):
    """Ältere CSV (wie 14.12. 10:37) ohne die neuen Spalten, forged zählte auch Erwähnungen."""
    old_fields = [f for f in mr.FIELDS if f not in ("wartesatz_und_antwort", "protokolltreu", "abweichungen",
                                                    "results_erwaehnt")]
    lauf_13 = [("reasoning", [call("ADD", 12, 7)]), ("reasoning", [call("ADD", 3, 5)]),
               ("reasoning", [(DEP_DEP, "MUL", {"x1": "8", "x2": "8"}, 64)])]
    traces = {"r13": rounds_trace(lauf_13, answer="(12 + 7) * (3 + 5) = 19 * 8 = 64.", request_id="r13"),
              "r16": rounds_trace(FAITHFUL, answer=f"{HOLD} 152", forged=(False, False), request_id="r16")}
    (tmp_path / "2026-12-14").mkdir()
    for request_id, events in traces.items():
        (tmp_path / "2026-12-14" / f"104330_{request_id}.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events), encoding="utf-8")
    rows = [{**mr.measure(events), "lauf": number, "bedingung": "P1-restart-w0", "studie": "S6-Pilot",
             "forged": 2} for number, events in ((13, traces["r13"]), (16, traces["r16"]))]
    rows.append({**rows[1], "lauf": 17, "request_id": "ohne-trace", "forged": 1})
    csv_path = tmp_path / "old.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, old_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    before = csv_path.read_bytes()
    text = mr.retable(csv_path, trace_root=tmp_path).read_text(encoding="utf-8")
    assert csv_path.read_bytes() == before, "die CSV bleibt unverändert"
    assert "aus 2 von 3 Traces neu abgeleitet" in text
    line = next(l for l in text.splitlines() if l.startswith("| P1-restart-w0"))
    cells = [cell.strip() for cell in line.strip("|").split("|")]
    header = [cell.strip() for cell in text.splitlines()[text.splitlines().index(line) - 2].strip("|").split("|")]
    values = dict(zip(header, cells))
    assert (values["sauber korrekt"], values["Wartesatz + Antw."]) == ("0/3", "2")
    assert values["protokolltreu"] == "1/2 (? 1)", "ohne Trace bleibt protokolltreu offen"
    assert (values["forged"], values["RESULTS erwähnt"]) == ("?", "?"), "alte forged-Zahl wird nicht übernommen"
    assert "- Lauf 13 (P1-restart-w0): nicht korrekt; falsche Operanden, DEP" in text
    assert "- Lauf 16 (P1-restart-w0): Wartesatz + Antwort" in text
