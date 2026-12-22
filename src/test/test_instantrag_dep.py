"""Dependency references of mode v2.2 (tools/PROTOCOL.md section 12): parser, numbering and
planning, the dependency graph and how a failed input travels on. Mode v2.1 stays as before.
No network, no LLM."""

import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from instantrag.calls import (  # noqa: E402
    dep_value_kind, ends_in_open_call, find_calls, is_placeholder,
)

SUM = '<ADD x1="<DEP:1>" x2="<DEP:2>"/>'


# ── parser (section 12.2) ────────────────────────────────────────────────────


def test_references_are_values_of_a_call_in_v22_only():
    (call,) = find_calls(f"Then I must obtain {SUM}.", mode="v2.2")
    assert (call.name, call.args, call.problem) == ("ADD", {"x1": "<DEP:1>", "x2": "<DEP:2>"}, "")
    assert find_calls(f"Then I must obtain {SUM}.") == [], "v2.1: no value of section 2, no call"
    (square,) = find_calls('<MUL x1="<DEP:1>" x2="<DEP:1>"/>', mode="v2.2")
    assert square.args == {"x1": "<DEP:1>", "x2": "<DEP:1>"}


@pytest.mark.parametrize("value, kind", [
    ("12", "plain"), ("<DEP:1>", "reference"), ("<DEP:12>", "reference"), ("<DEP>", "old"), ("<DEP-1>", "old"),
    ("<DEP:0>", "invalid"), ("<DEP:01>", "invalid"), ("<DEP:x>", "invalid"), ("<dep-1>", "invalid"),
    ("2*<DEP:1>", "invalid"), ("<DEP:1> ", "invalid"), ("a>b", "invalid"),
])
def test_value_kinds(value, kind):
    assert dep_value_kind(value) == kind


@pytest.mark.parametrize("raw", [
    '<ADD x1="<DEP:0>" x2="1"/>', '<ADD x1="<DEP:01>" x2="1"/>', '<ADD x1="<dep-1>" x2="1"/>',
    '<ADD x1="2*<DEP:1>" x2="1"/>', '<ADD x1="<DEP>" x2="1"/>', '<RAG domain="fiction" query="<DEP:1>"/>',
])
def test_broken_references_stay_attempted_calls_in_v22(raw):
    """D13: a call with another form in angle brackets is an attempted call (invalid_arguments)."""
    (call,) = find_calls(f"I must obtain {raw} now.", mode="v2.2")
    assert call.raw == raw and call.problem == "" and not is_placeholder(call)


def test_tags_that_were_no_calls_stay_no_calls_in_v22():
    for text in ('<ADD x1="1" x2="2">', '<ADD x1="1" x2="2"></ADD>', '<add x1="<DEP:1>" x2="1"/>',
                 '<SQRT x1="<DEP:1>"/>', '<ADD id="add-1"/>'):
        assert find_calls(text, mode="v2.2") == [], text
    (bare,) = find_calls("<RAG …/>", mode="v2.2")
    assert is_placeholder(bare)
    (placeholder,) = find_calls('<ADD x1="..." x2="<DEP:1>"/>', mode="v2.2")
    assert is_placeholder(placeholder), "x1 is a placeholder; a reference is not"


@pytest.mark.parametrize("text, v21, v22", [
    ('I must obtain <ADD x1="<DEP:1', False, True),
    ('I must obtain <ADD x1="<DEP:1>" x2="', False, True),
    ('I must obtain <ADD x1="<DEP:1>" x2="2"/>', False, False),
    ('I must obtain <ADD x1="1" x2="', True, True),
    ("plain text <", True, True),
])
def test_an_open_call_may_hold_a_reference_in_v22(text, v21, v22):
    """Q6 with section 12.2: the window waits while a reference is still being written."""
    assert (ends_in_open_call(text), ends_in_open_call(text, mode="v2.2")) == (v21, v22)


# ── numbering and planning (sections 12.3, 12.4, 12.6) ───────────────────────

from instantrag.calls import (  # noqa: E402
    CallRegistry, DepOutcome, compute, error_element, value_element, with_call_id,
)


def plan_v22(registry: CallRegistry, text: str, **options):
    return registry.plan(find_calls(text, mode="v2.2"), **options)


