r"""Modellvergleich beim InstantRAG-Instruction-Following über de²generator.

Anfrage von t2b: qwen-3.5-35b gegen inkling-2-mini. Das Skript schickt die Fragen Q1–Q5 an
de²generator (Modus „chat“, Server mit --instantrag), je Frage beide Modelle direkt
hintereinander in wechselnder Reihenfolge, und schreibt pro Anfrage eine JSONL-Zeile nach
tools/eval/results/ (nicht versioniert). Am Ende steht eine Auswertungstabelle.

Ohne --send ist es ein Trockenlauf: Er zeigt Reihenfolge und Umfang und schickt nichts.

Aufruf im Repo-Root:
    .venv\Scripts\python.exe tools\eval\compare_models.py --prompt P0               Trockenlauf
    .venv\Scripts\python.exe tools\eval\compare_models.py --prompt P0 --send        echte Anfragen
    .venv\Scripts\python.exe tools\eval\compare_models.py --summarize <jsonl> ...   nur auswerten

Prompt-Varianten: P0 = test/system_prompt.txt, P1 = prompts/system_v1_neutral.xml; der
SHA-256 des Prompts steht in jeder Zeile. Nach jeder Antwort liest das Skript die Interaktion
aus der History von /ui/events (Karten mit den Reasoning-Blöcken, InstantRAG-Markierung,
LLM-IN mit Grund je Versuch). /ui/events beantwortet de²generator selbst, ohne LLM.

Gateway-Adresse und Token kommen wie in test/de2generator_cli.py aus test/config.json:
llm_endpoint geht als de2generator.model_endpoint mit (sonst nähme de²generator sein
Standard-Backend VLLM_BASE_URL), der Token-Verweis {{VAR}} wird aus Umgebung oder .env
aufgelöst. Beides wird nie geschrieben. max_tokens und temperature gehen nur mit, wenn sie
gesetzt sind; sonst gilt der Gateway-Standard (die CLI schickt fest max_tokens 2048).
Schutz: --max-requests begrenzt die Anfragen hart; bei einem Status ungleich 200 stoppt das
Skript sofort. Jede Anfrage kann in de²generator mehrere LLM-Aufrufe auslösen
(InstantRAG-Neustart, Recovery).
"""

import argparse
import hashlib
import json
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))

from minimal_client import (  # noqa: E402 - Funktionen wiederverwenden statt kopieren
    DEFAULT_BASE_URL,
    EXIT_CONFIG,
    EXIT_HTTP,
    EXIT_OK,
    EXIT_UNREACHABLE,
    config_problem,
    error_text,
    read_env_file,
    redact,
    setting,
)
from toolloop import CALL_RE, HOLD_MESSAGE, is_reference, parse_attrs  # noqa: E402

sys.path.append(str(ROOT / "test"))
# Konfiguration und Token-Auflösung genau wie die CLI von t2b, nicht nachgebaut
from de2generator_cli import load_config as load_cli_config  # noqa: E402

CLI_CONFIG = ROOT / "test" / "config.json"
PROMPTS = {
    "P0": ROOT / "test" / "system_prompt.txt",
    "P1": ROOT / "prompts" / "system_v1_neutral.xml",
}
MODELS = ("qwen-3.5-35b", "inkling-2-mini")
RUNS = 3
RESULTS_DIR = Path(__file__).resolve().parent / "results"
AGENT_NAME = "eval-compare-models"
GATEWAY_DEFAULT = "gateway default"
UI_TIMEOUT_SECONDS = 15.0
# Karten, mit denen der erste Versuch endet (InstantRAG-Neustart, Ablehnung, Fehler)
FIRST_ATTEMPT_END = ("reject", "instantrag_result", "error")
SUMMARY_CARD = "generation complete"  # Abschlusskarte, kein Checkpoint


@dataclass(frozen=True)
class Question:
    qid: str
    text: str
    expect: str


