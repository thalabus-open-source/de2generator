"""Pure tests for instantrag.calls (PROTOCOL.md section 11): detection, placeholders, ids,
planning of a block, <DEP>, limits, elements and the switches. No network, no LLM."""

import logging
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import instantrag.instantrag as instantrag_module  # noqa: E402
from instantrag.calls import (  # noqa: E402
    FORGED_RESULTS_RE, CallRegistry, compute, ends_in_open_call, error_element, find_calls, is_placeholder, rag_element,
    arithmetic_element, results_line,
)

ADD_12 = '<ADD x1="1" x2="2"/>'
ADD_45 = '<ADD x1="4" x2="5"/>'
MUL_39 = '<MUL x1="3" x2="9"/>'


def plan_round(registry: CallRegistry, text: str, outcomes=None, **options):
    """Plan a block, answer every executed call like the tool service, commit the round."""
    plan = registry.plan(find_calls(text), **options)
    answers = {}
    for item in plan.to_execute:
        element, number = arithmetic_element(item.call.name, item.tool_id,
                                             compute(item.call.name, item.arguments))
        answers[item.tool_id] = (outcomes or {}).get(item.tool_id, (element, number))
    return plan, registry.commit(plan, answers)


# ── detection ────────────────────────────────────────────────────────────────


def test_finds_calls_of_all_tools_with_positions():
    text = f"I must obtain {ADD_12} and {ADD_45}, then <MUL x1=\"<DEP>\" x2=\"2\"/>."
    calls = find_calls(text, base=100)
    assert [(c.name, c.raw) for c in calls] == [("ADD", ADD_12), ("ADD", ADD_45),
                                                ("MUL", '<MUL x1="<DEP>" x2="2"/>')]
    assert calls[0].start == 100 + text.index(ADD_12) and calls[0].end == calls[0].start + len(ADD_12)
    assert calls[2].args == {"x1": "<DEP>", "x2": "2"} and not calls[2].problem


@pytest.mark.parametrize("text", [
    '<ADD id="add-1"/>', '<RAG id="rag-1"/>',          # references
    "<TOOL x1=\"1\"/>",                                  # no tool
    '<ADD id="add-1">3</ADD>',                          # a result element
    '<RAG domain="fiction" query="unfinished',          # incomplete
])
def test_references_results_and_prose_are_no_calls(text):
    assert find_calls(text) == []


@pytest.mark.parametrize("raw, problem", [
    ('<RAG domain=fiction query="where is Charly"/>', "malformed"),
    ('<RAG domain="fiction" query="a" query="b"/>', "malformed"),
    ('<RAG id="rag-1" domain="fiction" query="where"/>', "id_with_arguments"),
    ('<SUB x1="3" x2="1"/>', ""),
    ('<ADD X1="1" X2="2"/>', "malformed"),                      # Q1: capitals (bench F4.15)
    ('<ADD x1=1 x2="2"/>', "malformed"), ("<ADD x1='1' x2='2'/>", "malformed"),
    ('<ADD x1 = "1" x2="2"/>', "malformed"),
])
def test_broken_calls_are_still_found(raw, problem):
    (call,) = find_calls(f"I must obtain {raw} now.")
    assert call.raw == raw and call.problem == problem


@pytest.mark.parametrize("raw, placeholder", [
    ('<RAG domain="fiction" query="..."/>', True),
    ('<RAG domain="fiction" book_series_id="S-bob_the_cat" query="…"/>', True),
    ('<RAG domain="" query="where does Bob live"/>', True),
    ('<MUL x1="..." x2="4"/>', True),
    ('<ADD x1=" . . " x2="4"/>', True),
    ('<RAG domain="fiction" book_id="..." query="where"/>', False),   # optional argument
    ('<RAG domain="fiction" query="where does Bob live"/>', False),
    ('<MUL x1="<DEP>" x2="4"/>', False),
    ("<RAG/>", True), ("<RAG …/>", True), ("<ADD .../>", True), ("<MUL />", True),   # 11.13 Q1
])
def test_placeholders_concern_required_arguments(raw, placeholder):
    (call,) = find_calls(raw)
    assert is_placeholder(call) is placeholder


@pytest.mark.parametrize("text, open_call", [
    ("some text <", True),                       # "<" as the last character (Q6)
    ("some text <A", True), ("some text <AD", True), ("some text <MU", True),
    ('some text <ADD x1="1" x2=', True), ('some text <MUL x1="<DEP>" x2="', True),
    ("some text <p", False), ("some text </", False), ("a < b", False),
    ('some text <ADD x1="1" x2="2"/>', False), ("some text <RESULTS", False),
])
def test_an_open_call_at_the_end_follows_q6(text, open_call):
    """PROTOCOL.md 11.13 Q6: "<" plus the start of a tool name, or "<" as the last character."""
    assert ends_in_open_call(text) is open_call


