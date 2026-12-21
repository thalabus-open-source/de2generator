"""Tests für tools/trace_view.py mit einer kleinen, erfundenen Trace-Datei. Aufruf im Repo-Root:

    .venv\\Scripts\\python.exe -m pytest tools/tests
"""

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # Repo-Root

from tools import trace_view  # noqa: E402

CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
LONG_THOUGHT = "The user asks where Bob lives. " * 8  # länger als 120 Zeichen

# Ein InstantRAG-Ablauf im Format von src/utils/trace.py: Block 1, Neustart mit Ergebnissen
EXAMPLE = [
    {"ms": 0.2, "event": "client_request",
     "body": {"model": "inkling-2-mini", "messages": [{"role": "system", "content": "S"},
                                                      {"role": "user", "content": "Where does Bob live?"}]}},
    {"ms": 3.0, "restart": 0, "attempt": 0, "event": "upstream_request", "reason": "initial",
     "endpoint_source": "model_endpoint", "url": "https://<GATEWAY>/v1/chat/completions",
     "payload": {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]}},
    {"ms": 900.0, "restart": 0, "attempt": 0, "event": "upstream_sse",
     "line": 'data: {"choices":[{"delta":{"reasoning_content":"The"}}]}'},
    {"ms": 950.0, "restart": 0, "attempt": 0, "event": "upstream_sse", "line": "data: [DONE]"},
    {"ms": 1200.0, "restart": 0, "attempt": 0, "event": "checkpoint", "channel": "thinking",
     "label": "thinking @ CHAR- 240", "ui_index": 0, "start": 0, "end": 240, "text": LONG_THOUGHT},
    {"ms": 2003.0, "restart": 0, "attempt": 0, "event": "upstream_end", "end": "complete", "status": 200,
     "finish_reason": "stop", "usage": {"prompt_tokens": 4700, "completion_tokens": 60,
                                        "completion_tokens_details": {"reasoning_tokens": 40}},
     "lines": 2, "duration_ms": 2000.0, "error": None, "reasoning": "x" * 240, "content": f"I must obtain {CALL}"},
    {"ms": 2005.0, "restart": 0, "attempt": 0, "event": "instantrag", "where": "content-tail", "call": CALL,
     "ui_index": 1, "outcome": "armed"},
    {"ms": 2010.0, "restart": 0, "attempt": 0, "event": "instantrag_resume", "mode": "restart",
     "channel": "content", "fallback": "INSTANTRAG_CONTENT_CALL=restart"},
    {"ms": 2011.0, "restart": 0, "attempt": 0, "event": "decision", "verdict": "resume", "reason": "instantrag"},
    {"ms": 2020.0, "restart": 0, "attempt": 1, "event": "upstream_request", "reason": "instantrag",
     "payload": {"messages": [{"role": "system"}, {"role": "user"}, {"role": "user"}]}},
    {"ms": 2500.0, "restart": 0, "attempt": 1, "event": "upstream_sse",
     "line": 'data: {"choices":[{"delta":{"content":"Bob"}}]}'},
    {"ms": 3020.0, "restart": 0, "attempt": 1, "event": "upstream_end", "end": "complete", "status": 200,
     "finish_reason": "stop", "usage": {"prompt_tokens": 5000, "completion_tokens": 400},
     "duration_ms": 500.0, "reasoning": "", "content": "Bob lives at 14 Willow Lane."},
    {"ms": 3021.0, "restart": 0, "attempt": 1, "event": "decision", "verdict": "complete", "reason": None},
    {"ms": 3030.0, "restart": 0, "attempt": 1, "event": "client_response", "status": 200,
     "body": {"choices": [{"message": {"content": "Bob lives at 14 Willow Lane."}}],
              "de2generator": {"recovery_attempts": 0, "instantrag_rounds": 1}}},
]


