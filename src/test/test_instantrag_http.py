"""InstantRAG with the http backend: calls go to the tool service, answers become <RESULTS>.

The tool service is an httpx.MockTransport, so no test opens a connection. Format and error
codes follow tools/PROTOCOL.md (sections 3, 5 and 8). A RAG call runs through the tool layer of
the proxy mode (instantrag.calls, instantrag.execution), as one block of one call; the
single-call helpers of the first prototype are gone. The supervisor scenarios reuse the
scripted-stream helpers of test_supervision_scenarios.
"""

import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Optional

import httpx
import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
for path in (SRC_DIR, Path(__file__).resolve().parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import instantrag.instantrag as instantrag_module                        # noqa: E402
from instantrag.calls import CallRegistry, find_calls                    # noqa: E402
from instantrag.execution import run_block                               # noqa: E402
import orchestration.supervisor as supervisor_module                     # noqa: E402
from orchestration.request_context import parse_request                   # noqa: E402
from orchestration.supervisor import GenerationSupervisor                # noqa: E402
from test_supervision_scenarios import (                                 # noqa: E402
    ANSWER, FakeSemantic, content, finish, reasoning, request_body,
)

CHARLY_CALL = '<RAG domain="fiction" book_series_id="S-charly_the_dog" query="where does Charly sleep"/>'
CHARLY_ARGS = {"domain": "fiction", "book_series_id": "S-charly_the_dog", "query": "where does Charly sleep"}
CHARLY_SOURCE = "fiction/S-charly_the_dog/B-1"
CHARLY_TEXT = "Every night Charly curls up in his basket next to the stove."
CHARLY_RESULTS = f'<RESULTS><RAG id="rag-1" source="{CHARLY_SOURCE}">{CHARLY_TEXT}</RAG></RESULTS>'
BOB_CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
HOLD = "One moment, please. Retrieving the required information."


class FakeToolService:
    """Stand-in for tools/service.py: records requests, answers as configured."""

    def __init__(self, answer: object = None, *, status: int = 200, raw: Optional[bytes] = None,
                 raises: Optional[type] = None) -> None:
        self.answer, self.status, self.raw, self.raises = answer, status, raw, raises
        self.requests: list[httpx.Request] = []
        self.client_options: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises("simulated", request=request)
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=self.answer)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def service(monkeypatch):
    """http backend (the default) against a FakeToolService; answer set per test."""
    fake = FakeToolService({"sections": [{"source": CHARLY_SOURCE, "text": CHARLY_TEXT}]})
    for name in ("INSTANTRAG_BACKEND", "INSTANTRAG_URL", "INSTANTRAG_RAG_SECTIONS", "INSTANTRAG_RAG_DEDUP"):
        monkeypatch.delenv(name, raising=False)
    real_client = httpx.AsyncClient

    def client(**options):
        fake.client_options.append(options)
        return real_client(transport=httpx.MockTransport(fake), **options)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


def results_for(call: str) -> str:
    """The <RESULTS> line of one block holding only this call, from the active backend."""
    registry = CallRegistry()
    plan = registry.plan(find_calls(call))
    outcome = asyncio.run(run_block(plan, registry, backend=instantrag_module.instantrag_backend()))
    return outcome.line


def answers(call: str) -> bool:
    (found,) = find_calls(call)
    return instantrag_module.backend_answers(found)


def error_element(code: str, message: str) -> str:
    return f'<RESULTS><RAG id="rag-1" error="{code}">{message}</RAG></RESULTS>'


# ── backend switch ──────────────────────────────────────────────────────────

def test_http_is_the_default_and_answers_every_call(service) -> None:
    assert instantrag_module.instantrag_backend() == "http"
    assert instantrag_module.instantrag_url() == "http://127.0.0.1:8357"
    assert answers(CHARLY_CALL) and answers(BOB_CALL)


def test_mock_switch_keeps_the_mock_and_asks_no_service(service, monkeypatch) -> None:
    monkeypatch.setenv("INSTANTRAG_BACKEND", "mock")
    assert answers(BOB_CALL)
    assert not answers(CHARLY_CALL), "the mock ignores other series"
    passage = instantrag_module.mock_passage(BOB_CALL)
    assert results_for(BOB_CALL) == f'<RESULTS><RAG id="rag-1" source="{instantrag_module.MOCK_SOURCE}">{passage}</RAG></RESULTS>'
    assert results_for(BOB_CALL).startswith('<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-1">')
    assert service.requests == []