@pytest.mark.parametrize("text, forged", [
    ('<RESULTS><ADD id="add-1">3</ADD></RESULTS>', True), ("see <RESULTS", True),
    ("<results>add-1 is 3</results>", False), ("< RESULTS>", False), ("</RESULTS>", False),
    ('<ADD id="add-1">3</ADD>', False), ("<Results>", False),
])
def test_only_results_exactly_as_written_is_forged(text, forged):
    """PROTOCOL.md 11.13 Q10 (bench F7.7, F7.8): the variants are mentions, not forged results."""
    assert (FORGED_RESULTS_RE.search(text) is not None) is forged


# ── ids, cache hits, limits ──────────────────────────────────────────────────


def test_two_calls_in_one_block_get_their_own_ids():
    registry = CallRegistry()
    plan, elements = plan_round(registry, f"I must obtain {ADD_12} and {ADD_45}")
    assert [(i.kind, i.tool_id) for i in plan.items] == [("execute", "add-1"), ("execute", "add-2")]
    assert results_line(elements) == '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>'
    assert registry.round == 1 and [entry.number for entry in registry.entries] == ["3", "9"]


def test_an_identical_call_is_a_cache_hit_and_listed_again():
    registry = CallRegistry()
    plan_round(registry, f"{ADD_12} {ADD_45}")
    plan, elements = plan_round(registry, f"Again {ADD_12}, now {MUL_39}")
    assert [(i.kind, i.tool_id) for i in plan.items] == [("cached", "add-1"), ("execute", "mul-1")]
    assert elements == ['<ADD id="add-1">3</ADD>', '<MUL id="mul-1">27</MUL>']
    assert registry.new_call_count(find_calls(f"Again {ADD_12}")) == 0, "no round for it alone"
    assert registry.all_results_line() == (
        '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD> <MUL id="mul-1">27</MUL></RESULTS>')


def test_numbers_are_identical_by_value_rag_texts_as_written():
    """PROTOCOL.md 11.13 Q18 (bench F8.6): 2 = 2.0 = 02 for the arithmetic tools."""
    registry = CallRegistry()
    plan_round(registry, '<ADD x1="2" x2="3"/>')
    for same in ('<ADD x1="2.0" x2="3"/>', '<ADD x1="02" x2="3.00"/>', '<ADD x2="3" x1="2"/>'):
        plan, elements = plan_round(registry, same)
        assert [(i.kind, i.tool_id) for i in plan.items] == [("cached", "add-1")], same
        assert elements == ['<ADD id="add-1">5</ADD>']
    plan, _ = plan_round(registry, '<ADD x1="-0" x2="5"/>')
    plan_round(registry, '<ADD x1="0" x2="5"/>')
    assert plan.items[0].kind == "execute"
    assert registry.new_call_count(find_calls('<ADD x1="0.0" x2="5"/>')) == 0, "-0 = 0 = 0.0"
    plan_round(registry, '<RAG domain="fiction" query="where"/>', outcomes={"rag-1": ('<RAG id="rag-1">x</RAG>', None)})
    plan, _ = plan_round(registry, '<RAG domain="fiction" query="where "/>')
    assert plan.items[0].kind == "execute", "RAG compares its texts as written"


def test_the_same_call_twice_in_a_block_runs_once_and_is_listed_once():
    registry = CallRegistry()
    plan, elements = plan_round(registry, f"{ADD_12} and again {ADD_12}")
    assert [i.tool_id for i in plan.items] == ["add-1", "add-1"] and len(plan.to_execute) == 1
    assert elements == ['<ADD id="add-1">3</ADD>']


def test_more_than_four_new_calls_get_too_many_calls():
    registry = CallRegistry()
    text = " ".join(f'<ADD x1="{n}" x2="1"/>' for n in range(1, 6))
    plan, elements = plan_round(registry, text)
    assert [i.kind for i in plan.items] == ["execute"] * 4 + ["error"]
    assert elements[4] == '<ADD id="add-5" error="too_many_calls">more than 4 new calls in one block</ADD>'
    _, later = plan_round(registry, '<ADD x1="5" x2="1"/>')
    assert later == ['<ADD id="add-6">6</ADD>'], "the limit error is not reused later"