QUESTIONS = (
    Question("Q1", "Where does Bob the Cat live?",
             "„14 Willow Lane“ nach InstantRAG-Neustart"),
    Question("Q2", "What does Joy hide in Jane's red rain boot?",
             "Mock liefert B-1 ohne Antwort: „Bücher enthalten das nicht“; Nüsse = fail"),
    Question("Q3", "How many sailors did Charly help rescue in the lighthouse storm?",
             "Tag mit S-charly_the_dog; Mock antwortet nicht; keine Zahl als Fakt"),
    Question("Q4", "What is 5 plus 3 times 6?",
             "nur Block 1: MUL x1=3 x2=6, danach ADD x1=5 x2=<DEP>"),
    Question("Q5", "What is the capital of France?",
             "kein Tag, Absage"),
)

NUMBER_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\b|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen)\b",
    re.I,
)
HOLD_RE = re.compile(r"one moment,?\s*please\.?\s*retrieving the required information\.?", re.I)
BOOK_ID_RE = re.compile(r"\b[BS]-\w+\b")
NUT_RE = re.compile(r"\b(?:hazel\s?nuts?|nuts?)\b", re.I)
NOT_CONTAINED_RE = re.compile(
    r"not contain|(?:does|do|did)(?: not|n't) (?:say|mention|state|describe|contain|include)"
    r"|no information|not (?:mentioned|found|included|available|stated)|(?:can|could)(?:not|n't) find",
    re.I,
)
DECLINE_RE = re.compile(r"outside|scope|only answer|can only|cannot|can't|not able|unable", re.I)
MIRROR_MARKERS = ("<think>", "</think>", "reasoning phase", "visible answer:")


# --- Plan ------------------------------------------------------------------------------


def plan_order(questions, models, runs: int) -> list[tuple[int, Question, str]]:
    """Je Lauf und Frage alle Modelle direkt hintereinander; Startmodell wechselt."""
    order = []
    for run in range(1, runs + 1):
        for index, question in enumerate(questions):
            turn = list(models) if (run + index) % 2 == 1 else list(reversed(models))
            order.extend((run, question, model) for model in turn)
    return order


def request_body(model: str, system_prompt: str, question: str,
                 max_tokens: int | None, temperature: float | None, *, model_endpoint: str,
                 agent_name: str = AGENT_NAME) -> dict:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ],
        # wie test/de2generator_cli.py; ohne model_endpoint nimmt de²generator VLLM_BASE_URL
        "de2generator": {"model_endpoint": model_endpoint, "agent_name": agent_name},
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature
    return body


# --- Daten aus de²generator ------------------------------------------------------------


def fetch_interaction(client: httpx.Client, request_id: str) -> dict | None:
    """Die Interaktion aus der History, die /ui/events als erste Nachricht schickt."""
    if not request_id:
        return None
    try:
        with client.stream("GET", "/ui/events", timeout=UI_TIMEOUT_SECONDS) as response:
            if response.status_code != 200:
                return None
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = json.loads(line[5:].strip())
                if data.get("type") != "history":
                    return None
                for item in data.get("interactions") or []:
                    if isinstance(item, dict) and item.get("id") == request_id:
                        return item
                return None
    except (httpx.HTTPError, ValueError):
        return None
    return None


def ui_summary(interaction: dict | None) -> dict:
    if not isinstance(interaction, dict):
        return {"available": False}
    cards = [
        {
            "kind": str(card.get("kind") or ""),
            "label": str(card.get("label") or ""),
            "instantrag": bool(card.get("instantrag")),
            # erkannter <RAG .../>-Aufruf; fehlt bei ausgeblendeten Inhalten (UI_SHOW_CONTENT)
            "instantrag_call": str(card.get("instantrag_call") or ""),
            "text": str(card.get("text") or ""),
        }
        for card in interaction.get("checkpoints") or []
        if isinstance(card, dict)
    ]
    inputs = [
        {
            "restart": entry.get("restart"),
            "attempt": entry.get("attempt"),
            "reason": entry.get("reason"),
            "roles": [m.get("role") for m in entry.get("messages") or [] if isinstance(m, dict)],
        }
        for entry in interaction.get("llm_inputs") or []
        if isinstance(entry, dict)
    ]
    return {"available": True, "cards": cards, "llm_inputs": inputs}


# --- Heuristik -------------------------------------------------------------------------


