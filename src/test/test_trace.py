"""Request trace (--trace): one JSON-lines file per request through the whole chain.

The chat endpoint, the supervisor and the real stream client run in-process; the LLM backend
and the tool service are one httpx.MockTransport, so no test opens a connection. The scripted
answer puts the <RAG/> call into the unchecked thinking tail, the case from the inkling run.
"""

import html
import json
import logging
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import httpx
import pytest
from fastapi.testclient import TestClient

SRC_DIR = Path(__file__).resolve().parents[1]
for path in (SRC_DIR, Path(__file__).resolve().parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import api.stats as stats_module                                         # noqa: E402
import instantrag.instantrag as instantrag_module                        # noqa: E402
import orchestration.supervisor as supervisor_module                     # noqa: E402
import streaming.vllm_client as vllm_client_module                       # noqa: E402
import ui.events as events_module                                        # noqa: E402
import utils.trace as trace_module                                       # noqa: E402
from de2generator import create_app                                      # noqa: E402
from test_supervision_scenarios import FakeSemantic                      # noqa: E402
from ui import _ui_find                                                  # noqa: E402

CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
FIRST = "The question is about the Bob series, so I need a passage first.\n\n"
TAIL = f"I must obtain {CALL}"
SECOND_THOUGHT = "The passage names the address."
ANSWER = "Bob lives with Jane at 14 Willow Lane."
SECTION = "Bob is a ginger cat. He lives with Jane at 14 Willow Lane."
SOURCE = "fiction/S-bob_the_cat/B-1"
KEY = "sk-test-secret-123"
GATEWAY_HOST = "gateway.example.test"
CANCEL = "cancel-me-123"


def sse(*chunks: dict) -> bytes:
    lines = [f"data: {json.dumps(chunk)}" for chunk in chunks] + ["data: [DONE]"]
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


def delta(**fields) -> dict:
    return {"choices": [{"delta": fields, "finish_reason": None}]}


def finish(**usage) -> dict:
    return {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage}


class FakeUpstream:
    """LLM backend (SSE) and tool service (/rag) behind one MockTransport."""

    def __init__(self) -> None:
        self.chat_requests: list[httpx.Request] = []
        self.resumed_chunks: Optional[list[dict]] = None  # replaces the resumed attempt's stream

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/chat/completions"):
            self.chat_requests.append(request)
            messages = json.loads(request.content)["messages"]
            # restart: <RESULTS> as a user message; continue: inside the partial assistant turn
            resumed = any("<RESULTS>" in str(m.get("content", "")) for m in messages)
            chunks = ([delta(reasoning_content=SECOND_THOUGHT), delta(content=ANSWER),
                       finish(prompt_tokens=60, completion_tokens=20, reasoning_tokens=8)] if resumed
                      else [delta(reasoning_content=FIRST), delta(reasoning_content=TAIL),
                            finish(prompt_tokens=25, completion_tokens=40, reasoning_tokens=40)])
            if resumed and self.resumed_chunks is not None:
                chunks = self.resumed_chunks
            return httpx.Response(200, content=sse(*chunks), headers={"content-type": "text/event-stream"})
        if request.url.path == "/rag":
            return httpx.Response(200, json={"sections": [{"source": SOURCE, "text": SECTION}]})
        return httpx.Response(404)


@pytest.fixture
def chain(monkeypatch, tmp_path):
    """Trace on, files below tmp_path, InstantRAG (http) on, every connection faked."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(trace_module, "_enabled", True)
    monkeypatch.setattr(stats_module, "LOGS_DIR", str(tmp_path / "logs"))
    # The real stream client: earlier scenario tests can leave their fake stream behind
    monkeypatch.setattr(supervisor_module, "stream_from_vllm", vllm_client_module.stream_from_vllm)
    monkeypatch.setattr(supervisor_module, "SemanticProgressDetector", FakeSemantic)
    monkeypatch.setattr(instantrag_module, "_enabled", True)
    for name in ("INSTANTRAG_BACKEND", "INSTANTRAG_URL", "INSTANTRAG_RAG_SECTIONS", "INSTANTRAG_RAG_DEDUP"):
        monkeypatch.delenv(name, raising=False)
    upstream = FakeUpstream()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(upstream), **options))
    return upstream, TestClient(create_app())


def ask(client: TestClient) -> httpx.Response:
    body = {
        "model": "qwen-4.0-35b", "max_tokens": 2048,
        "messages": [{"role": "system", "content": "You answer questions about the books."},
                     {"role": "user", "content": "Where does Bob the Cat live?"}],
        "de2generator": {"model_endpoint": f"https://{GATEWAY_HOST}", "agent_name": "trace-test",
                         "cancellation_token": CANCEL},
    }
    return client.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {KEY}"})


def read_trace(tmp_path: Path, request_id: str) -> tuple[Path, list[dict]]:
    (path,) = (tmp_path / "logs" / "trace").glob(f"*/*_{request_id}.jsonl")
    return path, [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def first(events: list[dict], kind: str, **match) -> int:
    """Index of the first event of this kind whose fields match."""
    return next(i for i, e in enumerate(events)
                if e["event"] == kind and all(e.get(k) == v for k, v in match.items()))


def test_trace_holds_the_whole_request_in_order(chain, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("INSTANTRAG_RESUME", "restart")  # pins the former request order
    upstream, client = chain
    response = ask(client)
    assert response.status_code == 200
    request_id = response.json()["de2generator"]["request_id"]
    path, events = read_trace(tmp_path, request_id)

    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.parent.name)
    assert re.fullmatch(rf"\d{{6}}_{request_id}\.jsonl", path.name)
    assert events[0]["event"] == "client_request" and events[-1]["event"] == "client_response"
    for event in events:
        offset = datetime.fromisoformat(event["ts"]).utcoffset()
        assert offset in (timedelta(hours=1), timedelta(hours=2)), "Europe/Berlin"
    assert [e["ms"] for e in events] == sorted(e["ms"] for e in events), "monotonic"

    # Two upstream requests with reason, attempt and the exact payload
    requests = [e for e in events if e["event"] == "upstream_request"]
    assert [(e["restart"], e["attempt"], e["reason"]) for e in requests] == [(0, 0, "initial"), (0, 1, "instantrag")]
    for e in requests:
        assert e["endpoint_source"] == "model_endpoint"
        assert e["url"] == "https://<GATEWAY>/v1/chat/completions"
        assert e["payload"]["stream"] is True and e["payload"]["stream_options"] == {"include_usage": True}
        assert "de2generator" not in e["payload"]
    assert [m["role"] for m in requests[1]["payload"]["messages"]] == ["system", "user", "user"]
    assert requests[1]["payload"]["messages"][2]["content"] == (
        f'<RESULTS><RAG id="rag-1" source="{SOURCE}">{SECTION}</RAG></RESULTS>')

    # Raw SSE lines, then how each stream ended
    sse_lines = [e["line"] for e in events if e["event"] == "upstream_sse"]
    assert sse_lines and all(line.startswith("data: ") for line in sse_lines)
    ends = [e for e in events if e["event"] == "upstream_end"]
    assert [(e["end"], e["status"], e["finish_reason"]) for e in ends] == [("complete", 200, "stop")] * 2
    assert (ends[0]["reasoning"], ends[0]["content"]) == (FIRST + TAIL, "")
    assert ends[0]["usage"]["reasoning_tokens"] == 40 and ends[0]["lines"] >= 3
    assert ends[0]["deltas"]["content"] == 0 and ends[0]["deltas"]["reasoning"] >= 2
    (settings,) = [e for e in events if e["event"] == "instantrag_settings"]
    assert {k: settings[k] for k in ("resume", "block_window", "parallel", "content_call")} == {
        "resume": "restart", "block_window": 200, "parallel": True, "content_call": "into_think"}
    assert (settings["rag_sections"], settings["rag_dedup"]) == (2, False)
    assert events.index(settings) < events.index(requests[0]), "the condition comes first"

    # Cards with their character ranges; the call is collected from the stream (section 11.2)
    thinking_cp = events[first(events, "checkpoint", channel="thinking", start=0)]
    assert (thinking_cp["end"], thinking_cp["text"]) == (len(FIRST), FIRST)
    tail_cp_at = first(events, "checkpoint", label="thinking (tail)")
    tail_cp = events[tail_cp_at]
    assert (tail_cp["start"], tail_cp["end"], tail_cp["text"]) == (len(FIRST), len(FIRST + TAIL), TAIL)
    found_at = first(events, "instantrag")
    assert {k: events[found_at][k] for k in ("where", "call", "outcome")} == {
        "where": "thinking", "call": CALL, "outcome": "collected"}

    # Tool service round trip, the block and the decisions
    tool_request_at = first(events, "tool_request")
    assert events[tool_request_at]["url"] == "http://127.0.0.1:8357/rag", "loopback stays readable"
    assert events[tool_request_at]["arguments"] == {
        "domain": "fiction", "book_series_id": "S-bob_the_cat", "query": "where does Bob live"}
    assert (events[tool_request_at]["id"], events[tool_request_at]["name"]) == ("rag-1", "RAG")
    tool_response_at = first(events, "tool_response")
    assert events[tool_response_at]["status"] == 200 and events[tool_response_at]["cached"] is False
    assert events[tool_response_at]["results"] == f'<RAG id="rag-1" source="{SOURCE}">{SECTION}</RAG>'
    assert events[tool_response_at]["passed_sections"] == [{"rank": 1, "source": SOURCE}]
    batch_at = first(events, "tool_batch")
    assert events[batch_at]["results"] == requests[1]["payload"]["messages"][2]["content"]
    assert (events[batch_at]["round"], events[batch_at]["executed"], events[batch_at]["cached"]) == (1, 1, 0)
    block_at = first(events, "instantrag_block")
    assert (events[block_at]["reason"], events[block_at]["calls"]) == ("end", [CALL])
    # Overhead apart from the tools: building the clients, cut to the first tool start
    assert events[block_at]["pre_tool_ms"] >= 0 and events[batch_at]["client_ms"] >= 0
    assert all(r["client_ms"] >= 0 for r in requests)
    decisions = [(e["verdict"], e["reason"]) for e in events if e["event"] == "decision"]
    assert decisions == [("resume", "instantrag"), ("complete", None)]

    order = [found_at, events.index(ends[0]), tail_cp_at, tool_request_at, tool_response_at,
             batch_at, block_at, first(events, "decision"), events.index(requests[1]),
             events.index(ends[1]), first(events, "decision", verdict="complete"), len(events) - 1]
    assert order == sorted(order), "events in the order they happened"

    # The answer as the client got it, reasoning included
    final = events[-1]
    assert final["status"] == 200
    message = final["body"]["choices"][0]["message"]
    assert message["content"] == ANSWER and SECOND_THOUGHT in message["reasoning_content"]

    # Nothing secret, the gateway masked, the UI links the file
    text = path.read_text(encoding="utf-8")
    for secret in (KEY, "Bearer ", GATEWAY_HOST, CANCEL):
        assert secret not in text
    assert "<GATEWAY>" in text
    relative = f"trace/{path.parent.name}/{path.name}"
    assert _ui_find(request_id)["trace_file"] == relative
    served = client.get(f"/logs/{relative}")
    assert served.status_code == 200 and served.headers["content-type"].startswith("text/html")
    assert final_answer(served.text) == ANSWER
    timeline, raw_part = served.text.split("<pre>", 1)
    assert "where=thinking outcome=collected" in timeline and "upstream_sse" not in timeline
    assert "reason=instantrag roles=[system,user,user]" in timeline and "tok/s" in timeline
    assert html.escape(text) in raw_part, "the raw JSON lines, escaped and unchanged"


def test_no_trace_without_the_switch(chain, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(trace_module, "_enabled", False)
    _, client = chain
    response = ask(client)
    assert response.status_code == 200
    assert not (tmp_path / "logs" / "trace").exists()
    assert _ui_find(response.json()["de2generator"]["request_id"])["trace_file"] == ""


@pytest.mark.parametrize("breakage", ["start", "write"])
def test_a_failing_trace_never_breaks_the_request(chain, tmp_path, monkeypatch, caplog, breakage) -> None:
    _, client = chain
    if breakage == "start":
        (tmp_path / "logs").write_text("a file, so no directory can be made here", encoding="utf-8")
    else:
        def broken(*args, **kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(trace_module, "_clean", broken)
    with caplog.at_level(logging.WARNING):
        response = ask(client)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == ANSWER
    warnings = [r.getMessage() for r in caplog.records if "Trace " in r.getMessage()]
    assert len(warnings) == 1, "warned once, nothing else"


def test_link_and_route_only_while_content_is_shown(chain, tmp_path, monkeypatch) -> None:
    _, client = chain
    monkeypatch.setattr(events_module, "UI_SHOW_CONTENT", False)
    response = ask(client)
    request_id = response.json()["de2generator"]["request_id"]
    path, _ = read_trace(tmp_path, request_id)
    assert _ui_find(request_id)["trace_file"] == "", "no link while content is hidden"
    relative = f"/logs/trace/{path.parent.name}/{path.name}"
    assert client.get(relative).status_code == 200
    monkeypatch.setattr(stats_module, "UI_SHOW_CONTENT", False)
    assert client.get(relative).status_code == 403


def test_route_serves_trace_files_only(chain, tmp_path) -> None:
    _, client = chain
    day = tmp_path / "logs" / "trace" / "2026-12-07"
    day.mkdir(parents=True)
    (day / "142233_abc-123.jsonl").write_bytes(b'{"event": "x"}\n')
    (day / "notes.txt").write_text("not a trace", encoding="utf-8")
    (tmp_path / "logs" / "secret.txt").write_text("not a trace", encoding="utf-8")
    page = client.get("/logs/trace/2026-12-07/142233_abc-123.jsonl").text
    assert "<pre>{&quot;event&quot;: &quot;x&quot;}\n</pre>" in page
    for bad in ("/logs/trace/2026-12-07/notes.txt", "/logs/trace/2026-12-7/142233_abc-123.jsonl",
                "/logs/trace/2026-12-07/142233_abc-123.jsonl.bak", "/logs/trace/..%2F..%2Fsecret.txt/x.jsonl",
                "/logs/trace/2026-12-07/missing_000000.jsonl"):
        assert client.get(bad).status_code in (403, 404), bad


def test_trace_page_escapes_content_in_timeline_and_raw_lines() -> None:
    raw = json.dumps({"ms": 1.5, "event": "checkpoint", "restart": 0, "attempt": 0, "label": "thinking (tail)",
                      "text": "<script>alert(1)</script> & more"}) + "\n" + \
        json.dumps({"ms": 2.0, "event": "upstream_sse", "line": "data: <b>x</b>"}) + "\n"
    page = trace_module.render_html(raw, "x<y>.jsonl")
    assert "<script>" not in page and "<b>x</b>" not in page
    timeline, raw_part = page.split("<pre>", 1)
    assert "thinking (tail) | &lt;script&gt;alert(1)&lt;/script&gt; &amp; more" in timeline
    assert "upstream_sse" not in timeline and "data: &lt;b&gt;x&lt;/b&gt;" in raw_part
    assert "Trace x&lt;y&gt;.jsonl" in page


def final_answer(page: str) -> str:
    """The text of the block between the timeline and the raw lines."""
    block = page.split("</table><h2>Final answer</h2><pre class='answer'>", 1)[1]
    return html.unescape(block.split("</pre><h2>Raw JSON lines</h2>", 1)[0])


@pytest.mark.parametrize("answer", [
    "Short.",
    "First paragraph.\n\n- one\n- two\n\n" + "He climbed the ninety steps. " * 200 + "End.",
    "<script>alert(1)</script> & </pre><h2>Raw JSON lines</h2>",
    "line separators \u2028 inside \x85 the text \u2029 end",
])
def test_trace_page_shows_the_whole_final_answer(answer) -> None:
    event = {"ms": 9.5, "event": "client_response", "status": 200,
             "body": {"choices": [{"message": {"role": "assistant", "content": answer}}]}}
    raw = json.dumps(event, ensure_ascii=False) + "\n"  # as event() writes it
    page = trace_module.render_html(raw, "x.jsonl")
    assert final_answer(page) == answer and "<script>" not in page
    assert "status=200" in page.split("<h2>Final answer</h2>")[0], "the timeline has the line too"
    assert page.endswith(f"<h2>Raw JSON lines</h2><pre>{html.escape(raw)}</pre></body></html>")


@pytest.mark.parametrize("response", [
    {"status": None, "note": "no response (request ended early)"},
    {"status": 502, "body": {"error": {"message": "backend down"}}},
    {"status": 200, "body": {"choices": [{"message": {"content": None, "tool_calls": [{"id": "1"}]}}]}},
    {"status": 200, "body": {"choices": []}},
    {"status": 500, "body": "plain text"},
])
def test_trace_page_has_no_answer_block_without_an_answer(response) -> None:
    raw = json.dumps({"ms": 9.5, "event": "client_response", **response}) + "\n"
    page = trace_module.render_html(raw, "x.jsonl")
    assert "Final answer" not in page
    assert f"status={response['status']}" in page and "<h2>Raw JSON lines</h2><pre>" in page


def test_clean_hides_credentials_and_the_gateway_but_keeps_counters_and_loopback() -> None:
    mask = re.compile(re.escape(GATEWAY_HOST), re.IGNORECASE)
    value = {
        "Authorization": "Bearer abc", "api_key": "k", "cancellation_token": "c",
        "max_tokens": 100, "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        "url": "https://Gateway.Example.Test/v1", "tool": "http://127.0.0.1:8357/rag",
        "note": ["sent with Bearer xyz to gateway.example.test"],
    }
    assert trace_module._clean(value, mask) == {
        "Authorization": "***", "api_key": "***", "cancellation_token": "***",
        "max_tokens": 100, "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        "url": "https://<GATEWAY>/v1", "tool": "http://127.0.0.1:8357/rag",
        "note": ["sent with Bearer *** to <GATEWAY>"],
    }
    assert all(trace_module.is_loopback_url(url) for url in
               ("http://127.0.0.1:8357", "http://localhost:8356", "http://[::1]:8398"))
    assert not trace_module.is_loopback_url(f"https://{GATEWAY_HOST}")


@pytest.mark.parametrize("split", [False, True])
def test_continuation_written_as_content_is_read_as_thinking(chain, tmp_path, monkeypatch, split) -> None:
    """INSTANTRAG_RESUME=continue with think_content: some backends stream the continued
    reasoning and the closing </think> as content (feasibility run 2026-12-07). The stream
    client reads it as reasoning; the reply has no </think> and only the answer as content."""
    for name, value in (("INSTANTRAG_RESUME", "continue"), ("INSTANTRAG_PREFILL", "think_content"),
                        ("INSTANTRAG_CONTINUE_FINAL", "1"), ("INSTANTRAG_CUT", "keep_call")):
        monkeypatch.setenv(name, value)
    upstream, client = chain
    closing = [delta(content=" The passage names the address.\n</thi"), delta(content="nk>\n\n")] if split \
        else [delta(content=" The passage names the address.\n</think>\n\n")]
    upstream.resumed_chunks = [*closing, delta(content=ANSWER),
                               finish(prompt_tokens=60, completion_tokens=20)]
    response = ask(client)
    assert response.status_code == 200
    message = response.json()["choices"][0]["message"]
    assert message["content"].strip() == ANSWER
    assert "</think>" not in message["content"] and "</think>" not in message["reasoning_content"]
    assert message["reasoning_content"].startswith(FIRST + TAIL)
    assert message["reasoning_content"].endswith("The passage names the address.")
    assert "<RESULTS>" in message["reasoning_content"]

    _, events = read_trace(tmp_path, response.json()["de2generator"]["request_id"])
    # Own count: the continued reasoning arrives as content but counts as reasoning; a delta
    # holding both (the closing tag, then a line break) counts for both channels
    continued = [e for e in events if e["event"] == "upstream_end"][1]
    assert continued["deltas"] == {"reasoning": 1, "content": 2}
    resumed = [e for e in events if e["event"] == "upstream_request"][1]["payload"]
    assert resumed["messages"][-1]["role"] == "assistant"
    assert resumed["messages"][-1]["content"].startswith("<think>\n" + FIRST + TAIL + "\n<RESULTS>")
    assert resumed["continue_final_message"] is True and resumed["add_generation_prompt"] is False
    assert any(e["event"] == "instantrag_resume" and e["prefill"] == "think_content" for e in events)


def test_timeline_summary_of_dependencies() -> None:
    """PROTOCOL.md 12.7: references of a v2.2 block with the values set in, or the failure."""
    assert trace_module.summary({'event': 'instantrag_dependencies', 'round': 1, 'calls': [{'id': 'add-1', 'dep': 3, 'references': ['DEP:1', 'DEP:2'], 'values': {'DEP:1': '120', 'DEP:2': '63'}, 'status': 'resolved'}, {'id': 'mul-3', 'dep': 4, 'references': ['DEP:3'], 'values': {}, 'status': 'dep_value_error'}]}) == (
        "round=1 dependencies: id 3 add-1 <- DEP:1=120, DEP:2=63 resolved; id 4 mul-3 <- DEP:3 dep_value_error")


def test_timeline_summary_of_tool_rounds() -> None:
    """The HTML timeline shows blocks, batches, cache hits and ignored placeholders."""
    block = {"event": "instantrag_block", "round": 2, "channel": "reasoning", "reason": "hold",
             "calls": ["<ADD x1=\"1\" x2=\"2\"/>", "<ADD x1=\"4\" x2=\"5\"/>"], "window_wait_ms": 3.2,
             "first_call_ms": 100.0, "cut_ms": 140.0, "pre_tool_ms": 1.5, "parallel": False,
             "wall_ms": 410.0, "sum_ms": 409.0}
    assert trace_module.summary(block) == (
        "round=2 channel=reasoning end=hold calls=2 window wait=3.2 ms (first call 100.0 ms, "
        "cut 140.0 ms) cut to first tool=1.5 ms tools serial: wall=410.0 ms sum=409.0 ms")
    batch = {"event": "tool_batch", "round": 2, "calls": 2, "executed": 1, "cached": 1, "local_errors": 0,
             "parallel": True, "wall_ms": 205.0, "sum_ms": 204.0, "client_ms": 0.1,
             "results": "<RESULTS>…</RESULTS>"}
    assert trace_module.summary(batch).startswith(
        "round=2 calls=2 executed=1 cached=1 local errors=0 parallel wall=205.0 ms sum=204.0 ms "
        "client=0.1 ms")
    cached = {"event": "tool_response", "id": "add-1", "status": None, "duration_ms": 0.0, "cached": True,
              "results": '<ADD id="add-1">3</ADD>'}
    assert trace_module.summary(cached) == 'add-1 status=None 0.0 ms cached <ADD id="add-1">3</ADD>'
    forged = {"event": "instantrag_forged", "round": 2, "channel": "reasoning", "at": 41, "cut": True,
              "text": '<RESULTS><MUL id="mul-1">28'}
    assert trace_module.summary(forged) == (
        'forged results round=2 channel=reasoning at=41 cut | <RESULTS><MUL id="mul-1">28')
    settings = {"event": "instantrag_settings", "ms": 0.1, "resume": "continue", "block_window": 0}
    assert trace_module.summary(settings) == "resume=continue block_window=0"
    ended = {"event": "upstream_end", "end": "complete", "finish_reason": "stop", "usage": {},
             "duration_ms": 10.0, "deltas": {"reasoning": 7, "content": 3}}
    assert trace_module.summary(ended).endswith("deltas r=7 c=3")
    placeholder = {"event": "instantrag_placeholder", "where": "content", "call": '<MUL x1="..." x2="4"/>'}
    assert trace_module.summary(placeholder) == 'ignored placeholder where=content <MUL x1="..." x2="4"/>'
    resume = {"event": "instantrag_resume", "mode": "restart", "channel": "content",
              "fallback": "INSTANTRAG_CONTENT_CALL=restart"}
    assert trace_module.summary(resume) == "mode=restart channel=content fallback=INSTANTRAG_CONTENT_CALL=restart"
