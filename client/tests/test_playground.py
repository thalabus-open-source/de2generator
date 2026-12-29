"""Tests of the playground (client/playground/d2g_playground.py) without real requests.

The app runs in the TestClient, de²generator is an httpx.MockTransport (fake from the
console tests, extended by /health), test/config.json a file with invented values.
"""

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client" / "playground"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import d2g_playground as pg  # noqa: E402
import compare_models as cm  # noqa: E402 - d2g_console appends tools/eval to sys.path
import de2generator_cli as cli  # noqa: E402 - compare_models appends test/ to sys.path
from test_d2g_console import CALL, DE2_URL, ENDPOINT, KEY, QUESTION  # noqa: E402
from test_d2g_console import FakeServer as ConsoleFake  # noqa: E402

PLAYGROUND = "http://127.0.0.1:8360"


class FakeServer(ConsoleFake):
    """As in the console tests, plus the liveness check /health of de²generator."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health" and not self.refuse:
            return httpx.Response(200, json={"status": "ok"})
        return super().__call__(request)


@pytest.fixture
def setup(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"llm_endpoint": ENDPOINT, "token": "{{PG_TEST_TOKEN}}", "model": "cli-model",
                                  "de2generator": {"endpoint": DE2_URL}}), encoding="utf-8")
    monkeypatch.setattr(cm, "CLI_CONFIG", config)
    monkeypatch.chdir(tmp_path)  # the .env fallback of the CLI reads only in the test folder
    monkeypatch.setenv("PG_TEST_TOKEN", KEY)
    fake = FakeServer()
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(fake), **kw))
    app = pg.create_app(cm.load_cli_config(cm.CLI_CONFIG), runs_dir=tmp_path / "runs")
    return fake, TestClient(app, base_url=PLAYGROUND), tmp_path / "runs"


def ask(client: TestClient, **overrides) -> httpx.Response:
    """Question with P0 the way the browser sends it (prompt text from /api/prompt)."""
    p0 = client.get("/api/prompt", params={"name": "P0"}).json()
    body = {"model": "qwen-4.0-35b", "prompt_name": "P0", "prompt_text": p0["text"], "question": QUESTION}
    return client.post("/api/ask", json={**body, **overrides})


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_request_wie_test_cli_bis_auf_agent_name(setup):
    fake, client, _ = setup
    assert ask(client).status_code == 200
    config = cli.load_config(cm.CLI_CONFIG)
    exit_code, _ = cli.request_completion(config["de2generator_endpoint"], config["llm_endpoint"], config["token"],
                                          "qwen-4.0-35b", cli.load_system_prompt(), QUESTION)
    assert exit_code == 0
    ours_post, cli_post = fake.posts
    ours, theirs = json.loads(ours_post.content), json.loads(cli_post.content)
    assert ours_post.url == cli_post.url
    assert ours_post.headers["authorization"] == cli_post.headers["authorization"] == f"Bearer {KEY}"
    assert ours["de2generator"] == {**theirs["de2generator"], "agent_name": "d2g-playground"}
    assert {**ours, "de2generator": None} == {**theirs, "de2generator": None}


def test_ergebnis_und_jsonl_mit_unveraendertem_prompt(setup):
    _, client, runs_dir = setup
    run = ask(client).json()
    p0 = cm.PROMPTS["P0"].read_text(encoding="utf-8")
    assert run["prompt_sha256"] == sha(p0) and run["prompt_edited"] is False, "SHA wie in der Eval-JSONL"
    assert run["answer"] == "Bob lives at 14 Willow Lane." and run["reasoning"] == "The passage says so."
    assert run["attempts"] == ["initial", "instantrag"] and run["calls"] == [CALL]
    assert run["request_id"] == "r1" and run["duration_s"] is not None and run["error"] == ""
    (log,) = runs_dir.glob("session_*.jsonl")
    assert [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] == [run]
    assert (runs_dir / "prompts" / f"{sha(p0)}.txt").read_bytes() == p0.encode("utf-8")
    assert client.get("/api/runs").json() == [run]


def test_bearbeiteter_prompt_wird_gesendet_markiert_und_abgelegt(setup):
    fake, client, runs_dir = setup
    edited = "You answer only questions about the books.\n  \n"
    run = ask(client, prompt_text=edited).json()
    (post,) = fake.posts
    assert json.loads(post.content)["messages"][0]["content"] == edited.strip(), "strip() wie bei der CLI"
    assert run["prompt_edited"] is True and run["prompt_sha256"] == sha(edited)
    assert run["file_sha256"] == sha(cm.PROMPTS["P0"].read_text(encoding="utf-8"))
    assert (runs_dir / "prompts" / f"{sha(edited)}.txt").read_bytes().decode("utf-8") == edited


def test_kein_token_und_kein_gateway_im_browser_und_in_dateien(setup):
    fake, client, runs_dir = setup
    responses = [client.get(path) for path in ("/", "/api/config", "/api/status")]
    responses.append(client.get("/api/prompt", params={"name": "P1"}))
    responses.append(ask(client))
    fake.status, fake.error = 502, f"upstream {ENDPOINT} rejected token {KEY} at upstream.test"
    failed = ask(client)
    responses += [failed, client.get("/api/runs")]
    assert failed.status_code == 200
    assert failed.json()["error"] == "HTTP 502: upstream <URL> rejected token *** at <GATEWAY>", "bereinigt, nicht leer"
    texts = [response.text for response in responses]
    texts += [path.read_text(encoding="utf-8") for path in runs_dir.rglob("*") if path.is_file()]
    for text in texts:
        assert KEY not in text and "upstream.test" not in text and ENDPOINT not in text


def test_fremder_origin_und_host_werden_abgewiesen(setup):
    fake, client, _ = setup
    p0 = client.get("/api/prompt", params={"name": "P0"}).json()
    body = {"model": "qwen-4.0-35b", "prompt_name": "P0", "prompt_text": p0["text"], "question": QUESTION}
    assert client.post("/api/ask", json=body, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.get("/api/config", headers={"Host": "evil.example:8360"}).status_code == 403
    assert fake.posts == []
    assert client.post("/api/ask", json=body, headers={"Origin": PLAYGROUND}).status_code == 200


@pytest.mark.parametrize("overrides, detail", [
    ({"question": "  "}, "Frage fehlt"),
    ({"prompt_text": " \n"}, "Prompt ist leer"),
    ({"prompt_name": "../test/config.json"}, "unbekannter Prompt"),
    ({"model": "qwen 3"}, "Modell fehlt oder enthält Leerzeichen"),
])
def test_eingaben_werden_vor_dem_senden_geprueft(setup, overrides, detail):
    fake, client, _ = setup
    response = ask(client, **overrides)
    assert response.status_code == 400 and response.json()["detail"] == detail and fake.posts == []


def test_config_prompts_status_und_seite(setup):
    fake, client, _ = setup
    config = client.get("/api/config").json()
    names = [prompt["name"] for prompt in config["prompts"]]
    assert names[:2] == ["P0", "P1"] and "prompts/system_v1.xml" in names
    assert "prompts/system_v1_neutral.xml" not in names, "P1 nicht doppelt"
    assert config["ui_url"] == f"{DE2_URL}/ui" and config["agent_name"] == "d2g-playground"
    assert config["default_model"] in config["models"], "das Standardmodell steht in der Auswahl"
    assert client.get("/api/prompt", params={"name": "../test/config.json"}).status_code == 404
    assert client.get("/api/status").json()["de2generator"] is True
    fake.refuse = True
    assert client.get("/api/status").json()["de2generator"] is False
    page = client.get("/")
    assert page.status_code == 200 and "d2g Playground" in page.text


def test_main_bindet_nur_127_0_0_1_und_oeffnet_nur_mit_open(setup, monkeypatch, capsys):
    started, timers = [], []

    class FakeTimer:
        def __init__(self, delay, func, args):
            timers.append((func, args))

        def start(self):
            pass

    monkeypatch.setattr(pg.uvicorn, "run", lambda app, **kw: started.append(kw))
    monkeypatch.setattr(pg.threading, "Timer", FakeTimer)
    assert pg.main([]) == pg.EXIT_OK and timers == []
    assert pg.main(["--port", "8361", "--open"]) == pg.EXIT_OK
    assert [(kw["host"], kw["port"]) for kw in started] == [("127.0.0.1", 8360), ("127.0.0.1", 8361)]
    assert timers == [(pg.webbrowser.open, ("http://127.0.0.1:8361",))]
    out = capsys.readouterr()
    assert KEY not in out.out + out.err and "upstream.test" not in out.out + out.err


def test_main_ohne_token_startet_nicht(setup, monkeypatch, capsys):
    monkeypatch.delenv("PG_TEST_TOKEN")
    monkeypatch.setattr(pg.uvicorn, "run", lambda app, **kw: pytest.fail("darf ohne Token nicht starten"))
    assert pg.main([]) == pg.EXIT_CONFIG
    assert capsys.readouterr().err.startswith("Fehler: ")