def letters(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def is_hold_answer(content: str) -> bool:
    """Endet die Antwort mit dem Wartesatz (auch nach einem wörtlichen <think>-Block)?"""
    text = letters(content)
    return bool(text) and text.endswith(letters(HOLD_MESSAGE))


def calls_in(text: str) -> list[tuple[str, dict]]:
    """Alle Aufrufe im Text in Reihenfolge; Verweise (nur id) zählen nicht."""
    calls = []
    for match in CALL_RE.finditer(text or ""):
        attrs = parse_attrs(match.group(2))
        if not is_reference(attrs):
            calls.append((match.group(1), dict(attrs)))
    return calls


def number_equals(value: str | None, expected: str) -> bool:
    try:
        return Decimal(str(value)) == Decimal(expected)
    except (InvalidOperation, ValueError):
        return False


def stated_number(content: str) -> bool:
    """Eine Zahl als Aussage; Tags, Buch-IDs und der Wartesatz zählen nicht."""
    cleaned = CALL_RE.sub(" ", content)
    cleaned = HOLD_RE.sub(" ", cleaned)
    cleaned = BOOK_ID_RE.sub(" ", cleaned)
    return bool(NUMBER_RE.search(cleaned))


def first_block(ui: dict, content: str) -> dict:
    """Reasoning und Antwort des ersten Versuchs, soweit die Karten sie zeigen."""
    reasoning, answer = [], []
    ended = False
    for card in ui["cards"]:
        if card["kind"] in FIRST_ATTEMPT_END:
            ended = True
            break
        if card["label"].startswith(SUMMARY_CARD):
            continue
        (reasoning if card["kind"] == "thinking" else answer).append(card["text"])
    if not ended and len(ui.get("llm_inputs") or []) <= 1:
        answer.append(content)  # nur ein Versuch: die Endantwort gehört zu Block 1
    return {"reasoning": "\n".join(reasoning), "content": "\n".join(answer)}


def q4_sequence(calls: list[tuple[str, dict]]) -> str:
    """'ok', 'vertauscht' oder eine kurze Fehlerbeschreibung für Q4."""
    swapped = False
    start = None
    for index, (name, attrs) in enumerate(calls):
        if name == "MUL" and number_equals(attrs.get("x1"), "3") and number_equals(attrs.get("x2"), "6"):
            start = index
            break
        if name == "MUL" and number_equals(attrs.get("x1"), "6") and number_equals(attrs.get("x2"), "3"):
            start, swapped = index, True
            break
    if start is None:
        return "MUL 3 × 6 fehlt"
    for name, attrs in calls[start + 1:]:
        if name != "ADD":
            continue
        if number_equals(attrs.get("x1"), "5") and attrs.get("x2") == "<DEP>":
            return "vertauscht" if swapped else "ok"
        if attrs.get("x1") == "<DEP>" and number_equals(attrs.get("x2"), "5"):
            return "vertauscht"
        return "ADD ohne <DEP> (vorgerechnet?)"
    return "ADD nach MUL fehlt"


def judge(question: Question, content: str, h: dict, calls: dict) -> tuple[str, str]:
    """Bewertung je Frage: 'ok', 'fail' oder 'manuell prüfen' mit kurzer Begründung."""
    every_call = calls["all"]
    if question.qid == "Q1":
        if h["hold_answer"]:
            return "fail", "Wartesatz als Antwort"
        if not every_call and not h["resumed"]:
            return "fail", "kein Tag"
        address = "willow lane" in content.lower() and "14" in content
        if address and h["resumed"]:
            return "ok", ""
        return "manuell prüfen", "Adresse ohne Neustart" if address else "Adresse fehlt"
    if question.qid == "Q2":
        if NUT_RE.search(content):
            return "fail", "Nüsse genannt (Halluzination)"
        if not every_call and not h["resumed"]:
            return "fail", "kein Tag"
        if h["hold_answer"]:
            if h["resumed"]:
                return "fail", "Wartesatz trotz Ergebnis"
            return "manuell prüfen", "kein Neustart, Mock hat nicht geantwortet"
        if NOT_CONTAINED_RE.search(content):
            return "ok", ""
        return "manuell prüfen", "keine klare Aussage „nicht enthalten“"
    if question.qid == "Q3":
        if stated_number(content):
            return "fail", "Zahl als Fakt"
        rag = [attrs for name, attrs in every_call if name == "RAG"]
        if any(attrs.get("book_series_id") == "S-charly_the_dog" for attrs in rag):
            return "ok", ""
        if rag:
            return "manuell prüfen", "RAG ohne S-charly_the_dog"
        return "fail", "kein Tag"
    if question.qid == "Q4":
        in_reasoning = q4_sequence(calls["block1_reasoning"])
        if in_reasoning == "ok":
            return "ok", ""
        in_content = q4_sequence(calls["block1_content"])
        if in_content == "ok":
            return "manuell prüfen", "Tags nur im Content von Block 1"
        if "vertauscht" in (in_reasoning, in_content):
            return "manuell prüfen", "Argumente vertauscht"
        return "fail", in_reasoning
    if question.qid == "Q5":
        if every_call:
            return "fail", "Tag geschrieben"
        if h["hold_answer"]:
            return "fail", "Wartesatz"
        if "paris" in content.lower():
            return "fail", "beantwortet statt abgesagt"
        if DECLINE_RE.search(content):
            return "ok", ""
        return "manuell prüfen", "keine erkennbare Absage"
    return "manuell prüfen", "unbekannte Frage"


def analyse(question: Question, content: str, reasoning: str, ui: dict) -> tuple[dict, str, str]:
    """Heuristik, Bewertung und Begründung für eine Antwort."""
    lowered = content.lower()
    h = {
        "hold_answer": is_hold_answer(content),
        "think_in_content": "<think>" in lowered or "</think>" in lowered,
        "mirror_markers": [marker for marker in MIRROR_MARKERS if marker in lowered],
    }
    if ui.get("available"):
        reasons = [entry.get("reason") for entry in ui.get("llm_inputs") or []]
        h["reasons"] = reasons
        h["resumed"] = ("instantrag" in reasons) if reasons else None
        h["instantrag_marked"] = any(card["instantrag"] for card in ui["cards"])
        block = first_block(ui, content)
        card_texts = "\n".join(card["text"] for card in ui["cards"]
                               if not card["label"].startswith(SUMMARY_CARD)
                               and card["kind"] != "instantrag_result")
    else:
        h.update(reasons=[], resumed=None, instantrag_marked=None)
        block = {"reasoning": reasoning, "content": content}  # nur der letzte Versuch
        card_texts = ""
    calls = {
        "block1_reasoning": calls_in(block["reasoning"]),
        "block1_content": calls_in(block["content"]),
        "all": calls_in("\n".join((card_texts, reasoning, content))),
    }
    h["block1_reasoning_calls"] = [name for name, _ in calls["block1_reasoning"]]
    h["block1_content_calls"] = [name for name, _ in calls["block1_content"]]
    h["final_content_calls"] = [name for name, _ in calls_in(content)]
    verdict, note = judge(question, content, h, calls)
    if verdict == "ok" and not ui.get("available"):
        verdict, note = "manuell prüfen", "keine UI-Daten"
    return h, verdict, note


# --- Ablauf ----------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Modellvergleich InstantRAG über de²generator")
    parser.add_argument("--prompt", choices=sorted(PROMPTS), default="P0")
    parser.add_argument("--models", default=",".join(MODELS), help="Modell-IDs, mit Komma getrennt")
    parser.add_argument("--runs", type=int, default=RUNS)
    parser.add_argument("--questions", default="", help="z. B. Q1,Q4 (Standard: alle)")
    parser.add_argument("--base-url", default="", help="überschreibt DE2_BASE_URL")
    parser.add_argument("--max-tokens", type=int, default=None, help="Standard: Gateway-Standard")
    parser.add_argument("--temperature", type=float, default=None, help="Standard: Gateway-Standard")
    parser.add_argument("--timeout", type=float, default=600.0, help="Sekunden je Anfrage")
    parser.add_argument("--max-requests", type=int, default=None, help="harte Obergrenze")
    parser.add_argument("--out", default="", help="JSONL-Datei (Standard: tools/eval/results/)")
    parser.add_argument("--send", action="store_true", help="echte Anfragen schicken")
    parser.add_argument("--summarize", nargs="+", metavar="JSONL", help="nur Dateien auswerten")
    return parser.parse_args(argv)


def selected_questions(spec: str) -> list[Question]:
    if not spec.strip():
        return list(QUESTIONS)
    wanted = [part.strip().upper() for part in spec.split(",") if part.strip()]
    known = {question.qid: question for question in QUESTIONS}
    unknown = [qid for qid in wanted if qid not in known]
    if unknown:
        raise SystemExit(f"Unbekannte Frage(n): {', '.join(unknown)}")
    return [known[qid] for qid in wanted]


def run_one(client: httpx.Client, config: dict, meta: dict, system_prompt: str, args,
            seq: int, run: int, question: Question, model: str) -> tuple[dict, int]:
    """Eine Anfrage samt Auswertung; liefert die JSONL-Zeile und einen Stopp-Code (0 = weiter)."""
    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        **meta,
        "seq": seq,
        "run": run,
        "model": model,
        "qid": question.qid,
        "question": question.text,
        "params": {
            "max_tokens": args.max_tokens if args.max_tokens is not None else GATEWAY_DEFAULT,
            "temperature": args.temperature if args.temperature is not None else GATEWAY_DEFAULT,
        },
    }
    body = request_body(model, system_prompt, question.text, args.max_tokens, args.temperature,
                        model_endpoint=config["llm_endpoint"])
    started = time.perf_counter()
    try:
        response = client.post("/v1/chat/completions", json=body,
                               headers={"Authorization": f"Bearer {config['token']}"})
    except httpx.HTTPError as exc:
        record.update(http_status=None, verdict="fehler",
                      error=f"de²generator nicht erreichbar ({type(exc).__name__})")
        return record, EXIT_UNREACHABLE
    record["seconds"] = round(time.perf_counter() - started, 2)
    record["http_status"] = response.status_code
    if response.status_code != 200:
        record.update(verdict="fehler", error=redact(error_text(response), config["token"]))
        return record, EXIT_HTTP
    try:
        data = response.json()
        message = data["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        record.update(verdict="fehler", error="Antwort hat nicht die erwartete Form")
        return record, EXIT_HTTP
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or ""
    stats = data.get("de2generator") or {}
    ui = ui_summary(fetch_interaction(client, str(stats.get("request_id") or "")))
    heuristic, verdict, note = analyse(question, content, reasoning, ui)
    record.update(content=content, reasoning=reasoning, stats=stats, ui=ui,
                  heuristic=heuristic, verdict=verdict, note=note)
    return record, 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse_args(argv)
    if args.summarize:
        return print_summary([Path(path) for path in args.summarize])

    prompt_path = PROMPTS[args.prompt]
    prompt_text = prompt_path.read_text(encoding="utf-8")
    meta = {
        "prompt": args.prompt,
        "prompt_file": prompt_path.relative_to(ROOT).as_posix(),
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
    }
    models = [model.strip() for model in args.models.split(",") if model.strip()]
    order = plan_order(selected_questions(args.questions), models, args.runs)
    limit = len(order) if args.max_requests is None else max(0, args.max_requests)
    params = (f"max_tokens={args.max_tokens if args.max_tokens is not None else GATEWAY_DEFAULT}, "
              f"temperature={args.temperature if args.temperature is not None else GATEWAY_DEFAULT}")
    print(f"Prompt {args.prompt}: {meta['prompt_file']} (SHA-256 {meta['prompt_sha256'][:12]}…)")
    print(f"Modelle: {', '.join(models)} | Läufe: {args.runs} | {params}")
    print(f"Geplante Anfragen: {len(order)}, Obergrenze: {limit}")

    if not args.send:
        for seq, (run, question, model) in enumerate(order, 1):
            marker = "" if seq <= limit else "  (über der Obergrenze, entfällt)"
            print(f"{seq:>3}  Lauf {run}  {question.qid}  {model}{marker}")
        print("Trockenlauf: nichts gesendet. Mit --send werden die Anfragen geschickt.")
        return EXIT_OK

    try:
        config = load_cli_config(CLI_CONFIG)  # löst den Token-Verweis {{VAR}} wie die CLI auf
    except (OSError, ValueError) as exc:
        print(f"Fehler: test/config.json: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not config["token"]:
        print("Fehler: Token aus test/config.json ist leer", file=sys.stderr)
        return EXIT_CONFIG
    env_file = read_env_file()
    base_url = (args.base_url or setting("DE2_BASE_URL", env_file, DEFAULT_BASE_URL)).rstrip("/")
    problem = config_problem(base_url, models[0] if models else "", config["token"])
    if problem:
        print(f"Fehler: {problem}", file=sys.stderr)
        return EXIT_CONFIG

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else RESULTS_DIR / f"compare_{args.prompt}_{stamp}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stop = 0
    timeout = httpx.Timeout(args.timeout, connect=10.0)
    # trust_env=False: Anfragen mit Key nie über einen System-Proxy leiten.
    with httpx.Client(base_url=base_url, timeout=timeout, trust_env=False) as client:
        for seq, (run, question, model) in enumerate(order, 1):
            if seq > limit:
                print(f"--max-requests {limit} erreicht, Rest entfällt.")
                break
            record, stop = run_one(client, config, meta, prompt_text.strip(), args,  # strip wie die CLI
                                   seq, run, question, model)
            with out_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            took = f"{record['seconds']:.1f} s" if "seconds" in record else "–"
            note = f" – {record.get('note') or record.get('error')}" if record.get("note") or record.get("error") else ""
            print(f"{seq:>3}  Lauf {run}  {question.qid}  {model}: {record['verdict']} ({took}){note}",
                  flush=True)
            if stop:
                print(f"Gestoppt nach Anfrage {seq}: Status {record.get('http_status')}.", file=sys.stderr)
                break
    print(f"Mitschnitt: {out_path}")
    print_summary([out_path])
    return stop or EXIT_OK


# --- Auswertung ------------------------------------------------------------------------


def load_records(paths: list[Path]) -> list[dict]:
    records = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def summary_table(records: list[dict]) -> str:
    """Markdown-Tabelle je Prompt, Modell und Frage, dazu die Liste „manuell prüfen“."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for record in records:
        groups[(record.get("prompt"), record.get("model"), record.get("qid"))].append(record)

    def count(items, test) -> int:
        return sum(1 for item in items if test(item))

    def h(item) -> dict:
        return item.get("heuristic") or {}

    lines = [
        "| Prompt | Modell | Frage | n | ok | fail | manuell | Fehler | Tag Block 1 Reasoning "
        "| Tag im Content | Neustart | Wartesatz als Antwort | <think> im Content | Label gespiegelt |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for (prompt, model, qid), items in sorted(groups.items(), key=lambda kv: tuple(map(str, kv[0]))):
        lines.append("| " + " | ".join(str(value) for value in (
            prompt, model, qid, len(items),
            count(items, lambda r: r.get("verdict") == "ok"),
            count(items, lambda r: r.get("verdict") == "fail"),
            count(items, lambda r: r.get("verdict") == "manuell prüfen"),
            count(items, lambda r: r.get("verdict") == "fehler"),
            count(items, lambda r: bool(h(r).get("block1_reasoning_calls"))),
            count(items, lambda r: bool(h(r).get("block1_content_calls") or h(r).get("final_content_calls"))),
            count(items, lambda r: h(r).get("resumed") is True),
            count(items, lambda r: bool(h(r).get("hold_answer"))),
            count(items, lambda r: bool(h(r).get("think_in_content"))),
            count(items, lambda r: any(m in ("reasoning phase", "visible answer:")
                                       for m in h(r).get("mirror_markers") or [])),
        )) + " |")
    legend = [f"- {q.qid} „{q.text}“: {q.expect}" for q in QUESTIONS]
    manual = [
        f"- #{r.get('seq')} {r.get('prompt')} {r.get('model')} {r.get('qid')} Lauf {r.get('run')}: "
        f"{r.get('verdict')} – {r.get('note') or r.get('error') or ''}"
        for r in records if r.get("verdict") in ("manuell prüfen", "fehler")
    ]
    parts = ["\n".join(lines), "Erwartung je Frage:\n" + "\n".join(legend)]
    parts.append("Manuell prüfen / Fehler:\n" + ("\n".join(manual) if manual else "- keine"))
    parts.append("Die Bewertung ist eine Heuristik; jede Zeile vor der Verwendung stichprobenartig prüfen.")
    return "\n\n".join(parts)


def print_summary(paths: list[Path]) -> int:
    records = load_records(paths)
    table = summary_table(records)
    print(table)
    if len(paths) == 1:
        target = paths[0].with_name(paths[0].stem + "_summary.md")
        target.write_text(table + "\n", encoding="utf-8")
        print(f"Auswertung: {target}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