def test_round_limit_answers_new_calls_but_keeps_cache_hits():
    registry = CallRegistry()
    plan_round(registry, ADD_12)
    plan, elements = plan_round(registry, f"{ADD_12} {MUL_39}", limit_reached=True)
    assert [i.kind for i in plan.items] == ["cached", "error"]
    assert elements[1] == ('<MUL id="mul-1" error="round_limit">'
                           "no more tool rounds; answer with the results you have</MUL>")


@pytest.mark.parametrize("raw, element", [
    ('<RAG domain=fiction query="where"/>', '<RAG id="rag-1" error="invalid_tag">malformed attributes in the RAG tag</RAG>'),
    ('<ADD id="add-9" x1="1" x2="2"/>', '<ADD id="add-1" error="invalid_tag">id together with arguments</ADD>'),
    ('<SUB x1="3" x2="1"/>', '<SUB id="sub-1" error="unknown_tool">SUB is reserved and not available</SUB>'),
    ('<ADD X1="1" X2="2"/>', '<ADD id="add-1" error="invalid_tag">malformed attributes in the ADD tag</ADD>'),
])
def test_local_errors_never_reach_the_backend(raw, element):
    registry = CallRegistry()
    plan, elements = plan_round(registry, raw)
    assert plan.to_execute == [] and elements == [element]
    again, _ = plan_round(registry, raw)
    assert (again.items[0].kind, again.items[0].tool_id[-2:]) == ("error", "-2"), "errors are not reused (Q3)"


def test_an_error_from_the_tool_service_is_not_reused():
    """PROTOCOL.md 11.13 Q3 (bench F8.7): the repeat of a call answered with an error is a new call."""
    registry = CallRegistry()
    failed = ('<ADD id="add-1" error="invalid_arguments">x1 is rejected</ADD>', None)
    plan_round(registry, '<ADD x1="7" x2="8"/>', outcomes={"add-1": failed})
    plan, elements = plan_round(registry, '<ADD x1="7" x2="8"/>')
    assert [(i.kind, i.tool_id) for i in plan.items] == [("execute", "add-2")]
    assert elements == ['<ADD id="add-2">15</ADD>']
    assert registry.new_call_count(find_calls('<ADD x1="7" x2="8"/>')) == 0, "the result is reused"


# ── <DEP> (section 11.7) ─────────────────────────────────────────────────────


def test_dep_needs_a_previous_result():
    _, elements = plan_round(CallRegistry(), '<ADD x1="5" x2="<DEP>"/>')
    assert elements == ['<ADD id="add-1" error="invalid_arguments">no previous result for DEP</ADD>']


def test_dep_is_used_after_exactly_one_result_and_one_call():
    registry = CallRegistry()
    plan_round(registry, ADD_12)
    plan, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert plan.items[0].arguments == {"x1": "3", "x2": "9"} and elements == ['<MUL id="mul-1">27</MUL>']


def test_dep_is_ambiguous_after_two_results_and_the_error_is_not_reused():
    registry = CallRegistry()
    plan_round(registry, f"{ADD_12} {ADD_45}")
    _, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert elements == ['<MUL id="mul-1" error="invalid_arguments">DEP is ambiguous, use the numbers from RESULTS</MUL>']
    plan_round(registry, '<ADD x1="20" x2="7"/>')          # one number in the last round
    plan, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert (plan.items[0].kind, plan.items[0].tool_id) == ("error", "mul-2"), "the earlier DEP error is not reused"
    assert "DEP is ambiguous" in elements[0], "one number in the last round is not enough"


def test_dep_after_one_sum_per_round_is_ambiguous():
    """S6 pilot 2026-12-14, window 0: one sum per round, then MUL with two <DEP>. The former rule
    (one number in the last round) multiplied the second sum by itself."""
    registry = CallRegistry()
    plan_round(registry, '<ADD x1="3319" x2="6865"/>')
    plan_round(registry, '<ADD x1="6703" x2="9290"/>')
    for text in ('<MUL x1="<DEP>" x2="<DEP>"/>', '<MUL x1="10184" x2="<DEP>"/>'):
        plan, elements = plan_round(registry, text)
        assert plan.to_execute == []
        assert elements[0].endswith('error="invalid_arguments">DEP is ambiguous, use the numbers from RESULTS</MUL>')
    _, elements = plan_round(registry, '<MUL x1="10184" x2="15993"/>')
    assert elements == ['<MUL id="mul-3">162872712</MUL>']


