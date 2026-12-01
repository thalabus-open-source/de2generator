"""Tests des Chat-Clients (client/chat.py) ohne echte Anfragen.

Gateway und de²generator werden mit httpx.MockTransport ersetzt, der Tool-Dienst mit der
echten FastAPI-App über TestClient oder einem Fake.
"""

import io
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT))

import chat  # noqa: E402
from tools import service  # noqa: E402

KEY = "test-key-123"


def make_session(mode="tools", reasoning=False, **overrides):
    """Standard für die älteren Tests: kompakte Ausgabe ohne Reasoning-Anzeige."""
    flag = "--show-reasoning" if reasoning else "--no-show-reasoning"
    args = chat.parse_args(["--mode", mode, "--model", "test-model", flag])
    for key, value in overrides.items():
        setattr(args, key, value)
    out, err = io.StringIO(), io.StringIO()
    session = chat.ChatSession(args, {"LLM_API_KEY": KEY}, out=out, err=err)
    return session, out, err


def scripted_stream(*scripts):
    requests = []

    def stream(messages):
        requests.append(messages)
        reasoning, content = scripts[len(requests) - 1]
        yield reasoning, ""
        if content:
            yield "", content

    return stream, requests


def fake_tools(tool, payload):
    return service.compute(tool, payload)


# --- Befehle ----------------------------------------------------------------------------


def test_mode_reset_help_quit():
    session, out, _ = make_session("chat")
    session.history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
    assert session.command("/mode tools") and session.mode == "tools"
    assert session.command("/mode quatsch") and session.mode == "tools"
    assert session.command("/mode chat") and session.mode == "chat"
    assert session.command("/reset") and session.history == []
    assert session.command("/help")
    assert session.command("/foo")
    assert session.command("/quit") is False
    text = out.getvalue()
    assert "Aufruf: /mode chat|tools" in text and "/system load" in text and "Unbekannter Befehl" in text


def test_system_load_and_show(tmp_path):
    prompt = tmp_path / "prompt.xml"
    prompt.write_text("<system>Be a butler.</system>\n", encoding="utf-8")
    session, out, _ = make_session()
    session.command("/system show")
    assert "(kein System-Prompt)" in out.getvalue()
    session.command(f"/system load {prompt}")
    assert session.system_prompt == "<system>Be a butler.</system>"
    session.command("/system show")
    assert out.getvalue().rstrip().endswith("<system>Be a butler.</system>")
    session.command(f"/system load {tmp_path / 'fehlt.xml'}")
    assert "nicht lesbar" in out.getvalue()
    assert session.system_prompt == "<system>Be a butler.</system>"


# --- Modus tools ------------------------------------------------------------------------


def test_tools_mode_shows_calls_and_keeps_only_question_and_answer():
    session, out, err = make_session()
    session.system_prompt = "SYS"
    session.stream_fn, requests = scripted_stream(('so <MUL x1="3" x2="4"/>', ""), ("done", "Twelve, sir."))
    session.tool_fn = fake_tools
    session.ask("What is 3 times 4?")
    assert "→ [mul-1] MUL(3, 4) = 12" in out.getvalue()
    assert out.getvalue().rstrip().endswith("Twelve, sir.")
    assert "[tools] Anfrage 2/6" in err.getvalue()
    assert session.history == [
        {"role": "user", "content": "What is 3 times 4?"},
        {"role": "assistant", "content": "Twelve, sir."},
    ]
    assert requests[0] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "What is 3 times 4?"}]

    # Zweite Frage: Verlauf ohne Ergebnisse und Präfixe, IDs beginnen wieder bei 1
    session.stream_fn, requests = scripted_stream(('<MUL x1="2" x2="2"/>', ""), ("", "Four."))
    session.ask("And 2 times 2?")
    assert requests[0] == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "What is 3 times 4?"},
        {"role": "assistant", "content": "Twelve, sir."},
        {"role": "user", "content": "And 2 times 2?"},
    ]
    assert "→ [mul-1] MUL(2, 2) = 4" in out.getvalue()


def test_round_limit_not_in_history():
    session, _, err = make_session()
    session.stream_fn, _ = scripted_stream(*[(f'<ADD x1="{i}" x2="1"/>', "") for i in range(6)])
    session.tool_fn = fake_tools
    session.ask("loop")
    assert "round_limit" in err.getvalue()
    assert session.history == []


HOLD = "One moment, please. Retrieving the required information."


