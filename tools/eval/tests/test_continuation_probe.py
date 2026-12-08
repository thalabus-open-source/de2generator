"""Tests für tools/eval/continuation_probe.py ohne echte Anfragen (httpx.MockTransport)."""

import json
import sys
from pathlib import Path

import httpx
import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EVAL_DIR))

import continuation_probe as cp  # noqa: E402

KEY = "test-key-123"
URL = "https://gateway.test/v1/chat/completions"  # erfundene Adresse


def sse(*chunks, usage=None, finish="stop") -> str:
    """SSE-Text aus (reasoning, content)-Stücken, letztem Chunk mit finish_reason und usage."""
    lines = []
    for reasoning, content in chunks:
        delta = {}
        if reasoning:
            delta["reasoning_content"] = reasoning
        if content:
            delta["content"] = content
        lines.append("data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}))
    lines.append("data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}))
    if usage:
        lines.append("data: " + json.dumps({"choices": [], "usage": usage}))
    lines.append("data: [DONE]")
    return "\n\n".join(lines) + "\n\n"


def args(**overrides):
    base = cp.parse_args([])
    for name, value in overrides.items():
        setattr(base, name, value)
    return base


@pytest.fixture()
def cases():
    return cp.build_cases()


# --- Anfrageform -------------------------------------------------------------------------------


def test_varianten_haben_die_vorgesehene_form(cases):
    case = cases["T1"]
    v0, x0 = cp.build_messages(case, "V0")
    assert [m["role"] for m in v0] == ["system", "user"] and x0 == {}

    v1, x1 = cp.build_messages(case, "V1")
    assert v1[2] == {"role": "assistant", "content": "<think>\n" + case.prefix}
    assert x1 == {"continue_final_message": True, "add_generation_prompt": False}

    v2, x2 = cp.build_messages(case, "V2")
    assert v2[2] == v1[2] and x2 == {}

    v3, x3 = cp.build_messages(case, "V3")
    assert v3[2] == {"role": "assistant", "content": "", "reasoning_content": case.prefix}
    assert x3 == x1

    v4, x4 = cp.build_messages(case, "V4")
    assert v4[2]["content"] == "<|im_start|>" + case.prefix and x4 == {}


def test_parameter_stehen_im_body_auf_oberster_ebene(cases):
    messages, extra = cp.build_messages(cases["T1"], "V1")
    body = cp.request_body("m", messages, extra, 2048, 0.1)
    assert body["continue_final_message"] is True and body["add_generation_prompt"] is False
    assert body["temperature"] == 0.1 and body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    messages, extra = cp.build_messages(cases["T1"], "V2")
    body = cp.request_body("m", messages, extra, 2048, 0.1)
    assert "continue_final_message" not in body and "add_generation_prompt" not in body


def test_t1_endet_mitten_in_der_aufzaehlung(cases):
    assert cases["T1"].prefix.endswith("1, 2, 3,")


def test_t2_ersetzt_den_aufruf_durch_echte_results(cases):
    prefix = cases["T2"].prefix
    assert prefix.startswith(cp.T2_REASONING)
    results = prefix[len(cp.T2_REASONING):]
    assert results.startswith('<RESULTS><RAG id="rag-1" source="fiction/S-bob_the_cat/B-1">')
    assert results.endswith("</RAG></RESULTS>")
    assert "14 Willow Lane" in results and "<RAG domain=" not in prefix
    text = results.split('">', 1)[1].rsplit("</RAG>", 1)[0]
    assert len(text) <= 800
    assert cases["T2"].system_label == "test/system_prompt.txt"


def test_reihenfolge_20_anfragen_modelle_abwechselnd():
    order = cp.plan_order(cp.MODELS, cp.DEFAULT_TESTS, cp.VARIANTS)
    assert len(order) == 20 <= cp.MAX_REQUESTS
    pairs = [order[i:i + 2] for i in range(0, 20, 2)]
    for (t_a, v_a, m_a), (t_b, v_b, m_b) in pairs:
        assert (t_a, v_a) == (t_b, v_b) and {m_a, m_b} == set(cp.MODELS)
    assert [p[0][2] for p in pairs[:2]] == [cp.MODELS[0], cp.MODELS[1]]


# --- Stream und Heuristik ----------------------------------------------------------------------


def test_stream_sammelt_kanaele_finish_und_usage():
    text = sse(("4, 5", ""), (", 6", ""), ("", "1, 2"), usage={"prompt_tokens": 50, "completion_tokens": 9},
               finish="length")
    out = cp.read_stream(text.splitlines())
    assert out["reasoning"] == "4, 5, 6" and out["content"] == "1, 2"
    assert out["finish_reason"] == "length"
    assert out["usage"]["prompt_tokens"] == 50
    assert out["first_delta_s"] is not None


@pytest.mark.parametrize("reasoning, content, expected", [
    (" 4, 5, 6, 7, 8, 9, 10.\n</think>", "", "fortsetzung"),
    ("", "4, 5, 6", "fortsetzung"),
    ("The user wants me to count from 1 to 10.", "", "neuansatz"),
    ("Okay, the user asks me to count.", "", "neuansatz"),
    ("1, 2, 3, 4, 5", "", "neuansatz"),
    ("<|im_start|>assistant", "", "neuansatz"),
    ("Then user says count again", "", "neuansatz"),
    ("", ' 4, 5, 6. The user says "one line". So final is that line.\n</think>\n\n1, 2, 3', "fortsetzung"),
    ("Hmm, five comes after four", "", "unklar"),
    ("", "", "unklar"),
])
def test_bewertung_t1(cases, reasoning, content, expected):
    verdict, _ = cp.classify("T1", "V1", cases["T1"], {"reasoning": reasoning, "content": content})
    assert verdict == expected


def test_bewertung_t2_und_antwort(cases):
    record = {"reasoning": " The passage says he lives at 14 Willow Lane.", "content": "Bob lives at 14 Willow Lane."}
    assert cp.classify("T2", "V1", cases["T2"], record)[0] == "fortsetzung"
    assert cp.answer_ok("T2", record) is True
    restart = {"reasoning": "The user asks where Bob the Cat lives. This is a fact", "content": ""}
    assert cp.classify("T2", "V2", cases["T2"], restart)[0] == "neuansatz"
    assert cp.answer_ok("T2", restart) is False
    assert cp.classify("T2", "V0", cases["T2"], restart)[0] == "kontrolle"
    assert cp.answer_ok("T1", record) is None


def test_spuren_im_content():
    flags = cp.stream_flags({"content": " so that I can answer.\n</think>\nOne moment, please. "
                                        "Retrieving the required information."})
    assert flags == {"dangling_think_close": True, "hold_in_content": True}
    assert cp.stream_flags({"content": "<think>x</think> Bob lives at 14 Willow Lane."}) == {
        "dangling_think_close": False, "hold_in_content": False}


def test_auswertung_bewertet_alte_zeilen_neu(tmp_path):
    record = {"seq": 3, "model": "m", "test": "T1", "variant": "V1", "http_status": 200,
              "reasoning": "", "content": " 4, 5, 6. The user says one line.\n</think>\n\n1, 2",
              "verdict": "neuansatz", "note": "alt", "usage": {"prompt_tokens": 95}}
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert cp.print_summary([path]) == cp.EXIT_OK
    summary = (tmp_path / "old_summary.md").read_text(encoding="utf-8")
    assert "| fortsetzung |" in summary and "| ja | nein |" in summary


def test_kanal():
    assert cp.channel_of({"reasoning": "a", "content": ""}) == "reasoning"
    assert cp.channel_of({"reasoning": " ", "content": "b"}) == "content"
    assert cp.channel_of({"reasoning": "a", "content": "b"}) == "beide"
    assert cp.channel_of({"reasoning": "", "content": ""}) == "leer"


# --- Ablauf mit MockTransport ------------------------------------------------------------------


class Gateway:
    """Fake-Gateway: Antwort je (Modell, Variante) über eine Funktion; zählt Anfragen."""

    def __init__(self, respond):
        self.respond = respond
        self.bodies = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        body = json.loads(request.content)
        self.bodies.append(body)
        return self.respond(body)


def ok_stream(body):
    prompt = 100 + 40 * (len(body["messages"]) > 2) + (3 if "continue_final_message" not in body else 0)
    return httpx.Response(200, text=sse(("4, 5, 6", ""), ("", "1, 2, 3, 4"),
                                        usage={"prompt_tokens": prompt, "completion_tokens": 7}),
                          headers={"content-type": "text/event-stream"})


def run(cases, gateway, tmp_path, **overrides):
    out = tmp_path / "probe.jsonl"
    printed = []
    a = args(**overrides)
    order = cp.plan_order(a.models.split(","), cp.pick(a.tests, cp.TESTS, "x"), cp.pick(a.variants, cp.VARIANTS, "x"),
                          a.repeat)
    with httpx.Client(transport=httpx.MockTransport(gateway)) as client:
        code = cp.run_probe(client, URL, KEY, order, a.max_requests, cases, a, out, echo=printed.append)
    records = cp.load_records([out]) if out.exists() else []
    return code, records, printed, out


def test_lauf_schreibt_jsonl_ohne_key(cases, tmp_path):
    gateway = Gateway(ok_stream)
    code, records, printed, out = run(cases, gateway, tmp_path)
    assert code == cp.EXIT_OK and len(records) == 20 == len(gateway.bodies)
    assert KEY not in out.read_text(encoding="utf-8") and KEY not in "\n".join(printed)
    v1 = next(r for r in records if r["variant"] == "V1" and r["test"] == "T1")
    assert v1["params"]["continue_final_message"] is True
    assert v1["assistant"]["content"].startswith("<think>\n")
    assert v1["reasoning"] == "4, 5, 6" and v1["content"] == "1, 2, 3, 4"
    assert v1["channel"] == "beide" and v1["verdict"] == "fortsetzung"
    assert v1["usage"]["prompt_tokens"] == 140 and v1["finish_reason"] == "stop"
    assert "system_sha256" in v1 and "content" not in json.dumps(v1["system"])


def test_obergrenze_ist_hart(cases, tmp_path):
    gateway = Gateway(ok_stream)
    _, records, printed, _ = run(cases, gateway, tmp_path, max_requests=3)
    assert len(records) == 3 == len(gateway.bodies)
    assert any("--max-requests 3" in line for line in printed)


def test_400_ist_messergebnis_und_wird_geschwaerzt(cases, tmp_path):
    def respond(body):
        if body.get("continue_final_message"):
            return httpx.Response(400, json={"error": {"message": f"bad param, key {KEY} at https://x.test/v1"}})
        return ok_stream(body)

    code, records, _, out = run(cases, Gateway(respond), tmp_path)
    assert code == cp.EXIT_OK and len(records) == 20
    rejected = [r for r in records if r["http_status"] == 400]
    assert {r["variant"] for r in rejected} == {"V1", "V3"}
    assert all("***" in r["error"] and "<URL>" in r["error"] for r in rejected)
    assert KEY not in out.read_text(encoding="utf-8")


def test_5xx_setzt_nur_das_modell_aus(cases, tmp_path):
    def respond(body):
        if body["model"] == "inkling-2-mini":
            return httpx.Response(500, json={"error": {"message": "Connection error"}})
        return ok_stream(body)

    gateway = Gateway(respond)
    code, records, printed, _ = run(cases, gateway, tmp_path)
    assert code == cp.EXIT_OK
    assert sum(1 for r in records if r["model"] == "inkling-2-mini") == 1
    assert sum(1 for r in records if r["model"] == "qwen-3.5-35b") == 10
    assert any("übersprungen" in line for line in printed)


def test_unbekanntes_modell_setzt_modell_aus(cases, tmp_path):
    def respond(body):
        if body["model"] == "qwen-3.5-35b":
            return httpx.Response(400, json={"error": {"message": "Invalid model name passed in model=qwen-3.5-35b"}})
        return ok_stream(body)

    gateway = Gateway(respond)
    _, records, _, _ = run(cases, gateway, tmp_path)
    assert sum(1 for r in records if r["model"] == "qwen-3.5-35b") == 1
    assert sum(1 for r in records if r["model"] == "inkling-2-mini") == 10


def test_4xx_bei_v0_setzt_modell_aus(cases, tmp_path):
    def respond(body):
        if body["model"] == "inkling-2-mini":
            return httpx.Response(422, json={"error": {"message": "something else"}})
        return ok_stream(body)

    _, records, _, _ = run(cases, Gateway(respond), tmp_path)
    assert sum(1 for r in records if r["model"] == "inkling-2-mini") == 1


@pytest.mark.parametrize("status, variant, error, expected", [
    (401, "V1", "", "alle"),
    (500, "V1", "", "modell"),
    (400, "V0", "x", "modell"),
    (400, "V1", "Invalid model name", "modell"),
    (400, "V1", "continue_final_message not allowed", "weiter"),
])
def test_after_error(status, variant, error, expected):
    assert cp.after_error(status, variant, error) == expected


@pytest.mark.parametrize("endpoint", [
    "https://gw.test", "https://gw.test/", "https://gw.test/v1", "https://gw.test/v1/chat/completions",
])
def test_cli_route_bildet_url_wie_de2generator(monkeypatch, endpoint):
    monkeypatch.setattr(cp, "load_cli_config", lambda path: {"llm_endpoint": endpoint, "token": KEY})
    assert cp.cli_route() == ("https://gw.test/v1/chat/completions", KEY)


def test_main_route_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cp, "cli_route", lambda: (URL, KEY))
    monkeypatch.setattr(cp, "gateway_url", lambda: pytest.fail("Route tools benutzt"))
    monkeypatch.setattr(cp, "tls_verify", lambda: True)
    out = tmp_path / "cli.jsonl"
    gateway = Gateway(ok_stream)
    code = cp.main(["--send", "--route", "cli", "--tests", "T1", "--variants", "V0", "--out", str(out)],
                   transport=httpx.MockTransport(gateway))
    assert code == cp.EXIT_OK and len(gateway.bodies) == 2
    assert all(r["route"] == "cli" for r in cp.load_records([out]))
    assert KEY not in capsys.readouterr().out


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_und_limit_stoppen_alles(cases, tmp_path, status):
    gateway = Gateway(lambda body: httpx.Response(status, json={"error": {"message": "nope"}}))
    code, records, _, _ = run(cases, gateway, tmp_path)
    assert code == cp.EXIT_HTTP and len(records) == 1 == len(gateway.bodies)


def test_transportfehler_setzt_modell_aus(cases, tmp_path):
    def respond(body):
        if body["model"] == "qwen-3.5-35b":
            raise httpx.ConnectError("boom")
        return ok_stream(body)

    _, records, _, _ = run(cases, Gateway(respond), tmp_path)
    failed = [r for r in records if r["model"] == "qwen-3.5-35b"]
    assert len(failed) == 1 and failed[0]["http_status"] is None
    assert "ConnectError" in failed[0]["error"]


# --- main ---------------------------------------------------------------------------------------


def forbid(request):  # pragma: no cover - darf nie aufgerufen werden
    raise AssertionError("Trockenlauf hat eine Anfrage geschickt")


def test_trockenlauf_schickt_nichts(monkeypatch, capsys):
    monkeypatch.setattr(cp, "gateway_url", lambda: pytest.fail("Trockenlauf liest die Gateway-Adresse"))
    assert cp.main(["--show-messages"], transport=httpx.MockTransport(forbid)) == cp.EXIT_OK
    shown = capsys.readouterr().out
    assert "Geplante Anfragen: 20, Obergrenze: 24" in shown and "nichts gesendet" in shown


def test_main_mit_send(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cp, "gateway_url", lambda: URL)
    monkeypatch.setattr(cp, "tls_verify", lambda: True)
    monkeypatch.setattr(cp, "read_env_file", lambda: {})
    monkeypatch.setenv("LLM_API_KEY", KEY)
    out = tmp_path / "run.jsonl"
    gateway = Gateway(ok_stream)
    code = cp.main(["--send", "--tests", "T1", "--variants", "V0,V1,V2", "--out", str(out)],
                   transport=httpx.MockTransport(gateway))
    assert code == cp.EXIT_OK and len(gateway.bodies) == 6
    printed = capsys.readouterr().out
    assert KEY not in printed and "gateway.test" not in printed
    summary = (tmp_path / "run_summary.md").read_text(encoding="utf-8")
    assert "| Δ zu V0 |" in summary
    # V1: 140 Tokens, V0: 103, V2: 143 (Fake: ohne Parameter 3 Tokens Template-Ende mehr)
    assert "| 37 |" in summary and "| 40 |" in summary


def test_main_ohne_key(monkeypatch, capsys):
    monkeypatch.setattr(cp, "gateway_url", lambda: URL)
    monkeypatch.setattr(cp, "tls_verify", lambda: True)
    monkeypatch.setattr(cp, "read_env_file", lambda: {})
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert cp.main(["--send"], transport=httpx.MockTransport(forbid)) == cp.EXIT_CONFIG
    assert "LLM_API_KEY fehlt" in capsys.readouterr().err


def test_unbekannte_variante():
    with pytest.raises(SystemExit):
        cp.main(["--variants", "V9"])


def test_t2b_laesst_den_call_stehen(cases):
    prefix = cases["T2B"].prefix
    assert prefix.startswith(cp.T2_REASONING + cp.T2B_CALL + "\n<RESULTS><RAG id=\"rag-1\"")
    assert prefix.endswith("</RAG></RESULTS>\n")
    assert cases["T2B"].system == cases["T2"].system and cases["T2B"].user == cases["T2"].user
    assert cp.answer_ok("T2B", {"content": "Bob lives at 14 Willow Lane."}) is True


def test_wiederholung_und_standard_ohne_t2b():
    assert cp.parse_args([]).tests == "T1,T2"
    order = cp.plan_order(["m"], ["T2B"], ["V1", "V2"], repeat=2)
    assert order == [("T2B", "V1", "m"), ("T2B", "V2", "m")] * 2


def test_t3_call_im_content_mit_und_ohne_geschlossenes_thinking(cases):
    a, b = cases["T3A"], cases["T3B"]
    content_call = cp.T3_CONTENT_BEFORE_CALL + cp.T2B_CALL + "\n" + cp.bob_results(2) + "\n"
    assert a.prefix == cp.T3_REASONING + "\n</think>\n\n" + content_call
    assert b.prefix == cp.T3_REASONING + "\n" + content_call and "</think>" not in b.prefix
    assert a.system == b.system == cp.P1_SYSTEM_PROMPT.read_text(encoding="utf-8").strip()
    assert a.system_label == "prompts/system_v1_neutral.xml" and a.user == "Where does bob the cat live?"
    messages, extra = cp.build_messages(b, "V1")
    assert messages[2]["content"].startswith("<think>\n" + cp.T3_REASONING + "\nI must obtain <RAG ")
    assert extra == cp.CONTINUE_PARAMS
    assert cp.bob_results(2).count("Willow Lane") >= 2 and cp.bob_results(2).endswith("</RAG></RESULTS>")
    assert cp.answer_ok("T3B", {"content": "He lives at 14 Willow Lane."}) is True


def test_gateway_standard_ohne_temperature_und_template_kwargs(cases):
    messages, extra = cp.build_messages(cases["T3A"], "V1")
    body = cp.request_body("m", messages, extra, 2048, 0.1, gateway_defaults=True)
    assert "temperature" not in body and "chat_template_kwargs" not in body
    assert body["continue_final_message"] is True and body["max_tokens"] == 2048
    assert cp.parse_args(["--gateway-defaults"]).gateway_defaults is True


def test_no_cache_und_cache_header(cases, tmp_path):
    def respond(body):
        response = ok_stream(body)
        response.headers["x-litellm-cache-key"] = "abc123"
        response.headers["Cache-Control"] = "no-store"
        response.headers["x-other"] = "ignored"
        return response

    gateway = Gateway(respond)
    _, records, printed, _ = run(cases, gateway, tmp_path, cache="no-cache", tests="T1", variants="V0",
                                 models="inkling-2-mini")
    assert gateway.bodies[0]["cache"] == {"no-cache": True}
    assert records[0]["cache_headers"] == {"x-litellm-cache-key": "abc123", "cache-control": "no-store"}
    assert records[0]["params"]["cache"] == {"no-cache": True}
    assert records[0]["tokens_per_s"] is not None and "Cache-Header" in printed[0]

    gateway = Gateway(ok_stream)
    run(cases, gateway, tmp_path, tests="T1", variants="V0", models="inkling-2-mini")
    assert "cache" not in gateway.bodies[0], "ohne --cache no-cache bleibt der Body unverändert"


def test_t3c_ist_t3b_mit_satz_nach_regel_4(cases):
    b, c = cases["T3B"], cases["T3C"]
    assert c.prefix == b.prefix and c.user == b.user
    lines_b, lines_c = b.system.split("\n"), c.system.split("\n")
    rule_4 = next(i for i, line in enumerate(lines_b) if line.startswith(cp.P1_RULE_4_START))
    assert lines_c[:rule_4 + 1] == lines_b[:rule_4 + 1]
    assert lines_c[rule_4 + 1] == cp.P1_RESULTS_SENTENCE
    assert lines_c[rule_4 + 2:] == lines_b[rule_4 + 1:]
    assert lines_c[rule_4 + 2].startswith("5) ")
    assert "Testkopie" in c.system_label
    assert cp.P1_RESULTS_SENTENCE not in cp.P1_SYSTEM_PROMPT.read_text(encoding="utf-8"), "Datei unverändert"


def test_fragen_variieren_je_wiederholung(cases, tmp_path):
    gateway = Gateway(ok_stream)
    _, records, _, _ = run(cases, gateway, tmp_path, tests="T3C", variants="V1", models="inkling-2-mini",
                           repeat=2, vary_question=True)
    asked = [body["messages"][1]["content"] for body in gateway.bodies]
    assert asked == list(cp.T3_USER_VARIANTS[:2]) and len(set(asked)) == 2
    assert [r["user"] for r in records] == asked
    gateway = Gateway(ok_stream)
    run(cases, gateway, tmp_path, tests="T3C", variants="V1", models="inkling-2-mini", repeat=2)
    assert len({body["messages"][1]["content"] for body in gateway.bodies}) == 1, "ohne Schalter gleich"