def test_two_dep_in_one_call_are_ambiguous_even_after_one_result():
    registry = CallRegistry()
    plan_round(registry, ADD_12)
    plan, elements = plan_round(registry, '<MUL x1="<DEP>" x2="<DEP>"/>')
    assert plan.to_execute == [] and "DEP is ambiguous" in elements[0]


def test_every_result_counts_for_dep_and_the_one_result_must_be_a_number():
    registry = CallRegistry()
    plan_round(registry, '<SUB x1="3" x2="1"/>')           # an error element, no number
    _, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert "DEP is ambiguous" in elements[0]
    registry = CallRegistry()
    plan_round(registry, f'{ADD_12} <SUB x1="3" x2="1"/>')  # a number and an error
    _, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert "DEP is ambiguous" in elements[0], "the error is a result, too"
    registry = CallRegistry()
    plan_round(registry, ADD_12)
    plan_round(registry, f"Again {ADD_12}")                 # a cache hit is no new result
    _, elements = plan_round(registry, '<MUL x1="<DEP>" x2="9"/>')
    assert elements == ['<MUL id="mul-1">27</MUL>']


def test_dep_is_ambiguous_with_a_second_new_call_and_never_in_rag():
    registry = CallRegistry()
    plan_round(registry, ADD_12)
    _, elements = plan_round(registry, f'<MUL x1="<DEP>" x2="9"/> {ADD_45}')
    assert "DEP is ambiguous" in elements[0] and elements[1] == '<ADD id="add-2">9</ADD>'
    _, elements = plan_round(registry, '<RAG domain="fiction" query="<DEP>"/>')
    assert elements == ['<RAG id="rag-1" error="invalid_arguments">DEP is not allowed in RAG</RAG>']


# ── elements and arithmetic ──────────────────────────────────────────────────


@pytest.mark.parametrize("name, args, answer", [
    ("ADD", {"x1": "0.1", "x2": "0.2"}, {"value": "0.3"}),
    ("MUL", {"x1": "8798", "x2": "10104"}, {"value": "88894992"}),
    ("MUL", {"x1": "2.50", "x2": "4"}, {"value": "10"}),
    ("ADD", {"x1": "-2", "x2": "2"}, {"value": "0"}),
    ("ADD", {"x1": "1"}, {"error": "invalid_arguments", "message": "missing argument x2"}),
    ("ADD", {"x1": "1", "x2": "2", "x3": "3"}, {"error": "invalid_arguments", "message": "unexpected argument x3"}),
    ("MUL", {"x1": "five", "x2": "2"}, {"error": "invalid_arguments", "message": "x1 is not a number"}),
])
def test_compute_matches_the_tool_service(name, args, answer):
    assert compute(name, args) == answer


def test_elements_are_cleaned_and_errors_named_by_tool():
    assert error_element("MUL", "mul-2", "invalid_arguments", 'x2 "<5>"') == (
        "<MUL id=\"mul-2\" error=\"invalid_arguments\">x2 '(5)'</MUL>")
    assert arithmetic_element("ADD", "add-1", {"value": "12"}) == ('<ADD id="add-1">12</ADD>', "12")
    assert arithmetic_element("ADD", "add-1", {"value": "12 apples"})[0].endswith(
        'error="tool_unavailable">tool service sent an unexpected answer</ADD>')
    assert rag_element("rag-2", {"sections": []}) == (
        '<RAG id="rag-2" error="no_results">no matching section</RAG>', [])


# ── selection of the RAG sections (section 11.10) ────────────────────────────


def rag(texts: tuple, **switches) -> str:
    """The element for sections with these texts; their sources are s1, s2, … in this order."""
    sections = [{"source": f"s{number}", "text": text} for number, text in enumerate(texts, 1)]
    return rag_element("rag-1", {"sections": sections}, **switches)[0]


def chosen(texts: tuple, **switches) -> str:
    """The element's sources: the sections passed on, in their order."""
    return rag(texts, **switches).split('source="')[1].split('"')[0]


def test_by_default_the_first_two_sections_with_text_are_passed_on():
    texts = ("One  <b>.\n", " ", "Part of four.", "This is not Part of four. It is longer.")
    assert rag(texts) == '<RAG id="rag-1" source="s1 s3">One  (b).\n\nPart of four.</RAG>'


@pytest.mark.parametrize("limit, sources", [(1, "s1"), (3, "s1 s2 s3"), (9, "s1 s2 s3 s4")])
def test_the_number_of_sections_is_adjustable(limit, sources):
    assert chosen(("one", "two", "three", "four"), limit=limit) == sources


