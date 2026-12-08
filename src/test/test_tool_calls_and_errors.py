"""Tool calls, backend 4xx relay and finish reasons — client level and end to end.

The end-to-end tests drive the real ASGI app against the scripted mock backend,
in-process: the proxy's outgoing ``httpx.AsyncClient`` is routed to the mock's
ASGI app, so no ports are opened and nothing leaves the machine.

Run: python -m unittest src.test.test_tool_calls_and_errors   (or pytest)
"""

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
TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

import de2generator                                                        # noqa: E402
import mock_llm_backend                                                    # noqa: E402
import orchestration.supervisor as supervisor_module                      # noqa: E402
from streaming import BackendHTTPError, ToolCallAccumulator, vllm_client   # noqa: E402

TOOLS = [{"type": "function", "function": {
    "name": "WeatherForecast", "description": "Get the weather forecast for a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                   "required": ["city"]}}}]


def _fake_httpx(handler=None, app=None):
    """A stand-in ``httpx`` module for vllm_client whose clients never use the network."""
    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler) if handler else httpx.ASGITransport(app=app)
    return SimpleNamespace(
        AsyncClient=lambda **kwargs: original(transport=transport, **kwargs),
        Timeout=httpx.Timeout,
    )


def _sse(*events: dict) -> str:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


async def _collect(request_data: dict, handler) -> list:
    with patch.object(vllm_client, "httpx", _fake_httpx(handler)):
        return [event async for event in vllm_client.stream_from_vllm(
            request_data, "test-session", "http://model")]


class ToolCallAccumulatorTests(unittest.TestCase):
    def test_arguments_are_concatenated_per_index(self) -> None:
        acc = ToolCallAccumulator()
        acc.add([{"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"x"'}}])
        acc.add([{"index": 1, "id": "b", "function": {"name": "g", "arguments": "{}"}}])
        acc.add([{"index": 0, "function": {"arguments": ": 1}"}}])
        calls = acc.build()
        self.assertEqual([c["id"] for c in calls], ["a", "b"])
        self.assertEqual(calls[0]["function"], {"name": "f", "arguments": '{"x": 1}'})

    def test_missing_id_is_generated_and_empty_accumulator_is_falsy(self) -> None:
        acc = ToolCallAccumulator()
        self.assertFalse(acc)
        acc.add([{"index": 0, "function": {"name": "f", "arguments": "{}"}}])
        self.assertTrue(acc)
        self.assertTrue(acc.build()[0]["id"].startswith("call_"))


class StreamingClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_call_deltas_and_finish_reason_are_yielded(self) -> None:
        fragment = {"index": 0, "id": "call_a", "type": "function",
                    "function": {"name": "WeatherForecast", "arguments": '{"city":'}}
        body = _sse(
            {"choices": [{"delta": {"tool_calls": [fragment]}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        )
        events = await _collect({}, lambda request: httpx.Response(200, text=body))
        self.assertEqual(events[0][7], [fragment])
        self.assertIsNone(events[0][8])
        self.assertEqual(events[1][7], [])
        self.assertEqual(events[1][8], "tool_calls")

    async def test_tools_and_tool_choice_reach_the_backend(self) -> None:
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, text="data: [DONE]\n\n")

        await _collect({"tools": TOOLS, "tool_choice": "auto"}, handler)
        self.assertEqual(seen["tools"], TOOLS)
        self.assertEqual(seen["tool_choice"], "auto")

    async def test_4xx_raises_with_status_and_the_streamed_body(self) -> None:
        error = {"error": {"message": "reasoning_effort \"medium\" is not supported"}}
        handler = lambda request: httpx.Response(400, json=error)           # noqa: E731
        with self.assertRaises(BackendHTTPError) as raised:
            await _collect({}, handler)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(json.loads(raised.exception.body), error)
        self.assertIn("not supported", str(raised.exception))


class _InertSemantic:
    rollback_triggered = False
    rollback_local_idx = None

    def __init__(self, request_id: str) -> None:
        pass

    def submit(self, *args) -> None:
        pass

    def shutdown(self) -> None:
        pass


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    """Client → proxy → scripted backend, all through ASGI."""

    def setUp(self) -> None:
        self._patches = [
            patch.object(vllm_client, "httpx", _fake_httpx(app=mock_llm_backend.app)),
            patch.object(supervisor_module, "SemanticProgressDetector", _InertSemantic),
        ]
        for patcher in self._patches:
            patcher.start()
        mock_llm_backend._recorded.clear()

    def tearDown(self) -> None:
        for patcher in self._patches:
            patcher.stop()

    async def _post(self, model: str, **fields) -> httpx.Response:
        body = {"model": model,
                "messages": [{"role": "user", "content": "What is the weather in Paris?"}],
                "max_tokens": 2000,
                "de2generator": {"model_endpoint": "http://mock/v1/chat/completions"}}
        body.update(fields)
        transport = httpx.ASGITransport(app=de2generator.create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     timeout=30.0) as client:
            return await client.post("/v1/chat/completions", json=body)

    # ── bug 1: tool calls ──────────────────────────────────────────────────────

    async def test_tool_calls_reach_the_client(self) -> None:
        response = await self._post("mock/toolcall", tools=TOOLS, tool_choice="auto",
                                    reasoning_effort="low")
        self.assertEqual(response.status_code, 200)
        choice = response.json()["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        calls = choice["message"]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls],
                         ["WeatherForecast", "WeatherForecast"])
        self.assertEqual([json.loads(c["function"]["arguments"]) for c in calls],
                         [{"city": "Paris"}, {"city": "Rome"}])
        self.assertEqual(response.json()["de2generator"]["recovery_attempts"], 0)
        forwarded = mock_llm_backend._recorded[-1]["payload"]
        self.assertEqual(forwarded["tools"], TOOLS)
        self.assertEqual(forwarded["tool_choice"], "auto")
        self.assertEqual(len(mock_llm_backend._recorded), 1, "no retry for a tool call")

    async def test_tool_call_without_reasoning_or_text(self) -> None:
        response = await self._post("mock/toolonly", tools=TOOLS)
        choice = response.json()["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(len(choice["message"]["tool_calls"]), 1)

    async def test_plain_answers_have_no_tool_calls_key(self) -> None:
        response = await self._post("mock/healthy")
        message = response.json()["choices"][0]["message"]
        self.assertNotIn("tool_calls", message)
        self.assertIn("lighthouse keeper", message["content"])
        self.assertEqual(response.json()["choices"][0]["finish_reason"], "stop")

    # ── bug 2: backend 4xx ───────────────────────────────────────────────────

    async def test_backend_400_is_relayed_with_its_body(self) -> None:
        response = await self._post("mock/badrequest", reasoning_effort="medium")
        self.assertEqual(response.status_code, 400)
        message = response.json()["error"]["message"]
        self.assertIn('reasoning_effort "medium" is not supported by the chat template',
                      message)
        self.assertIn("supported levels: low, high, xhigh", message)
        forwarded = mock_llm_backend._recorded[-1]["payload"]
        self.assertEqual(forwarded["reasoning_effort"], "medium", "never rewritten")
        self.assertEqual(len(mock_llm_backend._recorded), 1, "a 4xx is not retried")

    async def test_other_4xx_statuses_pass_through(self) -> None:
        response = await self._post("mock/ratelimit")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["error"]["message"], "slow down")

    async def test_backend_5xx_stays_a_500(self) -> None:
        response = await self._post("mock/error500")
        self.assertEqual(response.status_code, 500)
        self.assertIn("backend exploded", response.json()["error"]["message"])

    async def test_connection_errors_stay_502(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with patch.object(vllm_client, "httpx", _fake_httpx(refuse)):
            response = await self._post("mock/healthy")
        self.assertEqual(response.status_code, 502)

    async def test_non_json_4xx_body_is_wrapped(self) -> None:
        handler = lambda request: httpx.Response(422, text="plain failure")  # noqa: E731
        with patch.object(vllm_client, "httpx", _fake_httpx(handler)):
            response = await self._post("mock/healthy")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["message"], "plain failure")

    # ── bug 3: finish reason ─────────────────────────────────────────────────

    async def test_length_finish_reason_is_passed_through(self) -> None:
        response = await self._post("mock/truncated")
        self.assertEqual(response.status_code, 200)
        choice = response.json()["choices"][0]
        self.assertEqual(choice["finish_reason"], "length")
        self.assertIn("lighthouse keeper", choice["message"]["content"])


if __name__ == "__main__":
    unittest.main()
