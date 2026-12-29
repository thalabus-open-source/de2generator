"""RAG calls with only an id and a query go to the Thalabus query API (mode v2.2); calls with
domain or book attributes keep their path. Thalabus is an httpx.MockTransport: no network, no LLM."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from instantrag import execution, instantrag as instantrag_module  # noqa: E402
from instantrag.calls import CallRegistry, find_calls, is_thalabus_call  # noqa: E402
from instantrag.thalabus_query_client import caller_from_extension  # noqa: E402
from utils import trace  # noqa: E402

TOKEN = "test-token"
CALL = '<RAG id="rag-7" query="what did Bob do in the kitchen"/>'


def test_only_id_and_query_make_a_thalabus_call():
    (call,) = find_calls(CALL, mode="v2.2")
    assert (call.problem, call.rag_id, call.args) == ("", "rag-7", {"query": "what did Bob do in the kitchen"})
    assert is_thalabus_call(call)
    (local,) = find_calls('<RAG id="rag-1" domain="fiction" query="x"/>', mode="v2.2")
    assert local.rag_id == "rag-1" and not is_thalabus_call(local), "domain keeps the tool service path"
    (v21,) = find_calls(CALL)
    assert v21.problem == "id_with_arguments" and not is_thalabus_call(v21), "mode v2.1 is unchanged"
    assert find_calls('<RAG id="rag-1"/>', mode="v2.2") == [], "an id alone is still a reference"
    assert find_calls('<RAG id="a b" query="x"/>', mode="v2.2")[0].problem == "id_with_arguments"


def test_the_mock_backend_does_not_ignore_a_thalabus_call(monkeypatch):
    monkeypatch.setenv(instantrag_module.BACKEND_ENV, "mock")
    (call,) = find_calls('<RAG id="rag-1" query="who is Joy"/>', mode="v2.2")
    assert instantrag_module.backend_answers(call)


@pytest.fixture
def thalabus(monkeypatch):
    """A fake Thalabus: the job is running once, then ends as ``state["status"]``."""
    state = {"requests": [], "status": "succeeded", "waiting": "running", "polls": 0, "contents": [
        {"content_url": "doc://docid-1-c2-p3", "text": " Bob slept by the stove. ", "rank": 0.9},
        {"content_url": "doc://docid-1-c2-p3", "text": "duplicate", "rank": 0.8},
        {"content_url": "doc://docid-2", "path": "docid-2", "text": "Joy baked bread.", "resolved": True},
        {"content_url": "doc://docid-3", "text": "third passage, cut by the element"},
        {"content_url": "doc://unresolved", "resolved": False},
    ]}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append((request.method, request.url.path, request.headers.get("authorization"),
                                  json.loads(request.content) if request.content else None))
        state.setdefault("hosts", set()).add(request.url.host)
        if request.method == "POST":
            return httpx.Response(202, json={"handle": "job-1"})
        if request.url.path == "/v1/query/jobs/job-1":
            state["polls"] += 1
            return httpx.Response(200, json={"status": state["waiting"] if state["polls"] == 1 else state["status"]})
        return httpx.Response(200, json={"contents": state["contents"]})

    monkeypatch.setenv("THALABUS_ENDPOINT", "http://thalabus.invalid/")
    monkeypatch.setenv("THALABUS_TOKEN", TOKEN)
    monkeypatch.setenv("THALABUS_POLL", "0")
    for name in ("INSTANTRAG_RAG_SECTIONS", "INSTANTRAG_RAG_DEDUP", "THALABUS_RERANK", "THALABUS_USER",
                 "THALABUS_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(handler), **options))
    return state


def run(text: str, registry: CallRegistry = None, extension: dict = None) -> execution.BlockOutcome:
    registry = registry or CallRegistry("v2.2")
    plan = registry.plan(find_calls(text, mode="v2.2"))
    return asyncio.run(execution.run_block(plan, registry, backend="mock",
                                           caller=caller_from_extension(extension or {})))


def test_a_query_runs_the_three_step_flow_and_returns_fragment_ids_and_text(thalabus):
    outcome = run(CALL)
    assert outcome.line == ('<RESULTS><RAG id="rag-7" source="doc://docid-1-c2-p3 doc://docid-2">'
                            "Bob slept by the stove.\n\nJoy baked bread.</RAG></RESULTS>")
    first, last = thalabus["requests"][0], thalabus["requests"][-1]
    assert first[:3] == ("POST", "/v1/query/execute", f"Bearer {TOKEN}")
    assert first[3] == {"query": "what did Bob do in the kitchen", "dataset": "rag-7",
                        "rerank": True, "async": True, "overwrite": True}
    assert last[1] == "/v1/dataset/job-1/contents"
    assert thalabus["polls"] == 2, "polled until the job left running"


# Parts of a document rank before the whole document; the first part is in two documents
PARTS_FIRST = [
    {"content_url": "doc://docid-1-c1", "text": "Bob slept by\nthe stove."},
    {"content_url": "doc://docid-1-c2", "text": "He woke up at noon."},
    {"content_url": "doc://docid-3", "text": "A third passage."},
    {"content_url": "doc://docid-2", "text": "Joy baked bread. Bob slept by the stove."},
    {"content_url": "doc://docid-1", "text": "Bob slept by the stove. He woke up at noon."},
]


@pytest.mark.parametrize("sections, dedup, sources", [
    ("", "", ["docid-1-c1", "docid-1-c2"]),
    ("3", "0", ["docid-1-c1", "docid-1-c2", "docid-3"]),
    ("", "1", ["docid-2", "docid-1"]),
    ("5", "1", ["docid-2", "docid-1", "docid-3"]),
])
def test_the_switches_choose_the_fragments(thalabus, monkeypatch, sections, dedup, sources):
    thalabus["contents"] = PARTS_FIRST
    monkeypatch.setenv("INSTANTRAG_RAG_SECTIONS", sections)
    monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", dedup)
    (element,) = run(CALL).elements
    texts = {part["content_url"][6:]: part["text"] for part in PARTS_FIRST}
    assert element == (f'<RAG id="rag-7" source="{" ".join("doc://" + source for source in sources)}">'
                       + "\n\n".join(texts[source] for source in sources) + "</RAG>")


@pytest.fixture
def events(monkeypatch):
    """The trace events of the run as (kind, fields)."""
    seen = []
    monkeypatch.setattr(execution.trace, "event", lambda request_id, kind, **fields: seen.append((kind, fields)))
    return seen


@pytest.mark.parametrize("value, sent", [("", True), ("0", False), ("1", True)])
def test_the_trace_names_reranking_and_the_passed_fragments(thalabus, events, monkeypatch, value, sent):
    thalabus["contents"] = PARTS_FIRST
    monkeypatch.setenv("THALABUS_RERANK", value)
    monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", "1")
    run(CALL)
    (request,) = [fields for kind, fields in events if kind == "tool_request"]
    (response,) = [fields for kind, fields in events if kind == "tool_response"]
    assert request["rerank"] is sent and thalabus["requests"][0][3]["rerank"] is sent, "the value that was sent"
    assert request["arguments"] == {"query": "what did Bob do in the kitchen", "dataset": "rag-7"}
    assert response["passed_sections"] == [{"rank": 4, "source": "doc://docid-2"},
                                           {"rank": 5, "source": "doc://docid-1"}]
    assert len(response["answer"]["sections"]) == 5, "the trace keeps the whole answer"
    assert TOKEN not in json.dumps(events)


def test_the_trace_of_a_search_that_was_not_sent(thalabus, events, monkeypatch):
    monkeypatch.delenv("THALABUS_TOKEN")
    monkeypatch.setenv("THALABUS_RERANK", "1")
    run(CALL)
    (request,) = [fields for kind, fields in events if kind == "tool_request"]
    (response,) = [fields for kind, fields in events if kind == "tool_response"]
    assert request["rerank"] is None and response["passed_sections"] == [] and response["timing"] == {}


def test_the_result_carries_the_id_of_its_call_and_a_repeat_is_not_asked_again(thalabus):
    registry = CallRegistry("v2.2")
    outcome = run(f'{CALL} <RAG id="rag-8" query="what did Bob do in the kitchen"/>', registry)
    assert [element[:15] for element in outcome.elements] == ['<RAG id="rag-7"', '<RAG id="rag-8"']
    assert sum(1 for request in thalabus["requests"] if request[0] == "POST") == 1
    assert registry.all_results_line().count("Bob slept by the stove.") == 2


@pytest.mark.parametrize("waiting", ["running", "pending"])
def test_the_trace_names_where_the_time_of_a_query_went(thalabus, events, waiting):
    thalabus["waiting"] = waiting
    run(CALL)
    (response,) = [fields for kind, fields in events if kind == "tool_response"]
    timing = response["timing"]
    assert set(timing) == {"post_ms", "job", "pending_ms", "job_ms", "polls", "contents_ms"}
    assert (timing["job"], timing["polls"]) == ("job-1", 2)
    if waiting == "running":
        assert timing["pending_ms"] <= timing["job_ms"], "set by the first job answer"
    else:
        assert timing["pending_ms"] == timing["job_ms"], "set only when the job left pending"


def test_a_query_without_a_result_is_timed_as_far_as_it_got(thalabus, events):
    thalabus["status"] = "failed"
    run(CALL)
    (response,) = [fields for kind, fields in events if kind == "tool_response"]
    assert "job_ms" in response["timing"] and "contents_ms" not in response["timing"]


@pytest.mark.parametrize("status,code", [("empty", "no_results"), ("failed", "tool_unavailable")])
def test_job_outcomes_without_a_result(thalabus, status, code):
    thalabus["status"] = status
    (element,) = run(CALL).elements
    assert element.startswith(f'<RAG id="rag-7" error="{code}">')


def test_missing_configuration_is_an_error_element_and_no_request(thalabus, monkeypatch):
    monkeypatch.delenv("THALABUS_TOKEN")
    (element,) = run(CALL).elements
    assert element.startswith('<RAG id="rag-7" error="tool_unavailable">')
    assert TOKEN not in element and not thalabus["requests"]


TWO_INSTANCES = "http://thalabus.invalid, http://other.invalid:5210/"


def test_the_request_chooses_an_authorized_instance_and_brings_its_token(thalabus, monkeypatch):
    monkeypatch.setenv("THALABUS_ENDPOINT", TWO_INSTANCES)
    monkeypatch.setenv("THALABUS_USER", "env-user")
    run(CALL, extension={"thalabus_endpoint": "HTTP://Other.invalid:5210", "thalabus_token": "session-token",
                         "session_guid": "guid-1", "goal_id": "1.2.3"})
    assert thalabus["hosts"] == {"other.invalid"}
    assert {request[2] for request in thalabus["requests"]} == {"Bearer session-token"}
    body = thalabus["requests"][0][3]
    assert (body["session_guid"], body["goal_id"]) == ("guid-1", "1.2.3")
    assert "effective_user_id" not in body, "the .env user belongs to the .env token"


@pytest.mark.parametrize("value, sent", [(None, None), ("  ", None), (" project-1 ", "project-1")])
def test_the_project_is_sent_only_when_configured(thalabus, monkeypatch, value, sent):
    if value is not None:
        monkeypatch.setenv("THALABUS_PROJECT", value)
    run(CALL, extension={"session_guid": "guid-1"})
    body = thalabus["requests"][0][3]
    assert body.get("project_id") == sent and ("project_id" in body) == (sent is not None)


def test_the_request_token_wins_on_the_default_instance(thalabus):
    run(CALL, extension={"thalabus_token": "session-token"})
    assert {request[2] for request in thalabus["requests"]} == {"Bearer session-token"}


@pytest.mark.parametrize("extension", [
    {"thalabus_endpoint": "http://evil.invalid", "thalabus_token": "t"},
    {"thalabus_endpoint": "http://user@thalabus.invalid", "thalabus_token": "t"},
    {"thalabus_endpoint": "http://other.invalid:5210"},
    {"thalabus_endpoint": 5, "thalabus_token": "t"},
    {"thalabus_token": "two\nlines"},
])
def test_a_refused_request_sends_nothing(thalabus, monkeypatch, extension):
    monkeypatch.setenv("THALABUS_ENDPOINT", TWO_INSTANCES)
    (element,) = run(CALL, extension=extension).elements
    assert element.startswith('<RAG id="rag-7" error="tool_unavailable">')
    assert TOKEN not in element and not thalabus["requests"]


def test_the_trace_hides_the_request_token_and_address():
    body = {"de2generator": {"thalabus_token": "session-token", "thalabus_endpoint": "http://other.invalid",
                             "goal_id": "1.2"}}
    assert trace._clean(body, None) == {"de2generator": {
        "thalabus_token": trace.REDACTED, "thalabus_endpoint": trace.REDACTED, "goal_id": "1.2"}}


def test_an_unreachable_thalabus_is_tool_unavailable(monkeypatch):
    monkeypatch.setenv("THALABUS_ENDPOINT", "http://thalabus.invalid")
    monkeypatch.setenv("THALABUS_TOKEN", TOKEN)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(refuse), **options))
    (element,) = run(CALL).elements
    assert element == '<RAG id="rag-7" error="tool_unavailable">thalabus not reachable</RAG>'


def test_only_a_sent_query_counts_toward_the_thalabus_time(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from instantrag import execution, thalabus_query_client

    async def answer(*args, **kwargs):
        return thalabus_query_client.unavailable("no answer")

    monkeypatch.setattr(execution.thalabus_query_client, "query", answer)
    item = SimpleNamespace(tool_id="rag-1", arguments={"query": "q"},
                           call=SimpleNamespace(rag_id="d", name="RAG"))
    timings = []
    for resolved in ((SimpleNamespace(rerank=True), None), (None, "not configured")):
        monkeypatch.setattr(execution.thalabus_query_client, "resolve_settings", lambda caller: resolved)
        timings.append(asyncio.run(execution._run_thalabus(item, None, None))[2])
    assert timings[0].thalabus_ms == timings[0].duration_ms
    assert timings[1].thalabus_ms is None