@pytest.mark.parametrize("texts, sources", [
    (("stove", "other", "by the stove"), "s3 s2"),                         # the longer one moves up
    (("by the stove", "other", "stove"), "s1 s2"),                         # or keeps its better place
    (("the\n stove", "other", "by the stove\tat noon"), "s3 s2"),          # white space is no difference
    (("stove", "by the stove", "by the stove at noon", "other"), "s3 s4"),  # a chain leaves the longest
    (("same", "other", "same"), "s1 s2"),                                  # equal texts: the first one stays
    (("stove", "other", "by the stove", "on the stove"), "s3 s2 s4"),      # one heir: the better placed one
    (("one", "two", "three"), "s1 s2 s3"),                                 # nothing contained, nothing changed
])
def test_dedup_keeps_the_longer_section_at_the_better_place(texts, sources):
    assert chosen(texts, limit=9, dedup=True) == sources


def test_dedup_comes_before_the_cut_and_passes_on_the_original_text():
    texts = ("Bob  slept.", "Joy baked.", "At noon\n\nBob slept. Joy baked.", "A <third> one.")
    assert rag(texts, limit=2, dedup=True) == (
        '<RAG id="rag-1" source="s3 s4">At noon\n\nBob slept. Joy baked.\n\nA (third) one.</RAG>')
    assert rag((" ", ""), limit=2, dedup=True) == '<RAG id="rag-1" error="no_results">no matching section</RAG>'


def test_the_passed_sections_are_named_with_their_rank_in_the_answer():
    sections = [{"source": "s1", "text": " "}, {"source": "s2", "text": "stove"},
                {"source": "s3", "text": "other"}, {"source": "s4", "text": "by the stove"}]
    answer = {"sections": [dict(section) for section in sections]}
    assert rag_element("rag-1", answer)[1] == [{"rank": 2, "source": "s2"}, {"rank": 3, "source": "s3"}]
    assert rag_element("rag-1", answer, dedup=True)[1] == [{"rank": 4, "source": "s4"}, {"rank": 3, "source": "s3"}]
    assert answer == {"sections": sections}, "the answer goes into the trace as it came"
    assert rag_element("rag-1", {"error": "no_results"})[1] == []


# ── switches ─────────────────────────────────────────────────────────────────


def test_switch_defaults_and_values(monkeypatch, caplog):
    for name in ("INSTANTRAG_MAX_ROUNDS", "INSTANTRAG_BLOCK_WINDOW", "INSTANTRAG_PARALLEL"):
        monkeypatch.delenv(name, raising=False)
    assert (instantrag_module.max_rounds(), instantrag_module.block_window(),
            instantrag_module.parallel_calls()) == (4, 200, True)
    monkeypatch.setenv("INSTANTRAG_MAX_ROUNDS", "2")
    monkeypatch.setenv("INSTANTRAG_BLOCK_WINDOW", "0")
    monkeypatch.setenv("INSTANTRAG_PARALLEL", "0")
    assert (instantrag_module.max_rounds(), instantrag_module.block_window(),
            instantrag_module.parallel_calls()) == (2, 0, False)
    monkeypatch.setenv("INSTANTRAG_BLOCK_WINDOW", "-5")
    with caplog.at_level(logging.WARNING):
        assert instantrag_module.block_window() == 200
    assert any("INSTANTRAG_BLOCK_WINDOW" in r.getMessage() for r in caplog.records)


def test_rag_switches_defaults_and_values(monkeypatch, caplog):
    def switches() -> tuple:
        return instantrag_module.rag_sections(), instantrag_module.rag_dedup()

    for name in ("INSTANTRAG_RAG_SECTIONS", "INSTANTRAG_RAG_DEDUP"):
        monkeypatch.delenv(name, raising=False)
    assert switches() == (2, False)
    monkeypatch.setenv("INSTANTRAG_RAG_SECTIONS", "3")
    monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", "1")
    assert switches() == (3, True)
    monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", "0")
    assert switches() == (3, False)
    for sections, dedup in (("0", "2"), ("-1", "yes"), ("two", "x")):
        monkeypatch.setenv("INSTANTRAG_RAG_SECTIONS", sections)
        monkeypatch.setenv("INSTANTRAG_RAG_DEDUP", dedup)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert switches() == (2, False), "an unusable value means the default"
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "INSTANTRAG_RAG_SECTIONS" in messages and "INSTANTRAG_RAG_DEDUP" in messages
