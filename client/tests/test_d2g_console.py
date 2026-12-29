"""Tests of the console (client/d2g_console.py) without real requests.

de²generator is replaced with httpx.MockTransport, test/config.json with a file in the format
of the CLI and invented values, the browser with a list of the opened addresses.
"""

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))

import d2g_console as console  # noqa: E402
import compare_models as cm  # noqa: E402 - d2g_console appends tools/eval to sys.path
import de2generator_cli as cli  # noqa: E402 - compare_models appends test/ to sys.path

KEY = "test-key-123"
ENDPOINT = "http://upstream.test:9000/v1"  # erfundene Gateway-Adresse
DE2_URL = "http://127.0.0.1:8356"
CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
QUESTION = "Where does Bob the Cat live?"
RESULTS = '<RESULTS><RAG id="rag-1">Bob lives at 14 Willow Lane.</RAG></RESULTS>'


class FakeServer:
    """de²generator replacement: answer on POST, history with InstantRAG flow on /ui/events."""

    def __init__(self):
        self.status = 200
        self.error = ""
        self.message: object = {"content": "Bob lives at 14 Willow Lane.", "reasoning_content": "The passage says so."}
        self.refuse = False
        self.history = True
        self.posts: list[httpx.Request] = []
        self.ui_requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.refuse:
            raise httpx.ConnectError("connection refused", request=request)
        if request.method == "POST":
            self.posts.append(request)
            if self.status != 200:
                return httpx.Response(self.status, json={"error": {"message": self.error}})
            return httpx.Response(200, json={
                "model": "qwen-4.0-35b", "choices": [{"message": self.message}],
                "de2generator": {"request_id": f"r{len(self.posts)}", "recovery_attempts": 0}})
        self.ui_requests.append(request)
        interactions = [{"id": f"r{i}", "checkpoints": [
            {"kind": "thinking", "label": "thinking @ CHAR- 191", "instantrag": True,
             "instantrag_call": CALL, "text": f"I must obtain {CALL}"},
            {"kind": "instantrag_result", "label": "InstantRAG — stream cut at …", "text": RESULTS},
        ], "llm_inputs": [{"restart": 0, "attempt": 0, "reason": "initial", "messages": []},
                          {"restart": 0, "attempt": 1, "reason": "instantrag", "messages": []}]}
            for i in range(1, len(self.posts) + 1)] if self.history else []
        history = json.dumps({"type": "history", "interactions": interactions})
        return httpx.Response(200, content=f"data: {history}\n\n".encode())


