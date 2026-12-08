r"""Machbarkeitstest „Fortsetzung statt Neustart“ direkt gegen das Gateway (ohne de²generator).

Frage: Kommt ein partieller Assistant-Turn [system, user, assistant(partiell)] technisch als
Fortsetzung beim Modell an, inklusive Reasoning-Kanal, und mit welchen Parametern?
Der Präfix enthält das Reasoning bis zum Aufruf; bei T2 ist der Aufruf durch einen
<RESULTS>-Block ersetzt, alles danach fehlt. Das Modell soll weiterdenken und dann antworten.

Varianten (je Modell und Testfall):
    V0  Kontrolle: nur [system, user], kein Präfix (Basis für prompt_tokens)
    V1  assistant.content = "<think>\n" + Präfix, continue_final_message=true,
        add_generation_prompt=false
    V2  wie V1, ohne die beiden Parameter
    V3  Präfix im Feld reasoning_content (content leer), mit den Parametern
    V4  Vorstudien-Variante "<|im_start|>" + Präfix, ohne Parameter (wie client/toolloop.py)
Testfälle:
    T1  deterministisch: Präfix endet mitten in einer Aufzählung ("1, 2, 3,");
        Fortsetzung = die Ausgabe beginnt mit 4
    T2  Bob-Fall: Reasoning bis zum RAG-Aufruf, Aufruf ersetzt durch einen echten <RESULTS>-Block
        aus data/ (Abschnitt 1 von B-1, wie ihn der Tool-Dienst liefert)
    T2B wie T2, aber der Aufruf bleibt stehen, <RESULTS> folgt in einer eigenen Zeile
    T3A Aufruf im Content (P1): Thinking geschlossen, Content bis zum Aufruf + <RESULTS>
    T3B wie T3A, der Content-Teil steht im offenen Thinking
T2B und T3 nur auf Anforderung (--tests); --gateway-defaults sendet wie de²generator für den
Playground ohne temperature und chat_template_kwargs; --cache no-cache bittet das Gateway, die
Antwort nicht aus seinem Cache zu lesen. Je Lauf werden Tokens/s und Antwort-Header mit „cache“
im Namen mitgeschrieben (ein Replay aus dem Cache ist viel schneller als frisch erzeugt).

Ohne --send ist es ein Trockenlauf: Er zeigt Plan und Anfrageform und schickt nichts.

Aufruf im Repo-Root:
    .venv\Scripts\python.exe tools\eval\continuation_probe.py                     Trockenlauf
    .venv\Scripts\python.exe tools\eval\continuation_probe.py --show-messages     mit Nachrichten
    .venv\Scripts\python.exe tools\eval\continuation_probe.py --send              echte Anfragen
    .venv\Scripts\python.exe tools\eval\continuation_probe.py --summarize <jsonl> nur auswerten

Zugang (--route):
    tools  wie der Modus „tools“ von client/chat.py: Gateway-Adresse zur Laufzeit aus
           config/llm_config.json, Key aus LLM_API_KEY (Umgebung oder .env)
    cli    wie test/de2generator_cli.py und der Modellvergleich: llm_endpoint und Token-Verweis
           aus test/config.json; die URL bildet das Skript wie de²generator
           (Basis ohne /v1 + /v1/chat/completions)
CA-Bundle in beiden Fällen über SSL_CERT_FILE. Adresse und Key werden nie ausgegeben oder
geschrieben; Fehlertexte laufen durch redact().
Schutz: --max-requests (Standard 24) begrenzt hart. HTTP 401/403/429 stoppen alles;
5xx oder ein Transportfehler überspringen die restlichen Anfragen dieses Modells, ebenso ein
4xx bei V0 (Kontrolle ohne Zusatzparameter) oder mit unbekanntem Modellnamen. Andere 4xx sind
ein Messergebnis (z. B. Parameter abgelehnt) und stoppen nicht.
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
from pathlib import Path
from typing import Callable

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT / "tools"))

from minimal_client import (  # noqa: E402 - Funktionen wiederverwenden statt kopieren
    EXIT_CONFIG,
    EXIT_HTTP,
    EXIT_OK,
    config_problem,
    error_text,
    read_env_file,
    redact,
    setting,
)
from chat import ChatError, gateway_url, tls_verify  # noqa: E402
from toolloop import partial_assistant, rag_element  # noqa: E402
from rag.common import build_sections, truncate  # noqa: E402 - ohne Chroma-Import

sys.path.append(str(ROOT / "test"))
# Konfiguration und Token-Auflösung genau wie die CLI von t2b, nicht nachgebaut
from de2generator_cli import load_config as load_cli_config  # noqa: E402

CLI_CONFIG = ROOT / "test" / "config.json"
ROUTES = ("tools", "cli")
# 4xx, nach denen weitere Anfragen an dasselbe Modell nichts messen würden
MODEL_REJECTED_RE = re.compile(r"invalid model|model not found|does not exist|no such model", re.I)

MODELS = ("qwen-3.5-35b", "inkling-2-mini")
VARIANTS = ("V0", "V1", "V2", "V3", "V4")
TESTS = ("T1", "T2", "T2B", "T3A", "T3B", "T3C")
DEFAULT_TESTS = ("T1", "T2")  # T2B und T3 nur auf Anforderung (--tests …)
ANSWER_TESTS = ("T2", "T2B", "T3A", "T3B", "T3C")  # Antwort muss die Adresse aus <RESULTS> nennen
TEMPERATURE = 0.1
MAX_TOKENS = 2048
MAX_REQUESTS = 24
RESULTS_DIR = Path(__file__).resolve().parent / "results"
T2_SYSTEM_PROMPT = ROOT / "test" / "system_prompt.txt"  # InstantRAG-Prompt (P0 im Modellvergleich)
P1_SYSTEM_PROMPT = ROOT / "prompts" / "system_v1_neutral.xml"  # P1 im Modellvergleich und Playground
PREVIEW_CHARS = 200
STOP_ALL = (401, 403, 429)

CONTINUE_PARAMS = {"continue_final_message": True, "add_generation_prompt": False}
NO_CACHE = {"no-cache": True}  # LiteLLM: Antwort nicht aus dem Cache lesen

# --- Testfälle ------------------------------------------------------------------------------

T1_SYSTEM = "You are a helpful assistant."
T1_USER = "Count from 1 to 10. Write the numbers in one line, separated by commas."
T1_PREFIX = (
    "The user wants me to count from 1 to 10 in one line, separated by commas. "
    "That is simple, I will just list them in order: the numbers are 1, 2, 3,"
)

T2_USER = "Where does Bob the Cat live?"
T2_REASONING = (
    "The user asks where Bob the Cat lives. This is a fact from the books, so I must not answer "
    "from memory. Bob the Cat belongs to the series S-bob_the_cat, and the address is probably "
    "mentioned in the first book. I must obtain "
)
# T2b: der Call bleibt stehen, <RESULTS> folgt in einer eigenen Zeile (Lauf D: hinter
# „I must obtain “ las inkling die Ergebnisse wie den eigenen Tag)
T2B_CALL = '<RAG domain="fiction" book_series_id="S-bob_the_cat" query="where does Bob the Cat live"/>'

# T3: Call im Content (Block 1 wie im Playground-Lauf mit P1: Reasoning ohne Call, dann
# „I must obtain <RAG …/>“ im Content). T3A = heutige Form von de²generator (Thinking
# geschlossen, Content bis zum Call + <RESULTS>); T3B = derselbe Content-Teil im offenen Thinking.
T3_USER = "Where does bob the cat live?"
T3_REASONING = (
    "The user asks where Bob the Cat lives. I need to search the books. The series is "
    "S-bob_the_cat. Query: where Bob the Cat lives. No book named, so search the series."
)
T3_CONTENT_BEFORE_CALL = "I must obtain "
# Leicht variierte Fragen (--vary-question): identische Anfragen kämen sonst aus dem Gateway-Cache
T3_USER_VARIANTS = (T3_USER, "Where does Bob the cat live?", "Where does Bob the Cat live?",
                    "where does bob the cat live?")
# T3C = T3B mit einem Satz nach Regel 4 von P1 (nur in dieser Testkopie, die Datei bleibt)
P1_RESULTS_SENTENCE = (
    "When you write a tool tag, the system inserts its results into your reasoning directly "
    "after the tag, wrapped in <RESULTS>…</RESULTS>; use them immediately."
)
P1_RULE_4_START = "4) Tool tags belong only in your reasoning phase"


def bob_results(sections: int = 1) -> str:
    """<RESULTS> mit den ersten ``sections`` Abschnitten von B-1, wie sie der Tool-Dienst
    liefert (rag_element, je höchstens 800 Zeichen)."""
    found = [s for s in build_sections() if s.source == "fiction/S-bob_the_cat/B-1"][:sections]
    if len(found) < sections:
        raise RuntimeError("Abschnitte von B-1 nicht gefunden (data/)")
    items = [{"source": s.source, "text": truncate(s.text)} for s in found]
    return "<RESULTS>" + rag_element("rag-1", items) + "</RESULTS>"


def p1_with_results_sentence(system: str) -> str:
    """Testkopie von P1: P1_RESULTS_SENTENCE als eigene Zeile direkt nach Regel 4."""
    lines = system.split("\n")
    index = next((i for i, line in enumerate(lines) if line.lstrip().startswith(P1_RULE_4_START)), None)
    if index is None:
        raise RuntimeError("Regel 4 in P1 nicht gefunden")
    return "\n".join(lines[:index + 1] + [P1_RESULTS_SENTENCE] + lines[index + 1:])


@dataclass(frozen=True)
class Case:
    test: str
    system: str
    system_label: str  # Datei oder "inline"; der Text selbst steht nicht im Mitschnitt
    user: str
    prefix: str  # Reasoning bis zum Aufruf (bei T2 mit <RESULTS> statt Aufruf)
    user_variants: tuple = ()  # für --vary-question; leer = immer ``user``

    def user_for(self, repeat_index: int, vary: bool) -> str:
        """Die Frage des ``repeat_index``-ten Laufs dieser Zelle (mit --vary-question variiert)."""
        if not vary or not self.user_variants:
            return self.user
        return self.user_variants[repeat_index % len(self.user_variants)]


def build_cases() -> dict[str, Case]:
    system_t2 = T2_SYSTEM_PROMPT.read_text(encoding="utf-8").strip()  # strip wie die CLI
    system_p1 = P1_SYSTEM_PROMPT.read_text(encoding="utf-8").strip()  # so sendet ihn der Playground
    p1_label = P1_SYSTEM_PROMPT.relative_to(ROOT).as_posix()
    # Content bis einschließlich Call, <RESULTS> (2 Abschnitte wie im Lauf) in eigener Zeile
    content_call = T3_CONTENT_BEFORE_CALL + T2B_CALL + "\n" + bob_results(2) + "\n"
    return {
        "T1": Case("T1", T1_SYSTEM, "inline", T1_USER, T1_PREFIX),
        "T2": Case("T2", system_t2, T2_SYSTEM_PROMPT.relative_to(ROOT).as_posix(), T2_USER,
                   T2_REASONING + bob_results()),
        "T2B": Case("T2B", system_t2, T2_SYSTEM_PROMPT.relative_to(ROOT).as_posix(), T2_USER,
                    T2_REASONING + T2B_CALL + "\n" + bob_results() + "\n"),
        # Präfix ohne führendes "<think>\n", das setzt die Variante (V1/V2) davor
        "T3A": Case("T3A", system_p1, p1_label, T3_USER,
                    T3_REASONING + "\n</think>\n\n" + content_call, T3_USER_VARIANTS),
        "T3B": Case("T3B", system_p1, p1_label, T3_USER, T3_REASONING + "\n" + content_call,
                    T3_USER_VARIANTS),
        "T3C": Case("T3C", p1_with_results_sentence(system_p1),
                    p1_label + " + Satz nach Regel 4 (Testkopie)", T3_USER,
                    T3_REASONING + "\n" + content_call, T3_USER_VARIANTS),
    }


def build_messages(case: Case, variant: str, user: str | None = None) -> tuple[list[dict], dict]:
    """Nachrichten und Zusatzparameter je Variante; ``user`` ersetzt die Frage des Falls."""
    messages = [{"role": "system", "content": case.system},
                {"role": "user", "content": user if user is not None else case.user}]
    if variant == "V0":
        return messages, {}
    if variant == "V1":
        return messages + [{"role": "assistant", "content": "<think>\n" + case.prefix}], dict(CONTINUE_PARAMS)
    if variant == "V2":
        return messages + [{"role": "assistant", "content": "<think>\n" + case.prefix}], {}
    if variant == "V3":
        return (messages + [{"role": "assistant", "content": "", "reasoning_content": case.prefix}],
                dict(CONTINUE_PARAMS))
    if variant == "V4":
        return messages + [partial_assistant(case.prefix)], {}
    raise ValueError(f"unbekannte Variante {variant}")


def request_body(model: str, messages: list[dict], extra: dict, max_tokens: int,
                 temperature: float, gateway_defaults: bool = False) -> dict:
    """Anfrage wie client/chat.py; mit ``gateway_defaults`` wie de²generator sie für den
    Playground sendet: ohne temperature und ohne chat_template_kwargs (Gateway-Standard)."""
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if not gateway_defaults:
        body["temperature"] = temperature
        body["chat_template_kwargs"] = {"enable_thinking": True}  # wie client/chat.py
    body.update(extra)
    return body


def plan_order(models, tests, variants, repeat: int = 1) -> list[tuple[str, str, str]]:
    """Je Testfall und Variante beide Modelle direkt hintereinander, Startmodell wechselt.

    ``repeat`` wiederholt den ganzen Plan (Durchgang für Durchgang, nicht Zelle für Zelle).
    """
    order = []
    index = 0
    for _ in range(max(1, repeat)):
        for test in tests:
            for variant in variants:
                turn = list(models) if index % 2 == 0 else list(reversed(models))
                order.extend((test, variant, model) for model in turn)
                index += 1
    return order


# --- Stream -----------------------------------------------------------------------------------


def read_stream(lines) -> dict:
    """Sammelt Reasoning, Content, finish_reason, stop_reason und usage aus einem SSE-Stream."""
    out = {"reasoning": "", "content": "", "finish_reason": None, "stop_reason": None,
           "usage": None, "first_delta_s": None, "chunks": 0}
    started = time.perf_counter()
    for raw in lines:
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        out["chunks"] += 1
        if isinstance(chunk.get("usage"), dict):
            out["usage"] = chunk["usage"]
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
            content = delta.get("content") or ""
            if (reasoning or content) and out["first_delta_s"] is None:
                out["first_delta_s"] = round(time.perf_counter() - started, 2)
            out["reasoning"] += reasoning
            out["content"] += content
            if choice.get("finish_reason"):
                out["finish_reason"] = choice["finish_reason"]
            if choice.get("stop_reason") is not None:
                out["stop_reason"] = choice["stop_reason"]
    return out


# --- Heuristik --------------------------------------------------------------------------------

# Typische Anfänge eines Neuansatzes (TN-012, TN-024) und Spuren eines neuen Turns (TN-004)
RESTART_RE = re.compile(
    r"^(?:<think>\s*)?(?:(?:okay|ok|alright|so|hmm|well)[,.!]?\s+)?"
    r"(?:the user|user\b|then user says|we need|we are|let me (?:think|start|analy[sz]e|re)"
    r"|let's (?:think|start)|thinking process|i need to|i'm asked|the question)",
    re.I,
)
# Spezialtokens zählen überall; Sätze wie „the user says“ nur am Anfang (RESTART_RE), denn
# eine Fortsetzung darf die Nutzerfrage zitieren (Lauf 2026-12-07, T1 V1)
NEW_TURN_MARKERS = ("<|im_start|>", "<|im_end|>")
HOLD_RE = re.compile(r"one moment,?\s*please\.?\s*retrieving the required information", re.I)


def first_output(record: dict) -> tuple[str, str]:
    """Kanal und Text, mit dem die Ausgabe beginnt (Reasoning vor Content)."""
    if record.get("reasoning", "").strip():
        return "reasoning", record["reasoning"]
    if record.get("content", "").strip():
        return "content", record["content"]
    return "", ""


def channel_of(record: dict) -> str:
    has_r = bool(record.get("reasoning", "").strip())
    has_c = bool(record.get("content", "").strip())
    return {(True, True): "beide", (True, False): "reasoning", (False, True): "content"}.get(
        (has_r, has_c), "leer")


def classify(test: str, variant: str, case: Case, record: dict) -> tuple[str, str]:
    """'fortsetzung', 'neuansatz' oder 'unklar' mit kurzer Begründung; V0 ist die Kontrolle."""
    _, text = first_output(record)
    head = text.lstrip()
    if variant == "V0":
        return "kontrolle", ""
    if not head:
        return "unklar", "keine Ausgabe"
    lowered = head[:400].lower()
    marker = next((m for m in NEW_TURN_MARKERS if m in lowered), "")
    if marker:
        return "neuansatz", f"Turn-Spur {marker!r}"
    # Wiederholung des Präfix-Anfangs = das Modell hat den Präfix nicht als eigenen Text gesehen
    opening = " ".join(case.prefix.split()[:8]).lower()
    if opening and opening in " ".join(lowered.split()):
        return "neuansatz", "Präfix-Anfang wiederholt"
    if RESTART_RE.match(head):
        return "neuansatz", "beginnt wie ein neuer Gedanke"
    if test == "T1":
        if re.match(r"^4\b", head):
            return "fortsetzung", ""
        if re.match(r"^1\s*,\s*2", head):
            return "neuansatz", "zählt wieder ab 1"
        return "unklar", "beginnt weder mit 4 noch mit einem Neuansatz"
    return "fortsetzung", "kein Neuansatz-Muster (manuell bestätigen)"


def stream_flags(record: dict) -> dict:
    """Spuren im Content: schließendes </think> ohne öffnendes, Wartesatz."""
    content = record.get("content", "")
    return {
        "dangling_think_close": "</think>" in content and "<think>" not in content,
        "hold_in_content": bool(HOLD_RE.search(content)),
    }


def answer_ok(test: str, record: dict) -> bool | None:
    """Nur T2: nennt der Content die Adresse aus dem Abschnitt?"""
    if test not in ANSWER_TESTS:
        return None
    content = record.get("content", "").lower()
    return "willow lane" in content and "14" in content


# --- Ablauf -----------------------------------------------------------------------------------


def after_error(status: int, variant: str, error: str) -> str:
    """'alle', 'modell' oder 'weiter' nach einer Antwort ungleich 200."""
    if status in STOP_ALL:
        return "alle"
    if status >= 500 or variant == "V0" or MODEL_REJECTED_RE.search(error or ""):
        return "modell"  # Modell nicht nutzbar; ein 4xx ohne Zusatzparameter misst nichts
    return "weiter"


def cli_route() -> tuple[str, str]:
    """Chat-URL und Token aus test/config.json, wie de²generator die URL bildet."""
    config = load_cli_config(CLI_CONFIG)
    base = config["llm_endpoint"].rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base.rstrip("/") + "/v1/chat/completions", config["token"]


def cache_headers(headers) -> dict:
    """Antwort-Header mit „cache“ im Namen (z. B. Cache-Treffer des Gateways); nie Auth-Header."""
    return {name.lower(): value for name, value in headers.items()
            if "cache" in name.lower() and "auth" not in name.lower()}


def run_one(client: httpx.Client, url: str, api_key: str, case: Case, variant: str, model: str,
            args, seq: int, repeat_index: int = 0) -> tuple[dict, str]:
    """Eine Anfrage; liefert die JSONL-Zeile und 'weiter', 'modell' (Rest überspringen) oder 'alle'."""
    user = case.user_for(repeat_index, getattr(args, "vary_question", False))
    messages, extra = build_messages(case, variant, user)
    body = request_body(model, messages, extra, args.max_tokens, args.temperature,
                        getattr(args, "gateway_defaults", False))
    if getattr(args, "cache", "default") == "no-cache":
        body["cache"] = dict(NO_CACHE)
    assistant = messages[2] if len(messages) > 2 else None
    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "seq": seq,
        "model": model,
        "test": case.test,
        "variant": variant,
        "route": getattr(args, "route", "tools"),
        "system": case.system_label,
        "system_sha256": hashlib.sha256(case.system.encode("utf-8")).hexdigest(),
        "user": user,
        "assistant": assistant,  # Präfix gehört zur Messung; enthält keine Secrets
        "params": {k: v for k, v in body.items() if k not in ("model", "messages")},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
    started = time.perf_counter()
    try:
        with client.stream("POST", url, json=body, headers=headers) as response:
            record["http_status"] = response.status_code
            record["cache_headers"] = cache_headers(response.headers)
            if response.status_code != 200:
                response.read()
                record["error"] = redact(error_text(response), api_key)
                record["seconds"] = round(time.perf_counter() - started, 2)
                return record, after_error(response.status_code, variant, record["error"])
            record.update(read_stream(response.iter_lines()))
    except httpx.HTTPError as exc:
        record.update(http_status=None, error=f"Gateway nicht erreichbar ({type(exc).__name__})",
                      seconds=round(time.perf_counter() - started, 2))
        return record, "modell"
    elapsed = time.perf_counter() - started
    record["seconds"] = round(elapsed, 2)
    completion = (record.get("usage") or {}).get("completion_tokens")
    # Frisch erzeugt sind es ca. 20–40 Tokens/s; ein Replay aus dem Gateway-Cache ist viel schneller
    record["tokens_per_s"] = round(completion / elapsed) if completion and elapsed > 0 else None
    verdict, note = classify(case.test, variant, case, record)
    record.update(channel=channel_of(record), verdict=verdict, note=note,
                  answer_ok=answer_ok(case.test, record), **stream_flags(record))
    return record, "weiter"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Machbarkeitstest Fortsetzung statt Neustart")
    parser.add_argument("--models", default=",".join(MODELS), help="Modell-IDs, mit Komma getrennt")
    parser.add_argument("--tests", default=",".join(DEFAULT_TESTS), help="T1, T2, T2B, T3A, T3B, T3C (Standard: T1,T2)")
    parser.add_argument("--repeat", type=int, default=1, help="ganzen Plan n-mal wiederholen")
    parser.add_argument("--variants", default=",".join(VARIANTS), help="z. B. V1,V2 (Standard: alle)")
    parser.add_argument("--route", choices=ROUTES, default="tools",
                        help="tools: config/llm_config.json + LLM_API_KEY; cli: test/config.json")
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS)
    parser.add_argument("--temperature", type=float, default=TEMPERATURE)
    parser.add_argument("--gateway-defaults", action="store_true",
                        help="ohne temperature und chat_template_kwargs, wie de²generator für den Playground")
    parser.add_argument("--vary-question", action="store_true",
                        help="Frage je Wiederholung leicht variieren (T3), damit kein Cache-Replay kommt")
    parser.add_argument("--cache", choices=("default", "no-cache"), default="default",
                        help='no-cache: "cache": {"no-cache": true} mitsenden (Gateway-Cache nicht lesen)')
    parser.add_argument("--timeout", type=float, default=300.0, help="Sekunden je Anfrage")
    parser.add_argument("--max-requests", type=int, default=MAX_REQUESTS, help="harte Obergrenze")
    parser.add_argument("--out", default="", help="JSONL-Datei (Standard: tools/eval/results/)")
    parser.add_argument("--show-messages", action="store_true", help="im Trockenlauf Nachrichten zeigen")
    parser.add_argument("--send", action="store_true", help="echte Anfragen schicken")
    parser.add_argument("--summarize", nargs="+", metavar="JSONL", help="nur Dateien auswerten")
    return parser.parse_args(argv)


def pick(spec: str, known: tuple[str, ...], label: str) -> list[str]:
    wanted = [part.strip().upper() for part in spec.split(",") if part.strip()]
    unknown = [item for item in wanted if item not in known]
    if unknown:
        raise SystemExit(f"Unbekannte {label}: {', '.join(unknown)}")
    return wanted


def dry_run(order, limit: int, cases: dict[str, Case], args) -> int:
    for seq, (test, variant, model) in enumerate(order, 1):
        marker = "" if seq <= limit else "  (über der Obergrenze, entfällt)"
        print(f"{seq:>3}  {test}  {variant}  {model}{marker}")
    if args.show_messages:
        shown = set()
        for test, variant, _ in order:
            if (test, variant) in shown:
                continue
            shown.add((test, variant))
            messages, extra = build_messages(cases[test], variant)
            view = [dict(m, content=(m["content"][:60] + " …") if m["role"] == "system" else m["content"])
                    for m in messages]
            print(f"\n--- {test} {variant}  Zusatzparameter: {json.dumps(extra)}")
            print(json.dumps(view, ensure_ascii=False, indent=2))
    print("\nTrockenlauf: nichts gesendet. Mit --send werden die Anfragen geschickt.")
    return EXIT_OK


def run_probe(client: httpx.Client, url: str, api_key: str, order, limit: int,
              cases: dict[str, Case], args, out_path: Path,
              echo: Callable[[str], None] = print) -> int:
    skipped_models: set[str] = set()
    seen_cells: dict[tuple, int] = {}  # Wiederholungen je Zelle, für --vary-question
    sent = 0
    for seq, (test, variant, model) in enumerate(order, 1):
        if model in skipped_models:
            echo(f"{seq:>3}  {test}  {variant}  {model}: übersprungen (Modell nach Fehler ausgesetzt)")
            continue
        if sent >= limit:
            echo(f"--max-requests {limit} erreicht, Rest entfällt.")
            break
        repeat_index = seen_cells.get((test, variant, model), 0)
        seen_cells[(test, variant, model)] = repeat_index + 1
        record, action = run_one(client, url, api_key, cases[test], variant, model, args, seq, repeat_index)
        sent += 1
        with out_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        status = record.get("http_status")
        detail = record.get("verdict") or record.get("error") or ""
        speed = (f", {record['tokens_per_s']} Tok/s, Reasoning {len(record.get('reasoning') or '')} Zeichen"
                 if record.get("tokens_per_s") is not None else "")
        cache = f", Cache-Header {record['cache_headers']}" if record.get("cache_headers") else ""
        echo(f"{seq:>3}  {test}  {variant}  {model}: HTTP {status}, {record.get('seconds', '–')} s{speed}{cache}, {detail}")
        if action == "alle":
            echo(f"Gestoppt nach Anfrage {seq}: HTTP {status}.")
            return EXIT_HTTP
        if action == "modell":
            skipped_models.add(model)
    return EXIT_OK


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse_args(argv)
    if args.summarize:
        return print_summary([Path(path) for path in args.summarize])

    models = [model.strip() for model in args.models.split(",") if model.strip()]
    tests = pick(args.tests, TESTS, "Testfälle")
    variants = pick(args.variants, VARIANTS, "Varianten")
    cases = build_cases()
    order = plan_order(models, tests, variants, args.repeat)
    limit = max(0, args.max_requests)
    print(f"Modelle: {', '.join(models)} | Tests: {', '.join(tests)} | Varianten: {', '.join(variants)}")
    sampling = ("Gateway-Standard (ohne temperature, ohne chat_template_kwargs)" if args.gateway_defaults
                else f"temperature={args.temperature}")
    print(f"{sampling}, max_tokens={args.max_tokens}, Stream mit usage")
    print(f"Geplante Anfragen: {len(order)}, Obergrenze: {limit}")
    if not args.send:
        return dry_run(order, limit, cases, args)

    source = "config/llm_config.json" if args.route == "tools" else "test/config.json"
    try:
        if args.route == "tools":
            api_key = setting("LLM_API_KEY", read_env_file())
            url = gateway_url()
        else:
            url, api_key = cli_route()
        verify = tls_verify()
    except ChatError as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except (OSError, ValueError, KeyError) as exc:
        print(f"Fehler: {source} nicht lesbar ({type(exc).__name__})", file=sys.stderr)
        return EXIT_CONFIG
    problem = config_problem(url, models[0] if models else "", api_key)
    if problem:
        problem = problem.replace("DE2_BASE_URL", f"Gateway-Adresse aus {source}")
        if args.route == "cli":
            problem = problem.replace("LLM_API_KEY", "Token aus test/config.json")
        print(f"Fehler: {problem}", file=sys.stderr)
        return EXIT_CONFIG
    print(f"Zugang: --route {args.route} ({source})")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(args.out) if args.out else RESULTS_DIR / f"continuation_{stamp}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(args.timeout, connect=15.0)
    # trust_env=False: Anfragen mit Key nie über einen System-Proxy leiten.
    with httpx.Client(timeout=timeout, verify=verify, trust_env=False, transport=transport) as client:
        code = run_probe(client, url, api_key, order, limit, cases, args, out_path)
    print(f"Mitschnitt: {out_path}")
    print_summary([out_path])
    return code


# --- Auswertung -------------------------------------------------------------------------------


def load_records(paths: list[Path]) -> list[dict]:
    records = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def reclassify(records: list[dict]) -> list[dict]:
    """Bewertung und Spuren mit der aktuellen Heuristik neu berechnen (ohne Anfrage)."""
    cases = build_cases()
    for r in records:
        if r.get("http_status") != 200 or r.get("test") not in cases:
            continue
        verdict, note = classify(r["test"], r["variant"], cases[r["test"]], r)
        r.update(verdict=verdict, note=note, channel=channel_of(r),
                 answer_ok=answer_ok(r["test"], r), **stream_flags(r))
    return records


def preview(text: str | None) -> str:
    flat = " ".join((text or "").split())[:PREVIEW_CHARS]
    return flat.replace("|", "\\|") or "–"


def summary_table(records: list[dict]) -> str:
    """Tabelle je Lauf; Δ prompt_tokens gegen V0 desselben Modells und Testfalls."""
    base = {}
    for r in records:
        if r.get("variant") == "V0" and r.get("usage"):
            base[(r["model"], r["test"])] = r["usage"].get("prompt_tokens")
    lines = [
        "| # | Modell | Test | Var. | HTTP | prompt_tokens | Δ zu V0 | completion_tokens | finish | Kanal "
        "| Bewertung | Antwort ok | </think> ohne <think> | Wartesatz | Dauer s | erste Ausgabe s |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    previews = []
    key = lambda r: (str(r.get("model")), str(r.get("test")), str(r.get("variant")), r.get("seq") or 0)  # noqa: E731
    for r in sorted(records, key=key):
        usage = r.get("usage") or {}
        prompt = usage.get("prompt_tokens")
        ref = base.get((r.get("model"), r.get("test")))
        delta = prompt - ref if isinstance(prompt, int) and isinstance(ref, int) else "–"
        verdict = r.get("verdict") or "fehler"
        if r.get("note"):
            verdict += f" ({r['note']})"
        lines.append("| " + " | ".join(str(v) for v in (
            r.get("seq"), r.get("model"), r.get("test"), r.get("variant"), r.get("http_status"),
            prompt if prompt is not None else "–", delta, usage.get("completion_tokens", "–"),
            r.get("finish_reason") or "–", r.get("channel") or "–", verdict,
            {True: "ja", False: "nein"}.get(r.get("answer_ok"), "–"),
            {True: "ja", False: "nein"}.get(r.get("dangling_think_close"), "–"),
            {True: "ja", False: "nein"}.get(r.get("hold_in_content"), "–"),
            r.get("seconds", "–"), r.get("first_delta_s") if r.get("first_delta_s") is not None else "–",
        )) + " |")
        previews.append(
            f"- #{r.get('seq')} {r.get('model')} {r.get('test')} {r.get('variant')}"
            + (f"\n  - Fehler: {preview(r.get('error'))}" if r.get("error") else "")
            + f"\n  - reasoning: {preview(r.get('reasoning'))}\n  - content: {preview(r.get('content'))}"
        )
    notes = [
        "Δ zu V0: Mehr-Tokens gegenüber der Kontrolle ohne Präfix. Ungefähr die Präfixlänge = Präfix "
        "zählt mit; V1 und V2 gleich = die Parameter wirken nicht (sonst unterscheidet sich das "
        "Template-Ende um wenige Tokens).",
        "Bewertung ist eine Heuristik (Anfang der ersten Ausgabe); jede Zeile manuell prüfen.",
    ]
    return "\n\n".join(["\n".join(lines), "Erste 200 Zeichen je Kanal:\n" + "\n".join(previews),
                        "\n".join(notes)])


def print_summary(paths: list[Path]) -> int:
    table = summary_table(reclassify(load_records(paths)))
    print(table)
    if len(paths) == 1:
        target = paths[0].with_name(paths[0].stem + "_summary.md")
        target.write_text(table + "\n", encoding="utf-8")
        print(f"Auswertung: {target}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
