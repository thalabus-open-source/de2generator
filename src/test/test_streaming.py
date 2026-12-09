"""Tests for normalizing model streaming response formats."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from streaming import vllm_client


class StreamingReasoningTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_prompt_tokens_are_extracted_when_reported(self) -> None:
        usage = {
            "prompt_tokens": 20,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 8},
        }
        event = {"choices": [], "usage": usage}
        sse_body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n"

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=sse_body)

        original_async_client = httpx.AsyncClient
        fake_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: original_async_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            Timeout=httpx.Timeout,
        )
        with patch.object(vllm_client, "httpx", fake_httpx):
            chunks = [
                chunk
                async for chunk in vllm_client.stream_from_vllm(
                    {"chat_template_kwargs": {}}, "test-session", "http://model"
                )
            ]

        self.assertEqual(chunks[-1][6], 8)

    async def test_cached_prompt_tokens_remain_unknown_when_not_reported(self) -> None:
        event = {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5}}
        sse_body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n"

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=sse_body)

        original_async_client = httpx.AsyncClient
        fake_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: original_async_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            Timeout=httpx.Timeout,
        )
        with patch.object(vllm_client, "httpx", fake_httpx):
            chunks = [
                chunk
                async for chunk in vllm_client.stream_from_vllm(
                    {"chat_template_kwargs": {}}, "test-session", "http://model"
                )
            ]

        self.assertIsNone(chunks[-1][6])

    async def test_native_reasoning_field_variants_are_extracted(self) -> None:
        responses = {
            "reasoning": "Qwen 3.5 reasoning",
            "reasoning_content": "Qwen 3.8 reasoning",
        }

        for field, expected in responses.items():
            with self.subTest(field=field):
                event = {
                    "choices": [
                        {
                            "delta": {field: expected},
                            "finish_reason": None,
                        }
                    ]
                }
                sse_body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n"

                async def handler(request: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, text=sse_body)

                original_async_client = httpx.AsyncClient
                fake_httpx = SimpleNamespace(
                    AsyncClient=lambda **kwargs: original_async_client(
                        transport=httpx.MockTransport(handler), **kwargs
                    ),
                    Timeout=httpx.Timeout,
                )
                with patch.object(vllm_client, "httpx", fake_httpx):
                    chunks = [
                        chunk
                        async for chunk in vllm_client.stream_from_vllm(
                                {"chat_template_kwargs": {}}, "test-session", "http://model"
                        )
                    ]

                self.assertEqual(chunks[0][1], expected)
                self.assertEqual(chunks[0][0], "")

    async def test_inline_think_tags_remain_supported(self) -> None:
        event = {
            "choices": [
                {
                    "delta": {"content": "<think>legacy reasoning</think>answer"},
                    "finish_reason": None,
                }
            ]
        }
        sse_body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n"

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=sse_body)

        original_async_client = httpx.AsyncClient
        fake_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: original_async_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            Timeout=httpx.Timeout,
        )
        with patch.object(vllm_client, "httpx", fake_httpx):
            chunks = [
                chunk
                async for chunk in vllm_client.stream_from_vllm(
                    {"chat_template_kwargs": {}}, "test-session", "http://model"
                )
            ]

        self.assertEqual(chunks[0][1], "legacy reasoning")
        self.assertEqual(chunks[0][0], "answer")


class StartInThinkTests(unittest.IsolatedAsyncioTestCase):
    """start_in_think: an InstantRAG continuation whose prompt ends inside <think>.

    Some backends stream the continued reasoning and the closing </think> as content,
    without an opening tag (feasibility run 2026-12-07)."""

    async def _stream(self, deltas: list[dict], **options) -> tuple[str, str]:
        events = [{"choices": [{"delta": d, "finish_reason": None}]} for d in deltas]
        sse_body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=sse_body)

        original_async_client = httpx.AsyncClient
        fake_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: original_async_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            Timeout=httpx.Timeout,
        )
        with patch.object(vllm_client, "httpx", fake_httpx):
            chunks = [chunk async for chunk in vllm_client.stream_from_vllm(
                {"chat_template_kwargs": {}}, "test-session", "http://model", **options)]
        return "".join(c[0] for c in chunks), "".join(c[1] for c in chunks)

    async def test_continued_reasoning_in_content_goes_to_reasoning(self) -> None:
        content, reasoning = await self._stream(
            [{"content": " 4, 5, 6, 7, 8, 9, 10. The user says one line.\n</think>\n\n"},
             {"content": "1, 2, 3, 4, 5, 6, 7, 8, 9, 10"}], start_in_think=True)
        self.assertEqual(reasoning, " 4, 5, 6, 7, 8, 9, 10. The user says one line.\n")
        self.assertEqual(content, "\n\n1, 2, 3, 4, 5, 6, 7, 8, 9, 10")

    async def test_leading_closing_tag_only_switches_to_content(self) -> None:
        content, reasoning = await self._stream(
            [{"content": "</think> Bob the Cat lives at 14 Willow Lane."}], start_in_think=True)
        self.assertEqual((content, reasoning), (" Bob the Cat lives at 14 Willow Lane.", ""))

    async def test_closing_tag_split_across_events(self) -> None:
        content, reasoning = await self._stream(
            [{"content": "The passage says so.\n</th"}, {"content": "ink>"}, {"content": "Answer."}],
            start_in_think=True)
        self.assertEqual((content, reasoning), ("Answer.", "The passage says so.\n"))

    async def test_unfinished_tag_prefix_at_the_end_stays_reasoning(self) -> None:
        content, reasoning = await self._stream([{"content": "Still thinking </th"}], start_in_think=True)
        self.assertEqual((content, reasoning), ("", "Still thinking </th"))

    async def test_a_backend_that_separates_reasoning_is_trusted(self) -> None:
        content, reasoning = await self._stream(
            [{"reasoning_content": "The passage names it."}, {"content": "Bob lives at 14 Willow Lane."}],
            start_in_think=True)
        self.assertEqual((content, reasoning), ("Bob lives at 14 Willow Lane.", "The passage names it."))

    async def test_without_the_flag_a_lone_closing_tag_stays_content(self) -> None:
        content, reasoning = await self._stream([{"content": "</think> Bob lives here."}])
        self.assertEqual((content, reasoning), ("</think> Bob lives here.", ""))


# Content deltas of a real block 1 (inkling-2-mini, 2026-12-07): the literal tags arrive in
# pieces, "<" "think" ">" and "<" "/" "think" ">", so a per-delta check never saw them.
SPLIT_THINK_DELTAS = [
    '<', 'think', '>', '\n', 'I', ' must', ' obtain', ' <', 'R', 'AG', ' domain', '=', '"', 'fiction', '"',
    ' book', '_', 'series', '_', 'id', '=', '"', 'S', '-', 'bob', '_', 'the', '_', 'cat', '"', ' query', '=',
    '"', 'where', ' does', ' Bob', ' the', ' cat', ' live', '"', '/', '>', ' so', ' that', ' I', ' can',
    ' answer', ' from', ' the', ' books', '.', '\n', '<', '/', 'think', '>', '\n', 'One', ' moment', ',',
    ' please', '.', ' ', 'Retriev', 'ing', ' the', ' required', ' information', '.',
]


class InlineThinkSplitTests(unittest.IsolatedAsyncioTestCase):
    """Inline <think>…</think> whose tags are split across SSE events."""

    _stream = StartInThinkTests._stream

    async def test_real_split_tags_are_recognised(self) -> None:
        content, reasoning = await self._stream([{"content": d} for d in SPLIT_THINK_DELTAS])
        call = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob the cat live"/>'
        self.assertEqual(reasoning, f"\nI must obtain {call} so that I can answer from the books.\n")
        self.assertEqual(content, "\nOne moment, please. Retrieving the required information.")

    async def test_a_held_angle_bracket_is_released_unchanged(self) -> None:
        content, reasoning = await self._stream([{"content": "I must obtain <"}, {"content": "RAG/> now <"}])
        self.assertEqual((content, reasoning), ("I must obtain <RAG/> now <", ""))

    def test_split_think_keeps_text_outside_and_inside(self) -> None:
        split = vllm_client._split_think
        self.assertEqual(split("a<think>b</think>c<think>d", False), ("ac", "bd", True, ""))
        self.assertEqual(split("text <thi", False), ("text ", "", False, "<thi"))
        self.assertEqual(split("still </thin", True), ("", "still ", True, "</thin"))
        self.assertEqual(split("x < y", False), ("x < y", "", False, ""))


class HeldTagFlushTests(unittest.IsolatedAsyncioTestCase):
    """A stream that ends right after the start of a possible tag (" <", e.g. cut by
    max_tokens): the held text is flushed as one more event of the same shape."""

    LENGTH_CUT = [{"content": "The keeper wrote"}, {"content": " <"}]

    @staticmethod
    def _sse(deltas: list[dict], finish_reason: str = "length") -> str:
        events = [{"choices": [{"delta": d, "finish_reason": None}]} for d in deltas]
        events.append({"choices": [{"delta": {}, "finish_reason": finish_reason}],
                       "usage": {"prompt_tokens": 20, "completion_tokens": 5}})
        return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"

    @staticmethod
    def _fake_httpx(body: str) -> SimpleNamespace:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=body)

        original_async_client = httpx.AsyncClient
        return SimpleNamespace(
            AsyncClient=lambda **kwargs: original_async_client(
                transport=httpx.MockTransport(handler), **kwargs),
            Timeout=httpx.Timeout,
        )

    async def test_every_event_has_the_same_shape(self) -> None:
        with patch.object(vllm_client, "httpx", self._fake_httpx(self._sse(self.LENGTH_CUT))):
            events = [event async for event in vllm_client.stream_from_vllm(
                {"chat_template_kwargs": {}}, "test-session", "http://model")]
        self.assertEqual({len(event) for event in events}, {9})
        self.assertEqual(events[-1][0], "<", "the held '<' comes back as content")
        self.assertEqual("".join(event[0] for event in events), "The keeper wrote <")

    async def test_the_supervisor_returns_the_text_through_the_real_stream_client(self) -> None:
        """End to end: app → supervisor → real stream client; before the fix the flushed
        event had 6 fields and the supervisor failed with a ValueError (HTTP 500)."""
        import de2generator
        import orchestration.supervisor as supervisor_module

        class InertSemantic:
            rollback_triggered = False
            rollback_local_idx = None

            def __init__(self, request_id: str) -> None:
                pass

            def submit(self, *args) -> None:
                pass

            def shutdown(self) -> None:
                pass

        body = {"model": "test-model", "max_tokens": 5,
                "messages": [{"role": "user", "content": "Write a log entry."}],
                "de2generator": {"model_endpoint": "http://mock/v1/chat/completions"}}
        with patch.object(vllm_client, "httpx", self._fake_httpx(self._sse(self.LENGTH_CUT))), \
                patch.object(supervisor_module, "SemanticProgressDetector", InertSemantic):
            transport = httpx.ASGITransport(app=de2generator.create_app())
            async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
                response = await client.post("/v1/chat/completions", json=body)
        self.assertEqual(response.status_code, 200, response.text[:300])
        choice = response.json()["choices"][0]
        self.assertEqual(choice["message"]["content"], "The keeper wrote <")
        self.assertEqual(choice["finish_reason"], "length")


if __name__ == "__main__":
    unittest.main()
