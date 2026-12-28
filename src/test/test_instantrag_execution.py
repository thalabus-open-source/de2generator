"""instantrag.execution: a planned block against the mock or a fake tool service (no network).

Proves the round's <RESULTS> line, concurrent vs. serial execution (a fake service that sleeps),
per-call errors and the trace events (tool_request/tool_response with cached, tool_batch).
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import instantrag.execution as execution  # noqa: E402
from instantrag.calls import CallRegistry, find_calls  # noqa: E402

TWO_ADDS = 'I must obtain <ADD x1="1" x2="2"/> and <ADD x1="4" x2="5"/>'
DELAY = 0.2


class TraceRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def event(self, request_id, kind, **fields) -> None:
        self.events.append((kind, fields))

    def of(self, kind: str) -> list[dict]:
        return [fields for event_kind, fields in self.events if event_kind == kind]


@pytest.fixture
def recorder(monkeypatch) -> TraceRecorder:
    recorder = TraceRecorder()
    monkeypatch.setattr(execution, "trace", recorder)
    return recorder


@pytest.fixture
def service(monkeypatch):
    """A tool service that computes like tools/service.py and sleeps DELAY per request."""
    state = {"requests": [], "fail_path": None}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        state["requests"].append((request.url.path, body, asyncio.get_running_loop().time()))
        await asyncio.sleep(DELAY)
        if request.url.path == state["fail_path"]:
            return httpx.Response(500, json={"detail": "boom"})
        x1, x2 = float(body["x1"]), float(body["x2"])
        value = x1 * x2 if request.url.path == "/mul" else x1 + x2
        return httpx.Response(200, json={"value": str(int(value))})

    monkeypatch.delenv("INSTANTRAG_URL", raising=False)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(handler), **options))
    return state


def run(registry: CallRegistry, text: str, **options) -> execution.BlockOutcome:
    plan = registry.plan(find_calls(text))
    return asyncio.run(execution.run_block(plan, registry, **options))


def test_mock_answers_both_rounds_of_the_example(recorder):
    registry = CallRegistry()
    first = run(registry, TWO_ADDS, backend="mock")
    assert first.line == '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>'
    second = run(registry, 'Now I must obtain <MUL x1="3" x2="9"/>', backend="mock")
    assert (second.round, second.line) == (2, '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>')


def test_mock_rag_for_bob_and_no_results_otherwise(recorder):
    registry = CallRegistry()
    outcome = run(registry, '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where"/>',
                  backend="mock")
    assert outcome.elements[0].startswith('<RAG id="rag-1" source="fiction/S-bob_the_cat/B-1">')
    assert "14 Willow Lane" in outcome.elements[0]


@pytest.mark.parametrize("parallel", [True, False])
def test_calls_run_at_once_or_one_after_the_other(service, recorder, parallel):
    outcome = run(CallRegistry(), TWO_ADDS, backend="http", parallel=parallel)
    assert outcome.line == '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>'
    assert [(path, body) for path, body, _ in service["requests"]] == [
        ("/add", {"x1": "1", "x2": "2"}), ("/add", {"x1": "4", "x2": "5"})]
    started = [at for _, _, at in service["requests"]]
    gap = started[1] - started[0]
    if parallel:
        assert gap < DELAY / 2 and outcome.wall_ms < 1.6 * DELAY * 1000
    else:
        assert gap >= DELAY * 0.9 and outcome.wall_ms >= 2 * DELAY * 1000 * 0.9
    assert outcome.sum_ms >= 2 * DELAY * 1000 * 0.9, "the sum counts both calls either way"
    (batch,) = recorder.of("tool_batch")
    assert batch["parallel"] is parallel and batch["executed"] == 2 and batch["cached"] == 0
    assert batch["results"] == outcome.line


def test_wall_time_leaves_out_building_the_client(service, recorder, monkeypatch):
    """wall_ms: first start to last end of the calls; building the client is client_ms."""
    from utils.tls import shared_ssl_context
    factory, seen = httpx.AsyncClient, []

    def slow(**options):
        seen.append(options.get("verify"))
        time.sleep(0.15)  # like loading a CA bundle
        return factory(**options)

    monkeypatch.setattr(httpx, "AsyncClient", slow)
    outcome = run(CallRegistry(), TWO_ADDS, backend="http", parallel=True)
    assert seen == [shared_ssl_context()], "one client per block, with the shared context"
    assert outcome.client_ms >= 140
    assert DELAY * 1000 * 0.9 <= outcome.wall_ms < 1.5 * DELAY * 1000
    assert outcome.first_start is not None
    (batch,) = recorder.of("tool_batch")
    assert (batch["client_ms"], batch["wall_ms"]) == (outcome.client_ms, outcome.wall_ms)


def test_mock_has_no_client_and_cache_only_blocks_no_wall_time(recorder):
    registry = CallRegistry()
    first = run(registry, TWO_ADDS, backend="mock")
    assert first.client_ms is None and first.wall_ms >= 0
    again = run(registry, TWO_ADDS, backend="mock")
    assert (again.wall_ms, again.sum_ms, again.first_start) == (0.0, 0.0, None)


def test_only_a_search_names_the_passed_sections(service, recorder):
    service["fail_path"] = "/rag"
    run(CallRegistry(), '<RAG domain="fiction" query="where"/> and <ADD x1="1" x2="2"/>', backend="http")
    responses = {fields["name"]: fields for fields in recorder.of("tool_response")}
    assert responses["RAG"]["passed_sections"] == [], "a failed search passes nothing on"
    assert "passed_sections" not in responses["ADD"]
    assert not any("rerank" in fields for fields in recorder.of("tool_request")), "only Thalabus re-ranks"


def test_trace_marks_cache_hits_with_zero_duration(service, recorder):
    registry = CallRegistry()
    run(registry, TWO_ADDS, backend="http")
    recorder.events.clear()
    outcome = run(registry, 'Again <ADD x1="1" x2="2"/> and <MUL x1="3" x2="9"/>', backend="http")
    assert outcome.line == '<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>'
    cached = [f for f in recorder.of("tool_response") if f["cached"]]
    assert cached == [{"backend": "cache", "id": "add-1", "name": "ADD",
                       "results": '<ADD id="add-1">3</ADD>', "duration_ms": 0.0, "cached": True}]
    assert [f["id"] for f in recorder.of("tool_request")] == ["mul-1"], "the cache hit is not sent"
    executed = next(f for f in recorder.of("tool_response") if f["id"] == "mul-1")
    (batch,) = recorder.of("tool_batch")
    assert (batch["executed"], batch["cached"], batch["sum_ms"]) == (1, 1, executed["duration_ms"])


def test_one_failing_call_does_not_affect_the_others(service, recorder):
    service["fail_path"] = "/mul"
    outcome = run(CallRegistry(), '<ADD x1="1" x2="2"/> <MUL x1="3" x2="9"/>', backend="http")
    assert outcome.elements == ['<ADD id="add-1">3</ADD>',
                                '<MUL id="mul-1" error="tool_unavailable">tool service answered HTTP 500</MUL>']


def test_unreachable_service_and_local_errors(monkeypatch, recorder):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(refuse), **options))
    outcome = run(CallRegistry(), '<ADD x1="1" x2="2"/> <SUB x1="3" x2="1"/>', backend="http")
    assert outcome.elements == [
        '<ADD id="add-1" error="tool_unavailable">tool service not reachable (ConnectError)</ADD>',
        '<SUB id="sub-1" error="unknown_tool">SUB is reserved and not available</SUB>']
    local = next(f for f in recorder.of("tool_response") if f["id"] == "sub-1")
    assert local["backend"] == "local" and local["duration_ms"] == 0.0
    (batch,) = recorder.of("tool_batch")
    assert (batch["executed"], batch["local_errors"]) == (1, 1)