def test_url_comes_from_the_environment(service, monkeypatch) -> None:
    monkeypatch.setenv("INSTANTRAG_URL", "http://127.0.0.1:9999/")
    results_for(CHARLY_CALL)
    assert str(service.requests[0].url) == "http://127.0.0.1:9999/rag"


# ── success ─────────────────────────────────────────────────────────────────

def test_charly_call_goes_to_the_service_and_becomes_results(service) -> None:
    assert results_for(CHARLY_CALL) == CHARLY_RESULTS
    (request,) = service.requests
    assert request.method == "POST" and str(request.url) == "http://127.0.0.1:8357/rag"
    assert service.bodies == [CHARLY_ARGS], "the tag's attributes, unchanged"
    (options,) = service.client_options
    assert options["trust_env"] is False and options["timeout"].connect == 1.0


def test_at_most_two_sections_with_blank_line_and_sources_in_order(service) -> None:
    service.answer = {"sections": [
        {"source": "fiction/S-charly_the_dog/B-1", "text": 'Charly said "woof" <loudly>. '},
        {"source": "fiction/S-charly_the_dog/B-2", "text": "He sleeps by the pier."},
        {"source": "fiction/S-charly_the_dog/B-3", "text": "A third section is dropped."},
    ]}
    assert results_for(CHARLY_CALL) == (
        '<RESULTS><RAG id="rag-1" source="fiction/S-charly_the_dog/B-1 fiction/S-charly_the_dog/B-2">'
        "Charly said 'woof' (loudly).\n\nHe sleeps by the pier.</RAG></RESULTS>")


def test_two_sections_from_one_book_name_it_once(service) -> None:
    service.answer = {"sections": [{"source": CHARLY_SOURCE, "text": "First."},
                                   {"source": CHARLY_SOURCE, "text": "Second."}]}
    assert results_for(CHARLY_CALL) == (
        f'<RESULTS><RAG id="rag-1" source="{CHARLY_SOURCE}">First.\n\nSecond.</RAG></RESULTS>')


def test_the_switches_choose_the_sections(service, monkeypatch) -> None:
    service.answer = {"sections": [{"source": "book-1", "text": "He sleeps by the pier."},
                                   {"source": "book-2", "text": "Charly barks."},
                                   {"source": "book-3", "text": "In summer: He sleeps\nby the pier."}]}
    monkeypatch.setenv("INSTANTRAG_RAG_SECTIONS", "1")
    assert results_for(CHARLY_CALL) == (
        '<RESULTS><RAG id="rag-1" source="book-1">He sleeps by the pier.</RAG></RESULTS>')
    monkeypatch.setenv("INSTANTRAG_RAG_SECTIONS", "3")
    monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", "1")
    assert results_for(CHARLY_CALL) == (
        '<RESULTS><RAG id="rag-1" source="book-3 book-2">In summer: He sleeps\nby the pier.\n\n'
        "Charly barks.</RAG></RESULTS>")


# ── errors ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, expected", [
    ({"error": "no_results", "message": "no matching section"}, error_element("no_results", "no matching section")),
    ({"error": "invalid_arguments", "message": "unexpected argument book"},
     error_element("invalid_arguments", "unexpected argument book")),
    ({"error": "no_results"}, error_element("no_results", "no_results")),
    ({"sections": []}, error_element("no_results", "no matching section")),
])
def test_service_errors_become_error_elements(service, answer, expected) -> None:
    service.answer = answer
    assert results_for(CHARLY_CALL) == expected


@pytest.mark.parametrize("setup, message", [
    ({"raises": httpx.ConnectError}, "tool service not reachable (ConnectError)"),
    ({"raises": httpx.ReadTimeout}, "tool service not reachable (ReadTimeout)"),
    ({"status": 500, "answer": {"detail": "boom"}}, "tool service answered HTTP 500"),
    ({"raw": b"not json"}, "tool service sent no JSON object"),
    ({"answer": ["not", "an", "object"]}, "tool service sent no JSON object"),
    ({"answer": {"sections": [{"text": "no source"}]}}, "tool service sent an unexpected answer"),
])
def test_unreachable_or_broken_service_becomes_tool_unavailable(service, setup, message) -> None:
    for name, value in setup.items():
        setattr(service, name, value)
    assert results_for(CHARLY_CALL) == error_element("tool_unavailable", message)


