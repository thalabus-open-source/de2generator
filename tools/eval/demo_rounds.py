r"""Fake-Stream-Durchlauf von (1+2)*(4+5) über den echten Supervisor – ohne LLM, ohne Netz.

Zeigt die Runden des Proxy-Modus (tools/PROTOCOL.md, Abschnitt 11) in vier Kombinationen:
INSTANTRAG_BLOCK_WINDOW 200 (beide ADD in einem Block) oder 0 (eine Runde je Aufruf) und
INSTANTRAG_PARALLEL 1 (gleichzeitig) oder 0 (nacheinander).

- Modell: ein geskripteter Stream (Reasoning und Antwort), wie in den Supervisor-Tests.
- Tool-Dienst: ein Fake über HTTP (httpx.MockTransport), der jede Antwort um --delay-ms
  verzögert, wie TOOL_DELAY_MS im echten Tool-Dienst.
- Gemessen wird aus den Trace-Ereignissen (instantrag_block, tool_batch).

Aufruf im Repo-Root:
    .venv\Scripts\python.exe tools\eval\demo_rounds.py
    .venv\Scripts\python.exe tools\eval\demo_rounds.py --delay-ms 500 --show-prefix
"""

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import instantrag.execution as execution  # noqa: E402
import instantrag.instantrag as instantrag_module  # noqa: E402
import orchestration.supervisor as supervisor_module  # noqa: E402
from orchestration.request_context import parse_request  # noqa: E402
from orchestration.supervisor import GenerationSupervisor  # noqa: E402

HOLD = "One moment, please. Retrieving the required information."
ADD_12, ADD_45, MUL_39 = '<ADD x1="1" x2="2"/>', '<ADD x1="4" x2="5"/>', '<MUL x1="3" x2="9"/>'
QUESTION = "What is (1 + 2) * (4 + 5)?"
BLOCK1 = f"To get (1 + 2) * (4 + 5) I need both sums first. I must obtain {ADD_12} and {ADD_45}."
EXPECTED = "27"
COMBINATIONS = (("200", "1"), ("200", "0"), ("0", "1"), ("0", "0"))


def reasoning(text: str, tokens: int = 20) -> tuple:
    """Ein Stream-Ereignis wie von stream_from_vllm: (content, reasoning, tokens, …)."""
    return ("", text, tokens, tokens, {}, 25, None, [], None)


def content(text: str, tokens: int = 10, finish_reason=None) -> tuple:
    return (text, "", tokens, 0, {}, 25, None, [], finish_reason)


# Je Fensterwert das Skript des Modells: bei 0 schreibt es den zweiten ADD erst in Runde 2
SCRIPTS = {
    "200": [[reasoning(BLOCK1, 40), content(HOLD)],
            [reasoning(f" Both sums are known: 3 and 9. Now I must obtain {MUL_39}.", 30), content(HOLD)],
            [reasoning(" The product is 27."), content("27", finish_reason="stop")]],
    "0": [[reasoning(BLOCK1, 40), content(HOLD)],
          [reasoning(f" Next I must obtain {ADD_45}.")],
          [reasoning(f" Now I must obtain {MUL_39}.")],
          [reasoning(" The product is 27."), content("27", finish_reason="stop")]],
}


class InertSemantic:
    """Ersatz für den Semantic-Verifier: keine HTTP-Aufrufe, keine Threads."""

    rollback_triggered = False
    rollback_local_idx = None

    def __init__(self, request_id: str) -> None:
        pass

    def submit(self, *args) -> None:
        pass

    def shutdown(self) -> None:
        pass