def test_correction_is_shown_and_answer_kept():
    session, out, _ = make_session()
    session.stream_fn, requests = scripted_stream(("x", HOLD), ('I must obtain <MUL x1="3" x2="4"/>', ""), ("", "12"))
    session.tool_fn = fake_tools
    session.ask("3 times 4?")
    assert "→ Korrekturhinweis gesendet (1/2)" in out.getvalue()
    assert session.history[-1] == {"role": "assistant", "content": "12"}
    assert session.last_result.corrections == 1


def test_no_call_not_in_history():
    session, out, err = make_session()
    session.stream_fn, _ = scripted_stream(("x", HOLD), ("y", HOLD), ("z", HOLD))
    session.tool_fn = fake_tools
    session.ask("Where is the key?")
    assert "no_call" in err.getvalue()
    assert HOLD not in out.getvalue()
    assert session.history == []
    assert session.last_result.status == "no_call"


def test_reasoning_options_and_command():
    assert chat.parse_args([]).show_reasoning is True
    assert chat.parse_args(["--no-show-reasoning"]).show_reasoning is False
    assert chat.parse_args(["--no-color"]).no_color is True
    session, out, _ = make_session(reasoning=True)
    assert session.show_reasoning and session.color is False  # StringIO ist kein Terminal
    session.command("/reasoning off")
    assert not session.show_reasoning
    session.command("/reasoning on")
    assert session.show_reasoning
    session.command("/reasoning vielleicht")
    session.command("/reasoning")
    text = out.getvalue()
    assert "Reasoning-Anzeige: aus" in text and "Aufruf: /reasoning on|off" in text
    assert text.rstrip().endswith("Reasoning-Anzeige: an")


def test_reasoning_view_shows_rounds_and_answer_once():
    session, out, err = make_session(reasoning=True)
    session.stream_fn, _ = scripted_stream(('so <MUL x1="3" x2="4"/>', ""), ("done", "Twelve, sir."))
    session.tool_fn = fake_tools
    session.ask("What is 3 times 4?")
    text = out.getvalue()
    assert "── Runde 1/6 ──" in text and "── Runde 2/6 ──" in text and "■ Stream angehalten" in text
    assert "→ [mul-1] MUL(3, 4) = 12" in text
    assert text.count("Twelve, sir.") == 1  # live gezeigt, nicht noch einmal am Ende
    assert "[tools] Anfrage" not in err.getvalue()
    assert session.history[-1] == {"role": "assistant", "content": "Twelve, sir."}


def test_reasoning_view_no_call_keeps_history_clean():
    session, _, err = make_session(reasoning=True)
    session.stream_fn, _ = scripted_stream(("x", HOLD), ("y", HOLD), ("z", HOLD))
    session.tool_fn = fake_tools
    session.ask("Where is the key?")
    assert "no_call" in err.getvalue() and session.history == []


def test_missing_model_is_reported():
    session, _, err = make_session()
    session.model = ""
    session.ask("hi")
    assert "LLM_MODEL fehlt" in err.getvalue()


# --- Transport zum Gateway --------------------------------------------------------------


def sse(*events):
    lines = [f"data: {json.dumps(e)}" for e in events] + ["data: [DONE]"]
    return ("\n\n".join(lines) + "\n\n").encode()


def delta(**fields):
    return {"choices": [{"delta": fields}]}


def test_gateway_stream_body_and_parsing():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        body = sse(delta(reasoning_content="think "), delta(content="Hi"))
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    session, _, _ = make_session()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        stream = session.gateway_stream_fn(client, "https://gateway.test/v1/chat/completions")
        chunks = list(stream([{"role": "user", "content": "q"}]))
    assert chunks == [("think ", ""), ("", "Hi")]
    body = seen["body"]
    assert body["stream"] is True and "stop" not in body
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["model"] == "test-model" and body["messages"] == [{"role": "user", "content": "q"}]
    assert seen["auth"] == f"Bearer {KEY}"


def test_gateway_stream_aborts_at_call():
    def handler(request):
        events = [delta(reasoning_content='a <MUL x1="3" '), delta(reasoning_content='x2="4"/> tail')]
        events += [delta(reasoning_content=" more")] * 20
        return httpx.Response(200, content=sse(*events))

    session, out, _ = make_session()
    session.tool_fn = fake_tools
    calls = {"n": 0}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        gateway = session.gateway_stream_fn(client, "https://gateway.test/v1/chat/completions")

        def stream(messages):
            calls["n"] += 1
            if calls["n"] == 1:
                return gateway(messages)
            return iter([("", "12")])

        answer = session.run_loop("q", stream, fake_tools)
    assert answer == "12"
    assert "→ [mul-1] MUL(3, 4) = 12" in out.getvalue()