@pytest.mark.parametrize("call, message", [
    ('<RAG domain=fiction query="where is Charly"/>', "malformed attributes in the RAG tag"),
    ('<RAG domain="fiction" query="a" query="b"/>', "malformed attributes in the RAG tag"),
    ('<RAG id="rag-1" domain="fiction" query="where is Charly"/>', "id together with arguments"),
])
def test_invalid_tags_are_answered_without_asking_the_service(service, call, message) -> None:
    assert [found.raw for found in find_calls(f"I must obtain {call} now.")] == [call], "detected as a call"
    assert results_for(call) == error_element("invalid_tag", message)
    assert service.requests == []


# ── supervisor ──────────────────────────────────────────────────────────────

def run_supervised(monkeypatch, attempts: list[list[tuple]]) -> tuple[dict, object, list[dict]]:
    """One supervised generation against a scripted stream (as in test_supervision_scenarios)."""
    requests: list[dict] = []
    state = {"count": 0}

    def fake_stream(request_data, session_id, vllm_endpoint=None, authorization=None,
                    with_logprobs=False, top_logprobs=5, start_in_think=False):
        async def generate():
            index = min(state["count"], len(attempts) - 1)
            state["count"] += 1
            requests.append(dict(request_data))
            counters = (0, 0, 25)
            for event in attempts[index]:
                counters = (event[2], event[3], event[5])
                yield event
            yield finish(*counters)
        return generate()

    monkeypatch.setattr(supervisor_module, "stream_from_vllm", fake_stream)
    monkeypatch.setattr(supervisor_module, "SemanticProgressDetector", FakeSemantic)
    monkeypatch.setattr(supervisor_module, "MAX_RECOVERY_ATTEMPTS", 1, raising=False)
    monkeypatch.setattr(supervisor_module, "MAX_FULL_RESTARTS", 0, raising=False)
    monkeypatch.setattr(instantrag_module, "_enabled", True)
    context = parse_request(request_body(), get_value=lambda key_path, env_var=None, default=None: default)
    supervisor = GenerationSupervisor(context, request_id=f"unit-{uuid.uuid4()}")
    response, session = asyncio.run(supervisor.run())
    return response, session, requests


def cut_then_answer(call: str) -> list[list[tuple]]:
    return [[reasoning(f"I must obtain {call} so that I can answer.", tokens=20, reasoning_tokens=20),
             content(HOLD)],
            [content(ANSWER), finish(30)]]


def last_message(request: dict) -> str:
    return (request.get("messages") or [{}])[-1].get("content", "")


def test_supervisor_resumes_a_charly_question_with_the_service_results(service, monkeypatch) -> None:
    monkeypatch.setenv("INSTANTRAG_RESUME", "restart")
    response, session, requests = run_supervised(monkeypatch, cut_then_answer(CHARLY_CALL))
    assert len(requests) == 2
    assert "<RESULTS>" not in str(requests[0]["messages"])
    assert last_message(requests[1]) == CHARLY_RESULTS
    assert service.bodies == [CHARLY_ARGS]
    assert response["choices"][0]["message"]["content"] == ANSWER
    assert session.recovery_attempts == 0, "a resume is no recovery"
    assert session.instantrag_rounds == 1
    assert response["de2generator"]["instantrag_rounds"] == 1


def test_supervisor_resumes_with_an_error_element_when_the_service_is_down(service, monkeypatch) -> None:
    monkeypatch.setenv("INSTANTRAG_RESUME", "restart")
    service.raises = httpx.ConnectError
    _, session, requests = run_supervised(monkeypatch, cut_then_answer(CHARLY_CALL))
    assert len(requests) == 2, "one call per request, then the usual restart"
    assert last_message(requests[1]) == error_element("tool_unavailable", "tool service not reachable (ConnectError)")
    assert session.recovery_attempts == 0
    assert session.instantrag_rounds == 1
