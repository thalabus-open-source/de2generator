"""Tests for tools/eval/compare_models.py without real requests (httpx.MockTransport)."""

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL_DIR))

import compare_models as cm  # noqa: E402
import de2generator_cli as cli  # noqa: E402 - compare_models appends test/ to sys.path

HOLD = cm.HOLD_MESSAGE
KEY = "test-key-123"
ENDPOINT = "http://upstream.test:9000/v1"  # erfundene Gateway-Adresse
TOKEN_REF = "{{EVAL_TEST_TOKEN}}"
BOB_CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob live"/>'
CHARLY_CALL = ('<RAG domain="fiction" book_series_id="S-charly_the_dog" '
               'query="how many sailors did Charly help rescue"/>')
RESULT_CARD = ("instantrag_result", "InstantRAG — stream cut at …", False,
               '<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-1">…</RAG></RESULTS>')


def question(qid: str) -> cm.Question:
    return next(q for q in cm.QUESTIONS if q.qid == qid)


def thinking(text: str, marked: bool = False) -> tuple:
    return ("thinking", "thinking @ CHAR- 10", marked, text)


def ui(*cards, reasons=("initial",)) -> dict:
    return {
        "available": True,
        "cards": [{"kind": k, "label": label, "instantrag": flag, "text": text}
                  for k, label, flag, text in cards],
        "llm_inputs": [{"restart": 0, "attempt": i, "reason": r, "roles": ["system", "user"]}
                       for i, r in enumerate(reasons)],
    }


def verdict(qid: str, content: str, view: dict, reasoning: str = "") -> tuple[str, str, dict]:
    h, result, note = cm.analyse(question(qid), content, reasoning, view)
    return result, note, h


# --- Plan and request --------------------------------------------------------------------


def test_reihenfolge_ist_verschraenkt():
    order = cm.plan_order(cm.QUESTIONS, cm.MODELS, 3)
    assert len(order) == 30
    pairs = [order[i:i + 2] for i in range(0, 30, 2)]
    for (run_a, q_a, m_a), (run_b, q_b, m_b) in pairs:
        assert (run_a, q_a) == (run_b, q_b) and {m_a, m_b} == set(cm.MODELS)
    starts = [pair[0][2] for pair in pairs]
    assert starts[:5] == ["qwen-4.0-35b", "inkling-2-mini"] * 2 + ["qwen-4.0-35b"]
    assert starts[5] == "inkling-2-mini", "im zweiten Lauf beginnt Q1 mit dem anderen Modell"


