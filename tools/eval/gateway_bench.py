r"""Gateway-Mikrobenchmark (tools/eval/GATEWAY_BENCH.md, eingefroren 2026-12-14): Lauf und Auswertung.

Treibt die Streams aus gateway_truth.py durch den echten de²generator im Prozess: App
(create_app), Supervisor und echter Stream-Client (SSE, Trennung am <think>). Das LLM-Backend
und der Tool-Dienst sind ein httpx.MockTransport (Muster: Fixture ``chain`` in
src/test/test_trace.py). Jeder echte HTTP-Transport ist gesperrt; erreicht eine Anfrage ihn, bricht
die Bench ab. Keine LLM-Anfrage, kein Netz, kein Tool-Dienst auf 8357.

Vergleich je Stream mit ``expect`` (Metriken aus Abschnitt 5 der Spezifikation), Ausgabe CSV und
Tabelle unter tools/eval/results/ (nicht versioniert). Code unter src/ wird nicht verändert.

Aufruf im Repo-Root:
    .venv\Scripts\python.exe tools\eval\gateway_bench.py
    .venv\Scripts\python.exe tools\eval\gateway_bench.py --families F1 F7 --limit 20
"""

import argparse
import contextlib
import csv
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import gateway_truth as gt  # noqa: E402

ENDPOINT = "http://llm.bench.invalid"
STREAM_LIMIT_S = 10.0
METRICS = (
    ("erkennung_p", "Erkennung P"), ("erkennung_r", "Erkennung R"), ("negative", "Negative"),
    ("bloecke", "Blöcke"), ("ausfuehrung", "Ausführung"), ("praefix", "Präfix"),
    ("forged_sens", "forged Sens."), ("forged_spez", "forged Spez."), ("fehler", "Fehlerelemente"),
    ("absturzfrei", "Absturzfrei"), ("antwort", "Antwort/Runden"), ("trace", "Trace"),
)
ERROR_ELEMENT = re.compile(r'<([A-Z]+) id="([^"]+)" error="([^"]+)">([^<]*)</\1>')


# --- Sperre für echte Transporte ------------------------------------------------------------------


class RealTransportBlocked(RuntimeError):
    pass


class Guard:
    """Sperrt httpx.HTTPTransport und httpx.AsyncHTTPTransport; merkt sich jeden Versuch."""

    def __init__(self) -> None:
        self.tripped: list = []

    def _block(self, request: httpx.Request):
        self.tripped.append(str(request.url))
        raise RealTransportBlocked(f"echter Transport gesperrt: {request.url}")

    @contextlib.contextmanager
    def active(self):
        guard = self

        def sync_block(transport, request):
            return guard._block(request)

        async def async_block(transport, request):
            return guard._block(request)

        with patch.object(httpx.HTTPTransport, "handle_request", sync_block), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", async_block):
            yield self


# --- Fake-Backend und Fake-Tool-Dienst ------------------------------------------------------------------


