"""Tests der Tool-Schleife (client/toolloop.py) mit Fake-Stream und Fake-Tool-Dienst.

Keine echten Anfragen. Aufruf im Repo-Root:
    .venv\\Scripts\\python.exe -m pytest client/tests
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT))

import toolloop as tl  # noqa: E402
from tools import service  # noqa: E402

SYSTEM = {"role": "system", "content": 'Use <MUL x1="1" x2="2"/> to multiply.'}
QUESTION = {"role": "user", "content": "What is (2 + 3) * 4?"}


class FakeStream:
    """Liefert je Anfrage ein vorgegebenes Skript in kleinen Stücken und protokolliert alles."""

    def __init__(self, *scripts: tuple[str, str], chunk: int = 3):
        self.scripts = list(scripts)
        self.chunk = chunk
        self.requests: list[list[dict]] = []
        self.consumed: list[int] = []
        self.closed: list[bool] = []

    def __call__(self, messages):
        self.requests.append([dict(m) for m in messages])
        reasoning, content = self.scripts[len(self.requests) - 1]
        index = len(self.requests) - 1
        self.consumed.append(0)
        self.closed.append(False)

        def generate():
            try:
                for i in range(0, len(reasoning), self.chunk):
                    self.consumed[index] += 1
                    yield reasoning[i : i + self.chunk], ""
                for i in range(0, len(content), self.chunk):
                    self.consumed[index] += 1
                    yield "", content[i : i + self.chunk]
            finally:
                self.closed[index] = True

        return generate()


class FakeTools:
    """Fake-Tool-Dienst: rechnet mit der Logik des echten Dienstes, RAG aus einer Tabelle."""

    def __init__(self, rag=None):
        self.calls: list[tuple[str, dict]] = []
        self.rag = rag

    def __call__(self, tool, payload):
        self.calls.append((tool, payload))
        if tool in ("mul", "add"):
            return service.compute(tool, payload)
        if tool == "rag" and self.rag is not None:
            return self.rag
        return {"error": "tool_unavailable", "message": "rag is not available yet"}


def run(stream, tools=None, base=None, **kwargs):
    events = []
    result = tl.run_question(
        base or [SYSTEM, QUESTION], stream, tools or FakeTools(), lambda k, t: events.append((k, t)), **kwargs
    )
    return result, events


def tool_lines(events):
    return [text for kind, text in events if kind == "tool"]


# --- Erkennung --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "raw"),
    [
        ('a <MUL x1="3" x2="4"/> b', '<MUL x1="3" x2="4"/>'),
        ('<MUL id="mul-1"/> then <ADD x2="1" x1="<DEP>" />', '<ADD x2="1" x1="<DEP>" />'),
        ("<MUL/>", "<MUL/>"),
        ('<RAG domain="fiction" query="where does Bob sleep"/>', '<RAG domain="fiction" query="where does Bob sleep"/>'),
        ('<SUB x1="1" x2="2"/>', '<SUB x1="1" x2="2"/>'),
    ],
)
def test_find_call(text, raw):
    assert tl.find_call(text).raw == raw


@pytest.mark.parametrize(
    "text",
    [
        '<MUL id="mul-1"/>',
        "<MUL x1='3' x2='4'/>",
        '<mul x1="3" x2="4"/>',
        '<MUL X1="3" x2="4"/>',
        '<MUL x1="3" x2="4">',
        '<MUL x1="3" x2="4"',
        '<POW x1="3" x2="4"/>',
        '<MUL id="mul-1">12</MUL>',
        '<MUL id="mul-1" error="invalid_arguments">x2 is not a number</MUL>',
    ],
)
def test_no_call(text):
    assert tl.find_call(text) is None


def test_results_message_contains_no_calls():
    entries = [
        tl.result_element("MUL", "mul-1", "12"),
        tl.error_element("ADD", "add-1", "invalid_arguments", "no previous result for DEP"),
        tl.rag_element("rag-1", [{"source": "fiction/S-a/B-1", "text": "t"}]),
    ]
    assert tl.find_call(tl.results_message(entries)["content"]) is None


# --- Beispiele aus PROTOCOL.md ----------------------------------------------------------


def test_example_a_two_steps():
    stream = FakeStream(
        ('Need sum. I must obtain <ADD x1="2" x2="3"/> and more junk that is discarded', ""),
        ('Sum known. and then obtain <MUL x1="<DEP>" x2="4"/> junk', ""),
        ("Done.", "20"),
    )
    tools = FakeTools()
    result, events = run(stream, tools)

    assert (result.status, result.answer, result.requests) == ("answer", "20", 3)
    assert tool_lines(events) == ["→ [add-1] ADD(2, 3) = 5", "→ [mul-1] MUL(<DEP>=5, 4) = 20"]
    assert tools.calls == [("add", {"x1": "2", "x2": "3"}), ("mul", {"x1": "5", "x2": "4"})]

    first, second, third = stream.requests
    assert first == [SYSTEM, QUESTION]
    assert second == [
        SYSTEM,
        QUESTION,
        {"role": "user", "content": '<RESULTS><ADD id="add-1">5</ADD></RESULTS>'},
        {"role": "assistant", "content": '<|im_start|>Need sum. I must obtain <ADD id="add-1"/>'},
    ]
    # Präfix nur aus dem letzten Stream (E12)
    assert third[2:] == [
        {"role": "user", "content": '<RESULTS><ADD id="add-1">5</ADD> <MUL id="mul-1">20</MUL></RESULTS>'},
        {"role": "assistant", "content": '<|im_start|>Sum known. and then obtain <MUL id="mul-1"/>'},
    ]


def test_stream_closed_at_first_call_and_rest_discarded():
    reasoning = 'x <MUL x1="3" x2="4"/>' + " tail" * 50 + ' <ADD x1="1" x2="1"/>'
    stream = FakeStream((reasoning, ""), ("ok", "12"), chunk=2)
    tools = FakeTools()
    result, _ = run(stream, tools)
    assert stream.closed[0] is True
    assert stream.consumed[0] == len('x <MUL x1="3" x2="4"/>') // 2  # kein Stück nach dem Aufruf gelesen
    assert tools.calls == [("mul", {"x1": "3", "x2": "4"})]
    assert result.answer == "12"


def test_example_c_dep_without_result_then_correction():
    stream = FakeStream(
        ('try <ADD x1="5" x2="<DEP>"/>', ""),
        ('fix <ADD x1="5" x2="7"/>', ""),
        ("", "12"),
    )
    tools = FakeTools()
    result, events = run(stream, tools)
    assert tools.calls == [("add", {"x1": "5", "x2": "7"})]
    assert stream.requests[2][2]["content"] == (
        '<RESULTS><ADD id="add-1" error="invalid_arguments">no previous result for DEP</ADD> '
        '<ADD id="add-2">12</ADD></RESULTS>'
    )
    assert tool_lines(events)[0] == "→ [add-1] ADD(5, <DEP>) ✗ invalid_arguments: no previous result for DEP"
    assert result.answer == "12"


def test_example_d_identical_call_reused():
    stream = FakeStream(
        ('a <ADD x1="2" x2="3"/>', ""),
        ('again <ADD x1="2" x2="3"/>', ""),
        ("", "5"),
    )
    tools = FakeTools()
    result, events = run(stream, tools)
    assert len(tools.calls) == 1
    assert stream.requests[2][2:] == [
        {"role": "user", "content": '<RESULTS><ADD id="add-1">5</ADD></RESULTS>'},
        {"role": "assistant", "content": '<|im_start|>again <ADD id="add-1"/>'},
    ]
    assert "wiederverwendet" in tool_lines(events)[1]
    assert result.answer == "5"


def test_identical_after_dep_substitution_is_reused():
    stream = FakeStream(
        ('<ADD x1="2" x2="3"/>', ""),
        ('<MUL x1="<DEP>" x2="4"/>', ""),
        ('<MUL x1="5" x2="4"/>', ""),
        ("", "20"),
    )
    tools = FakeTools()
    run(stream, tools)
    assert [c[0] for c in tools.calls] == ["add", "mul"]
    assert stream.requests[3][-1]["content"] == '<|im_start|><MUL id="mul-1"/>'


def test_ids_restart_per_question():
    tools = FakeTools()
    for _ in range(2):
        stream = FakeStream(('<MUL x1="3" x2="4"/>', ""), ("", "12"))
        _, events = run(stream, tools)
        assert tool_lines(events) == ["→ [mul-1] MUL(3, 4) = 12"]


# --- Grenzen und Fehler -----------------------------------------------------------------


def test_round_limit_six_requests():
    scripts = [(f'step <ADD x1="{i}" x2="1"/>', "") for i in range(10)]
    stream = FakeStream(*scripts)
    tools = FakeTools()
    result, events = run(stream, tools)
    assert result.status == "round_limit"
    assert len(stream.requests) == 6
    assert len(tools.calls) == 5  # der Aufruf aus Anfrage 6 wird nicht mehr ausgeführt
    assert any(kind == "warning" and "round_limit" in text for kind, text in events)


def test_call_in_content_is_channel_error():
    stream = FakeStream(("I think.", 'Answer: <MUL x1="3" x2="4"/> rest'), ("", "12"))
    result, events = run(stream)
    assert any(kind == "channel" for kind, _ in events)
    assert stream.requests[1][-1]["content"] == '<|im_start|>I think.<MUL id="mul-1"/>'
    assert result.answer == "12"


def test_forged_result_warns_but_echo_does_not():
    stream = FakeStream(('<MUL x1="3" x2="4"/>', ""), ('saw <MUL id="mul-1">12</MUL>', 'It is <MUL id="mul-1">13</MUL>'))
    result, events = run(stream)
    warnings = [text for kind, text in events if kind == "warning"]
    assert len(warnings) == 1 and "13" in warnings[0]
    assert result.status == "answer"


@pytest.mark.parametrize(
    ("call", "element"),
    [
        ('<MUL id="mul-1" x1="2" x2="3"/>', '<MUL id="mul-1" error="invalid_tag">id together with other attributes</MUL>'),
        ('<SUB x1="5" x2="3"/>', '<SUB id="sub-1" error="unknown_tool">SUB is not available in V1</SUB>'),
        ('<DIV x1="5" x2="3"/>', '<DIV id="div-1" error="unknown_tool">DIV is not available in V1</DIV>'),
        ('<MUL x1="2" x1="3"/>', '<MUL id="mul-1" error="invalid_arguments">duplicate argument x1</MUL>'),
        ('<MUL x1="2"/>', '<MUL id="mul-1" error="invalid_arguments">missing argument x2</MUL>'),
        ('<ADD x1="2" x2="3" x3="4"/>', '<ADD id="add-1" error="invalid_arguments">unexpected argument x3</ADD>'),
        ('<ADD x1="2" x2="drei"/>', '<ADD id="add-1" error="invalid_arguments">x2 is not a number</ADD>'),
        (
            '<RAG domain="fiction" query="<DEP>"/>',
            '<RAG id="rag-1" error="invalid_arguments">DEP is not allowed in RAG</RAG>',
        ),
        (
            '<RAG domain="fiction" query="where"/>',
            '<RAG id="rag-1" error="tool_unavailable">rag is not available yet</RAG>',
        ),
    ],
)
def test_error_elements(call, element):
    stream = FakeStream((call, ""), ("", "x"))
    run(stream)
    assert stream.requests[1][2]["content"] == f"<RESULTS>{element}</RESULTS>"


def test_dep_after_error_or_rag_is_invalid():
    rag = {"sections": [{"source": "fiction/S-bob_the_cat/B-2", "text": "Bob sleeps."}]}
    stream = FakeStream(('<RAG domain="fiction" query="sleep"/>', ""), ('<MUL x1="<DEP>" x2="2"/>', ""), ("", "x"))
    run(stream, FakeTools(rag=rag))
    assert stream.requests[2][2]["content"] == (
        '<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-2">Bob sleeps.</RAG> '
        '<MUL id="mul-1" error="invalid_arguments">previous result is not a number</MUL></RESULTS>'
    )


def test_rag_sections_and_sources():
    rag = {
        "sections": [
            {"source": "fiction/S-a/B-1", "text": "one"},
            {"source": "fiction/S-a/B-2", "text": "two"},
        ]
    }
    stream = FakeStream(('<RAG domain="fiction" book_series_id="S-a" query="q"/>', ""), ("", "x"))
    _, events = run(stream, FakeTools(rag=rag))
    assert stream.requests[1][2]["content"] == (
        '<RESULTS><RAG id="rag-1" source="fiction/S-a/B-1 fiction/S-a/B-2">one\n\ntwo</RAG></RESULTS>'
    )
    assert tool_lines(events) == [
        "→ [rag-1] RAG(domain=fiction, book_series_id=S-a, query=q) = 2 Abschnitt(e) aus fiction/S-a/B-1 fiction/S-a/B-2"
    ]


def test_tool_service_exception_is_tool_unavailable():
    def broken(tool, payload):
        raise ConnectionError("down")

    stream = FakeStream(('<MUL x1="3" x2="4"/>', ""), ("", "x"))
    tl.run_question([QUESTION], stream, broken)
    assert 'error="tool_unavailable"' in stream.requests[1][1]["content"]


def test_empty_answer():
    result, _ = run(FakeStream(("only thinking", "")))
    assert (result.status, result.answer) == ("empty", "")


# --- Korrekturhinweis -------------------------------------------------------------------

HOLD = "One moment, please. Retrieving the required information."
HINT = {"role": "user", "content": tl.CORRECTION_HINT}


@pytest.mark.parametrize(
    "text",
    [HOLD, "  one moment please. retrieving the required information  ", "One moment, please! Retrieving the required information…", '"One moment, please. Retrieving the required information."'],
)
def test_hold_message_tolerant(text):
    assert tl.is_hold_message(text)


@pytest.mark.parametrize("text", ["", "One moment, please.", "20", HOLD + " The answer is 20."])
def test_not_hold_message(text):
    assert not tl.is_hold_message(text)


def test_correction_hint_contains_no_call():
    assert tl.find_call(tl.CORRECTION_HINT) is None


def test_hold_then_tag_after_correction():
    stream = FakeStream(
        ("I need to search the books.", "\n\n" + HOLD),
        ('I must obtain <MUL x1="3" x2="4"/>', ""),
        ("", "12"),
    )
    result, events = run(stream)
    assert (result.status, result.answer, result.requests, result.corrections) == ("answer", "12", 3, 1)
    assert ("correction", "→ Korrekturhinweis gesendet (1/2)") in events
    # Korrekturanfrage: frischer Turn ohne RESULTS (noch keine) und ohne Präfix
    assert stream.requests[1] == [SYSTEM, QUESTION, HINT]
    # danach normal weiter: RESULTS und Präfix, der Hinweis entfällt
    assert stream.requests[2] == [
        SYSTEM,
        QUESTION,
        {"role": "user", "content": '<RESULTS><MUL id="mul-1">12</MUL></RESULTS>'},
        {"role": "assistant", "content": '<|im_start|>I must obtain <MUL id="mul-1"/>'},
    ]


def test_correction_keeps_existing_results():
    stream = FakeStream(
        ('I must obtain <ADD x1="2" x2="3"/>', ""),
        ("Now multiply by 4.", HOLD),
        ('I must obtain <MUL x1="<DEP>" x2="4"/>', ""),
        ("", "20"),
    )
    result, _ = run(stream)
    assert stream.requests[2] == [
        SYSTEM,
        QUESTION,
        {"role": "user", "content": '<RESULTS><ADD id="add-1">5</ADD></RESULTS>'},
        HINT,
    ]
    assert (result.status, result.answer, result.corrected) == ("answer", "20", True)


def test_hold_three_times_is_no_call_after_two_corrections():
    stream = FakeStream(("search", HOLD), ("still searching", HOLD), ("again", HOLD), ("", "never requested"))
    result, events = run(stream)
    assert (result.status, result.answer, result.requests, result.corrections) == ("no_call", "", 3, 2)
    assert len(stream.requests) == 3
    assert stream.requests[1][-1] == HINT and stream.requests[2][-1] == HINT
    assert [text for kind, text in events if kind == "correction"] == [
        "→ Korrekturhinweis gesendet (1/2)",
        "→ Korrekturhinweis gesendet (2/2)",
    ]


def test_second_correction_after_rag_like_follow_up_step():
    # Muster aus dem Lauf 16:51: Korrektur löst den ersten Tag aus, der Folgeschritt kommt nur in Prosa.
    stream = FakeStream(
        ("I need to search.", HOLD),
        ('I must obtain <ADD x1="2" x2="3"/>', ""),
        ("I will use the MUL tool with x1 and x2.", HOLD),
        ('I must obtain <MUL x1="<DEP>" x2="4"/>', ""),
        ("", "20"),
    )
    result, _ = run(stream)
    assert (result.status, result.answer, result.requests, result.corrections, result.mode) == (
        "answer",
        "20",
        5,
        2,
        "lenient",
    )
    assert stream.requests[3] == [
        SYSTEM,
        QUESTION,
        {"role": "user", "content": '<RESULTS><ADD id="add-1">5</ADD></RESULTS>'},
        HINT,
    ]


def test_third_hold_after_two_corrections_is_no_call():
    stream = FakeStream(
        ("a", HOLD),
        ('I must obtain <MUL x1="3" x2="4"/>', ""),
        ("b", HOLD),
        ('I must obtain <ADD x1="<DEP>" x2="1"/>', ""),
        ("c", HOLD),
    )
    result, _ = run(stream)
    assert (result.status, result.requests, result.corrections) == ("no_call", 5, 2)


def test_max_corrections_parameter():
    stream = FakeStream(("a", HOLD), ("b", HOLD))
    result, _ = run(stream, max_corrections=1)
    assert (result.status, result.requests, result.corrections) == ("no_call", 2, 1)


def test_hold_at_request_limit_is_no_call_without_correction():
    scripts = [(f'<ADD x1="{i}" x2="1"/>', "") for i in range(5)] + [("x", HOLD)]
    stream = FakeStream(*scripts)
    result, events = run(stream)
    assert (result.status, result.requests, result.corrections) == ("no_call", 6, 0)
    assert not any(kind == "correction" for kind, _ in events)


def test_strict_run_is_not_marked():
    result, _ = run(FakeStream(('<MUL x1="3" x2="4"/>', ""), ("", "12")))
    assert (result.corrections, result.corrected, result.mode) == (0, False, "strict")


# --- SSE --------------------------------------------------------------------------------


def test_iter_sse_deltas():
    lines = [
        ": keep-alive",
        'data: {"choices":[{"delta":{"role":"assistant"}}]}',
        'data: {"choices":[{"delta":{"reasoning_content":"think "}}]}',
        'data: {"choices":[{"delta":{"reasoning":"more"}}]}',
        'data: {"choices":[{"delta":{"content":"Hi"}}]}',
        'data: {"choices":[],"usage":{"completion_tokens":3}}',
        "data: [DONE]",
        'data: {"choices":[{"delta":{"content":"after done"}}]}',
    ]
    assert list(tl.iter_sse_deltas(lines)) == [("think ", ""), ("more", ""), ("", "Hi")]