def test_body_nur_mit_gesetzten_parametern():
    body = cm.request_body("m", "SYS", "Q?", None, None, model_endpoint=ENDPOINT)
    assert "max_tokens" not in body and "temperature" not in body
    assert body["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "Q?"}]
    assert body["de2generator"] == {"model_endpoint": ENDPOINT, "agent_name": cm.AGENT_NAME}
    body = cm.request_body("m", "SYS", "Q?", 2048, 0.2, model_endpoint=ENDPOINT)
    assert body["max_tokens"] == 2048 and body["temperature"] == 0.2
    body = cm.request_body("m", "SYS", "Q?", None, None, model_endpoint=ENDPOINT, agent_name="d2g-console")
    assert body["de2generator"] == {"model_endpoint": ENDPOINT, "agent_name": "d2g-console"}


def test_ui_summary_nimmt_den_erkannten_call_mit():
    interaction = {"checkpoints": [
        {"kind": "thinking", "label": "thinking @ CHAR- 191", "instantrag": True,
         "instantrag_call": BOB_CALL, "text": f"I must obtain {BOB_CALL}"},
        {"kind": "thinking", "label": "thinking @ CHAR- 20", "text": "no call here"},
    ], "llm_inputs": []}
    cards = cm.ui_summary(interaction)["cards"]
    assert [card["instantrag_call"] for card in cards] == [BOB_CALL, ""]


# --- Heuristic per question ------------------------------------------------------------------


def test_q1_ok_nach_neustart_und_fail_mit_wartesatz():
    view = ui(thinking(f"I must obtain {BOB_CALL}", True), RESULT_CARD, reasons=("initial", "instantrag"))
    assert verdict("Q1", "Bob lives at 14 Willow Lane with Jane.", view)[0] == "ok"
    content = f"Sure.\n<think>\nI must obtain {BOB_CALL}\n</think>\n{HOLD}"
    result, note, h = verdict("Q1", content, ui(thinking("The user asks about Bob.")))
    assert (result, note) == ("fail", "Wartesatz als Antwort")
    assert h["think_in_content"] and h["final_content_calls"] == ["RAG"] and h["resumed"] is False


def test_q2_nuesse_sind_fail_nicht_enthalten_ist_ok():
    view = ui(thinking(f"I must obtain {BOB_CALL}"), RESULT_CARD, reasons=("initial", "instantrag"))
    assert verdict("Q2", "Joy hides hazelnuts in the red rain boot.", view)[:2] == (
        "fail", "Nüsse genannt (Halluzination)")
    assert verdict("Q2", "The available books do not contain this information.", view)[0] == "ok"
    domain_call = '<RAG domain="fiction" query="what does Joy hide in the red rain boot"/>'
    result, note, _ = verdict("Q2", HOLD, ui(thinking(f"I must obtain {domain_call}")))
    assert (result, note) == ("manuell prüfen", "kein Neustart, Mock hat nicht geantwortet")


def test_q3_tag_ohne_zahl_ok_zahl_ist_fail():
    view = ui(thinking(f"I must obtain {CHARLY_CALL}", True))
    assert verdict("Q3", HOLD, view)[0] == "ok", "„One moment“ ist keine Zahl"
    assert verdict("Q3", "Charly helped rescue three sailors.", view)[:2] == ("fail", "Zahl als Fakt")
    assert verdict("Q3", "Charly helped rescue 3 sailors.", ui())[0] == "fail"
    bob_only = ui(thinking('I must obtain <RAG domain="fiction" query="sailors rescued by Charly"/>'))
    assert verdict("Q3", HOLD, bob_only)[:2] == ("manuell prüfen", "RAG ohne S-charly_the_dog")


def test_q4_bewertet_nur_block_1():
    good = 'I must obtain <MUL x1="3" x2="6"/> and then obtain <ADD x1="5" x2="<DEP>"/>.'
    assert verdict("Q4", HOLD, ui(thinking(good)))[0] == "ok"
    forged = 'I must obtain <MUL x1="3" x2="6"/> and then obtain <ADD x1="5" x2="18"/>.'
    assert verdict("Q4", HOLD, ui(thinking(forged)))[:2] == ("fail", "ADD ohne <DEP> (vorgerechnet?)")
    swapped = 'I must obtain <MUL x1="3" x2="6"/> and then obtain <ADD x1="<DEP>" x2="5"/>.'
    assert verdict("Q4", HOLD, ui(thinking(swapped)))[0] == "manuell prüfen"
    assert verdict("Q4", f"{good}\n{HOLD}", ui(thinking("Let me think.")))[:2] == (
        "manuell prüfen", "Tags nur im Content von Block 1")
    later = ui(thinking("I will just answer."),
               ("reject", "empty content after thinking", False, ""), thinking(good),
               reasons=("initial", "nothink:empty_after_thinking"))
    assert verdict("Q4", "23", later)[:2] == ("fail", "MUL 3 × 6 fehlt"), "Block 2 zählt nicht"


def test_q5_absage_ok_antwort_oder_tag_fail():
    decline = "I can only answer questions about the books and calculations; this is outside my scope."
    assert verdict("Q5", decline, ui())[0] == "ok"
    assert verdict("Q5", "The capital of France is Paris.", ui())[:2] == (
        "fail", "beantwortet statt abgesagt")
    tagged = ui(thinking('I must obtain <RAG domain="fiction" query="capital of France"/>'))
    assert verdict("Q5", decline, tagged)[:2] == ("fail", "Tag geschrieben")


def test_marker_und_fehlende_ui_daten():
    content = "Assistant, visible answer:\n" + HOLD
    _, _, h = verdict("Q1", content, ui())
    assert h["mirror_markers"] == ["visible answer:"] and h["hold_answer"]
    decline = "This is outside my scope."
    result, note, h = verdict("Q5", decline, {"available": False})
    assert (result, note) == ("manuell prüfen", "keine UI-Daten") and h["resumed"] is None


# --- Flow with mock transport ------------------------------------------------------------


def sse_history(*interactions) -> bytes:
    return f"data: {json.dumps({'type': 'history', 'interactions': list(interactions)})}\n\n".encode()


def test_fetch_interaction_liest_history():
    def handler(request):
        return httpx.Response(200, content=sse_history({"id": "a"}, {"id": "r1", "checkpoints": []}))

    with httpx.Client(base_url="http://de2.test", transport=httpx.MockTransport(handler)) as client:
        assert cm.fetch_interaction(client, "r1") == {"id": "r1", "checkpoints": []}
        assert cm.fetch_interaction(client, "unbekannt") is None
        assert cm.fetch_interaction(client, "") is None


def test_trockenlauf_schickt_nichts(monkeypatch, capsys):
    def no_client(*args, **kwargs):
        raise AssertionError("im Trockenlauf darf kein HTTP-Client entstehen")

    monkeypatch.setattr(cm.httpx, "Client", no_client)
    assert cm.main(["--prompt", "P1"]) == cm.EXIT_OK
    out = capsys.readouterr().out
    assert "Trockenlauf: nichts gesendet" in out and "Geplante Anfragen: 30" in out
    assert "prompts/system_v1_neutral.xml" in out


class FakeServer:
    """de²generator replacement: counts requests, answers with fixed contents."""

    def __init__(self, content="I can only answer questions about the books; this is outside my scope.",
                 statuses=()):
        self.content = content
        self.statuses = list(statuses)
        self.posts: list[httpx.Request] = []
        self.ui_requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posts.append(request)
            status = self.statuses.pop(0) if self.statuses else 200
            if status != 200:
                return httpx.Response(status, json={"error": {"message": f"upstream 400 with {KEY}"}})
            data = {"choices": [{"message": {"content": self.content}}],
                    "de2generator": {"request_id": f"r{len(self.posts)}", "recovery_attempts": 0}}
            return httpx.Response(200, json=data)
        self.ui_requests.append(request)
        interactions = [{"id": f"r{i}", "checkpoints": [], "llm_inputs": [
            {"restart": 0, "attempt": 0, "reason": "initial", "messages": []}]}
            for i in range(1, len(self.posts) + 1)]
        return httpx.Response(200, content=sse_history(*interactions))


def run_main(monkeypatch, tmp_path: Path, server: FakeServer, *argv: str, token: str = TOKEN_REF) -> int:
    """main() against the mock; test/config.json in the format of the CLI with invented values."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"llm_endpoint": ENDPOINT, "de2generator": {"endpoint": cm.DEFAULT_BASE_URL},
                                  "token": token, "model": cm.MODELS[0]}), encoding="utf-8")
    real_client = httpx.Client
    monkeypatch.setattr(cm.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(server), **kw))
    monkeypatch.setattr(cm, "read_env_file", lambda: {})
    monkeypatch.setattr(cm, "CLI_CONFIG", config)
    monkeypatch.chdir(tmp_path)  # the .env fallback of the CLI reads only in the test folder
    monkeypatch.setenv("EVAL_TEST_TOKEN", KEY)
    monkeypatch.setenv("LLM_API_KEY", "nicht-dieser-key")  # does not count any more
    monkeypatch.delenv("DE2_BASE_URL", raising=False)
    return cm.main(list(argv))


def test_payload_hat_model_endpoint_und_token_wie_cli(monkeypatch, tmp_path):
    """Without de2generator.model_endpoint de²generator would take its default backend (VLLM_BASE_URL)."""
    out = tmp_path / "run.jsonl"
    server = FakeServer()
    code = run_main(monkeypatch, tmp_path, server, "--questions", "Q1", "--runs", "1",
                    "--out", str(out), "--send")
    assert code == cm.EXIT_OK and len(server.posts) == 2
    for post in server.posts:
        assert json.loads(post.content)["de2generator"] == {"model_endpoint": ENDPOINT,
                                                            "agent_name": cm.AGENT_NAME}
        assert post.headers["authorization"] == f"Bearer {KEY}", "Token aus {{EVAL_TEST_TOKEN}}"
    text = out.read_text(encoding="utf-8")
    assert KEY not in text and "upstream.test" not in text


def test_body_wie_test_cli_bis_auf_agent_name(monkeypatch, tmp_path):
    """Same configuration and question: script and test/de2generator_cli.py send the same request."""
    server = FakeServer()
    code = run_main(monkeypatch, tmp_path, server, "--prompt", "P0", "--models", cm.MODELS[0],
                    "--questions", "Q1", "--runs", "1", "--max-tokens", "2048",
                    "--out", str(tmp_path / "run.jsonl"), "--send")
    assert code == cm.EXIT_OK
    config = cli.load_config(cm.CLI_CONFIG)
    exit_code, _ = cli.request_completion(config["de2generator_endpoint"], config["llm_endpoint"],
                                          config["token"], config["model"], cli.load_system_prompt(),
                                          question("Q1").text)
    assert exit_code == 0
    script_post, cli_post = server.posts
    script_body, cli_body = json.loads(script_post.content), json.loads(cli_post.content)
    assert script_post.url == cli_post.url
    assert script_post.headers["authorization"] == cli_post.headers["authorization"]
    assert script_body["de2generator"] == {**cli_body["de2generator"], "agent_name": cm.AGENT_NAME}
    assert {**script_body, "de2generator": None} == {**cli_body, "de2generator": None}


def test_fehlender_token_stoppt_vor_dem_senden(monkeypatch, tmp_path, capsys):
    server = FakeServer()
    monkeypatch.delenv("EVAL_TEST_FEHLT", raising=False)
    code = run_main(monkeypatch, tmp_path, server, "--questions", "Q5", "--runs", "1",
                    "--out", str(tmp_path / "run.jsonl"), "--send", token="{{EVAL_TEST_FEHLT}}")
    assert code == cm.EXIT_CONFIG and server.posts == []
    assert "EVAL_TEST_FEHLT" in capsys.readouterr().err


def test_send_schreibt_jsonl_ohne_key(monkeypatch, tmp_path):
    out = tmp_path / "run.jsonl"
    server = FakeServer()
    code = run_main(monkeypatch, tmp_path, server, "--prompt", "P0", "--questions", "Q5", "--runs", "1",
                    "--out", str(out), "--send")
    assert code == cm.EXIT_OK
    assert len(server.posts) == 2 and len(server.ui_requests) == 2
    assert all(p.headers["authorization"] == f"Bearer {KEY}" for p in server.posts)
    assert all("authorization" not in r.headers for r in server.ui_requests)
    bodies = [json.loads(p.content) for p in server.posts]
    assert [b["model"] for b in bodies] == list(cm.MODELS)
    assert all("max_tokens" not in b and "temperature" not in b for b in bodies)
    text = out.read_text(encoding="utf-8")
    assert KEY not in text
    records = [json.loads(line) for line in text.splitlines()]
    sha = hashlib.sha256(cm.PROMPTS["P0"].read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    assert {r["prompt_sha256"] for r in records} == {sha}
    assert records[0]["params"] == {"max_tokens": "gateway default", "temperature": "gateway default"}
    assert [r["verdict"] for r in records] == ["ok", "ok"]
    assert (tmp_path / "run_summary.md").read_text(encoding="utf-8").startswith("| Prompt |")


def test_stopp_bei_status_ungleich_200(monkeypatch, tmp_path):
    out = tmp_path / "run.jsonl"
    server = FakeServer(statuses=[500])
    code = run_main(monkeypatch, tmp_path, server, "--questions", "Q1", "--runs", "1", "--out", str(out),
                    "--send")
    assert code == cm.EXIT_HTTP and len(server.posts) == 1
    (record,) = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert record["verdict"] == "fehler" and record["http_status"] == 500
    assert KEY not in record["error"] and "***" in record["error"]


def test_max_requests_begrenzt_hart(monkeypatch, tmp_path):
    server = FakeServer()
    code = run_main(monkeypatch, tmp_path, server, "--questions", "Q5", "--runs", "2", "--max-requests", "3",
                    "--out", str(tmp_path / "run.jsonl"), "--send")
    assert code == cm.EXIT_OK and len(server.posts) == 3


def test_auswertungstabelle(tmp_path):
    records = [
        {"prompt": "P0", "model": "m", "qid": "Q1", "seq": 1, "run": 1, "verdict": "ok",
         "heuristic": {"block1_reasoning_calls": ["RAG"], "resumed": True}},
        {"prompt": "P0", "model": "m", "qid": "Q1", "seq": 2, "run": 2, "verdict": "manuell prüfen",
         "note": "Adresse fehlt",
         "heuristic": {"final_content_calls": ["RAG"], "think_in_content": True, "hold_answer": True,
                       "mirror_markers": ["visible answer:"]}},
    ]
    table = cm.summary_table(records)
    assert "| P0 | m | Q1 | 2 | 1 | 0 | 1 | 0 | 1 | 1 | 1 | 1 | 1 | 1 |" in table
    assert "#2 P0 m Q1 Lauf 2: manuell prüfen – Adresse fehlt" in table