class Fake:
    """LLM-Backend (SSE aus den Deltas der Wahrheit) und Tool-Dienst (/add, /mul, /rag) eines Streams."""

    def __init__(self) -> None:
        self.spec: dict = {}
        self.llm_requests: list = []
        self.tool_calls: list = []
        self.unexpected: list = []

    def reset(self, spec: dict) -> None:
        self.spec, self.llm_requests, self.tool_calls, self.unexpected = spec, [], [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/chat/completions"):
            return self._llm(request)
        if path in ("/add", "/mul", "/rag", "/sub", "/div"):
            return self._tool(request, path[1:].upper())
        self.unexpected.append(str(request.url))
        return httpx.Response(404, json={"detail": "unknown path"})

    def _llm(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        index = len(self.llm_requests)
        self.llm_requests.append(body)
        upstream = self.spec["upstream"]
        if index >= len(upstream):
            return httpx.Response(500, json={"error": {"message": "bench: no more scripted streams"}})
        stream = upstream[index]
        deltas = stream["deltas"]
        if stream["wire"] == "inline" and open_think(body):
            deltas = stream["deltas_continued"]
        events = [{"id": "bench", "object": "chat.completion.chunk",
                   "choices": [{"index": 0, "delta": {d["field"]: d["text"]}, "finish_reason": None}]}
                  for d in deltas]
        events.append({"id": "bench", "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": {}, "finish_reason": stream["finish"]}],
                       "usage": {"prompt_tokens": 50, "completion_tokens": max(1, len(deltas)),
                                 "completion_tokens_details": {"reasoning_tokens": 0}}})
        text = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, content=text.encode("utf-8"), headers={"content-type": "text/event-stream"})

    def _tool(self, request: httpx.Request, name: str) -> httpx.Response:
        args = json.loads(request.content or b"{}")
        self.tool_calls.append({"name": name, "arguments": args})
        mode = {"mode": "compute"}
        for override in self.spec.get("tool_fake", {}).get("overrides", []):
            if override["name"] == name and override["arguments"] == args:
                mode = override
        kind = mode["mode"]
        if kind == "error_json":
            return httpx.Response(200, json={"error": mode["code"], "message": mode["message"]})
        if kind == "http500":
            return httpx.Response(500, json={"detail": "bench: internal error"})
        if kind == "connect_error":
            raise httpx.ConnectError("bench: connection refused", request=request)
        if kind == "timeout":
            raise httpx.ReadTimeout("bench: timeout", request=request)
        if kind == "bad_json":
            return httpx.Response(200, content=b"not json", headers={"content-type": "application/json"})
        if name in ("ADD", "MUL"):
            return httpx.Response(200, json=gt.compute(name, args))
        if name == "RAG":
            if not args.get("domain") or not args.get("query"):
                return httpx.Response(200, json={"error": "invalid_arguments", "message": "missing argument"})
            return httpx.Response(200, json={"sections": [{"source": gt.RAG_SOURCE, "text": gt.RAG_TEXT}]})
        return httpx.Response(404, json={"detail": "unknown tool"})


def open_think(body: dict) -> bool:
    """Fortsetzung, deren Präfix im offenen Think endet: ein Inline-Backend schreibt dann kein <think>."""
    messages = body.get("messages") or []
    if not messages or messages[-1].get("role") != "assistant":
        return False
    content = str(messages[-1].get("content") or "")
    return "<think>" in content and "</think>" not in content


# --- Umgebung des Laufs ----------------------------------------------------------------------------------


class InertSemantic:
    """Fortschrittsprüfung ohne Wirkung (wie in den Ende-zu-Ende-Tests)."""

    rollback_triggered = False
    rollback_local_idx = None

    def __init__(self, *args, **kwargs) -> None:
        pass

    def submit(self, *args, **kwargs) -> None:
        pass

    def shutdown(self, *args, **kwargs) -> None:
        pass


ENV = {"INSTANTRAG_RESUME": "continue", "INSTANTRAG_PREFILL": "think_content", "INSTANTRAG_CONTINUE_FINAL": "1",
       "INSTANTRAG_CUT": "keep_call", "INSTANTRAG_CONTENT_CALL": "restart", "INSTANTRAG_BLOCK_WINDOW": "200",
       "INSTANTRAG_PARALLEL": "1", "INSTANTRAG_MAX_ROUNDS": "4", "INSTANTRAG_DEP": "v2.1",
       "INSTANTRAG_RAG_SECTIONS": "2", "INSTANTRAG_RAG_DEDUP": "0", "PYTHONUTF8": "1"}


@contextlib.contextmanager
def bench_environment(fake: Fake, guard: Guard, workdir: Path):
    """App im Prozess, alle Verbindungen über den Fake, Trace in workdir/logs."""
    sys.path.insert(0, str(ROOT / "src"))
    import api.stats as stats_module
    import instantrag.instantrag as instantrag_module
    import orchestration.supervisor as supervisor_module
    import streaming.vllm_client as vllm_client_module
    import utils.trace as trace_module
    from de2generator import create_app
    from fastapi.testclient import TestClient

    previous = os.getcwd()
    real_client = httpx.AsyncClient
    env = {key: value for key, value in os.environ.items() if key not in ("INSTANTRAG_BACKEND", "INSTANTRAG_URL")}
    env.update(ENV)
    with contextlib.ExitStack() as stack:
        os.chdir(workdir)
        stack.callback(os.chdir, previous)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(trace_module, "_enabled", True))
        stack.enter_context(patch.object(stats_module, "LOGS_DIR", str(workdir / "logs")))
        stack.enter_context(patch.object(supervisor_module, "stream_from_vllm", vllm_client_module.stream_from_vllm))
        stack.enter_context(patch.object(supervisor_module, "SemanticProgressDetector", InertSemantic))
        stack.enter_context(patch.object(instantrag_module, "_enabled", True))
        stack.enter_context(patch.object(httpx, "AsyncClient",
                                         lambda **options: real_client(transport=httpx.MockTransport(fake), **options)))
        stack.enter_context(guard.active())
        yield TestClient(create_app())