def finish_locally(registry: CallRegistry, plan) -> list[str]:
    """Commit a plan whose calls need no value from the block itself (planning tests only;
    the dependency graph is instantrag.execution)."""
    outcomes = []
    for item in plan.items:
        assert item.kind != "pending", "graph cases belong to the execution tests"
        if item.kind == "execute":
            answer = compute(item.call.name, item.arguments)
            outcomes.append(DepOutcome(item.tool_id, value_element(item.call.name, item.tool_id, answer["value"]),
                                       answer["value"], True, [], True, item.key))
        elif item.kind == "dup":
            source = outcomes[item.source]
            outcomes.append(DepOutcome(source.tool_id, source.element, source.value, source.ok, source.roots))
        elif item.kind == "cached":
            outcomes.append(DepOutcome(item.tool_id, item.element, item.value, True))
        else:
            outcomes.append(DepOutcome(item.tool_id, item.element, None, False, item.roots, status="error"))
    return registry.commit_v22(plan, outcomes)


def test_every_written_call_gets_the_next_number_of_its_kind():
    """12.3 (D1 B, D7 A): repeats, errors and SUB count; RAG has its own counter."""
    registry = CallRegistry("v2.2")
    plan = plan_v22(registry, '<MUL x1="10" x2="12"/> <RAG domain="fiction" query="where"/> '
                              '<MUL x1="7" x2="9"/> <SUB x1="3" x2="1"/> <MUL x1="10" x2="12"/>')
    assert [(i.call.name, i.number, i.kind, i.tool_id) for i in plan.items] == [
        ("MUL", 1, "execute", "mul-1"), ("RAG", 1, "execute", "rag-1"), ("MUL", 2, "execute", "mul-2"),
        ("SUB", 3, "error", "sub-1"), ("MUL", 4, "dup", "mul-1")]


def test_references_wait_for_calls_of_the_block_and_take_earlier_values():
    registry = CallRegistry("v2.2")
    plan = plan_v22(registry, f'<MUL x1="10" x2="12"/> <MUL x1="7" x2="9"/> {SUM}')
    total = plan.items[2]
    assert (total.number, total.kind, total.tool_id, total.waits_on) == (3, "pending", "add-1", {1: 0, 2: 1})
    finish = CallRegistry("v2.2")
    finish_locally(finish, plan_v22(finish, '<MUL x1="10" x2="12"/> <MUL x1="7" x2="9"/>'))
    later = plan_v22(finish, SUM).items[0]
    assert (later.number, later.kind, later.arguments) == (3, "execute", {"x1": "120", "x2": "63"})


def test_elements_echo_the_written_id_and_a_repeat_has_its_own():
    """12.5: no dep; the element carries the id the call wrote (its number when it wrote none)."""
    registry = CallRegistry("v2.2")
    assert finish_locally(registry, plan_v22(registry, '<ADD id="1" x1="1" x2="2"/>')) == ['<ADD id="1">3</ADD>']
    line = finish_locally(registry, plan_v22(registry, '<ADD id="2" x1="1" x2="2"/> <MUL x1="<DEP:2>" x2="3"/>'))
    assert line == ['<ADD id="2">3</ADD>', '<MUL id="3">9</MUL>']
    assert registry.all_results_line() == '<RESULTS><ADD id="1">3</ADD> <ADD id="2">3</ADD> <MUL id="3">9</MUL></RESULTS>'
    assert with_call_id('<RAG id="rag-1" source="s">t</RAG>', "4") == '<RAG id="rag-1" source="s">t</RAG>'


def test_a_numeric_id_on_arithmetic_calls_is_accepted_only_in_v22():
    call = '<MUL id="7" x1="2" x2="3"/>'
    (found,) = find_calls(call, mode="v2.2")
    assert (found.problem, found.call_id, found.args) == ("", "7", {"x1": "2", "x2": "3"})
    assert find_calls(call)[0].problem == "id_with_arguments"
    for bad in ('<MUL id="mul-1" x1="2" x2="3"/>', '<RAG id="a b" domain="d" query="q"/>'):
        assert find_calls(bad, mode="v2.2")[0].problem == "id_with_arguments"


def test_a_reference_names_the_written_id_not_the_position():
    """<DEP:id> follows the id attribute of an earlier ADD or MUL call, in this block and in
    earlier rounds; the latest call with an id wins; an unknown id is a dep_value_error."""
    registry = CallRegistry("v2.2")
    plan = plan_v22(registry, '<MUL id="5" x1="2" x2="3"/> <MUL id="6" x1="4" x2="5"/> '
                              '<ADD id="7" x1="<DEP:5>" x2="<DEP:6>"/> <ADD id="8" x1="<DEP:1>" x2="1"/>')
    assert plan.items[2].waits_on == {5: 0, 6: 1}
    assert plan.items[3].kind == "error" and "DEP:1 is not the id of an earlier call" in plan.items[3].element
    finish = CallRegistry("v2.2")
    finish_locally(finish, plan_v22(finish, '<MUL id="5" x1="2" x2="3"/> <MUL id="5" x1="4" x2="5"/>'))
    (later,) = plan_v22(finish, '<ADD id="3" x1="<DEP:5>" x2="1"/>').items
    assert (later.kind, later.arguments) == ("execute", {"x1": "20", "x2": "1"}), "the latest id 5 wins"


