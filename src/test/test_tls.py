"""utils.tls: one SSL context per process, reused by the stream client (no network)."""

import asyncio
import ssl
import sys
from pathlib import Path

import httpx

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import streaming.vllm_client as vllm_client  # noqa: E402
from utils.tls import shared_ssl_context  # noqa: E402


def test_context_is_built_once():
    first = shared_ssl_context()
    assert isinstance(first, ssl.SSLContext)
    assert shared_ssl_context() is first
    assert first.verify_mode == ssl.CERT_REQUIRED and first.check_hostname


def test_stream_client_passes_the_shared_context(monkeypatch):
    seen: list = []
    real_client = httpx.AsyncClient

    def client(**options):
        seen.append(options.get("verify"))
        return real_client(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, text="data: [DONE]\n\n", headers={"content-type": "text/event-stream"})), **options)

    monkeypatch.setattr(vllm_client.httpx, "AsyncClient", client)

    async def drain() -> None:
        stream = vllm_client.stream_from_vllm({"model": "m", "messages": []}, "tls-test",
                                              "http://127.0.0.1:9")
        async for _ in stream:
            pass

    asyncio.run(drain())
    assert seen and seen[0] is shared_ssl_context()
