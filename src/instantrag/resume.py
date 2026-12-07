"""InstantRAG "continue instead of restart": the attempt after the cut as a partial assistant turn.

Target shape of the next request: ``[system, user, assistant(partial)]``. The assistant turn
holds block 1 up to the call, the call (``keep_call``) or nothing in its place
(``replace_call``), then the <RESULTS> message; everything block 1 wrote after the call is
dropped. A call in the content keeps the whole reasoning plus the content up to the call,
either after a closed think (``as_content``) or inside the still open think (``into_think``);
by default the supervisor restarts instead (INSTANTRAG_CONTENT_CALL=restart).

Feasibility runs 2026-12-07 (tools/eval/continuation_probe.py, one independent run each;
repeated identical requests were answered from a gateway cache): with <RESULTS> directly
behind "I must obtain " the model read the results as its own tag and answered with the hold
message; with the call kept and <RESULTS> on a line of its own it used them. Hence
``keep_call`` is the default cut. A call in the content led to the hold message in both
content shapes, hence the restart default for those.

Everything here is pure: the supervisor passes texts and positions, these functions build
strings and the request; nothing is sent or logged.
"""

from dataclasses import dataclass
from typing import Optional

IM_START = "<|im_start|>"
CONTINUE_PARAMS = {"continue_final_message": True, "add_generation_prompt": False}


@dataclass(frozen=True)
class ResumePrefix:
    """Block 1 as the next attempt continues it."""

    channel: str              # "reasoning" or "content": where the call was found
    reasoning: str            # reasoning that goes into the assistant turn
    content: Optional[str]    # content up to the call (+ results); None for a reasoning call

    @property
    def visible_reasoning(self) -> str:
        """Reasoning shown to the client and the UI before the continuation is appended."""
        if self.content is None:
            return self.reasoning
        separator = "\n" if self.reasoning and not self.reasoning.endswith("\n") else ""
        return self.reasoning + separator + self.content


def _insert_results(before_call: str, call: str, results: str, cut: str) -> str:
    if cut == "replace_call":
        return before_call + results
    return before_call + call + "\n" + results + "\n"


def build_prefix(*, channel: str, thinking: str, content: str, offset: int, call: str,
                 results: str, cut: str = "keep_call", content_call: str = "as_content") -> ResumePrefix:
    """Cut block 1 at ``offset`` (start of ``call`` in ``thinking`` or ``content``).

    The text in front of the call stays as written; the call and anything after it are
    replaced by the call (kept or not, see ``cut``) and the results. For a call in the
    content, ``content_call="into_think"`` moves that content part into the open think
    after the reasoning (``content`` is then None, so the turn stays inside <think>).
    """
    if channel == "reasoning":
        return ResumePrefix("reasoning", _insert_results(thinking[:offset], call, results, cut), None)
    content_part = _insert_results(content[:offset], call, results, cut)
    if content_call == "into_think":
        reasoning = thinking.rstrip("\n")
        return ResumePrefix("content", (reasoning + "\n" if reasoning else "") + content_part, None)
    return ResumePrefix("content", thinking, content_part)


def partial_assistant(prefix: ResumePrefix, prefill: str = "think_content") -> dict:
    """The partial assistant message in one of three shapes (INSTANTRAG_PREFILL)."""
    if prefill == "reasoning_field":
        return {"role": "assistant", "content": prefix.content or "",
                "reasoning_content": prefix.reasoning}
    if prefill == "im_start":
        return {"role": "assistant", "content": IM_START + prefix.visible_reasoning}
    # think_content: the reasoning stays open inside <think> unless the call was in the content
    if prefix.content is None:
        return {"role": "assistant", "content": "<think>\n" + prefix.reasoning}
    if not prefix.reasoning.strip():
        return {"role": "assistant", "content": prefix.content}
    return {"role": "assistant",
            "content": "<think>\n" + prefix.reasoning.rstrip("\n") + "\n</think>\n\n" + prefix.content}


def build_resume_request(request_data: dict, messages: list, prefix: ResumePrefix, *,
                         prefill: str = "think_content", continue_final: bool = True) -> dict:
    """Copy of the original request: ``messages`` plus the partial assistant turn.

    ``continue_final`` adds continue_final_message=true and add_generation_prompt=false
    (vLLM). Thinking stays as the client asked for it.
    """
    request = dict(request_data)
    request["messages"] = list(messages) + [partial_assistant(prefix, prefill)]
    if isinstance(request.get("chat_template_kwargs"), dict):
        request["chat_template_kwargs"] = dict(request["chat_template_kwargs"])
    for key in CONTINUE_PARAMS:
        request.pop(key, None)
    if continue_final:
        request.update(CONTINUE_PARAMS)
    return request