def test_a_failed_call_is_named_by_its_id_in_the_chain():
    registry = CallRegistry("v2.2")
    plan = plan_v22(registry, '<MUL id="3" x1="2" x2="2"/> <SUB x1="1" x2="1"/> <ADD id="5" x1="<DEP:2>" x2="1"/>')
    assert 'error="dep_value_error">DEP:2 failed (unknown_tool)' in plan.items[2].element


def test_the_old_reference_form_is_a_syntax_error_in_v22():
    registry = CallRegistry("v2.2")
    (item,) = plan_v22(registry, '<ADD id="1" x1="<DEP-1>" x2="1"/>').items
    assert item.kind == "error" and 'error="dep_syntax"' in item.element and "DEP:1" in item.element


def test_identity_after_substitution_by_value():
    """12.4 (D2 B): <ADD x1="<DEP:1>" x2="1"/> with DEP:1 = 8 is the earlier ADD(8, 1)."""
    registry = CallRegistry("v2.2")
    finish_locally(registry, plan_v22(registry, '<MUL x1="2" x2="4"/> <ADD x1="8.0" x2="1"/>'))
    (item,) = plan_v22(registry, '<ADD x1="<DEP:1>" x2="1"/>').items
    assert (item.number, item.kind, item.tool_id, item.value) == (3, "cached", "add-1", "9")


@pytest.mark.parametrize("text, code, message", [
    ('<ADD x1="<DEP>" x2="1"/>', "dep_syntax", "written DEP:id"),
    ('<RAG domain="fiction" query="<DEP:1>"/>', "invalid_arguments", "not allowed in RAG"),
    ('<ADD x1="<DEP:01>" x2="1"/>', "invalid_arguments", "x1 is neither a number nor a reference"),
    ('<ADD x1="2*<DEP:1>" x2="1"/>', "invalid_arguments", "x1 is neither"),
    ('<ADD x1="<DEP:2>" x2="1"/>', "dep_value_error", "DEP:2 is not the id of an earlier call"),   # its own number
    ('<ADD x1="<DEP:5>" x2="1"/>', "dep_value_error", "DEP:5 is not the id of an earlier call"),
    ('<ADD x1="1" x2="2" x3="3"/>', None, None),                                         # the service checks
])
def test_local_errors_of_v22(text, code, message):
    """12.2, 12.4 (D3 A, D5 A, D10 B, D13 A): answered without the backend, with a number."""
    registry = CallRegistry("v2.2")
    finish_locally(registry, plan_v22(registry, '<MUL x1="2" x2="3"/>'))
    (item,) = plan_v22(registry, text).items
    assert item.number == (1 if item.call.name == "RAG" else 2), "RAG counts on its own"
    if code is None:
        assert item.kind == "execute"
    else:
        assert item.kind == "error" and f'error="{code}"' in item.element and message in item.element


def test_a_failed_input_names_the_first_failure_of_the_chain():
    """12.6 (D9 B): DEP:1 fails; DEP:3 depends on it, DEP:4 on DEP:3: both name DEP:1."""
    registry = CallRegistry("v2.2")
    finish_locally(registry, plan_v22(registry, '<SUB x1="10" x2="12"/> <MUL x1="7" x2="9"/>'))
    total, outer = plan_v22(registry, f'{SUM} <MUL x1="<DEP:3>" x2="3"/>').items
    assert (total.number, total.kind, outer.number, outer.kind) == (3, "error", 4, "error")
    assert total.element == '<ADD id="add-1" error="dep_value_error">DEP:1 failed (unknown_tool)</ADD>'
    assert outer.element == '<MUL id="mul-2" error="dep_value_error">DEP:1 failed (unknown_tool)</MUL>'