# --- ein Stream -------------------------------------------------------------------------------------------


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.records: list = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info:
            self.records.append(f"{record.name}: {record.getMessage()[:120]}")


def run_stream(client, fake: Fake, spec: dict, workdir: Path) -> dict:
    """Eine Client-Anfrage; Rückgabe: Beobachtungen."""
    variant = spec["variant"]
    os.environ["INSTANTRAG_MAX_ROUNDS"] = str(variant["max_rounds"])
    fake.reset(spec)
    switches = {"resume": variant["resume"], "content_call": variant["content_call"],
                "block_window": variant["block_window"], "parallel": variant["parallel"]}
    if "dep" in variant:                 # Version 2: nur Streams des Modus v2.2 setzen den Schalter
        switches["dep"] = variant["dep"]
    body = {"model": "bench-model", "max_tokens": 2048, "messages": spec["request"]["messages"],
            "de2generator": {"model_endpoint": ENDPOINT, "agent_name": "gateway-bench", "instantrag": switches}}
    capture = LogCapture()
    logging.getLogger().addHandler(capture)
    started = time.monotonic()
    status, payload, failure = 0, None, ""
    try:
        response = client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer bench-key"})
        status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            failure = "Antwort ist kein JSON"
    except Exception as exc:  # noqa: BLE001 - ein Absturz ist ein Messergebnis
        failure = f"{type(exc).__name__}: {str(exc)[:160]}"
    finally:
        logging.getLogger().removeHandler(capture)
    seconds = time.monotonic() - started
    request_id = ((payload or {}).get("de2generator") or {}).get("request_id", "")
    events = read_trace(workdir, request_id)
    return {"status": status, "payload": payload, "failure": failure, "seconds": seconds, "events": events,
            "llm_requests": list(fake.llm_requests), "tool_calls": list(fake.tool_calls),
            "unexpected": list(fake.unexpected), "exceptions": capture.records}


def read_trace(workdir: Path, request_id: str) -> list:
    if not request_id:
        return []
    found = sorted((workdir / "logs" / "trace").glob(f"*/*_{request_id}.jsonl"))
    if not found:
        return []
    events = []
    for line in found[-1].read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            if event.get("event") != "upstream_sse":
                events.append(event)
    return events


# --- Vergleich ---------------------------------------------------------------------------------------------


def find_key(data, key: str):
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for value in data.values():
            found = find_key(value, key)
            if found is not None:
                return found
    return None


def flag(body: dict, key: str):
    if key in body:
        return body[key]
    return (body.get("chat_template_kwargs") or {}).get(key)


def multiset_hits(expected: list, observed: list) -> int:
    left = Counter(json.dumps(item, sort_keys=True) for item in observed)
    hits = 0
    for item in expected:
        key = json.dumps(item, sort_keys=True)
        if left[key] > 0:
            left[key] -= 1
            hits += 1
    return hits