def write_trace(path: Path, events: list[dict], broken_line: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(event, ensure_ascii=False) for event in events]
    if broken_line:
        lines.insert(3, '{"ms": 999, "event": "upstream_sse", "line": "abgebroch')  # halb geschrieben
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def view(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = trace_view.main(list(argv), out=out)
    return code, out.getvalue()


@pytest.fixture()
def trace_file(tmp_path) -> Path:
    return write_trace(tmp_path / "trace" / "2026-12-08" / "100000_abc.jsonl", EXAMPLE, broken_line=True)


def test_zeitleiste_ohne_sse_mit_kernfeldern(trace_file):
    code, text = view(str(trace_file))
    assert code == trace_view.EXIT_OK
    assert "14 Ereignisse, davon 3 SSE-Zeilen ausgeblendet, 1 unlesbare Zeile(n)" in text
    rows = text.splitlines()[3:]
    assert len(rows) == 11 and not any("upstream_sse" in row for row in rows)
    assert "model=inkling-2-mini, messages=system,user" in rows[0]
    assert "reason=initial, messages=system,user" in rows[1]
    assert "reason=instantrag, messages=system,user,user" in text
    # usage, Dauer und Tokens/s: 60 Tokens in 2 s = 30 Tok/s; 400 in 0,5 s = 800 Tok/s
    assert "usage prompt=4700 completion=60 reasoning=40, Dauer 2.00 s, 30 Tok/s, reasoning 240 Z." in text
    assert "Dauer 0.50 s, 800 Tok/s, reasoning 0 Z." in text
    checkpoint = next(row for row in rows if "checkpoint" in row)
    assert checkpoint.endswith(LONG_THOUGHT[:120] + " …") and "[0:240]" in checkpoint
    assert "where=content-tail, outcome=armed" in text
    assert "mode=restart, channel=content, fallback=INSTANTRAG_CONTENT_CALL=restart" in text
    assert "verdict=resume, reason=instantrag" in text
    assert "instantrag_rounds=1, content=Bob lives at 14 Willow Lane." in text
    assert [row.split()[1] for row in rows[1:]][:2] == ["1", "1"] and rows[-1].split()[1] == "2"


def test_sse_eines_versuchs(trace_file):
    code, text = view(str(trace_file), "--sse", "1")
    assert code == trace_view.EXIT_OK
    assert "Rohe SSE-Zeilen von Versuch 1 (Neustart 0): 2" in text
    assert 'data: {"choices":[{"delta":{"reasoning_content":"The"}}]}' in text and "data: [DONE]" in text
    assert '"content":"Bob"' not in text, "Versuch 2 gehört nicht dazu"


def test_latest_nimmt_die_neueste_datei(tmp_path):
    write_trace(tmp_path / "trace" / "2026-12-07" / "235959_alt.jsonl", EXAMPLE[:1])
    newest = write_trace(tmp_path / "trace" / "2026-12-08" / "090000_neu.jsonl", EXAMPLE[:2])
    write_trace(tmp_path / "trace" / "2026-12-08" / "080000_frueher.jsonl", EXAMPLE[:3])
    assert trace_view.latest_trace(tmp_path / "trace") == newest
    code, text = view("--latest", "--dir", str(tmp_path / "trace"))
    assert code == trace_view.EXIT_OK and "090000_neu.jsonl" in text


def test_ohne_datei_exit_2(tmp_path, capsys):
    assert view("--latest", "--dir", str(tmp_path / "leer"))[0] == trace_view.EXIT_NO_TRACE
    assert view(str(tmp_path / "fehlt.jsonl"))[0] == trace_view.EXIT_NO_TRACE
    assert "Keine Trace-Datei gefunden" in capsys.readouterr().err


# Ereignisse des Proxy-Modus mit mehreren Aufrufen (tools/PROTOCOL.md 11.11)
ROUND_EVENTS = [
    {"ms": 10.0, "restart": 0, "attempt": 0, "event": "instantrag_placeholder", "where": "thinking",
     "call": '<RAG domain="fiction" query="..."/>'},
    {"ms": 20.0, "restart": 0, "attempt": 0, "event": "tool_request", "backend": "http", "id": "add-2",
     "name": "ADD", "url": "http://127.0.0.1:8357/add", "arguments": {"x1": "4", "x2": "5"}},
    {"ms": 21.0, "restart": 0, "attempt": 0, "event": "tool_response", "backend": "cache", "id": "add-1",
     "name": "ADD", "results": '<ADD id="add-1">3</ADD>', "duration_ms": 0.0, "cached": True},
    {"ms": 230.0, "restart": 0, "attempt": 0, "event": "tool_response", "backend": "http", "id": "add-2",
     "name": "ADD", "status": 200, "results": '<ADD id="add-2">9</ADD>', "duration_ms": 208.4, "cached": False},
    {"ms": 231.0, "restart": 0, "attempt": 0, "event": "tool_batch", "round": 1, "calls": 2, "executed": 1,
     "cached": 1, "local_errors": 0, "parallel": True, "wall_ms": 209.0, "sum_ms": 208.4, "client_ms": 0.1,
     "results": '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>'},
    {"ms": 232.0, "restart": 0, "attempt": 0, "event": "instantrag_block", "round": 1, "channel": "reasoning",
     "reason": "window", "calls": ['<ADD x1="1" x2="2"/>', '<ADD x1="4" x2="5"/>'], "first_call_ms": 5.0,
     "last_call_ms": 8.0, "cut_ms": 19.5, "window_wait_ms": 11.5, "pre_tool_ms": 0.5, "parallel": True,
     "wall_ms": 209.0,
     "sum_ms": 208.4},
    {"ms": 0.5, "restart": 0, "attempt": 0, "event": "instantrag_settings", "resume": "continue",
     "content_call": "into_think", "block_window": 200, "parallel": True, "prefill": "think_content",
     "cut": "keep_call", "continue_final": True, "max_rounds": 4, "backend": "http"},
    {"ms": 232.5, "restart": 0, "attempt": 0, "event": "instantrag_forged", "round": 1,
     "channel": "reasoning", "at": 41, "cut": False, "text": '<RESULTS><ADD id="add-1">3'},
    {"ms": 233.0, "restart": 0, "attempt": 0, "event": "instantrag_resume", "mode": "continue", "round": 1,
     "channel": "reasoning", "prefill": "think_content"},
]


def test_runden_ereignisse_lesbar(tmp_path):
    path = write_trace(tmp_path / "trace" / "2026-12-09" / "120000_runden.jsonl", ROUND_EVENTS)
    code, text = view(str(path))
    assert code == trace_view.EXIT_OK
    assert 'Platzhalter ignoriert, where=thinking, call=<RAG domain="fiction" query="..."/>' in text
    assert "add-2 backend=http, arguments=" in text
    assert "add-1, backend=cache, status=–, 0.0 ms, Cache-Treffer" in text
    assert ("Runde 1: 2 Ergebnis(se), 1 ausgeführt, 1 Cache-Treffer, 0 lokale Fehler; gleichzeitig, "
            "Wandzeit 209.0 ms vs. Summe 208.4 ms, Client-Aufbau 0.1 ms") in text
    assert ("Runde 1, reasoning, Ende=window, 2 Aufruf(e), Fenster-Wartezeit 11.5 ms "
            "(erster Aufruf 5.0 ms, Schnitt 19.5 ms), Schnitt bis Tool-Start 0.5 ms, Tools gleichzeitig") in text
    assert "mode=continue, round=1, channel=reasoning, prefill=think_content" in text
    assert ("resume=continue, content_call=into_think, block_window=200, parallel=True, "
            "prefill=think_content") in text
    assert ("Ergebnisse vom Modell gefälscht, Runde 1, reasoning, Zeichen 41: kein Block, kein Schnitt | "
            '<RESULTS><ADD id="add-1">3') in text


def test_abhaengigkeiten_lesbar(tmp_path):
    """V2.2 (PROTOCOL.md 12.7): Verweise je Aufruf mit eingesetzten Werten oder dem Fehler."""
    event = {"ms": 240.0, "restart": 0, "attempt": 0, **{'event': 'instantrag_dependencies', 'round': 1, 'calls': [{'id': 'add-1', 'dep': 3, 'references': ['DEP-1', 'DEP-2'], 'values': {'DEP-1': '120', 'DEP-2': '63'}, 'status': 'resolved'}, {'id': 'mul-3', 'dep': 4, 'references': ['DEP-3'], 'values': {}, 'status': 'dep_value_error'}]}}
    path = write_trace(tmp_path / "trace" / "2026-12-21" / "120000_deps.jsonl", [event])
    code, text = view(str(path))
    assert code == trace_view.EXIT_OK
    assert ("Runde 1, Abhängigkeiten: DEP-3 (add-1) ← DEP-1 = 120, DEP-2 = 63: resolved; "
            "DEP-4 (mul-3) ← DEP-3: dep_value_error") in text