@pytest.fixture
def server(monkeypatch, tmp_path) -> FakeServer:
    """Configuration in CLI format with invented values, network and browser replaced."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"llm_endpoint": ENDPOINT, "token": "{{D2G_TEST_TOKEN}}", "model": "cli-model",
                                  "de2generator": {"endpoint": DE2_URL}}), encoding="utf-8")
    monkeypatch.setattr(cm, "CLI_CONFIG", config)
    monkeypatch.chdir(tmp_path)  # the .env fallback of the CLI reads only in the test folder
    monkeypatch.setenv("D2G_TEST_TOKEN", KEY)
    fake = FakeServer()
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(fake), **kw))
    fake.opened = []
    monkeypatch.setattr(console.webbrowser, "open", lambda url, *a, **k: fake.opened.append(url) or True)
    return fake


def lines(*items: str):
    """Replacement for input(): returns the lines one after the other, then EOF."""
    queue = list(items)

    def read(_prompt: str = "") -> str:
        if not queue:
            raise EOFError
        return queue.pop(0)

    return read


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def system_of(request: httpx.Request) -> str:
    return json.loads(request.content)["messages"][0]["content"]


# --- Request ------------------------------------------------------------------------------


def test_request_wie_test_cli_bis_auf_agent_name(server):
    """Same configuration, question and prompt P0: console and CLI send the same request."""
    assert console.main(["--no-color"], read=lines(QUESTION)) == console.EXIT_OK
    config = cli.load_config(cm.CLI_CONFIG)
    exit_code, _ = cli.request_completion(config["de2generator_endpoint"], config["llm_endpoint"], config["token"],
                                          console.DEFAULT_MODEL, cli.load_system_prompt(), QUESTION)
    assert exit_code == 0
    console_post, cli_post = server.posts
    ours, theirs = json.loads(console_post.content), json.loads(cli_post.content)
    assert console_post.url == cli_post.url == f"{DE2_URL}/v1/chat/completions"
    assert console_post.headers["authorization"] == cli_post.headers["authorization"] == f"Bearer {KEY}"
    assert ours["de2generator"] == {**theirs["de2generator"], "agent_name": "d2g-console"}
    assert {**ours, "de2generator": None} == {**theirs, "de2generator": None}
    assert ours["max_tokens"] == 2048 and "temperature" not in ours
    assert all("authorization" not in r.headers for r in server.ui_requests), "History ohne Token"


def test_ausgabe_nach_der_antwort(server, capsys):
    console.main(["--no-color"], read=lines(QUESTION))
    out, err = capsys.readouterr()
    assert "/ui öffnet http://127.0.0.1:8356/ui" in out, "Hinweis beim Start"
    assert "The passage says so." in out and "Bob lives at 14 Willow Lane." in out
    assert out.index("· Reasoning") < out.index("· Antwort")
    assert "request_id: r1" in out and "Versuche: 2 (initial → instantrag)" in out
    assert f"InstantRAG: {CALL}  [thinking @ CHAR- 191]" in out
    assert f"InstantRESULT: {len(RESULTS)} Zeichen eingespielt" in out
    assert "Details: http://127.0.0.1:8356/ui" in out
    assert "recovery_attempts=0" in err
    assert KEY not in out + err and "upstream.test" not in out + err


def test_ohne_ui_history_kommt_ein_hinweis(server, capsys):
    server.history = False
    console.main(["--no-color"], read=lines(QUESTION))
    out = capsys.readouterr().out
    assert "UI-History: nicht verfügbar" in out and "Bob lives at 14 Willow Lane." in out


# --- Prompt -------------------------------------------------------------------------------


def test_prompt_wird_vor_jeder_frage_neu_gelesen(server, capsys, tmp_path):
    prompt = tmp_path / "mein_prompt.txt"
    prompt.write_text("Version 1\n", encoding="utf-8")
    calls = iter(["Frage eins", "Frage zwei", "Frage drei"])

    def read(_prompt=""):
        line = next(calls, None)
        if line is None:
            raise EOFError
        if line == "Frage zwei":
            prompt.write_text("Version 2\n", encoding="utf-8")  # changed between two questions
        return line

    assert console.main(["--no-color", "--prompt", str(prompt)], read=read) == console.EXIT_OK
    assert [system_of(post) for post in server.posts] == ["Version 1", "Version 2", "Version 2"]
    out = capsys.readouterr().out
    assert out.count("hat sich geändert") == 1, "nur bei einer Änderung, nicht bei jeder Frage"
    assert f"SHA-256 {sha('Version 1' + chr(10))[:12]}… → {sha('Version 2' + chr(10))[:12]}…" in out


def test_fehlende_prompt_datei_behaelt_den_bisherigen(server, capsys):
    console.main(["--no-color"], read=lines("/prompt gibt-es-nicht.txt", QUESTION))
    (post,) = server.posts
    assert system_of(post) == cm.PROMPTS["P0"].read_text(encoding="utf-8").strip()
    assert "Fehler: Prompt gibt-es-nicht.txt: nicht lesbar (FileNotFoundError)" in capsys.readouterr().err


def test_leere_prompt_datei_beim_start_stoppt(server, capsys, tmp_path):
    empty = tmp_path / "leer.txt"
    empty.write_text("  \n", encoding="utf-8")
    assert console.main(["--prompt", str(empty)], read=lines(QUESTION)) == console.EXIT_CONFIG
    assert server.posts == [] and "Datei ist leer" in capsys.readouterr().err


# --- Commands -----------------------------------------------------------------------------


def test_model_prompt_show_ui_und_quit(server, capsys):
    code = console.main(["--no-color"], read=lines(
        "/model inkling-2-mini", "/prompt p1", "/show", "/ui", QUESTION, "/quit", "wird nicht mehr gesendet"))
    assert code == console.EXIT_OK
    (post,) = server.posts
    p1 = cm.PROMPTS["P1"].read_text(encoding="utf-8")
    assert json.loads(post.content)["model"] == "inkling-2-mini" and system_of(post) == p1.strip()
    assert server.opened == ["http://127.0.0.1:8356/ui"]
    out = capsys.readouterr().out
    assert f"{sha(p1)} (unverändert)" in out, "/show nennt den vollen SHA-256"
    assert "prompts/system_v1_neutral.xml" in out and "Gateway       gesetzt" in out
    assert KEY not in out and "upstream.test" not in out


def test_bom_vor_dem_ersten_befehl(server, capsys):
    """PowerShell pipes put a BOM before the first line; /show must not become a question."""
    console.main(["--no-color"], read=lines("﻿/show"))
    assert server.posts == [] and "SHA-256" in capsys.readouterr().out


def test_unbekannter_befehl_geht_nicht_ans_modell(server, capsys):
    console.main(["--no-color"], read=lines("/modell x"))
    assert server.posts == [] and "Unbekannter Befehl /modell" in capsys.readouterr().out


# --- Errors -------------------------------------------------------------------------------


def test_http_fehler_eine_zeile_ohne_key_und_gateway(server, capsys):
    server.status = 502
    server.error = f"upstream {ENDPOINT} rejected token {KEY} at upstream.test"
    assert console.main(["--no-color"], read=lines(QUESTION, QUESTION)) == console.EXIT_OK
    assert len(server.posts) == 2, "die Konsole läuft nach einem Fehler weiter"
    err = capsys.readouterr().err
    assert err.count("Fehler: HTTP 502: ") == 2
    assert KEY not in err and "upstream.test" not in err and "***" in err


def test_nicht_erreichbar_und_falsche_form(server, capsys):
    server.refuse = True
    console.main(["--no-color"], read=lines(QUESTION))
    assert "Fehler: de²generator nicht erreichbar (ConnectError)" in capsys.readouterr().err
    server.refuse, server.message = False, "kein Objekt"
    console.main(["--no-color"], read=lines(QUESTION))
    assert "Fehler: Antwort hat nicht die erwartete Form" in capsys.readouterr().err


def test_fehlender_token_stoppt_vor_dem_start(server, monkeypatch, capsys):
    monkeypatch.delenv("D2G_TEST_TOKEN")
    assert console.main([], read=lines(QUESTION)) == console.EXIT_CONFIG
    assert server.posts == [] and "D2G_TEST_TOKEN" in capsys.readouterr().err


def test_instantdep_karte_wird_eine_zeile():
    """V2.2 (PROTOCOL.md 12.7): the InstantDEP card appears as a line of its own."""
    ui = {"available": True, "llm_inputs": [], "cards": [
        {"kind": "instantrag_dependencies", "label": "InstantDEP round 1",
         "text": "id 3 (add-1) <- DEP:1 = 120, DEP:2 = 63: resolved"}]}
    info = console.attempt_info(ui)
    assert info["instantrag"] == [{"kind": "deps", "text": "id 3 (add-1) <- DEP:1 = 120, DEP:2 = 63: resolved"}]