def evaluate(spec: dict, obs: dict) -> tuple:
    """Metriken eines Streams als {Name: (k, n)} und die Abweichungen."""
    expect, events = spec["expect"], obs["events"]
    of = lambda kind: [e for e in events if e.get("event") == kind]  # noqa: E731
    metrics: dict = {}
    notes: list = []
    blocks = of("instantrag_block")
    observed_blocks: dict = {}
    for block in blocks:
        observed_blocks.setdefault(block.get("attempt", 0), []).append(block)
    expected_blocks = {block["upstream"]: block for block in expect["blocks"]}

    # 1. Erkennung
    if not expect.get("quoted"):
        tp = n_w = n_b = 0
        for upstream in sorted(set(expected_blocks) | set(observed_blocks)):
            wanted = expected_blocks.get(upstream, {}).get("calls", [])
            seen = [raw for block in observed_blocks.get(upstream, []) for raw in block.get("calls") or []]
            tp += sum((Counter(wanted) & Counter(seen)).values())
            n_w, n_b = n_w + len(wanted), n_b + len(seen)
        metrics["erkennung_p"] = (tp, n_b)
        metrics["erkennung_r"] = (tp, n_w)
        if tp != n_w or tp != n_b:
            notes.append(f"Blockmitglieder: erwartet {n_w}, beobachtet {n_b}, gleich {tp}")
        member_raws = {raw for block in blocks for raw in block.get("calls") or []}
        hits = [raw for raw in expect["negatives"] if raw in member_raws]
        metrics["negative"] = (len(expect["negatives"]) - len(hits), len(expect["negatives"]))
        for raw in hits:
            notes.append(f"Nicht-Aufruf als Aufruf behandelt: {raw}")

    # 2. Blockgrenzen
    correct, phantoms = 0, 0
    for upstream, block in expected_blocks.items():
        got = observed_blocks.get(upstream, [])
        if len(got) == 1 and list(got[0].get("calls") or []) == block["calls"] and got[0].get("reason") == block["reason"]:
            correct += 1
        else:
            shown = [(g.get("reason"), g.get("calls")) for g in got]
            notes.append(f"Block {block['round']} (Stream {upstream}): erwartet {block['reason']} {block['calls']}, "
                         f"beobachtet {shown}")
    for upstream, got in observed_blocks.items():
        if upstream not in expected_blocks:
            phantoms += len(got)
            notes.append(f"Phantomblock in Stream {upstream}: {[(g.get('reason'), g.get('calls')) for g in got]}")
    metrics["bloecke"] = (correct, len(expected_blocks) + phantoms)

    # 3. Ausführung
    requests = [{"id": e.get("id"), "name": e.get("name"), "arguments": e.get("arguments")} for e in of("tool_request")]
    neutral = [json.dumps(item, sort_keys=True) for item in expect["neutral"]]
    pool_trace = Counter(json.dumps(item, sort_keys=True) for item in requests)
    pool_fake = Counter(json.dumps(item, sort_keys=True) for item in obs["tool_calls"])
    good = 0
    for item in expect["executions"]:
        traced = json.dumps(item, sort_keys=True)
        called = json.dumps({"name": item["name"], "arguments": item["arguments"]}, sort_keys=True)
        if pool_trace[traced] > 0 and pool_fake[called] > 0:
            pool_trace[traced] -= 1
            pool_fake[called] -= 1
            good += 1
        else:
            notes.append(f"Ausführung fehlt oder abweichend: {item['id']} {item['name']} {item['arguments']}")
    extra = [key for key, count in pool_fake.items() for _ in range(count) if key not in neutral]
    for key in extra:
        notes.append(f"überzählige Ausführung: {key}")
    cached_seen = [e.get("id") for e in of("tool_response") if e.get("cached")]
    cached_hits = sum((Counter(expect["cached"]) & Counter(cached_seen)).values())
    extra_cached = len(cached_seen) - cached_hits
    if cached_hits != len(expect["cached"]) or extra_cached:
        notes.append(f"Cache-Treffer: erwartet {expect['cached']}, beobachtet {cached_seen}")
    total = len(expect["executions"]) + len(expect["cached"]) + len(extra) + extra_cached
    k = good + cached_hits
    if spec["variant"]["parallel"] == 0 and len(expect["executions"]) > 1:
        order_expected = [(e["name"], e["arguments"]) for e in expect["executions"]]
        order_seen = [(c["name"], c["arguments"]) for c in obs["tool_calls"]
                      if json.dumps(c, sort_keys=True) not in neutral]
        total += 1
        k += int(order_seen == order_expected)
        if order_seen != order_expected:
            notes.append("Reihenfolge bei PARALLEL=0 weicht ab")
    metrics["ausfuehrung"] = (k, total)

    # 4. Präfix-Integrität
    expected_next = expect["next_requests"]
    observed_next = obs["llm_requests"][1:]
    intact = 0
    for index, wanted in enumerate(expected_next):
        if index >= len(observed_next):
            notes.append(f"Folgeanfrage {index + 1} fehlt")
            continue
        body = observed_next[index]
        got = [{"role": m.get("role"), "content": gt.mask_errors(str(m.get("content")))} for m in body.get("messages") or []]
        want = [{"role": m["role"], "content": gt.mask_errors(m["content"])} for m in wanted["messages"]]
        params_ok = ((flag(body, "continue_final_message") is True and flag(body, "add_generation_prompt") is False)
                     if wanted["form"] == "continue" else not flag(body, "continue_final_message"))
        if got == want and params_ok:
            intact += 1
        else:
            notes.append(f"Folgeanfrage {index + 1} ({wanted['form']}) weicht ab: {describe_difference(want, got)}"
                         + ("" if params_ok else "; Zusatzparameter"))
    surplus = max(0, len(observed_next) - len(expected_next))
    if surplus:
        notes.append(f"{surplus} überzählige Anfrage(n) ans Modell")
    metrics["praefix"] = (intact, len(expected_next) + surplus)

    # 5. Fälschung
    forged_expected = [b for b in expect["blocks"] if b["reason"] == "forged"]
    if forged_expected:
        seen = sum(1 for b in forged_expected
                   if any(g.get("reason") == "forged" for g in observed_blocks.get(b["upstream"], [])))
        metrics["forged_sens"] = (seen, len(forged_expected))
    negative_case = expect["mentions"] or spec["case"] in ("F7.7", "F7.8")
    if negative_case and not forged_expected:
        clean = not any(g.get("reason") == "forged" for g in blocks)
        metrics["forged_spez"] = (int(clean), 1)
        if not clean:
            notes.append("Erwähnung als Fälschung geschnitten")

    # 6. Fehlerelemente
    observed_errors: dict = {}
    for body in obs["llm_requests"][1:]:
        for message in body.get("messages") or []:
            for name, tool_id, code, message_text in ERROR_ELEMENT.findall(str(message.get("content") or "")):
                observed_errors[tool_id] = (name, code, message_text)
    right = 0
    for error in expect["errors"]:
        got = observed_errors.get(error["id"])
        ok = got is not None and got[0] == error["name"] and got[1] == error["code"]
        if ok and "message" in error:
            ok = got[2] == error["message"]
        right += int(ok)
        if not ok:
            notes.append(f"Fehlerelement {error['id']}: erwartet {error['code']}"
                         + (f" „{error['message']}“" if "message" in error else "") + f", beobachtet {got}")
    surplus_errors = [tool_id for tool_id in observed_errors if tool_id not in {e["id"] for e in expect["errors"]}]
    for tool_id in surplus_errors:
        notes.append(f"überzähliges Fehlerelement {tool_id}: {observed_errors[tool_id][1]}")
    metrics["fehler"] = (right, len(expect["errors"]) + len(surplus_errors))

    # 7. Absturzfreiheit und Antwort/Runden
    alive = obs["status"] == 200 and obs["payload"] is not None and not obs["failure"] and obs["seconds"] < STREAM_LIMIT_S
    metrics["absturzfrei"] = (int(alive), 1)
    if not alive:
        notes.append(f"Absturz/Status: HTTP {obs['status']} {obs['failure']} {obs['seconds']:.1f} s")
    answer = ""
    if obs["payload"]:
        answer = str((((obs["payload"].get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
    wanted = expect["answer"]
    answer_ok = (answer.strip() == wanted) if expect["answer_mode"] == "equal" else answer.strip().endswith(wanted)
    rounds = find_key(obs["payload"] or {}, "instantrag_rounds")
    rounds_ok = rounds == expect["rounds"]
    metrics["antwort"] = (int(answer_ok) + int(rounds_ok), 2)
    if not answer_ok:
        notes.append(f"Antwort {answer.strip()[:80]!r} statt {wanted!r}")
    if not rounds_ok:
        notes.append(f"instantrag_rounds {rounds} statt {expect['rounds']}")

    # 8. Trace-Konsistenz (§11.11)
    wanted_events, present = 0, 0
    def check(condition: bool, text: str) -> None:
        nonlocal wanted_events, present
        wanted_events += 1
        present += int(condition)
        if not condition:
            notes.append(f"Trace: {text}")
    check(bool(events) and events[0].get("event") in ("instantrag_settings", "client_request")
          and any(e.get("event") == "instantrag_settings" for e in events[:2]), "instantrag_settings nicht zuerst")
    for block in expect["blocks"]:
        check(any(b.get("round") == block["round"] and b.get("reason") == block["reason"] for b in blocks),
              f"instantrag_block Runde {block['round']} ({block['reason']}) fehlt")
        check(any(b.get("round") == block["round"] for b in of("tool_batch")), f"tool_batch Runde {block['round']} fehlt")
        if block.get("dependencies"):    # Version 2, §12.7
            seen = [[(c.get("dep"), c.get("status")) for c in e.get("calls") or []]
                    for e in of("instantrag_dependencies") if e.get("round") == block["round"]]
            wanted = [(d["dep"], d["status"]) for d in block["dependencies"]]
            check(wanted in seen, f"instantrag_dependencies Runde {block['round']}: erwartet {wanted}, "
                                  f"beobachtet {seen}")
    traced_ids = Counter(e.get("id") for e in of("tool_request"))
    for item in expect["executions"]:
        check(traced_ids[item["id"]] > 0, f"tool_request {item['id']} fehlt")
        traced_ids[item["id"]] -= 1
    cached_ids = Counter(cached_seen)
    for tool_id in expect["cached"]:
        check(cached_ids[tool_id] > 0, f"tool_response cached {tool_id} fehlt")
        cached_ids[tool_id] -= 1
    placeholder_raws = Counter(e.get("call") for e in of("instantrag_placeholder"))
    for raw in expect["placeholders"]:
        check(placeholder_raws[raw] > 0, f"instantrag_placeholder {raw} fehlt")
        placeholder_raws[raw] -= 1
    forged_events = of("instantrag_forged")
    for _ in forged_expected:
        check(any(e.get("cut") is True for e in forged_events), "instantrag_forged cut=true fehlt")
    mentions = sum(1 for e in forged_events if e.get("cut") is False)
    for index in range(expect["mentions"]):
        check(mentions > index, "instantrag_forged cut=false fehlt")
    continues = sum(1 for e in of("instantrag_resume") if e.get("mode") == "continue")
    wanted_continues = sum(1 for r in expected_next if r["form"] == "continue")
    for index in range(wanted_continues):
        check(continues > index, "instantrag_resume mode=continue fehlt")
    metrics["trace"] = (present, wanted_events)

    if obs["unexpected"]:
        notes.append(f"unerwartete Pfade: {obs['unexpected']}")
    if obs["exceptions"]:
        notes.append(f"Ausnahmen im Log: {obs['exceptions'][:2]}")
    return metrics, notes


def describe_difference(want: list, got: list) -> str:
    if len(want) != len(got):
        return f"{len(got)} statt {len(want)} Nachrichten, Rollen {[m['role'] for m in got]}"
    for index, (a, b) in enumerate(zip(want, got)):
        if a != b:
            if a["role"] != b["role"]:
                return f"Nachricht {index}: Rolle {b['role']} statt {a['role']}"
            x, y = a["content"], b["content"]
            at = next((i for i in range(min(len(x), len(y))) if x[i] != y[i]), min(len(x), len(y)))
            return (f"Nachricht {index} ({a['role']}) ab Zeichen {at}: erwartet {x[at:at + 40]!r}, "
                    f"beobachtet {y[at:at + 40]!r}")
    return "gleich"


def signature(obs: dict) -> str:
    """Beobachtungen ohne Zeiten, für die Chunking-Invarianz."""
    tools = sorted(json.dumps(c, sort_keys=True) for c in obs["tool_calls"])
    requests = [[{"role": m.get("role"), "content": gt.mask_errors(str(m.get("content")))} for m in body.get("messages") or []]
                for body in obs["llm_requests"]]
    answer = ""
    if obs["payload"]:
        answer = str((((obs["payload"].get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
    blocks = [(e.get("attempt"), e.get("reason"), e.get("calls")) for e in obs["events"] if e.get("event") == "instantrag_block"]
    return json.dumps([tools, requests, answer, blocks], sort_keys=True)


# --- Statistik und Bericht --------------------------------------------------------------------------------


def wilson(k: int, n: int, z: float = 1.96) -> tuple:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    width = z / (1 + z * z / n) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, centre - width), min(1.0, centre + width))


def cell(k: int, n: int) -> str:
    if n == 0:
        return "–"
    low, high = wilson(k, n)
    return f"{k}/{n} ({100 * low:.1f}–{100 * high:.1f})"


def report(rows: list, groups: dict, digest: str, seconds: float, guard: Guard) -> str:
    lines = [
        "# Gateway-Mikrobenchmark: Ergebnis", "",
        f"Lauf {datetime.now().strftime('%Y-%m-%d %H:%M')}, {len(rows)} Streams, {seconds:.0f} s, offline "
        f"(alle Verbindungen über den Fake; Sperre echter Transporte: {len(guard.tripped)} Versuche).",
        f"Wahrheit: gateway_truth.jsonl, SHA-256 {digest}.",
        "Zellen: k/n (Wilson-95-%-KI in %). F6.1–F6.5 (zitierte Syntax) gehen nur in die eigene Rate ein.",
    ]
    for mode in sorted({row["mode"] for row in rows}):
        lines += ["", f"## Modus {mode}", ""] + _mode_tables([r for r in rows if r["mode"] == mode], groups, mode)
    failures: dict = {}
    for row in rows:
        if not row["bestanden"] and not row["quoted"]:
            failures.setdefault((row["mode"], row["case"]), []).append(row)
    lines += ["", f"## Fehlschläge ({sum(len(v) for v in failures.values())} Streams in {len(failures)} Fällen)", ""]
    for mode, case in sorted(failures, key=lambda k: (k[0], [int(x) if x.isdigit() else x
                                                             for x in re.split(r"[.\-]", k[1][1:])])):
        failing = failures[(mode, case)]
        total = sum(1 for r in rows if r["case"] == case and r["mode"] == mode)
        notes = Counter(note for r in failing for note in r["notes"])
        lines.append(f"- **{case}** ({mode}): {len(failing)}/{total} Streams, z. B. `{failing[0]['stream_id']}`")
        for note, count in notes.most_common(4):
            lines.append(f"  - {count}× {note[:300]}")
    return "\n".join(lines) + "\n"


def _mode_tables(rows: list, groups: dict, mode: str) -> list:
    families = sorted({row["family"] for row in rows}, key=lambda name: int(name[1:]))
    lines = ["| Familie | Streams | bestanden | Chunking-Invarianz |", "|---|---|---|---|"]
    for family in families + ["gesamt"]:
        chosen = [r for r in rows if (family == "gesamt" or r["family"] == family) and not r["quoted"]]
        passed = sum(1 for r in chosen if r["bestanden"])
        family_groups = [ok for key, ok in groups.items()
                         if (key.endswith("-v22") == (mode == "v2.2"))
                         and (family == "gesamt" or key.split(".")[0] == family)]
        lines.append(f"| {family} | {len(chosen)} | {cell(passed, len(chosen))} | "
                     f"{cell(sum(family_groups), len(family_groups))} |")
    lines += ["", "| Familie | " + " | ".join(label for _, label in METRICS) + " |",
              "|---|" + "---|" * len(METRICS)]
    for family in families + ["gesamt"]:
        chosen = [r for r in rows if (family == "gesamt" or r["family"] == family) and not r["quoted"]]
        cells = []
        for key, _ in METRICS:
            k = sum(r["metrics"].get(key, (0, 0))[0] for r in chosen)
            n = sum(r["metrics"].get(key, (0, 0))[1] for r in chosen)
            cells.append(cell(k, n))
        lines.append(f"| {family} | " + " | ".join(cells) + " |")
    quoted = [r for r in rows if r["quoted"]]
    if quoted:
        executed = sum(1 for r in quoted if r["quoted_executed"])
        lines += ["", f"Bekannte Grenze F6.1–F6.5 (zitierte Aufrufsyntax ausgeführt, wie vom Protokoll verlangt): "
                      f"{cell(executed, len(quoted))}."]
    return lines


# --- Lauf --------------------------------------------------------------------------------------------------


def run(specs: list, out_dir: Path, *, say: Callable[[str], None] = print,
        fake: Optional[Fake] = None) -> tuple:
    """Alle Streams; Rückgabe (Exit-Code, Zeilen). 3 = Abbruch, weil ein echter Transport erreicht wurde."""
    fake = fake or Fake()
    guard = Guard()
    rows, signatures = [], {}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gateway-bench-") as tmp:
        workdir = Path(tmp)
        with bench_environment(fake, guard, workdir) as client:
            for number, spec in enumerate(specs, 1):
                obs = run_stream(client, fake, spec, workdir)
                if guard.tripped:
                    say(f"ABBRUCH: echter Transport erreicht ({guard.tripped[0]}) in {spec['stream_id']}")
                    return 3, rows
                metrics, notes = evaluate(spec, obs)
                passed = all(k == n for k, n in metrics.values())
                quoted_executed = bool(spec["expect"].get("quoted")) and bool(obs["tool_calls"])
                rows.append({"stream_id": spec["stream_id"], "family": spec["family"], "case": spec["case"],
                             "mode": spec["variant"].get("dep", "v2.1"),
                             "group": spec["group"], "variant": spec["variant"], "metrics": metrics,
                             "notes": notes, "bestanden": passed, "quoted": bool(spec["expect"].get("quoted")),
                             "quoted_executed": quoted_executed, "seconds": obs["seconds"], "status": obs["status"]})
                signatures.setdefault(spec["group"], []).append(signature(obs))
                if number % 100 == 0:
                    say(f"{number}/{len(specs)} Streams")
    groups = {key: len(set(values)) == 1 for key, values in signatures.items()}
    seconds = time.monotonic() - started
    return 0, rows, groups, seconds, guard


def write_outputs(rows: list, groups: dict, digest: str, seconds: float, guard: Guard, out_dir: Path) -> tuple:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path, md_path = out_dir / f"gateway_bench_{stamp}.csv", out_dir / f"gateway_bench_{stamp}.md"
    fields = ["stream_id", "mode", "family", "case", "group", "chunking", "resume", "block_window", "content_call", "parallel",
              "max_rounds", "status", "sekunden", "bestanden"] + [f"{key}_{part}" for key, _ in METRICS for part in ("k", "n")] \
        + ["abweichungen"]
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fields)
        writer.writeheader()
        for row in rows:
            record = {"stream_id": row["stream_id"], "mode": row["mode"], "family": row["family"], "case": row["case"],
                      "group": row["group"],
                      **{key: row["variant"][key] for key in ("resume", "block_window", "content_call", "parallel",
                                                              "max_rounds")},
                      "chunking": row["variant"]["chunking"], "status": row["status"],
                      "sekunden": f"{row['seconds']:.3f}", "bestanden": int(row["bestanden"]),
                      "abweichungen": " | ".join(row["notes"])}
            for key, _ in METRICS:
                k, n = row["metrics"].get(key, (0, 0))
                record[f"{key}_k"], record[f"{key}_n"] = k, n
            writer.writerow(record)
    md_path.write_text(report(rows, groups, digest, seconds, guard), encoding="utf-8")
    return csv_path, md_path


def main(argv: Optional[list] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--families", nargs="+", help="nur diese Familien, z. B. F1 F7")
    parser.add_argument("--limit", type=int, help="höchstens so viele Streams")
    args = parser.parse_args(argv)
    specs = gt.generate()
    digest = gt.write_truth(specs)
    if args.families:
        specs = [s for s in specs if s["family"] in args.families]
    if args.limit:
        specs = specs[:args.limit]
    logging.disable(logging.WARNING)       # das Protokoll des Servers nicht auf die Konsole
    try:
        with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
            result = run(specs, gt.RESULTS_DIR, say=lambda text: print(text, file=sys.stderr))
    finally:
        logging.disable(logging.NOTSET)
    if result[0] != 0:
        return result[0]
    _, rows, groups, seconds, guard = result
    csv_path, md_path = write_outputs(rows, groups, digest, seconds, guard, gt.RESULTS_DIR)
    print(md_path.read_text(encoding="utf-8"))
    print(f"CSV: {csv_path.relative_to(ROOT)}\nTabelle: {md_path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