class TraceRecorder:
    """Fängt trace.event ab; andere Trace-Funktionen tun nichts."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def event(self, request_id, kind, **fields) -> None:
        self.events.append((kind, fields))

    def of(self, kind: str) -> list[dict]:
        return [fields for event_kind, fields in self.events if event_kind == kind]

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@dataclass
class DemoRun:
    window: str
    parallel: str
    requests: list
    answer: str
    rounds: int
    recovery_attempts: int
    blocks: list
    batches: list
    total_ms: float

    @property
    def tool_wall_ms(self) -> float:
        return round(sum(batch["wall_ms"] for batch in self.batches), 1)

    @property
    def tool_sum_ms(self) -> float:
        return round(sum(batch["sum_ms"] for batch in self.batches), 1)


def fake_tool_service(delay_s: float):
    """Rechnet ADD/MUL wie der Tool-Dienst und wartet delay_s je Anfrage."""
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        await asyncio.sleep(delay_s)
        x1, x2 = int(body["x1"]), int(body["x2"])
        value = x1 * x2 if request.url.path == "/mul" else x1 + x2
        return httpx.Response(200, json={"value": str(value)})
    return handler


async def run_one(window: str, parallel: str, delay_s: float) -> DemoRun:
    attempts = SCRIPTS[window]
    requests: list[dict] = []
    state = {"count": 0}

    def fake_stream(request_data, session_id, vllm_endpoint=None, authorization=None,
                    with_logprobs=False, top_logprobs=5, start_in_think=False):
        async def generate():
            index = min(state["count"], len(attempts) - 1)
            state["count"] += 1
            requests.append(dict(request_data))
            for event in attempts[index]:
                yield event
        return generate()

    recorder = TraceRecorder()
    real_client = httpx.AsyncClient
    handler = fake_tool_service(delay_s)
    env = {"INSTANTRAG_RESUME": "continue", "INSTANTRAG_PREFILL": "think_content",
           "INSTANTRAG_CONTINUE_FINAL": "1", "INSTANTRAG_CUT": "keep_call",
           "INSTANTRAG_BLOCK_WINDOW": window, "INSTANTRAG_PARALLEL": parallel,
           "INSTANTRAG_MAX_ROUNDS": "4", "INSTANTRAG_BACKEND": "http", "INSTANTRAG_DEP": "v2.1"}
    with patch.dict(os.environ, env), \
            patch.object(instantrag_module, "_enabled", True), \
            patch.object(supervisor_module, "stream_from_vllm", fake_stream), \
            patch.object(supervisor_module, "SemanticProgressDetector", InertSemantic), \
            patch.object(supervisor_module, "trace", recorder), \
            patch.object(execution, "trace", recorder), \
            patch.object(httpx, "AsyncClient",
                         lambda **options: real_client(transport=httpx.MockTransport(handler), **options)), \
            contextlib.redirect_stdout(io.StringIO()):  # die Blockausgabe des Servers ausblenden
        body = {"model": "demo-model", "max_tokens": 2048,
                "messages": [{"role": "user", "content": QUESTION}]}
        context = parse_request(body, get_value=lambda key_path, env_var=None, default=None: default)
        started = time.perf_counter()
        response, session = await GenerationSupervisor(context, request_id=f"demo-{window}-{parallel}").run()
        total_ms = round((time.perf_counter() - started) * 1000, 1)
    return DemoRun(window, parallel, requests, response["choices"][0]["message"]["content"],
                   session.instantrag_rounds, session.recovery_attempts,
                   recorder.of("instantrag_block"), recorder.of("tool_batch"), total_ms)


def run_all(delay_ms: int = 200) -> list[DemoRun]:
    return [asyncio.run(run_one(window, parallel, delay_ms / 1000)) for window, parallel in COMBINATIONS]


def report(runs: list[DemoRun], show_prefix: bool = False) -> str:
    lines = []
    for run in runs:
        lines.append(f"=== BLOCK_WINDOW={run.window}, PARALLEL={run.parallel} ===")
        for block, batch in zip(run.blocks, run.batches):
            lines.append(f"Runde {batch['round']}: Blockende={block['reason']}, Aufrufe={len(block['calls'])}, "
                         f"Wandzeit {batch['wall_ms']:.0f} ms, Summe {batch['sum_ms']:.0f} ms, "
                         f"Fenster-Wartezeit {block['window_wait_ms']} ms")
            lines.append(f"   {batch['results']}")
        lines.append(f"Upstream-Anfragen {len(run.requests)}, Runden {run.rounds}, Antwort {run.answer!r}")
        if show_prefix and len(run.requests) > 1:
            lines.append("Letzter Assistant-Präfix:")
            lines.extend("   " + line for line in run.requests[-1]["messages"][-1]["content"].splitlines())
        lines.append("")
    lines.append("| BLOCK_WINDOW | PARALLEL | Upstream-Anfragen | Runden | Tool-Wandzeit | Summe Tool-Dauern | Antwort |")
    lines.append("|---|---|---|---|---|---|---|")
    for run in runs:
        lines.append(f"| {run.window} | {run.parallel} | {len(run.requests)} | {run.rounds} | "
                     f"{run.tool_wall_ms:.0f} ms | {run.tool_sum_ms:.0f} ms | {run.answer} |")
    return "\n".join(lines)


@contextlib.contextmanager
def quiet_logs():
    """Warnungen des Servers nur im Skriptmodus ausblenden, danach die Pegel zurücksetzen."""
    loggers = [logging.getLogger(name) for name in list(logging.root.manager.loggerDict)] + [logging.root]
    levels = [(logger, logger.level) for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        for logger, level in levels:
            logger.setLevel(level)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Fake-Stream-Durchlauf (1+2)*(4+5), ohne LLM")
    parser.add_argument("--delay-ms", type=int, default=200, help="Verzögerung je Tool-Antwort (Standard 200)")
    parser.add_argument("--show-prefix", action="store_true", help="letzten Assistant-Präfix je Lauf zeigen")
    args = parser.parse_args(argv)
    with quiet_logs():
        runs = run_all(max(0, args.delay_ms))
    print(report(runs, args.show_prefix))
    return 0 if all(run.answer == EXPECTED for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
