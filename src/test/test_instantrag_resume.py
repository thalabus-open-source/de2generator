"""Pure tests for instantrag.resume and the INSTANTRAG_* resume switches (no network, no LLM)."""

import logging
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import instantrag.instantrag as instantrag_module  # noqa: E402
from instantrag.resume import (  # noqa: E402
    ResumePrefix, build_prefix, build_resume_request, partial_assistant,
)

CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
RESULTS = '<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-1">14 Willow Lane</RAG></RESULTS>'
THINKING = f"Bob is in the first series. I must obtain {CALL} so that I can answer.\nOne moment."
CONTENT = f"Sure. I must obtain {CALL}\nOne moment, please."


# ── cutting block 1 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("cut, expected", [
    ("keep_call", f"Bob is in the first series. I must obtain {CALL}\n{RESULTS}\n"),
    ("replace_call", f"Bob is in the first series. I must obtain {RESULTS}"),
])
def test_reasoning_call_is_cut_at_its_position(cut, expected):
    prefix = build_prefix(channel="reasoning", thinking=THINKING, content="", offset=THINKING.index(CALL),
                          call=CALL, results=RESULTS, cut=cut)
    assert prefix == ResumePrefix("reasoning", expected, None)
    assert prefix.visible_reasoning == expected


def test_content_call_keeps_the_whole_reasoning():
    prefix = build_prefix(channel="content", thinking="Think first.", content=CONTENT,
                          offset=CONTENT.index(CALL), call=CALL, results=RESULTS)
    assert prefix.reasoning == "Think first."
    assert prefix.content == f"Sure. I must obtain {CALL}\n{RESULTS}\n"
    assert prefix.visible_reasoning == f"Think first.\nSure. I must obtain {CALL}\n{RESULTS}\n"


def test_content_call_into_think_stays_in_the_open_think():
    prefix = build_prefix(channel="content", thinking="Think first.\n", content=CONTENT,
                          offset=CONTENT.index(CALL), call=CALL, results=RESULTS, content_call="into_think")
    expected = f"Think first.\nSure. I must obtain {CALL}\n{RESULTS}\n"
    assert prefix == ResumePrefix("content", expected, None)
    assert partial_assistant(prefix)["content"] == "<think>\n" + expected
    empty = build_prefix(channel="content", thinking="", content=CONTENT, offset=CONTENT.index(CALL),
                         call=CALL, results=RESULTS, content_call="into_think")
    assert empty.reasoning == f"Sure. I must obtain {CALL}\n{RESULTS}\n"


# ── the partial assistant turn ────────────────────────────────────────────────


def test_prefill_shapes_for_a_reasoning_call():
    prefix = ResumePrefix("reasoning", "R", None)
    assert partial_assistant(prefix, "think_content") == {"role": "assistant", "content": "<think>\nR"}
    assert partial_assistant(prefix, "reasoning_field") == {"role": "assistant", "content": "",
                                                            "reasoning_content": "R"}
    assert partial_assistant(prefix, "im_start") == {"role": "assistant", "content": "<|im_start|>R"}


def test_prefill_shapes_for_a_content_call():
    prefix = ResumePrefix("content", "R\n", "C")
    assert partial_assistant(prefix, "think_content")["content"] == "<think>\nR\n</think>\n\nC"
    assert partial_assistant(prefix, "reasoning_field") == {"role": "assistant", "content": "C",
                                                            "reasoning_content": "R\n"}
    assert partial_assistant(ResumePrefix("content", "  ", "C"), "think_content")["content"] == "C"


def test_resume_request_adds_the_turn_and_the_switch():
    original = {"model": "m", "messages": [{"role": "user", "content": "q"}],
                "chat_template_kwargs": {"enable_thinking": True}, "continue_final_message": False}
    prefix = ResumePrefix("reasoning", "R", None)
    request = build_resume_request(original, original["messages"], prefix)
    assert [m["role"] for m in request["messages"]] == ["user", "assistant"]
    assert request["continue_final_message"] is True and request["add_generation_prompt"] is False
    assert request["chat_template_kwargs"] is not original["chat_template_kwargs"]
    assert original["messages"] == [{"role": "user", "content": "q"}], "input untouched"

    plain = build_resume_request(original, original["messages"], prefix, continue_final=False)
    assert "continue_final_message" not in plain and "add_generation_prompt" not in plain
    assert [m["role"] for m in plain["messages"]] == ["user", "assistant", "user"]
    assert plain["messages"][-1]["content"] == "Please continue your reasoning"


# ── switches ─────────────────────────────────────────────────────────────────


def test_switch_defaults(monkeypatch):
    for name in ("INSTANTRAG_RESUME", "INSTANTRAG_PREFILL", "INSTANTRAG_CONTINUE_FINAL", "INSTANTRAG_CUT",
                 "INSTANTRAG_CONTENT_CALL"):
        monkeypatch.delenv(name, raising=False)
    assert instantrag_module.content_call_mode() == "into_think"
    assert instantrag_module.resume_mode() == "continue"
    assert instantrag_module.prefill_mode() == "think_content"
    assert instantrag_module.continue_final() is False
    assert instantrag_module.cut_mode() == "keep_call"


def test_switch_values(monkeypatch):
    monkeypatch.setenv("INSTANTRAG_RESUME", " Restart ")
    monkeypatch.setenv("INSTANTRAG_PREFILL", "reasoning_field")
    monkeypatch.setenv("INSTANTRAG_CONTINUE_FINAL", "1")
    monkeypatch.setenv("INSTANTRAG_CUT", "replace_call")
    monkeypatch.setenv("INSTANTRAG_CONTENT_CALL", "into_think")
    assert instantrag_module.content_call_mode() == "into_think"
    assert instantrag_module.resume_mode() == "restart"
    assert instantrag_module.prefill_mode() == "reasoning_field"
    assert instantrag_module.continue_final() is True
    assert instantrag_module.cut_mode() == "replace_call"


def test_unknown_switch_value_falls_back_with_a_warning(monkeypatch, caplog):
    monkeypatch.setenv("INSTANTRAG_PREFILL", "assistant_json")
    with caplog.at_level(logging.WARNING):
        assert instantrag_module.prefill_mode() == "think_content"
    assert any("INSTANTRAG_PREFILL" in r.getMessage() for r in caplog.records)
