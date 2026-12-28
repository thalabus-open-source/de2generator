"""Supervision scenarios driven by a scripted backend stream.

Every test replaces ``orchestration.supervisor.stream_from_vllm`` with a fake
backend and the semantic verifier with an inert recorder, so the whole state
machine — checkpointing, the ordered recovery checks, retry request rewriting,
token accounting and response assembly — runs in-process and deterministically:
no GPU, no network, no verifier model.

Run: python -m unittest src.test.test_supervision_scenarios   (or pytest)
"""

import json
import os
import sys
import threading
import unittest
import uuid
from pathlib import Path
from typing import Optional
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import orchestration.supervisor as supervisor_module                     # noqa: E402
import detection.semantic as semantic_module                             # noqa: E402
import instantrag.instantrag as instantrag_module                        # noqa: E402
from instantrag.calls import results_line                                # noqa: E402
from orchestration.request_context import parse_request                   # noqa: E402
from orchestration.supervisor import GenerationSupervisor                # noqa: E402
from ui import _ui_find                                                  # noqa: E402

# ── scripted payloads ───────────────────────────────────────────────────────

HEALTHY = "The harbour master filed the log."
ANSWER = (
    "The lighthouse keeper logged every passing ship.\n\n"
    "Each night he climbed the ninety steps, and each dawn he wrote the same summary.\n\n"
    "That routine was the reason no wreck happened on his watch."
)
DEGENERATE_BLOCK = "aaaa bbbb cccc dddd eeee " * 6     # ~150 chars, entropy ≈ 1.9
THOUGHT = "The keeper checked the tide tables and the fuel reserve."
LOOP_BLOCK = (
    "The keeper must weigh the tide tables, the fuel reserve, the relay schedule "
    "and the visibility forecast again."
)


def content(text: str, tokens: int = 40, prompts: int = 25,
            cached_tokens: Optional[int] = None) -> tuple:
    """Inhaltsereignis mit Abschluss-, Eingabe- und Cache-Tokenzaehlern."""
    return (text, "", tokens, 0, {}, prompts, cached_tokens, [], None)


def reasoning(text: str, tokens: int = 40, reasoning_tokens: int = 40,
              cached_tokens: Optional[int] = None) -> tuple:
    return ("", text, tokens, reasoning_tokens, {}, 25, cached_tokens, [], None)


def tool_fragment(index: int, call_id: Optional[str] = None, name: Optional[str] = None,
                  arguments: Optional[str] = None, tokens: int = 40) -> tuple:
    """Event carrying one ``delta.tool_calls`` fragment."""
    function = {}
    if name is not None:
        function["name"] = name
    if arguments is not None:
        function["arguments"] = arguments
    fragment = {"index": index, "function": function}
    if call_id is not None:
        fragment.update(id=call_id, type="function")
    return ("", "", tokens, 0, {}, 25, None, [fragment], None)


def finish(tokens: int, reasoning_tokens: int = 0, prompts: int = 25,
           cached_tokens: Optional[int] = None, reason: Optional[str] = None) -> tuple:
    """Abschliessendes leeres Ereignis mit den exakten Backend-Zaehlern."""
    return ("", "", tokens, reasoning_tokens, {}, prompts, cached_tokens, [], reason)


def degenerate_stream() -> list[tuple]:
    """One healthy checkpoint, then three low-entropy checkpoints (three strikes)."""
    return [
        content(HEALTHY),
        content("\n\n" + DEGENERATE_BLOCK),
        content("\n\n" + DEGENERATE_BLOCK),
        content("\n\n" + DEGENERATE_BLOCK, tokens=600),
    ]


def paragraph_events(text: str) -> list[tuple]:
    """Stream one event per paragraph, as a real model would."""
    parts = text.split("\n\n")
    return [
        content(part + ("\n\n" if index < len(parts) - 1 else ""), tokens=40 * (index + 1))
        for index, part in enumerate(parts)
    ]


class FakeSemantic:
    """Stand-in for the async verifier: records submissions, no HTTP, no threads."""

    def __init__(self, request_id: str) -> None:
        self.submitted: list[tuple] = []
        self.shutdown_calls = 0
        self.rollback_triggered = False
        self.rollback_local_idx: Optional[int] = None

    def submit(self, local_idx, block, context, global_idx, callback) -> None:
        self.submitted.append((local_idx, block, context, global_idx))

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class RollbackOnSecondCheckpoint(FakeSemantic):
    """Verifier whose three-strike rule fires exactly once per test run.

    Latching matters: the supervisor deliberately keeps the flagged verifier for
    the retry (only a full restart rebuilds it), so an unlatched stand-in would
    abort every attempt and say nothing about the recovery path under test.
    """

    fired = False

    def submit(self, local_idx, block, context, global_idx, callback) -> None:
        super().submit(local_idx, block, context, global_idx, callback)
        if not RollbackOnSecondCheckpoint.fired and local_idx >= 1:
            RollbackOnSecondCheckpoint.fired = True
            self.rollback_triggered = True
            self.rollback_local_idx = 0


class HeldVerifier:
    """Stands in for the verifier's httpx.Client; every answer waits for ``gate``."""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

    def __call__(self, *args, **kwargs) -> "HeldVerifier":
        return self

    def __enter__(self) -> "HeldVerifier":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def post(self, url, json=None) -> "HeldVerifier":
        self.gate.wait(5)
        return self

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"choices": [{"message": {"content": "INCOHERENCE:NO_PROBLEM"}}]}


class DisconnectAfter:
    """Fake ASGI request whose client disappears after ``after`` checks."""

    def __init__(self, after: int = 1) -> None:
        self.after = after
        self.checked = 0

    async def is_disconnected(self) -> bool:
        self.checked += 1
        return self.checked > self.after


def request_body(model: str = "test-model", **overrides) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Write a short log entry."}],
        "max_tokens": 8192,
        "chat_template_kwargs": {"enable_thinking": True},
    }
    body.update(overrides)
    return body


