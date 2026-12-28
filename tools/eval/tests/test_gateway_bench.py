"""Gateway-Mikrobenchmark: Wahrheit (drei Hand-Fälle, Umfang, Unabhängigkeit von src/) und Bench
(Abbruch bei echtem Transport, Ablauf). Ohne LLM, ohne Netz: alle Verbindungen über den Fake."""

import ast
import re
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gateway_bench as gb  # noqa: E402
import gateway_truth as gt  # noqa: E402


@pytest.fixture(scope="module")
def specs():
    return {spec["stream_id"]: spec for spec in gt.generate()}


def test_scope_and_determinism(specs, tmp_path):
    """Version 2: F1–F14 und F15 in beiden Modi; v2.1 ohne Schalter wie Version 1."""
    version_1 = {"F1": 80, "F2": 164, "F3": 110, "F4": 64, "F5": 56, "F6": 24, "F7": 48, "F8": 64,
                 "F9": 40, "F10": 48, "F11": 56, "F12": 28, "F13": 28, "F14": 48}
    for mode in ("v2.1", "v2.2"):
        counts = {}
        for spec in specs.values():
            if spec["variant"].get("dep", "v2.1") == mode:
                counts[spec["family"]] = counts.get(spec["family"], 0) + 1
        assert counts == {**version_1, "F15": 176}, mode
    assert not any("dep" in spec["variant"] for spec in list(specs.values())[:858]), "v2.1 wie Version 1"
    assert all(spec["graded"] for spec in specs.values())
    first = gt.write_truth(gt.generate(), tmp_path / "a.jsonl")
    assert first == gt.write_truth(gt.generate(), tmp_path / "b.jsonl"), "fester Seed, gleiche SHA-256"


def test_truth_imports_nothing_from_src():
    tree = ast.parse(Path(gt.__file__).read_text(encoding="utf-8"))
    modules = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    modules |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert not modules & {"instantrag", "orchestration", "streaming", "utils", "api", "src", "de2generator"}
    assert "sys.path.insert" not in Path(gt.__file__).read_text(encoding="utf-8")


def test_hand_case_single_call_continue(specs):
    """F1.1: ein Aufruf, Fortsetzung (G4, §11.12 E), Blockende Kanalwechsel."""
    expect = specs["F1.1-fix7-continue-w200-restart-p1-r4"]["expect"]
    assert expect["blocks"] == [{"upstream": 0, "round": 1, "channel": "reasoning", "calls": ['<ADD x1="12" x2="7"/>'],
                                 "cut_at": 57, "reason": "channel"}]
    assert expect["executions"] == [{"id": "add-1", "name": "ADD", "arguments": {"x1": "12", "x2": "7"}}]
    (following,) = expect["next_requests"]
    assert following["form"] == "continue"
    assert following["messages"][-1] == {"role": "assistant", "content": (
        '<think>\nI need the sum first. I must obtain <ADD x1="12" x2="7"/>\n'
        '<RESULTS><ADD id="add-1">19</ADD></RESULTS>\n')}
    assert following["messages"][:2] == [{"role": "system", "content": gt.SYS},
                                         {"role": "user", "content": "What is (12 + 7) * 2?"}]
    assert (expect["rounds"], expect["answer"]) == (1, "The answer is ready.")


def test_hand_case_two_dep_after_one_sum_per_round_restart(specs):
    """F11.7 (D4): je eine Summe in zwei Runden, dann MUL mit zwei <DEP> → Fehler, keine Ausführung."""
    expect = specs["F11.7-fix1-restart-w200-restart-p1-r4"]["expect"]
    assert [e["id"] for e in expect["executions"]] == ["add-1", "add-2"]
    assert expect["errors"] == [{"id": "mul-1", "name": "MUL", "code": "invalid_arguments"}]
    assert expect["next_requests"][-1]["messages"][-1] == {"role": "user", "content": (
        '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD> '
        '<MUL id="mul-1" error="invalid_arguments">…</MUL></RESULTS>')}
    assert expect["rounds"] == 3


def test_hand_case_block_of_only_a_repeat(specs):
    """F8.3 (Q20): ein Block nur aus einer Wiederholung wird geschnitten und ist eine Runde."""
    expect = specs["F8.3-fix1-continue-w200-restart-p1-r4"]["expect"]
    assert [b["calls"] for b in expect["blocks"]] == [['<ADD x1="1" x2="2"/>'], ['<ADD x1="1" x2="2"/>']]
    assert expect["cached"] == ["add-1"] and len(expect["executions"]) == 1
    assert expect["next_requests"][1]["messages"][-1]["content"] == (
        '<think>\nI must obtain <ADD x1="1" x2="2"/>\n<RESULTS><ADD id="add-1">3</ADD></RESULTS>\n'
        'So <ADD x1="1" x2="2"/>\n<RESULTS><ADD id="add-1">3</ADD></RESULTS>\n')
    assert expect["rounds"] == 2