def test_eight_new_calls_per_block_in_v22_and_the_round_limit():
    """12.4 (D8 B): 8 new calls per block, cache hits not counted; round_limit as before."""
    registry = CallRegistry("v2.2")
    finish_locally(registry, plan_v22(registry, '<ADD x1="1" x2="1"/>'))
    text = '<ADD x1="1" x2="1"/> ' + " ".join(f'<ADD x1="{n}" x2="0"/>' for n in range(2, 11))
    plan = plan_v22(registry, text)
    assert [i.kind for i in plan.items] == ["cached"] + ["execute"] * 8 + ["error"]
    assert [i.number for i in plan.items] == list(range(2, 12))
    assert 'error="too_many_calls">more than 8 new calls in one block' in plan.items[-1].element
    plan = plan_v22(registry, '<ADD x1="1" x2="1"/> <ADD x1="5" x2="5"/>', limit_reached=True)
    assert [i.kind for i in plan.items] == ["cached", "error"] and "round_limit" in plan.items[1].element


def test_v21_registry_is_untouched():
    """Mode v2.1 keeps BlockPlan, elements without dep and the limit of 4 (section 12.8)."""
    registry = CallRegistry()
    plan = registry.plan(find_calls(" ".join(f'<ADD x1="{n}" x2="0"/>' for n in range(1, 6))))
    assert type(plan).__name__ == "BlockPlan" and plan.items[4].kind == "error"
    assert "dep=" not in plan.items[4].element and "more than 4 new calls" in plan.items[4].element


# ── dependency graph and failed inputs at run time (sections 12.4, 12.6) ─────

import asyncio  # noqa: E402
import json  # noqa: E402

import httpx  # noqa: E402

import instantrag.execution as execution  # noqa: E402

TWO_PRODUCTS = '<MUL x1="10" x2="12"/> <MUL x1="7" x2="9"/>'


class Recorder:
    def __init__(self) -> None:
        self.events: list = []

    def event(self, request_id, kind, **fields) -> None:
        self.events.append((kind, fields))

    def of(self, kind: str) -> list:
        return [fields for event_kind, fields in self.events if event_kind == kind]


@pytest.fixture
def recorder(monkeypatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(execution, "trace", recorder)
    return recorder


@pytest.fixture
def service(monkeypatch):
    """A tool service computing like tools/service.py; per request a delay and optional failure."""
    state = {"log": [], "delay": {}, "fail": set()}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = request.url.path[1:].upper()
        loop = asyncio.get_running_loop()
        state["log"].append(("start", name, body, loop.time()))
        await asyncio.sleep(state["delay"].get((name, body["x1"], body["x2"]), 0.05))
        state["log"].append(("end", name, body, loop.time()))
        if (name, body["x1"], body["x2"]) in state["fail"]:
            return httpx.Response(500, json={"detail": "boom"})
        return httpx.Response(200, json=compute(name, body))

    monkeypatch.delenv("INSTANTRAG_URL", raising=False)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(handler), **options))
    return state


def run_v22(registry: CallRegistry, text: str, **options) -> execution.BlockOutcome:
    plan = registry.plan(find_calls(text, mode="v2.2"))
    return asyncio.run(execution.run_block(plan, registry, **options))


def test_the_sum_of_two_products_runs_as_a_graph(service, recorder):
    """12.4: both MUL at once, the ADD after both, with 120 and 63 set in by the proxy."""
    outcome = run_v22(CallRegistry("v2.2"), f"{TWO_PRODUCTS} {SUM}")
    assert outcome.line == ('<RESULTS><MUL id="1">120</MUL> <MUL id="2">63</MUL> '
                            '<ADD id="3">183</ADD></RESULTS>')
    starts = {entry[1] + str(entry[2]["x1"]): entry[3] for entry in service["log"] if entry[0] == "start"}
    ends = {entry[1] + str(entry[2]["x1"]): entry[3] for entry in service["log"] if entry[0] == "end"}
    assert max(starts["MUL10"], starts["MUL7"]) < min(ends["MUL10"], ends["MUL7"]), "the products run at once"
    assert starts["ADD120"] >= max(ends["MUL10"], ends["MUL7"]), "the sum waits for both"
    (arguments,) = [r["arguments"] for r in recorder.of("tool_request") if r["name"] == "ADD"]
    assert arguments == {"x1": "120", "x2": "63"}
    assert recorder.of("instantrag_dependencies") == [{"round": 1, "calls": [
        {"id": "add-1", "dep": 3, "references": ["DEP:1", "DEP:2"], "values": {"DEP:1": "120", "DEP:2": "63"},
         "status": "resolved"}]}]