def test_gateway_http_error_hides_key():
    def handler(request):
        return httpx.Response(401, json={"error": {"message": f"bad key {KEY} at https://gateway.test/x"}})

    session, _, _ = make_session()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        stream = session.gateway_stream_fn(client, "https://gateway.test/v1/chat/completions")
        with pytest.raises(chat.ChatError) as info:
            list(stream([]))
    message = str(info.value)
    assert "401" in message and KEY not in message and "gateway.test" not in message


def test_gateway_unreachable():
    def handler(request):
        raise httpx.ConnectError("no route")

    session, _, err = make_session()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        session.stream_fn = session.gateway_stream_fn(client, "https://gateway.test/v1/chat/completions")
        session.tool_fn = fake_tools
        session.ask("q")
    assert "Gateway nicht erreichbar (ConnectError)" in err.getvalue()
    assert session.history == []


def test_gateway_url_from_config(tmp_path):
    config = tmp_path / "llm_config.json"
    config.write_text(json.dumps({"base_url": "https://gw.test/", "endpoint": "/v1/chat/completions"}), "utf-8")
    assert chat.gateway_url(config) == "https://gw.test/v1/chat/completions"
    config.write_text(json.dumps({"base_url": "https://secret.test", "endpoint": "/v1/models"}), "utf-8")
    with pytest.raises(chat.ChatError) as info:
        chat.gateway_url(config)
    assert "secret" not in str(info.value)
    with pytest.raises(chat.ChatError, match="nicht lesbar"):
        chat.gateway_url(tmp_path / "fehlt.json")


def test_tls_verify(monkeypatch, tmp_path):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    assert chat.tls_verify() is True
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "fehlt.pem"))
    with pytest.raises(chat.ChatError, match="SSL_CERT_FILE"):
        chat.tls_verify()


# --- Tool-Dienst ------------------------------------------------------------------------


def test_http_tool_fn_against_real_service():
    service.set_rag_handler(None)
    call = chat.http_tool_fn(TestClient(service.app))
    assert call("mul", {"x1": "3", "x2": "4"}) == {"value": "12"}
    assert call("add", {"x1": "0.1", "x2": "0.2"}) == {"value": "0.3"}
    assert call("rag", {"domain": "fiction", "query": "q"})["error"] == "tool_unavailable"


@pytest.mark.parametrize(
    "response",
    [httpx.ConnectError("down"), httpx.Response(500, text="boom"), httpx.Response(200, text="kein json")],
)
def test_http_tool_fn_failures_are_tool_unavailable(response):
    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    with httpx.Client(base_url=chat.TOOLS_BASE_URL, transport=httpx.MockTransport(handler)) as client:
        assert chat.http_tool_fn(client)("mul", {"x1": "1", "x2": "2"})["error"] == "tool_unavailable"


# --- Modus chat und REPL ----------------------------------------------------------------


def test_chat_mode_via_de2generator(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        data = {"model": "test-model", "choices": [{"message": {"content": "Hello."}}], "de2generator": {}}
        return httpx.Response(200, json=data)

    real_client = httpx.Client
    monkeypatch.setattr(chat.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    session, out, _ = make_session("chat")
    session.history = [{"role": "user", "content": "q0"}, {"role": "assistant", "content": "a0"}]
    session.ask("Hi")
    assert seen["url"] == "http://127.0.0.1:8356/v1/chat/completions"
    assert seen["body"]["de2generator"] == {"agent_name": "chat-client"}
    assert seen["body"]["messages"][-1] == {"role": "user", "content": "Hi"}
    assert "stream" not in seen["body"]
    assert out.getvalue().rstrip().endswith("Hello.")
    assert session.history[-1] == {"role": "assistant", "content": "Hello."}


def test_repl_strips_leading_bom_so_commands_stay_commands():
    session, out, _ = make_session()
    requests = []
    session.stream_fn = lambda messages: requests.append(messages) or iter([])
    session.tool_fn = fake_tools
    inputs = iter(["﻿/mode chat", "﻿﻿/system show", "/quit"])
    assert session.repl(lambda prompt: next(inputs)) == chat.EXIT_OK
    assert requests == []
    assert session.mode == "chat"
    assert "(kein System-Prompt)" in out.getvalue()


def test_repl_runs_commands_and_ends_on_eof():
    session, out, _ = make_session()
    session.stream_fn, _ = scripted_stream(("", "Hi there."))
    session.tool_fn = fake_tools
    inputs = iter(["/mode", "", "hello"])

    def read(prompt):
        try:
            return next(inputs)
        except StopIteration:
            raise EOFError from None

    assert session.repl(read) == chat.EXIT_OK
    assert "Modus: tools" in out.getvalue() and "Hi there." in out.getvalue()