def test_hand_case_dependency_graph_v22(specs):
    """F15.1 im Modus v2.2 (§12.4, §12.5): ein Block, drei Aufrufe, ADD mit 120 und 63; zwei
    Modellanfragen; derselbe Stream in v2.1 kennt <DEP:n> nicht (§12.8)."""
    expect = specs["F15.1-fix1-continue-w200-restart-p1-r4-v22"]["expect"]
    assert expect["executions"][-1] == {"id": "add-1", "name": "ADD", "arguments": {"x1": "120", "x2": "63"}}
    (following,) = expect["next_requests"]
    assert following["messages"][-1]["content"] == (
        '<think>\nI must obtain <MUL x1="10" x2="12"/> and <MUL x1="7" x2="9"/>, then '
        '<ADD x1="<DEP:1>" x2="<DEP:2>"/>\n<RESULTS><MUL id="1">120</MUL> '
        '<MUL id="2">63</MUL> <ADD id="3">183</ADD></RESULTS>\n')
    assert expect["blocks"][0]["dependencies"] == [{"dep": 3, "status": "resolved"}]
    old = specs["F15.1-fix1-continue-w200-restart-p1-r4"]["expect"]
    assert [call for block in old["blocks"] for call in block["calls"]] == ['<MUL x1="10" x2="12"/>',
                                                                           '<MUL x1="7" x2="9"/>']


def test_window_boundary_follows_q6(specs):
    in_block = specs["F2.14-fix7-continue-w200-restart-p1-r4"]["expect"]["blocks"][0]
    out_of_block = specs["F2.15-fix7-continue-w200-restart-p1-r4"]["expect"]["blocks"][0]
    assert len(in_block["calls"]) == 2, "Lücke 199: das < am Fensterende ist ein unvollständiger Tag"
    assert (len(out_of_block["calls"]), out_of_block["reason"]) == (1, "window"), "Lücke 200: Fenster erreicht"


def test_wilson_interval():
    low, high = gb.wilson(64, 64)
    assert round(100 * low, 1) == 94.3 and high == 1.0
    assert round(100 * gb.wilson(834, 834)[0], 1) == 99.5


class LeakyFake(gb.Fake):
    """Ein Fake, der eine Anfrage an einen echten Transport weitergibt."""

    def _llm(self, request):
        return httpx.HTTPTransport().handle_request(request)


def test_bench_aborts_when_a_real_transport_would_be_reached(specs):
    spec = specs["F1.1-fix7-continue-w200-restart-p1-r4"]
    said = []
    result = gb.run([spec], gt.RESULTS_DIR, say=said.append, fake=LeakyFake())
    assert result[0] == 3 and said and said[0].startswith("ABBRUCH")


def test_guard_blocks_real_transports():
    guard = gb.Guard()
    with guard.active():
        with pytest.raises(gb.RealTransportBlocked):
            httpx.Client().get("http://bench.invalid/")
    assert guard.tripped == ["http://bench.invalid/"]


def test_the_bench_pins_every_switch():
    """Werte aus der Shell oder der .env ändern kein Ergebnis; Backend und Adresse entfernt die Bench."""
    source = (gb.ROOT / "src" / "instantrag" / "instantrag.py").read_text(encoding="utf-8")
    switches = set(re.findall(r'^[A-Z_]+_ENV = "(INSTANTRAG_[A-Z_]+)"', source, re.M))
    assert {"INSTANTRAG_RAG_SECTIONS", "INSTANTRAG_RAG_DEDUP"} <= switches
    assert switches - {"INSTANTRAG_BACKEND", "INSTANTRAG_URL"} <= set(gb.ENV)


def test_bench_runs_streams_through_the_app(specs):
    chosen = [specs["F1.1-fix7-continue-w200-restart-p1-r4"], specs["F7.5-rnd-restart-w200-restart-p1-r4"]]
    code, rows, groups, _, guard = gb.run(chosen, gt.RESULTS_DIR, say=lambda text: None)
    assert code == 0 and not guard.tripped and len(rows) == 2
    assert all(row["metrics"]["absturzfrei"] == (1, 1) for row in rows)


def test_one_variant_per_case_matches_the_frozen_truth(specs):
    """Regressionstest: je Modus und Fall die erste Variante (knapp 300 Streams, wenige Sekunden) durch
    die echte App; jede Abweichung von der eingefrorenen Wahrheit ist ein Fehlschlag. Der volle Lauf
    bleibt tools/eval/gateway_bench.py."""
    chosen, seen = [], set()
    for spec in specs.values():                      # je Modus und Fall die erste Variante
        key = (spec["variant"].get("dep", "v2.1"), spec["case"])
        if key not in seen:
            seen.add(key)
            chosen.append(spec)
    code, rows, _, seconds, guard = gb.run(chosen, gt.RESULTS_DIR, say=lambda text: None)
    assert code == 0 and not guard.tripped
    failing = [(row["stream_id"], row["notes"][:2]) for row in rows if not row["bestanden"] and not row["quoted"]]
    assert failing == []
    assert all(row["quoted_executed"] for row in rows if row["quoted"]), "F6.1–F6.5: wie vom Protokoll verlangt"
    assert seconds < 15, f"{seconds:.1f} s"