def test_a_chain_of_three_levels_and_serial_order(service, recorder):
    outcome = run_v22(CallRegistry("v2.2"), f'{TWO_PRODUCTS} {SUM} <MUL x1="<DEP:3>" x2="3"/>', parallel=False)
    assert outcome.elements[-1] == '<MUL id="4">549</MUL>'
    order = [(entry[1], entry[2]["x1"]) for entry in service["log"] if entry[0] == "start"]
    assert order == [("MUL", "10"), ("MUL", "7"), ("ADD", "120"), ("MUL", "183")], "PARALLEL=0: text order"


def test_a_graph_follows_written_ids(service, recorder):
    outcome = run_v22(CallRegistry("v2.2"), '<MUL id="5" x1="10" x2="12"/> <MUL id="6" x1="7" x2="9"/> '
                                            '<ADD id="7" x1="<DEP:5>" x2="<DEP:6>"/>')
    assert outcome.line == ('<RESULTS><MUL id="5">120</MUL> <MUL id="6">63</MUL> '
                            '<ADD id="7">183</ADD></RESULTS>')
    assert recorder.of("instantrag_dependencies")[0]["calls"][0]["dep"] == 7


def test_a_failed_input_stops_the_chain_and_names_its_cause(service, recorder):
    """12.6: MUL 10*12 fails (HTTP 500); ADD and the outer MUL are not sent, both name DEP:1."""
    service["fail"].add(("MUL", "10", "12"))
    outcome = run_v22(CallRegistry("v2.2"), f'{TWO_PRODUCTS} {SUM} <MUL x1="<DEP:3>" x2="3"/>')
    assert outcome.elements[2:] == [
        '<ADD id="3" error="dep_value_error">DEP:1 failed (tool_unavailable)</ADD>',
        '<MUL id="4" error="dep_value_error">DEP:1 failed (tool_unavailable)</MUL>']
    assert [entry[1] for entry in service["log"] if entry[0] == "start"] == ["MUL", "MUL"]
    statuses = [call["status"] for call in recorder.of("instantrag_dependencies")[0]["calls"]]
    assert statuses == ["dep_value_error", "dep_value_error"]


def test_identical_after_substitution_takes_the_existing_id(service, recorder):
    """12.4 (D2 B, 12.9 item 3): ADD(<DEP:3>, 1) with DEP:3 = 8 is the earlier ADD(8, 1): not run
    again, id add-1; its provisional id add-3 stays free, the next new ADD is add-4."""
    registry = CallRegistry("v2.2")
    run_v22(registry, '<ADD x1="8" x2="1"/> <ADD x1="4" x2="4"/>')
    outcome = run_v22(registry, '<MUL x1="2" x2="4"/> <ADD x1="<DEP:3>" x2="1"/> <ADD x1="6" x2="6"/>')
    assert outcome.elements == ['<MUL id="3">8</MUL>', '<ADD id="4">9</ADD>', '<ADD id="5">12</ADD>']
    assert ("ADD", {"x1": "8", "x2": "1"}) not in [(e[1], e[2]) for e in service["log"][4:] if e[0] == "start"]
    cached = [r["id"] for r in recorder.of("tool_response") if r.get("cached")]
    assert cached == ["add-1"]


def test_two_pending_calls_that_become_identical_run_once_in_text_order(service, recorder):
    """The earlier call in the text owns the identity, even when its inputs arrive later."""
    service["delay"][("MUL", "2", "4")] = 0.2           # the first ADD's input is the slow one
    outcome = run_v22(CallRegistry("v2.2"), '<MUL x1="2" x2="4"/> <MUL x1="4" x2="2"/> '
                                            '<ADD x1="<DEP:1>" x2="1"/> <ADD x1="<DEP:2>" x2="1"/>')
    assert outcome.elements[2:] == ['<ADD id="3">9</ADD>', '<ADD id="4">9</ADD>']
    assert [e[2] for e in service["log"] if e[0] == "start" and e[1] == "ADD"] == [{"x1": "8", "x2": "1"}]


def test_v22_blocks_with_the_mock_backend_and_round_two_values():
    registry = CallRegistry("v2.2")
    run_v22(registry, TWO_PRODUCTS, backend="mock")
    outcome = run_v22(registry, SUM, backend="mock")
    assert outcome.line == '<RESULTS><ADD id="3">183</ADD></RESULTS>'
    assert registry.all_results_line() == ('<RESULTS><MUL id="1">120</MUL> '
                                           '<MUL id="2">63</MUL> <ADD id="3">183</ADD></RESULTS>')