class SupervisionScenarioTests(unittest.IsolatedAsyncioTestCase):
    """The supervisor's decision table, one scenario per test."""

    def setUp(self) -> None:
        self.created_detectors: list[FakeSemantic] = []
        self._patches = []
        self._start(
            patch.object(supervisor_module, "SemanticProgressDetector",
                         self._detector_factory),
            patch.object(supervisor_module, "MAX_RECOVERY_ATTEMPTS", 1, create=True),
            patch.object(supervisor_module, "MAX_FULL_RESTARTS", 0, create=True),
            patch.dict("os.environ", {"INSTANTRAG_BACKEND": "mock",  # scenarios check the mock
                                      "INSTANTRAG_DEP": "v2.1"}),    # most scenarios are written for v2.1
        )

    def tearDown(self) -> None:
        # Reverse order: a test may patch one attribute twice (a second ``_run``),
        # and undoing in start order would restore the first patch's value.
        for patcher in reversed(self._patches):
            patcher.stop()

    def _start(self, *patchers):
        for patcher in patchers:
            patcher.start()
            self._patches.append(patcher)

    def _restart_mode(self) -> None:
        """INSTANTRAG_RESUME=restart: results as a user message, block 1 dropped."""
        self._start(patch.dict(os.environ, {"INSTANTRAG_RESUME": "restart"}))

    def _detector_factory(self, request_id: str) -> FakeSemantic:
        detector = self.detector_class(request_id)
        self.created_detectors.append(detector)
        return detector

    detector_class = FakeSemantic

    async def _run(self, attempts: list[list[tuple]], *, body: Optional[dict] = None,
                   request=None, max_attempts: int = 1, max_restarts: int = 0,
                   authorization: Optional[str] = None,
                   default_finish: Optional[str] = "stop"):
        """Supervise one generation against a scripted backend.

        Returns ``(response, session, requests, endpoints)`` where ``requests`` /
        ``endpoints`` hold what the supervisor actually sent upstream, per attempt.
        """
        requests: list[dict] = []
        endpoints: list[Optional[str]] = []
        state = {"count": 0}
        self.start_in_think_flags: list[bool] = []  # per attempt, as passed to the stream

        def fake_stream(request_data, session_id, vllm_endpoint=None, authorization=None,
                        with_logprobs=False, top_logprobs=5, start_in_think=False):
            async def generate():
                index = min(state["count"], len(attempts) - 1)
                state["count"] += 1
                requests.append(dict(request_data))
                self.start_in_think_flags.append(start_in_think)
                endpoints.append(vllm_endpoint)
                counters = (0, 0, 25, None)
                if isinstance(attempts[index], BaseException):  # e.g. a backend 4xx
                    raise attempts[index]
                for event in attempts[index]:
                    counters = (event[2], event[3], event[5], event[6])
                    yield event
                # Backends always close a stream with a usage event; repeat the
                # counters instead of inventing one, so accounting stays honest.
                # An attempt that scripted its own finish reason keeps it.
                if not any(event[8] for event in attempts[index]):
                    yield finish(*counters, reason=default_finish)
            return generate()

        self._start(
            patch.object(supervisor_module, "stream_from_vllm", fake_stream),
            patch.object(supervisor_module, "MAX_RECOVERY_ATTEMPTS", max_attempts, create=True),
            patch.object(supervisor_module, "MAX_FULL_RESTARTS", max_restarts, create=True),
        )

        context = parse_request(body or request_body(),
                                get_value=lambda key_path, env_var=None, default=None: default)
        supervisor = GenerationSupervisor(context, request_id=f"unit-{uuid.uuid4()}")
        if request is not None:
            supervisor.request = request
        if authorization is not None:
            supervisor.authorization = authorization
        response, session = await supervisor.run()
        return response, session, requests, endpoints

    # ── helpers ─────────────────────────────────────────────────────────────

    @staticmethod
    def _content_of(response: dict) -> str:
        return response["choices"][0]["message"]["content"]

    @staticmethod
    def _last_message(request: dict) -> str:
        return (request.get("messages") or [{}])[-1].get("content", "")

    # ── happy paths ─────────────────────────────────────────────────────────

    async def test_plain_answer_completes_without_recovery(self) -> None:
        response, session, requests, _ = await self._run([[content(ANSWER)]])
        self.assertEqual(len(requests), 1)
        self.assertEqual(self._content_of(response), ANSWER)
        self.assertEqual(response["de2generator"]["recovery_attempts"], 0)
        self.assertEqual(session.recovery_attempts, 0)
        self.assertEqual(response["de2generator"]["truncation_status"], "no_truncation")
        self.assertEqual(self.created_detectors[-1].rollback_triggered, False)

    async def test_paragraph_boundaries_produce_checkpoints(self) -> None:
        events = paragraph_events(ANSWER)
        self.assertGreaterEqual(len(events), 2)
        response, session, _, _ = await self._run([events])
        checkpoints = [cp for cp in session.checkpoints
                       if not cp.metrics_snapshot.get("thinking_checkpoint")]
        self.assertGreaterEqual(len(checkpoints), 2)
        # Checkpoints grow monotonically and every one is a prefix of the answer
        texts = [cp.generated_text for cp in checkpoints]
        self.assertTrue(all(b.startswith(a) for a, b in zip(texts, texts[1:])), texts)
        self.assertTrue(all(text in ANSWER for text in texts), texts)
        self.assertEqual(self._content_of(response), ANSWER,
                         "the unccheckpointed tail still reaches the client")

    async def test_usage_event_alone_never_creates_a_checkpoint(self) -> None:
        """The closing usage chunk jumps the token counter but carries no text."""
        _, session, _, _ = await self._run(
            [[content("A complete sentence.", tokens=300), finish(5000)]])
        checkpoints = [cp for cp in session.checkpoints
                       if not cp.metrics_snapshot.get("thinking_checkpoint")]
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(checkpoints[0].generated_text, "A complete sentence.")

    async def test_backend_counters_drive_the_usage_block(self) -> None:
        response, _, _, _ = await self._run(
            [[content("Short answer.", tokens=31, prompts=44)]])
        usage = response["usage"]
        self.assertEqual(usage["prompt_tokens"], 44)
        self.assertEqual(usage["completion_tokens"], 31)
        self.assertEqual(usage["total_tokens"], 75)
        stats = response["de2generator"]
        self.assertEqual(stats["input_tokens"], 44)
        self.assertEqual(stats["reasoning_tokens_est"] + stats["answer_tokens_est"], 31)

    async def test_thinking_is_checkpointed_streamed_and_returned(self) -> None:
        response, session, _, _ = await self._run(
            [[reasoning(THOUGHT + "\n\n", tokens=20, reasoning_tokens=20),
              content(ANSWER), finish(60, 20)]])
        message = response["choices"][0]["message"]
        self.assertTrue(message["reasoning_content"].startswith(THOUGHT))
        self.assertEqual(session.thinking_tokens, 20)
        self.assertEqual(response["de2generator"]["thinking_tokens"], 20)
        thinking = [cp for cp in session.checkpoints
                    if cp.metrics_snapshot.get("thinking_checkpoint")]
        self.assertTrue(thinking, "reasoning should be checkpointed")
        self.assertTrue(self.created_detectors[0].submitted,
                        "reasoning should be submitted for semantic validation")

    async def test_reasoning_tail_is_checkpointed_before_the_answer(self) -> None:
        """Short reasoning without a paragraph break must not surface after the answer."""
        _, session, _, _ = await self._run(
            [[reasoning(THOUGHT, tokens=20, reasoning_tokens=20),
              content(ANSWER), finish(60, 20)]])
        kinds = ["thinking" if cp.metrics_snapshot.get("thinking_checkpoint") else "answer"
                 for cp in session.checkpoints]
        self.assertIn("thinking", kinds)
        self.assertEqual(kinds, sorted(kinds, key=lambda k: k != "thinking"),
                         "every thinking checkpoint must precede the answer checkpoints")

    async def test_instantrag_cuts_the_stream_and_resumes_with_results(self) -> None:
        self._restart_mode()
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {call} so that I can answer.", tokens=20,
                        reasoning_tokens=20),
              content("One moment, please. Retrieving the required information.")],
             [content(ANSWER), finish(30)]])
        self.assertEqual(len(requests), 2)
        self.assertNotIn("<RESULTS>", str(requests[0]["messages"]))
        self.assertTrue(self._last_message(requests[1]).startswith("<RESULTS><RAG id="))
        self.assertIn("Willow Lane", self._last_message(requests[1]))
        self.assertIn("Jane, a 12-year-old girl", self._last_message(requests[1]))
        self.assertIn("small yellow house at 14 Willow Lane", self._last_message(requests[1]))
        self.assertEqual(self._content_of(response), ANSWER)
        self.assertEqual(session.recovery_attempts, 0, "a resume is no recovery")
        self.assertEqual(session.instantrag_rounds, 1)
        self.assertEqual(response["de2generator"]["instantrag_rounds"], 1)
        ui_checkpoints = _ui_find(session.request_id)["checkpoints"]
        self.assertTrue(any(cp["kind"] == "instantrag_result" for cp in ui_checkpoints))
        result_checkpoint = next(cp for cp in ui_checkpoints if cp["kind"] == "instantrag_result")
        self.assertIn("At 14 Willow Lane, everything is exactly as it should be.", result_checkpoint["text"])
        self.assertTrue(any(cp.get("instantrag") for cp in ui_checkpoints))
        self.assertFalse(any(
            cp.get("instantrag") and '<RAG id="rag-1"/>' in cp["text"]
            for cp in ui_checkpoints
        ))

    async def test_instantrag_resume_adds_no_stall_marker(self) -> None:
        """A stream cut at a call in the reasoning is no exhausted thinking phase: the
        reply carries no [AUTOMATIC-RETRY-…] marker and no truncation status."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        response, session, _, _ = await self._run(
            [[reasoning(f"I must obtain {call} now.", tokens=20, reasoning_tokens=20)],
             [reasoning("The passage names the address.", tokens=10, reasoning_tokens=10),
              content(ANSWER), finish(40, 10)]])
        reasoning_text = response["choices"][0]["message"].get("reasoning_content") or ""
        self.assertNotIn("AUTOMATIC-RETRY", reasoning_text)
        self.assertNotIn("TRUNCATED-BECAUSE", reasoning_text)
        self.assertEqual(response["de2generator"]["truncation_status"], "no_truncation")
        self.assertEqual(self._content_of(response), ANSWER)

    async def test_exhausted_thinking_without_instantrag_still_marks_the_reply(self) -> None:
        """The marker stays for a real stall: thinking only, no call, then a recovered answer."""
        response, _, requests, _ = await self._run(
            [[reasoning(THOUGHT, tokens=200, reasoning_tokens=200)],
             [content(ANSWER), finish(300, 200)]])
        self.assertEqual(len(requests), 2)
        self.assertIn("[AUTOMATIC-RETRY-SUCCESSFUL-AFTER-THINKING-STALL]",
                      response["choices"][0]["message"]["reasoning_content"])

    async def test_instantrag_resume_uses_no_recovery_slot(self) -> None:
        """With one recovery slot, a failed resumed attempt can still be recovered: block 1,
        the resume and one recovery make three upstream calls. A continuation that stopped
        inside the open think is closed (instantrag:close_think, PROTOCOL.md 11.6)."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {call} now.", tokens=20, reasoning_tokens=20)],
             [reasoning(THOUGHT, tokens=30, reasoning_tokens=30)],   # thinking, no answer
             [content(ANSWER), finish(40)]], max_attempts=1)
        self.assertEqual(len(requests), 3)
        self.assertEqual(self._content_of(response), ANSWER)
        self.assertEqual((session.recovery_attempts, session.instantrag_rounds), (1, 1))
        llm_inputs = _ui_find(session.request_id)["llm_inputs"]
        self.assertEqual([(e["attempt"], e["reason"]) for e in llm_inputs],
                         [(0, "initial"), (1, "instantrag:continue"), (2, "instantrag:close_think")])

    # ── InstantRAG: continue instead of restart (INSTANTRAG_RESUME=continue) ──

    BOB_CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
    HOLD = "One moment, please. Retrieving the required information."
    DEFAULT_RESUME_ENV = {"INSTANTRAG_RESUME": "continue", "INSTANTRAG_PREFILL": "think_content",
                          "INSTANTRAG_CONTINUE_FINAL": "1", "INSTANTRAG_CUT": "keep_call",
                          "INSTANTRAG_CONTENT_CALL": "restart"}

    def _continue_mode(self, **env: str) -> None:
        self._start(patch.object(instantrag_module, "_enabled", True),
                    patch.dict(os.environ, {**self.DEFAULT_RESUME_ENV, **env}))

    def _results(self) -> str:
        """The mock backend's <RESULTS> line for the Bob call (instantrag.execution, mock path)."""
        passage = instantrag_module.mock_passage(self.BOB_CALL)
        return results_line([f'<RAG id="rag-1" source="{instantrag_module.MOCK_SOURCE}">{passage}</RAG>'])

    async def test_continue_sends_block_one_as_a_partial_assistant_turn(self) -> None:
        """Default: block 1 up to the call, the call, <RESULTS> on its own line; nothing that
        block 1 wrote after the call. The reply's reasoning is block 1 + continuation."""
        self._continue_mode()
        before = f"{THOUGHT} I must obtain "
        response, session, requests, _ = await self._run(
            [[reasoning(f"{before}{self.BOB_CALL} so that I can answer.", tokens=20, reasoning_tokens=20),
              content(self.HOLD)],
             [reasoning("The passage names the address.", tokens=10, reasoning_tokens=10),
              content(ANSWER), finish(40, 10)]])
        first, second = requests
        prefix = before + self.BOB_CALL + "\n" + self._results() + "\n"
        self.assertEqual(second["messages"][:-1], first["messages"])
        self.assertEqual(second["messages"][-1], {"role": "assistant", "content": "<think>\n" + prefix})
        self.assertIs(second["continue_final_message"], True)
        self.assertIs(second["add_generation_prompt"], False)
        for left_out in ("so that I can answer", self.HOLD):
            self.assertNotIn(left_out, json.dumps(second["messages"]))
        self.assertNotIn("continue_final_message", first)
        self.assertEqual(self._content_of(response), ANSWER)
        self.assertEqual(response["choices"][0]["message"]["reasoning_content"],
                         (prefix + "The passage names the address.").strip())
        self.assertEqual((session.recovery_attempts, session.instantrag_rounds), (0, 1))
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                         ["initial", "instantrag:continue"])

    async def test_continue_prefill_shapes_and_switches(self) -> None:
        before = f"{THOUGHT} I must obtain "
        results = self._results()
        kept = before + self.BOB_CALL + "\n" + results + "\n"
        cases = {
            "reasoning_field": ({"INSTANTRAG_PREFILL": "reasoning_field"},
                                {"role": "assistant", "content": "", "reasoning_content": kept}, True),
            "im_start": ({"INSTANTRAG_PREFILL": "im_start"},
                         {"role": "assistant", "content": "<|im_start|>" + kept}, True),
            "no_params": ({"INSTANTRAG_CONTINUE_FINAL": "0"},
                          {"role": "assistant", "content": "<think>\n" + kept}, False),
            "replace_call": ({"INSTANTRAG_CUT": "replace_call"},
                             {"role": "assistant", "content": "<think>\n" + before + results}, True),
        }
        for name, (env, expected, with_params) in cases.items():
            with self.subTest(name):
                with patch.dict(os.environ, {**self.DEFAULT_RESUME_ENV, **env}), \
                        patch.object(instantrag_module, "_enabled", True):
                    _, _, requests, _ = await self._run(
                        [[reasoning(f"{before}{self.BOB_CALL} now.", tokens=20, reasoning_tokens=20)],
                         [content(ANSWER), finish(30)]])
                self.assertEqual(requests[1]["messages"][-1 - (not with_params)], expected)
                if not with_params:
                    self.assertEqual(requests[1]["messages"][-1],
                                     {"role": "user", "content": "Please continue your reasoning"})
                self.assertEqual("continue_final_message" in requests[1], with_params)

    async def test_continue_starts_the_stream_in_think_only_when_think_stays_open(self) -> None:
        """start_in_think only for think_content with a call in the reasoning: there the
        prompt ends inside <think> (also a content call moved into_think). A content call
        after a closed think or restarted, the other prefills
        and every other attempt, read the stream as usual."""
        reasoning_call = [[reasoning(f"I must obtain {self.BOB_CALL} now.", tokens=20, reasoning_tokens=20)],
                          [content(ANSWER), finish(30)]]
        content_call = [[reasoning(THOUGHT, tokens=10, reasoning_tokens=10),
                         content(f"I must obtain {self.BOB_CALL}\n{self.HOLD}", tokens=40)],
                        [content(ANSWER), finish(30)]]
        cases = {
            "think_content, reasoning call": ({}, reasoning_call, [False, True]),
            "content call, restart (default)": ({}, content_call, [False, False]),
            "content call, as_content": ({"INSTANTRAG_CONTENT_CALL": "as_content"}, content_call, [False, False]),
            "content call, into_think": ({"INSTANTRAG_CONTENT_CALL": "into_think"}, content_call, [False, True]),
            "reasoning_field": ({"INSTANTRAG_PREFILL": "reasoning_field"}, reasoning_call, [False, False]),
            "im_start": ({"INSTANTRAG_PREFILL": "im_start"}, reasoning_call, [False, False]),
            "restart": ({"INSTANTRAG_RESUME": "restart"}, reasoning_call, [False, False]),
        }
        for name, (env, attempts, expected) in cases.items():
            with self.subTest(name):
                with patch.dict(os.environ, {**self.DEFAULT_RESUME_ENV, **env}), \
                        patch.object(instantrag_module, "_enabled", True):
                    await self._run(attempts)
                self.assertEqual(self.start_in_think_flags, expected)

    async def test_continue_with_restart_mode_keeps_the_former_shape(self) -> None:
        self._continue_mode(INSTANTRAG_RESUME="restart")
        _, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.BOB_CALL} now.", tokens=20, reasoning_tokens=20)],
             [content(ANSWER), finish(30)]])
        self.assertEqual([m["role"] for m in requests[1]["messages"]], ["user", "user"])
        self.assertNotIn("continue_final_message", requests[1])
        self.assertEqual(_ui_find(session.request_id)["llm_inputs"][1]["reason"], "instantrag")

    def _content_call_attempts(self) -> list:
        return [[reasoning(THOUGHT, tokens=10, reasoning_tokens=10),
                 content(f"Sure. I must obtain {self.BOB_CALL}\n{self.HOLD}", tokens=40)],
                [content(ANSWER), finish(30)]]

    async def test_continue_falls_back_to_restart_for_a_call_in_the_content(self) -> None:
        """Default INSTANTRAG_CONTENT_CALL=restart: a call in the visible answer restarts
        with the results as a user message, even with INSTANTRAG_RESUME=continue."""
        self._continue_mode()
        _, session, requests, _ = await self._run(self._content_call_attempts())
        self.assertEqual([m["role"] for m in requests[1]["messages"]], ["user", "user"])
        self.assertEqual(requests[1]["messages"][-1], {"role": "user", "content": self._results()})
        self.assertNotIn("continue_final_message", requests[1])
        self.assertEqual(_ui_find(session.request_id)["llm_inputs"][1]["reason"], "instantrag")
        self.assertEqual((session.recovery_attempts, session.instantrag_rounds), (0, 1))

    async def test_continue_after_a_call_in_the_content_as_content(self) -> None:
        """as_content: the whole reasoning, closed, then the content up to the call."""
        self._continue_mode(INSTANTRAG_CONTENT_CALL="as_content")
        _, _, requests, _ = await self._run(self._content_call_attempts())
        expected = ("<think>\n" + THOUGHT + "\n</think>\n\nSure. I must obtain " + self.BOB_CALL
                    + "\n" + self._results() + "\n")
        self.assertEqual(requests[1]["messages"][-1], {"role": "assistant", "content": expected})

    async def test_continue_after_a_call_in_the_content_into_think(self) -> None:
        """into_think: the content part goes into the still open think, after the reasoning."""
        self._continue_mode(INSTANTRAG_CONTENT_CALL="into_think")
        response, _, requests, _ = await self._run(self._content_call_attempts())
        expected = ("<think>\n" + THOUGHT + "\nSure. I must obtain " + self.BOB_CALL
                    + "\n" + self._results() + "\n")
        self.assertEqual(requests[1]["messages"][-1], {"role": "assistant", "content": expected})
        self.assertEqual(response["choices"][0]["message"]["reasoning_content"], expected[len("<think>\n"):].strip())

    async def test_continue_cuts_at_a_call_in_a_later_thinking_checkpoint(self) -> None:
        """The cut is the call's position in the whole reasoning, not in its block."""
        self._continue_mode()
        _, _, requests, _ = await self._run(
            [[reasoning(f"{THOUGHT}\n\n", tokens=10, reasoning_tokens=10),
              reasoning(f"Next I must obtain {self.BOB_CALL} now.\n\n", tokens=30, reasoning_tokens=30),
              content(self.HOLD)],
             [content(ANSWER), finish(30)]])
        expected = f"<think>\n{THOUGHT}\n\nNext I must obtain {self.BOB_CALL}\n{self._results()}\n"
        self.assertEqual(requests[1]["messages"][-1]["content"], expected)

    async def test_continue_fallback_keeps_the_results_and_block_one(self) -> None:
        """A resumed attempt that only thinks until the token limit falls back to the usual
        no-think retry: the results stay as a user message, the injected reasoning is block 1 +
        continuation. (A regular stop inside the open think is closed instead, see below.)"""
        self._continue_mode()
        _, _, requests, _ = await self._run(
            [[reasoning(f"{THOUGHT} I must obtain {self.BOB_CALL} now.", tokens=20, reasoning_tokens=20)],
             [reasoning("Still weighing the passage.", tokens=30, reasoning_tokens=30),
              finish(30, 30, reason="length")],
             [content(ANSWER), finish(40)]])
        self.assertEqual(len(requests), 3)
        retry = requests[2]["messages"]
        self.assertEqual(retry[-1], {"role": "user", "content": self._results()})
        self.assertIn(THOUGHT, retry[0]["content"])
        self.assertIn("Still weighing the passage.", retry[0]["content"])
        self.assertNotIn("continue_final_message", requests[2])

    async def test_continue_gives_the_verifier_block_one_as_context(self) -> None:
        self._continue_mode()
        self.created_detectors.clear()
        await self._run(
            [[reasoning(f"{THOUGHT} I must obtain {self.BOB_CALL} now.", tokens=20, reasoning_tokens=20)],
             [reasoning("The passage names the address.\n\n", tokens=10, reasoning_tokens=10),
              content(ANSWER), finish(40, 10)]])
        submitted = [entry for d in self.created_detectors for entry in d.submitted]
        continuation = next(e for e in submitted if e[1].startswith("The passage names"))
        self.assertTrue(continuation[2].startswith(f"{THOUGHT} I must obtain {self.BOB_CALL}\n<RESULTS>"))

    # ── several calls per request (tools/PROTOCOL.md section 11) ─────────────

    ADD_12 = '<ADD x1="1" x2="2"/>'
    ADD_45 = '<ADD x1="4" x2="5"/>'
    MUL_39 = '<MUL x1="3" x2="9"/>'
    BOTH_SUMS = f"To get (1 + 2) * (4 + 5) I need both sums first. I must obtain {ADD_12} and {ADD_45}."
    ADD_RESULTS = '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD></RESULTS>'

    def _rounds_mode(self, **env: str) -> list:
        """continue mode with the mock backend (MUL/ADD computed locally); records run_block."""
        calls = []
        real_run_block = supervisor_module.run_block

        async def recording_run_block(plan, registry, **options):
            calls.append(options)
            return await real_run_block(plan, registry, **options)

        self._continue_mode(**{"INSTANTRAG_BLOCK_WINDOW": "200", "INSTANTRAG_PARALLEL": "1",
                               "INSTANTRAG_MAX_ROUNDS": "4", **env})
        self._start(patch.object(supervisor_module, "run_block", recording_run_block))
        return calls

    def _assistant(self, request: dict) -> str:
        message = request["messages"][-1]
        self.assertEqual(message["role"], "assistant")
        return message["content"]

    async def test_two_calls_in_one_block_then_a_second_round(self) -> None:
        """(1+2)*(4+5) with the default window: both ADD in one round (run together), then
        MUL in a second round; the prefix grows over the rounds."""
        for parallel in ("1", "0"):
            with self.subTest(parallel=parallel):
                runs = self._rounds_mode(INSTANTRAG_PARALLEL=parallel)
                continuation = f" Both sums are known: 3 and 9. Now I must obtain {self.MUL_39}."
                response, session, requests, _ = await self._run(
                    [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
                     [reasoning(continuation, tokens=30, reasoning_tokens=30), content(self.HOLD)],
                     [reasoning(" The product is 27.", tokens=10, reasoning_tokens=10),
                      content("27"), finish(20, 10)]])
                self.assertEqual(len(requests), 3)
                first = self._assistant(requests[1])
                self.assertEqual(first, "<think>\n" + self.BOTH_SUMS[:-1] + "\n" + self.ADD_RESULTS + "\n")
                second = self._assistant(requests[2])
                self.assertEqual(second, first + continuation[:-1] + "\n"
                                 + '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>' + "\n")
                self.assertEqual(self._content_of(response), "27")
                self.assertEqual((session.instantrag_rounds, session.recovery_attempts), (2, 0))
                self.assertEqual([run["parallel"] for run in runs], [parallel == "1"] * 2)
                self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                                 ["initial", "instantrag:continue", "instantrag:continue"])
                self.assertIn("The product is 27.", response["choices"][0]["message"]["reasoning_content"])

    async def test_window_zero_makes_one_round_per_call(self) -> None:
        """INSTANTRAG_BLOCK_WINDOW=0: the cut follows the first complete call, even when the
        second call arrived in the same event; three rounds instead of two."""
        for parallel in ("1", "0"):
            with self.subTest(parallel=parallel):
                self._rounds_mode(INSTANTRAG_BLOCK_WINDOW="0", INSTANTRAG_PARALLEL=parallel)
                response, session, requests, _ = await self._run(
                    [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
                     [reasoning(f" Next I must obtain {self.ADD_45}.", tokens=20, reasoning_tokens=20)],
                     [reasoning(f" Now I must obtain {self.MUL_39}.", tokens=20, reasoning_tokens=20)],
                     [content("27"), finish(10)]])
                self.assertEqual(len(requests), 4)
                prefix_end = self.BOTH_SUMS.index(self.ADD_12) + len(self.ADD_12)
                self.assertEqual(self._assistant(requests[1]),
                                 "<think>\n" + self.BOTH_SUMS[:prefix_end] + "\n"
                                 + '<RESULTS><ADD id="add-1">3</ADD></RESULTS>' + "\n")
                self.assertTrue(self._assistant(requests[2]).endswith(
                    self.ADD_45 + "\n" + '<RESULTS><ADD id="add-2">9</ADD></RESULTS>' + "\n"))
                self.assertTrue(self._assistant(requests[3]).endswith(
                    self.MUL_39 + "\n" + '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>' + "\n"))
                self.assertEqual((self._content_of(response), session.instantrag_rounds), ("27", 3))

    def _trace_events(self) -> list:
        events: list = []
        self._start(patch.object(supervisor_module.trace, "event",
                                 lambda request_id, kind, **fields: events.append((kind, fields))))
        return events

    async def test_results_written_by_the_model_end_the_block_at_once(self) -> None:
        """The model forges <RESULTS> after its call: cut there (forged), not after the window;
        the forged text and a call after it are dropped, the real result follows the call."""
        self._rounds_mode()
        events = self._trace_events()
        head = f"I must obtain {self.MUL_39}"
        forged = head + '\n<RESULTS><MUL id="mul-1">28</MUL></RESULTS> and then ' + self.ADD_12
        response, session, requests, _ = await self._run(
            [[reasoning(forged, tokens=30, reasoning_tokens=30)],
             [reasoning(" The product is 27.", tokens=10, reasoning_tokens=10),
              content("27"), finish(20, 10)]])
        self.assertEqual(len(requests), 2)
        self.assertEqual(self._assistant(requests[1]),
                         "<think>\n" + head + "\n" + '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>' + "\n")
        (block,) = [fields for kind, fields in events if kind == "instantrag_block"]
        self.assertEqual((block["reason"], block["calls"]), ("forged", [self.MUL_39]))
        (note,) = [fields for kind, fields in events if kind == "instantrag_forged"]
        self.assertEqual((note["round"], note["channel"], note["cut"], note["at"]),
                         (1, "reasoning", True, len(head) + 1))
        self.assertTrue(note["text"].startswith("<RESULTS><MUL"))
        outcomes = [(f["call"], f["outcome"]) for kind, f in events if kind == "instantrag"]
        self.assertIn((self.ADD_12, "ignored: after forged results"), outcomes)
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("27", 1))

    async def test_forged_results_split_over_events_cut_as_soon_as_complete(self) -> None:
        self._rounds_mode()
        events = self._trace_events()
        response, _, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.MUL_39}\n<", tokens=20, reasoning_tokens=20),
              reasoning("RESU", tokens=1, reasoning_tokens=1), reasoning("LTS><MUL", tokens=2, reasoning_tokens=2),
              reasoning(' id="mul-1">28</MUL></RESULTS>' + " x" * 150, tokens=150, reasoning_tokens=150)],
             [content("27"), finish(10)]])
        self.assertEqual(len(requests), 2)
        (block,) = [fields for kind, fields in events if kind == "instantrag_block"]
        self.assertEqual(block["reason"], "forged")
        self.assertEqual(self._content_of(response), "27")

    async def test_forged_results_without_a_call_are_only_traced(self) -> None:
        self._rounds_mode()
        events = self._trace_events()
        text = 'The sums are <RESULTS><ADD id="add-1">3</ADD></RESULTS> so the answer is 27.'
        response, session, requests, _ = await self._run(
            [[reasoning(text, tokens=20, reasoning_tokens=20), content("27"), finish(30, 20)]])
        self.assertEqual((len(requests), session.instantrag_rounds), (1, 0))
        (note,) = [fields for kind, fields in events if kind == "instantrag_forged"]
        self.assertEqual((note["cut"], note["at"]), (False, text.index("<RESULTS>")))
        self.assertEqual(self._content_of(response), "27")

    async def test_two_content_rounds_continue_into_the_open_think(self) -> None:
        """Live 2026-12-09 (V2): both blocks in the visible answer, each with the hold message.
        into_think moves each content part up to the last call into the open think, also in the
        second round after a </think>; the hold messages and the </think> stay out of the prefix."""
        self._rounds_mode(INSTANTRAG_CONTENT_CALL="into_think")
        events = self._trace_events()
        sums = f"{self.ADD_12} {self.ADD_45}"
        product = f"Now the product: {self.MUL_39}"
        response, session, requests, _ = await self._run(
            [[reasoning("Two independent additions.", tokens=10, reasoning_tokens=10),
              content(f"{sums}\n{self.HOLD}", tokens=30)],
             [reasoning(" The sums are 3 and 9.", tokens=10, reasoning_tokens=10),
              content(f"{product}\n{self.HOLD}", tokens=20)],
             [reasoning(" The product is 27.", tokens=5, reasoning_tokens=5), content("27"), finish(10, 5)]])
        self.assertEqual(len(requests), 3)
        first = self._assistant(requests[1])
        self.assertEqual(first, "<think>\nTwo independent additions.\n" + sums + "\n" + self.ADD_RESULTS + "\n")
        second = self._assistant(requests[2])
        self.assertEqual(second, first + " The sums are 3 and 9.\n" + product + "\n"
                         + '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>' + "\n")
        self.assertNotIn("</think>", second)
        self.assertNotIn(self.HOLD, second)
        resumes = [(f["mode"], f.get("content_call"), f.get("round"))
                   for kind, f in events if kind == "instantrag_resume"]
        self.assertEqual(resumes, [("continue", "into_think", 1), ("continue", "into_think", 2)])
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                         ["initial", "instantrag:continue", "instantrag:continue"])
        self.assertEqual(self._content_of(response), "27")
        self.assertEqual((session.instantrag_rounds, session.recovery_attempts), (2, 0))

    async def test_content_round_then_reasoning_round_into_the_open_think(self) -> None:
        self._rounds_mode(INSTANTRAG_CONTENT_CALL="into_think")
        sums = f"{self.ADD_12} {self.ADD_45}"
        response, session, requests, _ = await self._run(
            [[reasoning("Two independent additions.", tokens=10, reasoning_tokens=10),
              content(f"{sums}\n{self.HOLD}", tokens=30)],
             [reasoning(f" The sums are 3 and 9. Now {self.MUL_39}", tokens=20, reasoning_tokens=20)],
             [content("27"), finish(10)]])
        self.assertEqual(len(requests), 3)
        first = self._assistant(requests[1])
        self.assertEqual(self._assistant(requests[2]), first + f" The sums are 3 and 9. Now {self.MUL_39}\n"
                         + '<RESULTS><MUL id="mul-1">27</MUL></RESULTS>' + "\n")
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("27", 2))

    async def test_switches_from_the_request_override_the_environment(self) -> None:
        """de2generator.instantrag: block_window 0 for this request although the environment
        says 200; unknown keys are ignored, the trace names the condition in effect."""
        self._rounds_mode()
        events = self._trace_events()
        body = request_body(de2generator={"agent_name": "test", "instantrag": {
            "block_window": 0, "parallel": 0, "cut": "replace_call"}})
        response, session, requests, _ = await self._run(
            [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(f" Next I must obtain {self.ADD_45}.", tokens=20, reasoning_tokens=20)],
             [reasoning(f" Now I must obtain {self.MUL_39}.", tokens=20, reasoning_tokens=20)],
             [content("27"), finish(10)]], body=body)
        self.assertEqual((len(requests), session.instantrag_rounds), (4, 3), "one round per call")
        self.assertNotIn("de2generator", requests[0], "the block never reaches the backend")
        (settings,) = [f for kind, f in events if kind == "instantrag_settings"]
        self.assertEqual((settings["block_window"], settings["parallel"], settings["cut"]), (0, False, "keep_call"))
        self.assertEqual(settings["overrides"], {"block_window": "0", "parallel": "0"})
        self.assertEqual(settings["ignored"], ["cut='replace_call'"])
        self.assertEqual(instantrag_module.block_window(), 200, "the environment again after the request")
        self.assertEqual(self._content_of(response), "27")

    LABELLED = (" The product is 27.\nAssistant, visible answer:\n(1 + 2) * (4 + 5) = 27.")

    async def test_open_think_without_answer_is_closed_once(self) -> None:
        """Live 2026-12-09: the continuation stops inside the open think, the answer under a
        mirrored example label. Instead of a retry without thinking, continue once after a closed
        think: the whole reasoning stays, the model writes only the visible answer."""
        self._rounds_mode()
        events = self._trace_events()
        response, session, requests, _ = await self._run(
            [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(self.LABELLED, tokens=30, reasoning_tokens=0), finish(30, reason="stop")],
             [content("(1 + 2) * (4 + 5) = 27."), finish(10, reason="stop")]])
        self.assertEqual(len(requests), 3)
        first = self._assistant(requests[1])
        self.assertEqual(self._assistant(requests[2]),
                         first.rstrip("\n") + "\n" + self.LABELLED + "\n</think>\n\n")
        self.assertIs(requests[2]["continue_final_message"], True)
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                         ["initial", "instantrag:continue", "instantrag:close_think"])
        self.assertEqual(self._content_of(response), "(1 + 2) * (4 + 5) = 27.")
        self.assertEqual((session.instantrag_rounds, session.recovery_attempts), (1, 1))
        self.assertIn("Assistant, visible answer:", response["choices"][0]["message"]["reasoning_content"])
        (closing,) = [f for kind, f in events if kind == "instantrag_resume" and f.get("mode") == "close_think"]
        self.assertEqual(closing["round"], 1)

    async def test_closed_think_without_answer_falls_back_to_the_retry(self) -> None:
        self._rounds_mode()
        response, session, requests, _ = await self._run(
            [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(self.LABELLED, tokens=30, reasoning_tokens=0), finish(30, reason="stop")],
             [reasoning(" Still thinking.", tokens=5, reasoning_tokens=5), finish(5, reason="stop")],
             [content("27"), finish(10, reason="stop")]], max_attempts=3)
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]][:3],
                         ["initial", "instantrag:continue", "instantrag:close_think"])
        self.assertEqual(len(requests), 4, "once only, then the usual retry")
        self.assertTrue(_ui_find(session.request_id)["llm_inputs"][3]["reason"].startswith("nothink:"))
        self.assertEqual(self._content_of(response), "27")

    async def test_cut_by_length_inside_the_open_think_keeps_the_retry(self) -> None:
        self._rounds_mode()
        _, session, requests, _ = await self._run(
            [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(self.LABELLED, tokens=30, reasoning_tokens=0), finish(30, reason="length")],
             [content("27"), finish(10, reason="stop")]])
        reasons = [e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]]
        self.assertNotIn("instantrag:close_think", reasons)
        self.assertTrue(reasons[2].startswith("nothink:"))

    async def test_restart_form_collects_all_results_in_one_message(self) -> None:
        """Calls in the visible answer (default: restart): each round replaces the results
        message with all results of the request; the hold message ends the block."""
        self._rounds_mode()
        hold_block = f"I must obtain {self.ADD_12} and {self.ADD_45}\n{self.HOLD}"
        response, session, requests, _ = await self._run(
            [[content(hold_block, tokens=40)],
             [content(f"I must obtain {self.MUL_39}\n{self.HOLD}", tokens=30)],
             [content("27"), finish(10)]])
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[1]["messages"],
                         [requests[0]["messages"][0], {"role": "user", "content": self.ADD_RESULTS}])
        self.assertEqual(requests[2]["messages"][1:], [{"role": "user", "content": (
            '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD> <MUL id="mul-1">27</MUL></RESULTS>')}])
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("27", 2))

    async def test_dep_after_one_sum_per_round_gets_an_error_instead_of_a_wrong_product(self) -> None:
        """S6 pilot 2026-12-14, run 13 (restart form, window 0): one sum per round, then
        <MUL x1="<DEP>" x2="<DEP>"/>. The former rule (one number in the last round) sent
        MUL(15993, 15993) to the tool. Now the call gets an error element without reaching the
        tool, and the next round carries the numbers from RESULTS (tools/PROTOCOL.md 11.7)."""
        self._rounds_mode(INSTANTRAG_RESUME="restart", INSTANTRAG_BLOCK_WINDOW="0")
        events = self._trace_events()
        add_1, add_2 = '<ADD x1="3319" x2="6865"/>', '<ADD x1="6703" x2="9290"/>'
        answer = "(3319 + 6865) * (6703 + 9290) = 10184 * 15993 = 162872712."
        response, session, requests, _ = await self._run(
            [[reasoning(f"Innermost first. I must obtain {add_1} and {add_2}.", tokens=40, reasoning_tokens=40)],
             [reasoning(f"Only add-1 arrived. I must obtain {add_2}.", tokens=20, reasoning_tokens=20)],
             [reasoning('I must obtain <MUL x1="<DEP>" x2="<DEP>"/> ...', tokens=10, reasoning_tokens=10)],
             [reasoning('DEP is ambiguous. I must obtain <MUL x1="10184" x2="15993"/>.', tokens=20,
                        reasoning_tokens=20)],
             [reasoning("The results are all in.", tokens=10, reasoning_tokens=10), content(answer), finish(30, 10)]])
        executed = [(f["name"], f["arguments"]) for kind, f in events if kind == "tool_request"]
        self.assertEqual(executed, [("ADD", {"x1": "3319", "x2": "6865"}), ("ADD", {"x1": "6703", "x2": "9290"}),
                                    ("MUL", {"x1": "10184", "x2": "15993"})])
        self.assertEqual(len(requests), 5)
        sums = '<RESULTS><ADD id="add-1">10184</ADD> <ADD id="add-2">15993</ADD> '
        error = '<MUL id="mul-1" error="invalid_arguments">DEP is ambiguous, use the numbers from RESULTS</MUL>'
        self.assertEqual(requests[3]["messages"][-1]["content"], sums + error + "</RESULTS>")
        self.assertEqual(requests[4]["messages"][-1]["content"],
                         sums + error + ' <MUL id="mul-2">162872712</MUL></RESULTS>')
        (batch,) = [f for kind, f in events if kind == "tool_batch" and f.get("round") == 3]
        self.assertEqual((batch["executed"], batch["local_errors"]), (0, 1))
        self.assertEqual((self._content_of(response), session.instantrag_rounds), (answer, 4))

    async def test_a_lone_open_bracket_at_the_window_end_waits_for_the_call(self) -> None:
        """Bench F2.14 (PROTOCOL.md 11.13 Q6): the 200th character after a call is the "<" of the
        next call, arriving on its own; the window waits and the call joins the block."""
        self._rounds_mode()
        gap = ("The harbour master checked the tide table twice. " * 5)[:199]
        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.ADD_12}{gap}<", tokens=40, reasoning_tokens=40),
              reasoning(f'ADD x1="4" x2="5"/> done.', tokens=10, reasoning_tokens=10), content(self.HOLD)],
             [content("27"), finish(10)]])
        self.assertEqual(len(requests), 2)
        self.assertTrue(self._assistant(requests[1]).endswith(self.ADD_45 + "\n" + self.ADD_RESULTS + "\n"))
        self.assertEqual(session.instantrag_rounds, 1)

    async def test_the_window_is_checked_per_call_not_per_event(self) -> None:
        """Bench F2.15 (PROTOCOL.md 11.13 Q6, Q7): 200 characters after the first call, the second
        call arrives in the same event; the window was full before it, so it is the next block."""
        gap = ("The harbour master checked the tide table twice. " * 5)[:200]
        for size in (200, 199):
            with self.subTest(gap=size):
                self._rounds_mode()
                response, session, requests, _ = await self._run(
                    [[reasoning(f"I must obtain {self.ADD_12}{gap[:size]}{self.ADD_45} done.", tokens=60,
                                reasoning_tokens=60), content(self.HOLD)],
                     [reasoning(f" Now I must obtain {self.ADD_45}.", tokens=10, reasoning_tokens=10),
                      content(self.HOLD)],
                     [content("27"), finish(10)]])
                first = self._assistant(requests[1])
                self.assertEqual(first.endswith(self.ADD_45 + "\n" + self.ADD_RESULTS + "\n"), size == 199)
                if size == 200:
                    self.assertTrue(first.endswith(self.ADD_12 + "\n" + '<RESULTS><ADD id="add-1">3</ADD></RESULTS>\n'))
                    self.assertEqual(session.instantrag_rounds, 2)

    async def test_repeated_calls_belong_to_the_block_and_the_cut_follows_the_last(self) -> None:
        """Bench F8.1/F8.2 (PROTOCOL.md 11.13 Q20, 11.12 G): a repeat before the new call is part of
        the block and appears as a cache hit; a call written twice is cut after its second place."""
        self._rounds_mode()
        events = self._trace_events()
        twice = f"I must obtain {self.ADD_12} and again {self.ADD_12}"
        response, session, requests, _ = await self._run(
            [[reasoning(twice + ".", tokens=20, reasoning_tokens=20), content(self.HOLD)],
             [reasoning(f" Again {self.ADD_12}, now {self.MUL_39}.", tokens=20, reasoning_tokens=20),
              content(self.HOLD)],
             [content("27"), finish(10)]])
        first = self._assistant(requests[1])
        self.assertEqual(first, "<think>\n" + twice + "\n" + '<RESULTS><ADD id="add-1">3</ADD></RESULTS>' + "\n")
        self.assertEqual(self._assistant(requests[2]), first + f" Again {self.ADD_12}, now {self.MUL_39}\n"
                         + '<RESULTS><ADD id="add-1">3</ADD> <MUL id="mul-1">27</MUL></RESULTS>' + "\n")
        blocks = [f["calls"] for kind, f in events if kind == "instantrag_block"]
        self.assertEqual(blocks, [[self.ADD_12, self.ADD_12], [self.ADD_12, self.MUL_39]])
        cached = [f["id"] for kind, f in events if kind == "tool_response" and f.get("cached")]
        self.assertEqual(cached, ["add-1"])
        self.assertEqual(session.instantrag_rounds, 2)

    async def test_bare_tool_tags_are_traced_placeholders(self) -> None:
        """PROTOCOL.md 11.13 Q1 (bench F5.9–F5.14): "<RAG/>", "<RAG …/>" and "<ADD .../>" are
        placeholders: no round, no error element, one instantrag_placeholder event each."""
        self._rounds_mode()
        events = self._trace_events()
        thought = "Tags look like <RAG/> or <RAG …/> or <ADD .../>; this is plain arithmetic."
        response, session, requests, _ = await self._run(
            [[reasoning(thought, tokens=20, reasoning_tokens=20), content("27"), finish(30, 20)]])
        self.assertEqual((len(requests), session.instantrag_rounds), (1, 0))
        placeholders = [f["call"] for kind, f in events if kind == "instantrag_placeholder"]
        self.assertEqual(placeholders, ["<RAG/>", "<RAG …/>", "<ADD .../>"])
        self.assertEqual(self._content_of(response), "27")

    PRODUCTS = 'I must obtain <MUL x1="10" x2="12"/> and <MUL x1="7" x2="9"/>, then <ADD x1="<DEP:1>" x2="<DEP:2>"/>'
    GRAPH_RESULTS = '<RESULTS><MUL id="1">120</MUL> <MUL id="2">63</MUL> <ADD id="3">183</ADD></RESULTS>'
    PRODUCTS_V22 = ('I must obtain <MUL id="1" x1="10" x2="12"/> and <MUL id="2" x1="7" x2="9"/>, '
                    'then <ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>')

    async def test_v22_runs_a_block_with_references_in_two_model_requests(self) -> None:
        """PROTOCOL.md 12.4 (the goal of V2.2): (10*12)+(7*9) in one block; the proxy runs both
        MUL, then the ADD with their values; the continuation carries all three results."""
        self._rounds_mode(INSTANTRAG_DEP="v2.2")
        events = self._trace_events()
        response, session, requests, _ = await self._run(
            [[reasoning(self.PRODUCTS_V22 + ".", tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(" The sum is 183.", tokens=10, reasoning_tokens=10), content("183"), finish(20, 10)]])
        self.assertEqual(len(requests), 2)
        self.assertEqual(self._assistant(requests[1]), "<think>\n" + self.PRODUCTS_V22 + "\n" + self.GRAPH_RESULTS + "\n")
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("183", 1))
        (settings,) = [f for kind, f in events if kind == "instantrag_settings"]
        self.assertEqual(settings["dep"], "v2.2")
        (deps,) = [f for kind, f in events if kind == "instantrag_dependencies"]
        self.assertEqual(deps["calls"], [{"id": "add-1", "dep": 3, "references": ["DEP:1", "DEP:2"],
                                          "values": {"DEP:1": "120", "DEP:2": "63"}, "status": "resolved"}])
        (card,) = [cp for cp in _ui_find(session.request_id)["checkpoints"] if cp["kind"] == "instantrag_dependencies"]
        self.assertEqual(card["text"], "id 3 (add-1) <- DEP:1 = 120, DEP:2 = 63: resolved")

    async def test_v21_leaves_numbered_references_as_prose(self) -> None:
        """PROTOCOL.md 12.8: with INSTANTRAG_DEP=v2.1 <DEP:n> is no value of section 2,
        so the ADD is no call; the round line has no dep attributes, exactly as before."""
        self._rounds_mode()
        response, session, requests, _ = await self._run(
            [[reasoning(self.PRODUCTS + ".", tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [reasoning(" Done.", tokens=10, reasoning_tokens=10), content("183"), finish(20, 10)]])
        self.assertTrue(self._assistant(requests[1]).endswith(
            '<MUL x1="7" x2="9"/>\n<RESULTS><MUL id="mul-1">120</MUL> <MUL id="mul-2">63</MUL></RESULTS>\n'))
        self.assertEqual(session.instantrag_rounds, 1)

    async def test_v22_restart_form_lists_every_number(self) -> None:
        self._rounds_mode(INSTANTRAG_DEP="v2.2", INSTANTRAG_RESUME="restart")
        response, session, requests, _ = await self._run(
            [[reasoning(self.PRODUCTS_V22 + ".", tokens=40, reasoning_tokens=40), content(self.HOLD)],
             [content("183"), finish(10)]])
        self.assertEqual(requests[1]["messages"][-1], {"role": "user", "content": self.GRAPH_RESULTS})
        self.assertNotIn("continue_final_message", requests[1])

    async def test_v22_window_zero_stays_one_round_per_call(self) -> None:
        """12.4 (D6 A): with BLOCK_WINDOW=0 every call is a round; later rounds find the values of
        earlier ones in RESULTS, and the numbers keep counting across the rounds."""
        self._rounds_mode(INSTANTRAG_DEP="v2.2", INSTANTRAG_BLOCK_WINDOW="0")
        response, session, requests, _ = await self._run(
            [[reasoning(self.PRODUCTS_V22 + ".", tokens=40, reasoning_tokens=40)],
             [reasoning(' Next <MUL id="2" x1="7" x2="9"/>, then <ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>.', tokens=20,
                        reasoning_tokens=20)],
             [reasoning(' Now <ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>.', tokens=20, reasoning_tokens=20)],
             [content("183"), finish(10)]])
        self.assertEqual((len(requests), session.instantrag_rounds), (4, 3))
        self.assertTrue(self._assistant(requests[3]).endswith(
            '<ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>\n<RESULTS><ADD id="3">183</ADD></RESULTS>\n'))

    async def test_placeholders_start_no_round_a_repeated_call_does(self) -> None:
        """A placeholder never starts a block. A repeated call does since V2.1 (PROTOCOL.md 11.13
        Q20; before: "no round"): it is cut, answered from the cache and counts as a round."""
        self._rounds_mode()
        quoted = 'The tag format is <RAG domain="fiction" query="..."/>; this is plain arithmetic.'
        response, session, requests, _ = await self._run(
            [[reasoning(quoted, tokens=20, reasoning_tokens=20), content("27"), finish(30, 20)]])
        self.assertEqual((len(requests), session.instantrag_rounds), (1, 0))
        self.assertFalse(any(card.get("instantrag") for card in _ui_find(session.request_id)["checkpoints"]))

        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.ADD_12}.", tokens=20, reasoning_tokens=20), content(self.HOLD)],
             [reasoning(f" So {self.ADD_12} gave 3.", tokens=10, reasoning_tokens=10),
              content("3"), finish(20, 10)],
             [reasoning(" Done.", tokens=5, reasoning_tokens=5), content("3"), finish(20, 5)]])
        self.assertEqual((len(requests), session.instantrag_rounds), (3, 2), "the repeat is a round")
        self.assertEqual(self._assistant(requests[2]), self._assistant(requests[1]) + f" So {self.ADD_12}\n"
                         + '<RESULTS><ADD id="add-1">3</ADD></RESULTS>' + "\n", "the cached result again")
        self.assertEqual(self._content_of(response), "3")

    async def test_round_limit_answers_further_calls_with_an_error_once(self) -> None:
        self._rounds_mode(INSTANTRAG_MAX_ROUNDS="1")
        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.ADD_12}.", tokens=20, reasoning_tokens=20), content(self.HOLD)],
             [reasoning(f" Now {self.MUL_39}.", tokens=10, reasoning_tokens=10), content(self.HOLD)],
             [reasoning(f' And <ADD x1="7" x2="1"/> too.', tokens=10, reasoning_tokens=10),
              content("done"), finish(20, 10)]])
        self.assertEqual(len(requests), 3, "after the limit there is no further cut")
        self.assertIn('<MUL id="mul-1" error="round_limit">', self._assistant(requests[2]))
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("done", 2))

    async def test_a_rejected_continuation_is_restarted_once(self) -> None:
        from streaming import BackendHTTPError

        self._rounds_mode()
        response, session, requests, _ = await self._run(
            [[reasoning(f"I must obtain {self.ADD_12}.", tokens=20, reasoning_tokens=20), content(self.HOLD)],
             BackendHTTPError(400, '{"error": {"message": "unknown field continue_final_message"}}'),
             [content("3"), finish(10)]])
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[1]["messages"][-1]["role"], "assistant", "the continuation was sent")
        self.assertEqual([m["role"] for m in requests[2]["messages"]], ["user", "user"])
        self.assertNotIn("continue_final_message", requests[2])
        self.assertEqual(requests[2]["messages"][-1]["content"], '<RESULTS><ADD id="add-1">3</ADD></RESULTS>')
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                         ["initial", "instantrag:continue", "instantrag:fallback_4xx"])
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("3", 1))

    async def test_after_a_rejected_continuation_every_later_round_restarts(self) -> None:
        """Live 2026-12-14: the backend rejects continue_final_message (HTTP 400). After the one
        fallback the rest of the request stays in the restart form; no second 400 reaches the
        client. The trace shows the fallback once, then sticky restarts."""
        from streaming import BackendHTTPError

        self._rounds_mode(INSTANTRAG_CONTENT_CALL="into_think")
        events = self._trace_events()
        rejected = BackendHTTPError(400, '{"error": {"message": "does not support continuing a final message"}}')
        response, session, requests, _ = await self._run(
            [[reasoning(self.BOTH_SUMS, tokens=40, reasoning_tokens=40)],
             rejected,
             [reasoning(f"The sums are 3 and 9. Now I must obtain {self.MUL_39}.", tokens=20, reasoning_tokens=20)],
             [reasoning("The product is 27.", tokens=10, reasoning_tokens=10), content("27"), finish(20, 10)]])
        self.assertEqual(len(requests), 4)
        self.assertEqual(requests[1]["messages"][-1]["role"], "assistant", "the one continuation sent")
        for later in requests[2:]:
            self.assertNotIn("continue_final_message", later)
            self.assertEqual([m["role"] for m in later["messages"]], ["user", "user"])
        self.assertEqual(requests[3]["messages"][-1]["content"],
                         '<RESULTS><ADD id="add-1">3</ADD> <ADD id="add-2">9</ADD> <MUL id="mul-1">27</MUL></RESULTS>')
        resumes = [(f.get("mode"), f.get("sticky"), f.get("fallback")) for kind, f in events
                   if kind == "instantrag_resume"]
        self.assertEqual(resumes, [("continue", None, None),
                                   ("restart", None, "continuation rejected with HTTP 400"),
                                   ("restart", True, "sticky: continuation rejected with HTTP 400")])
        self.assertEqual([e["reason"] for e in _ui_find(session.request_id)["llm_inputs"]],
                         ["initial", "instantrag:continue", "instantrag:fallback_4xx", "instantrag"])
        self.assertEqual((self._content_of(response), session.instantrag_rounds), ("27", 2))

    async def test_instantrag_ignores_other_series(self) -> None:
        call = '<RAG domain="fiction" book_series_id="S-charly_the_dog" query="where is the pier"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        _, _, requests, _ = await self._run(
            [[reasoning(f"I must obtain {call} now.", tokens=20, reasoning_tokens=20),
              content(ANSWER)]])
        self.assertEqual(len(requests), 1)

    async def test_instantrag_checks_the_unchecked_content_tail(self) -> None:
        """A short answer never reaches a content checkpoint; a call in it (here inside a
        literal <think> block written into the content) still takes the resume path."""
        self._restart_mode()
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        hold = "One moment, please. Retrieving the required information."
        self._start(patch.object(instantrag_module, "_enabled", True))
        response, session, requests, _ = await self._run(
            [[reasoning("The user asks where Bob the Cat lives.", tokens=10, reasoning_tokens=10),
              content("Sure.\n<think>\nI must obtain ", tokens=20),
              content(f"{call}\n</think>\n{hold}", tokens=50)],
             [content(ANSWER, tokens=60), finish(60)]])
        self.assertEqual(len(requests), 2, "the call in the content tail must trigger the resume")
        reasons = [entry["reason"] for entry in _ui_find(session.request_id)["llm_inputs"]]
        self.assertEqual(reasons, ["initial", "instantrag"])
        self.assertTrue(self._last_message(requests[1]).startswith('<RESULTS><RAG id="rag-1"'))
        self.assertEqual(self._content_of(response), ANSWER)
        kinds = [card["kind"] for card in _ui_find(session.request_id)["checkpoints"]]
        self.assertNotIn("ok", kinds[:kinds.index("instantrag_result")],
                         "attempt 1 had no content checkpoint")

    async def test_instantrag_checks_the_unchecked_reasoning_tail(self) -> None:
        """A call written after the last thinking checkpoint, with no content following,
        takes the resume path instead of the no-think retry."""
        self._restart_mode()
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        response, session, requests, _ = await self._run(
            [[reasoning("The question is about the Bob series, so I need a passage first.\n\n",
                        tokens=20, reasoning_tokens=20),
              reasoning(f"I must obtain {call}", tokens=40, reasoning_tokens=40)],
             [content(ANSWER, tokens=60), finish(60)]])
        reasons = [entry["reason"] for entry in _ui_find(session.request_id)["llm_inputs"]]
        self.assertEqual(reasons, ["initial", "instantrag"], "not the no-think retry")
        self.assertTrue(self._last_message(requests[1]).startswith('<RESULTS><RAG id="rag-1"'))
        self.assertEqual(self._content_of(response), ANSWER)

    def _tail_card(self, request_id: str, label: str) -> dict:
        """The single card with this label; it must precede the InstantRAG result card."""
        cards = _ui_find(request_id)["checkpoints"]
        matches = [index for index, card in enumerate(cards) if card["label"] == label]
        self.assertEqual(len(matches), 1, f"exactly one '{label}' card")
        result_index = next(i for i, card in enumerate(cards) if card["kind"] == "instantrag_result")
        self.assertLess(matches[0], result_index, "the tail card comes before the results")
        return cards[matches[0]]

    async def test_instantrag_call_in_the_content_tail_gets_its_own_card(self) -> None:
        """A call found in the unchecked content tail is shown: one card for exactly that
        tail, with the InstantRAG pill and the call."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        hold = "One moment, please. Retrieving the required information."
        self._start(patch.object(instantrag_module, "_enabled", True))
        _, session, _, _ = await self._run(
            [[reasoning("The user asks where Bob the Cat lives.", tokens=10, reasoning_tokens=10),
              content("Sure.\n<think>\nI must obtain ", tokens=20),
              content(f"{call}\n</think>\n{hold}", tokens=50)],
             [content(ANSWER, tokens=60), finish(60)]])
        card = self._tail_card(session.request_id, "content (tail)")
        self.assertEqual(card["kind"], "content", "never health-checked, so no OK card")
        self.assertTrue(card.get("instantrag"))
        self.assertEqual(card.get("instantrag_call"), call)
        self.assertEqual(card.get("full_text") or card["text"],
                         f"Sure.\n<think>\nI must obtain {call}\n</think>\n{hold}")

    async def test_instantrag_call_in_the_reasoning_tail_gets_its_own_card(self) -> None:
        """A call written after the last thinking checkpoint gets a card for that tail;
        the checkpoint before it keeps its own card without the pill."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True))
        _, session, _, _ = await self._run(
            [[reasoning("The question is about the Bob series, so I need a passage first.\n\n",
                        tokens=20, reasoning_tokens=20),
              reasoning(f"I must obtain {call}", tokens=40, reasoning_tokens=40)],
             [content(ANSWER, tokens=60), finish(60)]])
        card = self._tail_card(session.request_id, "thinking (tail)")
        self.assertEqual(card["kind"], "thinking")
        self.assertTrue(card.get("instantrag"))
        self.assertEqual(card.get("instantrag_call"), call)
        self.assertEqual(card.get("full_text") or card["text"], f"I must obtain {call}")
        thinking_cards = [c for c in _ui_find(session.request_id)["checkpoints"]
                          if c["kind"] == "thinking" and c is not card]
        self.assertTrue(thinking_cards and not any(c.get("instantrag") for c in thinking_cards))

    async def test_instantrag_second_attempt_sends_system_user_results(self) -> None:
        """Pins the current behaviour: the resumed attempt gets the results as a user
        message and nothing from block 1 — no assistant prefix, no reasoning."""
        self._restart_mode()
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        thought = "The question needs a passage from the Bob series."
        self._start(patch.object(instantrag_module, "_enabled", True))
        body = request_body(messages=[
            {"role": "system", "content": "You are a librarian."},
            {"role": "user", "content": "Where does Bob the Cat live?"},
        ])
        _, session, requests, _ = await self._run(
            [[reasoning(f"{thought} I must obtain {call} now.", tokens=20, reasoning_tokens=20),
              content("One moment, please. Retrieving the required information.")],
             [content(ANSWER), finish(30)]], body=body)

        first, second = (request["messages"] for request in requests)
        self.assertEqual([m["role"] for m in first], ["system", "user"])
        self.assertEqual([m["role"] for m in second], ["system", "user", "user"])
        self.assertEqual(second[:2], first)
        self.assertTrue(second[2]["content"].startswith('<RESULTS><RAG id="rag-1"'))
        self.assertTrue(second[2]["content"].endswith("</RESULTS>"))
        sent = json.dumps(second)
        for left_out in (thought, "I must obtain", call, "One moment"):
            self.assertNotIn(left_out, sent)

        llm_inputs = _ui_find(session.request_id)["llm_inputs"]
        self.assertEqual([(e["restart"], e["attempt"], e["reason"]) for e in llm_inputs],
                         [(0, 0, "initial"), (0, 1, "instantrag")])
        for entry, messages in zip(llm_inputs, (first, second)):
            self.assertEqual([m["role"] for m in entry["messages"]], [m["role"] for m in messages])
            self.assertEqual([m["chars"] for m in entry["messages"]],
                             [len(m["content"]) for m in messages])
        self.assertLess(len(llm_inputs[1]["messages"][2]["preview"]), 200,
                        "the results are shortened, not copied")

    async def test_ui_cards_keep_full_thinking_and_name_the_call(self) -> None:
        """A shortened thinking card carries its full text, the InstantRAG card names the
        detected call, and the UI record holds every attempt and the full results."""
        self._restart_mode()
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        self._start(patch.object(instantrag_module, "_enabled", True),
                    patch.object(supervisor_module, "THINKING_SNIPPET_CHARS", 40))
        _, session, requests, _ = await self._run(
            [[reasoning(f"{THOUGHT} So I must obtain {call} now.\n\n", tokens=30, reasoning_tokens=30),
              content("One moment, please. Retrieving the required information.")],
             [content(ANSWER), finish(30)]])
        self.assertEqual(len(requests), 2)
        interaction = _ui_find(session.request_id)
        rag_card = next(card for card in interaction["checkpoints"] if card.get("instantrag"))
        self.assertEqual(rag_card["instantrag_call"], call)
        self.assertEqual(len(rag_card["text"]), 40)
        self.assertNotIn(call, rag_card["text"], "the call lies beyond the shortened text")
        self.assertTrue(rag_card["full_text"].startswith(rag_card["text"]))
        self.assertIn(call, rag_card["full_text"])
        result_card = next(card for card in interaction["checkpoints"]
                           if card["kind"] == "instantrag_result")
        self.assertEqual(result_card["text"], self._last_message(requests[1]), "the complete results")
        self.assertEqual([entry["reason"] for entry in interaction["llm_inputs"]],
                         ["initial", "instantrag"])
        self.assertTrue(interaction["llm_inputs"][1]["messages"][-1]["preview"].startswith("<RESULTS>"))

    async def test_semantic_updates_target_the_submitted_card(self) -> None:
        """Verdicts are addressed by UI card index: UI-only cards (the InstantRAG result,
        a rejection) must not shift them onto a neighbouring card."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        scenarios = {
            "instantrag": [
                [reasoning(f"{THOUGHT}\n\n", tokens=20, reasoning_tokens=20),
                 reasoning(f"I must obtain {call} now.", tokens=30, reasoning_tokens=30),
                 content("One moment, please. Retrieving the required information.")],
                [reasoning(f"{THOUGHT}\n\n", tokens=20, reasoning_tokens=20),
                 *paragraph_events(ANSWER), finish(160, 20)],
            ],
            "nothink_retry": [
                [reasoning(THOUGHT, tokens=200, reasoning_tokens=200)],
                [*paragraph_events(ANSWER), finish(320, 200)],
            ],
        }
        self._start(patch.object(instantrag_module, "_enabled", True))
        for name, attempts in scenarios.items():
            with self.subTest(name):
                self.created_detectors.clear()
                _, session, _, _ = await self._run(attempts)
                cards = _ui_find(session.request_id)["checkpoints"]
                submitted = [entry for d in self.created_detectors for entry in d.submitted]
                self.assertTrue(any(card["kind"] not in ("thinking", "ok") for card in cards),
                                "the scenario must contain a UI-only card")
                self.assertGreaterEqual(len(submitted), 3)
                for _local_idx, block, _context, ui_idx in submitted:
                    card = cards[ui_idx]
                    self.assertIn(card["kind"], ("thinking", "ok"), card["label"])
                    self.assertTrue(block.startswith(card["text"]), (block[:60], card["text"][:60]))

    async def test_instantrag_restart_leaves_no_check_pending(self) -> None:
        """Checks still open when the verifier is replaced (InstantRAG restart) or the
        request ends are reported as "unclear"/"aborted" instead of hanging."""
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
        gate = threading.Event()
        self.detector_class = semantic_module.SemanticProgressDetector
        self._start(
            patch.object(instantrag_module, "_enabled", True),
            patch.object(semantic_module.httpx, "Client", HeldVerifier(gate)),
            patch.object(semantic_module, "_semantic_llm_tracker",
                         semantic_module.SemanticLLMAvailabilityTracker()),
            patch.object(semantic_module, "SEMANTIC_MIN_BLOCK_CHARS", 20),
        )
        try:
            _, session, requests, _ = await self._run(
                [[reasoning(f"{THOUGHT}\n\n", tokens=20, reasoning_tokens=20),
                  reasoning(f"I must obtain {call} now.", tokens=30, reasoning_tokens=30),
                  content("One moment, please. Retrieving the required information.")],
                 [reasoning(f"{THOUGHT}\n\n", tokens=20, reasoning_tokens=20),
                  *paragraph_events(ANSWER), finish(160, 20)]])
        finally:
            gate.set()
            for detector in self.created_detectors:
                detector._executor.shutdown(wait=True)

        self.assertEqual(len(requests), 2)
        self.assertEqual(len(self.created_detectors), 2, "the restart replaced the verifier")
        cards = _ui_find(session.request_id)["checkpoints"]
        checked = [card for card in cards if "semantic_verdict" in card]
        self.assertGreaterEqual(len(checked), 4)
        self.assertEqual({card["semantic_verdict"] for card in checked}, {"unclear"})
        self.assertEqual({card.get("semantic_reason") for card in checked}, {"aborted"})
        self.assertTrue(all(card["kind"] in ("thinking", "ok") for card in checked))
        rag_card = next(card for card in cards if card.get("instantrag"))
        self.assertEqual(rag_card["semantic_reason"], "aborted")

    async def test_llm_input_names_the_reason_of_every_attempt(self) -> None:
        scenarios = [
            ([degenerate_stream(), [content(ANSWER), finish(500)]], {},
             [(0, 0, "initial"), (0, 1, "continuation:rollback")]),
            ([[reasoning(THOUGHT, tokens=200, reasoning_tokens=200)],
              [content(ANSWER), finish(300, 200)]], {},
             [(0, 0, "initial"), (0, 1, "nothink:thinking_exhausted")]),
            ([degenerate_stream(), [content(ANSWER), finish(900)]],
             {"max_attempts": 0, "max_restarts": 1},
             [(0, 0, "initial"), (1, 0, "full_restart")]),
        ]
        for attempts, limits, expected in scenarios:
            with self.subTest(reason=expected[-1][2]):
                _, session, _, _ = await self._run(attempts, **limits)
                llm_inputs = _ui_find(session.request_id)["llm_inputs"]
                self.assertEqual(
                    [(e["restart"], e["attempt"], e["reason"]) for e in llm_inputs], expected)

    async def test_llm_input_record_holds_no_header_key_or_endpoint(self) -> None:
        secret = "Bearer sk-test-never-logged"
        body = request_body(de2generator={"model_endpoint": "http://upstream.test:9000/v1"})
        with self.assertLogs("de2generator", level="INFO") as captured:
            _, session, _, endpoints = await self._run(
                [[content(ANSWER)]], body=body, authorization=secret)
        self.assertEqual(endpoints[0], "http://upstream.test:9000")
        llm_in = [r.getMessage() for r in captured.records if r.funcName == "log_llm_input"]
        levels = {r.levelname for r in captured.records if r.funcName == "log_llm_input"}
        self.assertEqual(levels, {"WARNING"}, "the server shows no INFO records")
        self.assertIn("LLM-IN attempt 1 (restart 0, initial): 1 messages, "
                      "enable_thinking=True, max_tokens=8192", llm_in[0])
        self.assertIn("[0] user (24 chars): Write a short log entry.", llm_in[1])
        recorded = "\n".join(llm_in) + json.dumps(_ui_find(session.request_id)["llm_inputs"])
        for hidden in ("sk-test", "Bearer", "upstream.test", "authorization", "Authorization"):
            self.assertNotIn(hidden, recorded)

    async def test_extension_block_never_reaches_the_backend(self) -> None:
        body = request_body(de2generator={"model_endpoint": "http://other:9000/v1",
                                          "agent_name": "AgentAssistant"})
        _, _, requests, endpoints = await self._run([[content(ANSWER)]], body=body)
        self.assertNotIn("de2generator", requests[0])
        self.assertEqual(endpoints[0], "http://other:9000")

    # ── degeneration: rollback, continuation, give up ───────────────────────

    async def test_repeated_low_entropy_checkpoints_abort_the_stream(self) -> None:
        response, session, requests, _ = await self._run(
            [degenerate_stream(), [content(ANSWER), finish(500)]])

        self.assertEqual(len(requests), 2, "a second attempt was made")
        self.assertEqual(session.recovery_attempts, 1)
        self.assertEqual(session.rejected_checkpoints_count, 1)
        self.assertEqual(response["de2generator"]["recovery_attempts"], 1)

        continuation = requests[1]["messages"][-1]["content"]
        self.assertIn("Continue from the following text", continuation)
        self.assertIn(HEALTHY, continuation, "accepted text is fed back")
        self.assertIn(HEALTHY, self._content_of(response))
        self.assertIn(ANSWER, self._content_of(response))

    async def test_rollback_keeps_text_committed_before_the_strikes(self) -> None:
        """Strikes 1 and 2 still commit checkpoints, so the rollback point is the
        last thing that was accepted — the third strike only stops the stream."""
        _, session, requests, _ = await self._run(
            [degenerate_stream(), [content(ANSWER), finish(900)]])
        committed = session.checkpoints
        self.assertGreaterEqual(len(committed), 2)
        self.assertTrue(requests[1]["messages"][-1]["content"].startswith(
            "Continue from the following text"))
        self.assertTrue(committed[-1].generated_text.startswith(HEALTHY))

    async def test_semantic_three_strike_rolls_back_where_the_verifier_says(self) -> None:
        """Verifier three-strike pins the rollback; only a restart clears the flag."""
        self.detector_class = RollbackOnSecondCheckpoint
        RollbackOnSecondCheckpoint.fired = False
        response, session, requests, _ = await self._run(
            [paragraph_events(ANSWER)], max_attempts=1, max_restarts=1)

        # Attempt 1 rejects, attempt 2 rejects again (the flagged verifier is
        # deliberately kept for the retry), so a full restart clears it
        self.assertEqual(len(requests), 3)
        self.assertIn("Continue from the following text",
                      requests[1]["messages"][-1]["content"])
        self.assertNotIn("Continue from the following text",
                         requests[2]["messages"][-1]["content"])
        self.assertEqual(len(self.created_detectors), 2, "one verifier per restart")
        self.assertTrue(self.created_detectors[0].rollback_triggered)
        self.assertFalse(self.created_detectors[-1].rollback_triggered,
                         "a restart starts a clean three-strike count")
        self.assertEqual(session.recovery_attempts, 0, "restarts clear the counter")
        self.assertIn(ANSWER, self._content_of(response))

    async def test_all_attempts_exhausted_returns_best_output(self) -> None:
        response, session, requests, _ = await self._run(
            [[finish(0)]], max_attempts=1, max_restarts=0)
        self.assertEqual(len(requests), 2)
        self.assertEqual(session.recovery_attempts, 2)
        self.assertEqual(self._content_of(response), "")

    async def test_full_restart_restarts_from_the_original_request(self) -> None:
        response, session, requests, _ = await self._run(
            [degenerate_stream(), degenerate_stream(), [content(ANSWER), finish(900)]],
            max_attempts=0, max_restarts=2)
        # one attempt per restart, three restarts
        self.assertEqual(len(requests), 3)
        last_message = requests[2]["messages"][-1]["content"]
        self.assertNotIn("Continue from the following text", last_message,
                         "a restart must not continue discarded output")
        self.assertIn(ANSWER, self._content_of(response))
        self.assertEqual(session.recovery_attempts, 0, "restarts clear the attempt counter")

    # ── thinking failures ───────────────────────────────────────────────────

    async def test_thinking_without_an_answer_retries_without_thinking(self) -> None:
        response, session, requests, _ = await self._run(
            [[reasoning(THOUGHT, tokens=200, reasoning_tokens=200)],
             [content(ANSWER), finish(300, 200)]])

        self.assertEqual(len(requests), 2)
        self.assertEqual(session.recovery_attempts, 1)
        self.assertTrue(session.should_log_interaction, "overthinking is audited")

        retry = requests[1]
        self.assertIs(retry["chat_template_kwargs"]["enable_thinking"], False)
        self.assertNotIn("thinking_budget", retry["chat_template_kwargs"])
        joined = " ".join(m.get("content", "") for m in retry["messages"])
        self.assertIn("[PREVIOUS INTERRUPTED REASONING]", joined)
        self.assertIn("/no_think", joined)
        self.assertEqual(self._content_of(response), ANSWER)
        self.assertEqual(response["de2generator"]["truncation_status"],
                         "thinking_budget_exhausted_but_recovered")

    async def test_nothink_retry_is_given_more_room(self) -> None:
        _, _, requests, _ = await self._run(
            [[reasoning(THOUGHT, tokens=200, reasoning_tokens=200)],
             [content(ANSWER), finish(300, 200)]],
            body=request_body(max_tokens=8192))
        self.assertEqual(requests[1]["max_tokens"], 12192)
        self.assertEqual(requests[1]["max_completion_tokens"], 12192)

    async def test_budget_exhaustion_aborts_the_stream_early(self) -> None:
        """A budgeted request stops streaming once the budget is mathematically gone."""
        body = request_body(chat_template_kwargs={"enable_thinking": True,
                                                 "thinking_budget": 50})
        chatty = [reasoning(THOUGHT + " " * 200, tokens=400 * (i + 1),
                           reasoning_tokens=400 * (i + 1)) for i in range(4)]
        _, _, requests, _ = await self._run([chatty, [content(ANSWER), finish(900, 20)]],
                                           body=body)
        self.assertEqual(len(requests), 2)
        self.assertIs(requests[1]["chat_template_kwargs"]["enable_thinking"], False)

    async def test_repeated_thinking_block_is_cut_and_answered_without_thinking(self) -> None:
        looping = [reasoning(LOOP_BLOCK + "\n\n", tokens=100 * (i + 1),
                            reasoning_tokens=100 * (i + 1)) for i in range(5)]
        response, session, requests, _ = await self._run(
            [looping, [content(ANSWER), finish(900, 200)]])

        self.assertEqual(len(requests), 2)
        self.assertEqual(session.recovery_attempts, 1)
        self.assertTrue(session.should_log_interaction)
        self.assertLess(len(session.thinking_text), len(LOOP_BLOCK) * 5,
                        "the looped part is dropped, the useful prefix is kept")
        self.assertIs(requests[1]["chat_template_kwargs"]["enable_thinking"], False)
        self.assertEqual(response["de2generator"]["truncation_status"],
                         "thinking_budget_exhausted_but_recovered")

    async def test_unrequested_thinking_keeps_the_answer(self) -> None:
        """enable_thinking=False yet the model thinks anyway: an answer is an answer."""
        body = request_body(chat_template_kwargs={"enable_thinking": False})
        response, session, requests, _ = await self._run(
            [[reasoning(THOUGHT, tokens=10, reasoning_tokens=10),
              content(ANSWER), finish(50, 10)]], body=body)
        self.assertEqual(len(requests), 1)
        self.assertEqual(session.recovery_attempts, 0)
        self.assertEqual(self._content_of(response), ANSWER)

    # ── tool calls and finish reasons ───────────────────────────────────────

    @staticmethod
    def _weather_call(index: int, call_id: str, city: str) -> list[tuple]:
        """One call whose arguments arrive in three deltas."""
        half = len(city) // 2
        return [
            tool_fragment(index, call_id, "WeatherForecast", ""),
            tool_fragment(index, arguments='{"city": "' + city[:half]),
            tool_fragment(index, arguments=city[half:] + '"}'),
        ]

    @staticmethod
    def _call_args(response: dict) -> list[str]:
        calls = response["choices"][0]["message"]["tool_calls"]
        return [json.loads(call["function"]["arguments"])["city"] for call in calls]

    async def test_split_tool_calls_are_assembled_after_reasoning(self) -> None:
        """Reasoning, then two calls: the answer is the calls, so nothing is retried."""
        events = [reasoning(THOUGHT, tokens=10, reasoning_tokens=10)]
        events += self._weather_call(0, "call_a", "Paris")
        events += self._weather_call(1, "call_b", "Rome")
        events.append(finish(60, 10, reason="tool_calls"))
        response, session, requests, _ = await self._run([events])

        self.assertEqual(len(requests), 1, "a tool-call answer must not be retried")
        self.assertEqual(session.recovery_attempts, 0)
        choice = response["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        calls = choice["message"]["tool_calls"]
        self.assertEqual([c["id"] for c in calls], ["call_a", "call_b"])
        self.assertEqual({c["type"] for c in calls}, {"function"})
        self.assertEqual({c["function"]["name"] for c in calls}, {"WeatherForecast"})
        self.assertEqual(self._call_args(response), ["Paris", "Rome"])
        self.assertEqual(response["de2generator"]["truncation_status"], "no_truncation")

    async def test_tool_calls_only_response_is_not_empty_or_exhausted(self) -> None:
        events = self._weather_call(0, "call_a", "Paris") + [finish(20, reason="tool_calls")]
        response, _, requests, _ = await self._run([events])
        self.assertEqual(len(requests), 1)
        self.assertEqual(self._call_args(response), ["Paris"])

    async def test_reasoning_before_a_tool_call_is_not_flagged_as_exhausted(self) -> None:
        """No budget: any reasoning with empty text counts as exhausted — unless a call came."""
        events = [reasoning(THOUGHT * 4, tokens=50, reasoning_tokens=50)]
        events += self._weather_call(0, "call_a", "Paris")
        events.append(finish(60, 50, reason="tool_calls"))
        response, _, requests, _ = await self._run([events])
        self.assertEqual(len(requests), 1)
        self.assertEqual(response["de2generator"]["truncation_status"], "no_truncation")
        self.assertNotIn("TRUNCATED", response["choices"][0]["message"]["reasoning_content"])
        self.assertEqual(self._call_args(response), ["Paris"])

    async def test_text_and_tool_calls_travel_together(self) -> None:
        events = [content(HEALTHY)] + self._weather_call(0, "call_a", "Paris")
        events.append(finish(30, reason="tool_calls"))
        response, _, _, _ = await self._run([events])
        message = response["choices"][0]["message"]
        self.assertEqual(message["content"], HEALTHY)
        self.assertEqual(self._call_args(response), ["Paris"])

    async def test_tool_calls_of_a_rolled_back_attempt_are_not_duplicated(self) -> None:
        """Rollback discards the whole attempt; the retry's calls are the only ones."""
        first = ([content(HEALTHY)] + self._weather_call(0, "call_old", "Paris")
                 + degenerate_stream()[1:])
        retry = [content(ANSWER)] + self._weather_call(0, "call_new", "Paris")
        retry.append(finish(90, reason="tool_calls"))
        response, session, requests, _ = await self._run([first, retry])

        self.assertEqual(len(requests), 2)
        self.assertEqual(session.recovery_attempts, 1)
        calls = response["choices"][0]["message"]["tool_calls"]
        self.assertEqual([c["id"] for c in calls], ["call_new"])
        self.assertEqual(self._call_args(response), ["Paris"], "arguments are whole")
        self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")

    async def test_tool_call_without_index_or_id_is_still_assembled(self) -> None:
        bare = [("", "", 5, 0, {}, 25, None, [frag], None) for frag in (
            {"id": "call_a", "function": {"name": "WeatherForecast", "arguments": '{"city":'}},
            {"function": {"arguments": ' "Paris"}'}},
            {"id": "call_b", "function": {"name": "WeatherForecast", "arguments": '{"city": "Rome"}'}},
        )]
        response, _, _, _ = await self._run([bare + [finish(20, reason="tool_calls")]])
        self.assertEqual(self._call_args(response), ["Paris", "Rome"])

    async def test_finish_reason_is_the_backends(self) -> None:
        response, _, _, _ = await self._run([[content(ANSWER)]])
        self.assertEqual(response["choices"][0]["finish_reason"], "stop")

        response, _, _, _ = await self._run(
            [[content(ANSWER), finish(40, reason="length")]])
        self.assertEqual(response["choices"][0]["finish_reason"], "length")
        self.assertEqual(self._content_of(response), ANSWER)

    async def test_finish_reason_falls_back_to_stop_when_the_backend_sent_none(self) -> None:
        response, _, _, _ = await self._run([[content(ANSWER)]], default_finish=None)
        self.assertEqual(response["choices"][0]["finish_reason"], "stop")

    async def test_tool_calls_with_backend_stop_are_reported_as_tool_calls(self) -> None:
        events = self._weather_call(0, "call_a", "Paris") + [finish(20, reason="stop")]
        response, _, _, _ = await self._run([events])
        self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")

    async def test_cut_off_tool_calls_keep_the_length_reason(self) -> None:
        events = self._weather_call(0, "call_a", "Paris")[:2] + [finish(20, reason="length")]
        response, _, _, _ = await self._run([events])
        self.assertEqual(response["choices"][0]["finish_reason"], "length")

    async def test_recovered_generation_reports_the_final_attempts_reason(self) -> None:
        response, session, _, _ = await self._run(
            [degenerate_stream(), [content(ANSWER), finish(500, reason="stop")]])
        self.assertEqual(session.recovery_attempts, 1)
        self.assertEqual(response["choices"][0]["finish_reason"], "stop")

    async def test_giving_up_reports_length(self) -> None:
        """Recovery exhausted: the output was cut short by de2generator, not finished."""
        response, session, _, _ = await self._run(
            [[finish(0, reason="stop")]], max_attempts=1, max_restarts=0)
        self.assertEqual(session.recovery_attempts, 2)
        self.assertEqual(response["choices"][0]["finish_reason"], "length")

    # ── client behaviour and dashboards ─────────────────────────────────────

    async def test_client_disconnect_abandons_the_stream(self) -> None:
        response, session, requests, _ = await self._run(
            [[content("Enough for a valid answer."), content(" Never delivered.")]],
            request=DisconnectAfter(1))
        self.assertEqual(session.recovery_attempts, 0)
        self.assertNotIn("Never delivered", self._content_of(response))

    async def test_dashboard_receives_checkpoints(self) -> None:
        response, _, _, _ = await self._run([[content(ANSWER)]])
        request_id = response["de2generator"]["request_id"]
        interaction = _ui_find(request_id)
        self.assertIsNotNone(interaction)
        self.assertEqual(interaction["model"], "test-model")
        self.assertTrue(interaction["checkpoints"], "the UI saw checkpoints")
        self.assertTrue(any(cp["kind"] == "ok" for cp in interaction["checkpoints"]))

    async def test_completion_card_carries_the_whole_answer(self) -> None:
        """The card text stays the excerpt it was; the answer the client gets goes along in
        full, also when the last attempt only continued an earlier one."""
        self._start(patch.object(supervisor_module, "REJECT_EXCERPT_CHARS", 60))
        first, second, _ = [block + "\n\n" for block in ANSWER.split("\n\n")]
        ending = "In spring the log went to the harbour office, where a clerk copied it by hand."
        scenarios = {
            "one attempt": (FakeSemantic, [paragraph_events(ANSWER)], ANSWER, ANSWER),
            "continued after a rollback": (
                RollbackOnSecondCheckpoint, [[content(first), content(second)], [content(ending)]],
                ending, first + ending),
        }
        for name, (detector, attempts, last_attempt, answer) in scenarios.items():
            with self.subTest(name):
                self.detector_class = detector
                RollbackOnSecondCheckpoint.fired = False
                response, session, requests, _ = await self._run(attempts)
                self.assertEqual(len(requests), len(attempts))
                self.assertEqual(self._content_of(response), answer)
                *others, card = _ui_find(session.request_id)["checkpoints"]
                self.assertTrue(card["label"].startswith("generation complete"), card["label"])
                self.assertEqual((card["kind"], card["text"]), ("ok", last_attempt[:60]))
                self.assertEqual(card["full_text"], answer)
                self.assertFalse(any("full_text" in other for other in others))
                self.assertTrue(all(len(other["text"]) <= 60 for other in others if other["kind"] == "reject"))

    async def test_renamed_checkpoint_carries_the_whole_answer(self) -> None:
        """The last checkpoint reaches the end of the answer: its card is renamed. It holds
        only the last block, so the whole answer is added."""
        blocks = [block + "\n\n" for block in ANSWER.split("\n\n")]
        response, session, _, _ = await self._run([[content(block) for block in blocks]])
        cards = _ui_find(session.request_id)["checkpoints"]
        self.assertEqual([card["text"] for card in cards], blocks, "no second card for the end")
        self.assertTrue(cards[-1]["label"].startswith("generation complete"))
        self.assertEqual(cards[-1]["full_text"], self._content_of(response))
        self.assertFalse(any("full_text" in card for card in cards[:-1]))

    async def test_hidden_content_keeps_the_answer_out_of_the_dashboard(self) -> None:
        """UI_SHOW_CONTENT off: neither completion card gets the text; the client does."""
        self._start(patch("ui.events.UI_SHOW_CONTENT", False),
                    patch.object(supervisor_module, "REJECT_EXCERPT_CHARS", 60))
        for name, end in (("own card", ""), ("renamed checkpoint", "\n\n")):
            with self.subTest(name):
                response, session, _, _ = await self._run(
                    [[content(block + "\n\n") for block in ANSWER.split("\n\n")[:-1]]
                     + [content(ANSWER.split("\n\n")[-1] + end)]])
                self.assertEqual(self._content_of(response), ANSWER + end)
                cards = _ui_find(session.request_id)["checkpoints"]
                self.assertTrue(cards[-1]["label"].startswith("generation complete"))
                self.assertEqual({card["text"] for card in cards}, {"[...] OMITTED [...]"})
                self.assertFalse(any("full_text" in card for card in cards))


if __name__ == "__main__":
    unittest.main()
