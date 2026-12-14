r"""S6-Messlauf: mehrere Aufrufe je Block, Fortsetzung oder Neustart (tools/PROTOCOL.md, Abschnitt 11).

Bedingungen (8) = Prompt P1/V2 × Form continue/restart × BLOCK_WINDOW 200/0, immer PARALLEL=1:
    continue = resume=continue + content_call=into_think
    restart  = resume=restart  + content_call=restart
Die Schalter gehen pro Anfrage im Feld de2generator.instantrag mit (PROTOCOL.md 11.10). Daher
laufen alle Bedingungen in EINEM Serverlauf, in n Blöcken; jeder Block enthält alle 8 Bedingungen
in zufälliger Reihenfolge (fester Seed). So verteilt sich die Tageslast des Gateways gleichmäßig
auf die Bedingungen, statt eine Bedingung zu treffen.

Fragen: (a + b) * (c + d) mit vierstelligen Zufallszahlen, eindeutig über alle Läufe und über
frühere Läufe (results/measure_rounds_used.txt), damit der Antwort-Cache des Gateways nicht
greift. Den Erwartungswert rechnet das Skript selbst.

Messwerte kommen aus dem Trace der Anfrage (logs/trace/…); der Server muss daher mit --trace
laufen. Je Lauf prüft das Skript instantrag_settings gegen die Bedingung und bricht bei einer
Abweichung ab, ebenso bei HTTP-Fehlern, Transportfehlern oder fehlendem Trace. --max-requests
begrenzt die LLM-Anfragen (gezählt aus den Traces); ein Lauf beginnt nur, wenn noch 4 frei sind.

Ausgabe: eine CSV-Zeile je Lauf und eine Tabelle je Bedingung in tools/eval/results/ (nicht
versioniert), die Tabelle auch auf der Konsole. Token und Gateway-Adresse erscheinen nirgends.

S6 ist ein PILOT (results/README.md): Die Daten dienen der Varianzschätzung und Fallzahlplanung
und gehen nicht in die Hauptmessung ein. Jede CSV-Zeile trägt deshalb die Spalte studie
(Standard S6-Pilot), die Tabelle einen Hinweis im Kopf; die Hauptmessung läuft mit eigenem
--studie und eigenem --seed.

Gültig ist ein Lauf nur in seiner Bedingung: Lehnt das Backend die Fortsetzung ab (4xx) und läuft
die Anfrage deshalb in der Neustart-Form weiter (PROTOCOL.md 11.1), steht bedingung_verletzt=1
in der CSV. Die Tabelle wertet nur gültige Läufe aus; verletzte und abgebrochene Läufe (Spalte
fehler) bleiben in der CSV und werden je Bedingung getrennt gezählt. --table baut die Tabelle
einer vorhandenen CSV neu, --conditions fährt nur einen Teil der Bedingungen.

Auswertung je Lauf:
    korrekt               die erwartete Zahl steht in der Antwort
    wartesatz_und_antwort dazu steht der Wartesatz in der Antwort; zählt nicht als sauber korrekt
    protokolltreu         ADD(a, b) und ADD(c, d), danach MUL mit den beiden Tool-Werten, alle
                          Calls im Reasoning; sonst nennt abweichungen, was fehlte: Call im Content,
                          MUL ohne ADD, falsche Operanden, DEP, Tool-Fehler, ADD fehlt, MUL fehlt,
                          fremder Call (ein wiederholter identischer Call ist keine Abweichung)
    forged                vom Modell geschriebenes <RESULTS bei offenem Block (geschnitten)
    results_erwaehnt      <RESULTS ohne offenen Block (nur im Trace, kein Schnitt)
--table nimmt die Messwerte aus der CSV und leitet diese Spalten aus den Traces neu ab (ältere
CSVs haben sie nicht, und forged zählte dort auch Erwähnungen); ohne Trace steht „?“.

Aufruf im Repo-Root (de²generator mit --instantrag --trace, Tool-Dienst mit TOOL_DELAY_MS=0):
    .venv\Scripts\python.exe tools\eval\measure_rounds.py --dry-run
    .venv\Scripts\python.exe tools\eval\measure_rounds.py --model qwen-4.0-35b
    .venv\Scripts\python.exe tools\eval\measure_rounds.py --from-traces logs\trace\2026-12-09
    .venv\Scripts\python.exe tools\eval\measure_rounds.py --conditions P1-restart-w200 V2-restart-w200
    .venv\Scripts\python.exe tools\eval\measure_rounds.py --table tools\eval\results\<Datei>.csv
"""

import argparse
import csv
import json
import random
import re
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))

import d2g_console as dc  # noqa: E402 - Request wie Konsole und Playground

PROMPTS = {"P1": ROOT / "prompts" / "system_v1_neutral.xml", "V2": ROOT / "prompts" / "system_v2_multi.xml"}
FORMS = {
    "continue": {"resume": "continue", "content_call": "into_think"},
    "restart": {"resume": "restart", "content_call": "restart"},
}
WINDOWS = (200, 0)
DEFAULT_MODEL = "qwen-4.0-35b"
DEFAULT_N = 5
DEFAULT_SEED = 20261209
DEFAULT_MAX_REQUESTS = 155
DEFAULT_STUDY = "S6-Pilot"
PILOT_NOTE = ("PILOT: Daten nur zur Varianzschätzung und Fallzahlplanung, gehen nicht in die "
              "Hauptmessung ein (tools/eval/results/README.md).")
RUN_RESERVE = 4                # ein Lauf beginnt nur mit so vielen freien Anfragen
AGENT_NAME = "eval-measure-rounds"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
USED_FILE = RESULTS_DIR / "measure_rounds_used.txt"
TRACE_ROOT = ROOT / "logs" / "trace"
TRACE_WAIT_SECONDS = 5.0
REPLAY_MS = 2000               # erste Antwort ohne Reasoning und schneller: Verdacht auf Cache-Replay

QUESTION_RE = re.compile(r"\(\s*(\d+)\s*\+\s*(\d+)\s*\)\s*[*×x]\s*\(\s*(\d+)\s*\+\s*(\d+)\s*\)")
HOLD_RE = re.compile(r"one moment,?\s*please\W*\s*retrieving the required information", re.I)
FIRST_FORMS = ("initial", "instantrag", "instantrag:continue")
ELEMENT_VALUE_RE = re.compile(r">([^<]*)</")
DEVIATIONS = ("Call im Content", "MUL ohne ADD", "falsche Operanden", "DEP", "Tool-Fehler", "ADD fehlt",
              "MUL fehlt", "fremder Call")
# Spalten, die --table aus dem Trace neu ableitet (die übrigen Messwerte kommen aus der CSV)
EVALUATION = ("wartesatz_und_antwort", "protokolltreu", "abweichungen", "forged", "results_erwaehnt")

FIELDS = [
    "studie", "lauf", "block", "bedingung", "prompt", "form", "fenster", "request_id", "frage", "erwartet",
    "antwort", "korrekt", "nur_wartesatz", "wartesatz_und_antwort", "protokolltreu", "abweichungen",
    "gesamt_ms", "llm_anfragen", "runden", "recoveries",
    "gruende", "calls_je_block", "runde1_gebuendelt", "formen", "rueckfaelle", "forged", "results_erwaehnt",
    "platzhalter", "cache_treffer", "llm_ms", "overhead_ms", "client_ms", "pre_tool_ms",
    "fenster_wartezeit_ms", "tool_wand_ms", "tool_summe_ms", "deltas_reasoning", "deltas_content",
    "deltas_je_runde", "prompt_tokens", "cached_tokens", "completion_tokens", "replay_verdacht",
    "einstellungen", "bedingung_verletzt", "verletzung", "fehler",
]


# --- Plan ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    prompt: str
    form: str
    window: int

    @property
    def name(self) -> str:
        return f"{self.prompt}-{self.form}-w{self.window}"

    def overrides(self) -> dict:
        """Das Objekt de2generator.instantrag dieser Bedingung."""
        return {**FORMS[self.form], "block_window": self.window, "parallel": 1}


CONDITIONS = tuple(Condition(prompt, form, window)
                   for prompt in PROMPTS for form in FORMS for window in WINDOWS)


@dataclass(frozen=True)
class Run:
    index: int        # 1-basiert
    block: int        # 1-basiert
    condition: Condition
    question: str
    expected: int


def expected_value(question: str) -> Optional[int]:
    match = QUESTION_RE.search(question or "")
    if match is None:
        return None
    a, b, c, d = (int(group) for group in match.groups())
    return (a + b) * (c + d)


def new_question(rng: random.Random, taken: set) -> str:
    while True:
        a, b, c, d = (rng.randint(1000, 9999) for _ in range(4))
        question = f"What is ({a} + {b}) * ({c} + {d})?"
        if question not in taken:
            taken.add(question)
            return question


def plan_runs(n: int, seed: int, used: Iterable[str] = (),
              conditions: Iterable[Condition] = CONDITIONS) -> list[Run]:
    """n Blöcke, je Block alle (gewählten) Bedingungen gemischt; jede Frage nur einmal, auch über
    frühere Läufe."""
    conditions = tuple(conditions)
    rng = random.Random(seed)
    taken = set(used)
    runs: list[Run] = []
    for block in range(1, n + 1):
        order = list(conditions)
        rng.shuffle(order)
        for condition in order:
            question = new_question(rng, taken)
            runs.append(Run(len(runs) + 1, block, condition, question, expected_value(question)))
    return runs


def read_used(path: Path = USED_FILE) -> set:
    try:
        return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}
    except FileNotFoundError:
        return set()


def note_used(question: str, path: Path = USED_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(question + "\n")


# --- Auswertung eines Traces -------------------------------------------------------------------


def read_trace(path: Path) -> list[dict]:
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            if event.get("event") != "upstream_sse":
                events.append(event)
    return events


def find_trace(request_id: str, root: Path = TRACE_ROOT, wait: float = TRACE_WAIT_SECONDS) -> Optional[Path]:
    deadline = time.monotonic() + wait
    while True:
        found = sorted(root.glob(f"*/*_{request_id}.jsonl")) if request_id else []
        if found or time.monotonic() >= deadline:
            return found[-1] if found else None
        time.sleep(0.2)


def answer_numbers(answer: str) -> set:
    """Zahlen der Antwort, Tausendertrenner (Komma, Punkt, Leerzeichen) entfernt."""
    joined = re.sub(r"(?<=\d)[,.   ](?=\d{3}(?!\d))", "", answer or "")
    return {int(number) for number in re.findall(r"\d+", joined)}


def settings_problem(events: list[dict], condition: Condition) -> str:
    """Leer, wenn instantrag_settings die Bedingung belegt; sonst der Grund."""
    settings = next((e for e in events if e.get("event") == "instantrag_settings"), None)
    if settings is None:
        return "kein instantrag_settings im Trace (Server ohne --instantrag oder alter Stand?)"
    wanted = {**FORMS[condition.form], "block_window": condition.window, "parallel": True}
    actual = {key: settings.get(key) for key in wanted}
    if actual != wanted:
        return f"Einstellungen {actual} statt {wanted}"
    if settings.get("ignored"):
        return f"ignorierte Schalter {settings['ignored']}"
    return ""


def _key(event: dict) -> tuple:
    return event.get("restart", 0), event.get("attempt", 0)


def _sum(values: Iterable) -> float:
    return round(sum(value for value in values if isinstance(value, (int, float))), 1)


def _detect_prompt(system: str) -> str:
    for name, path in {**PROMPTS, "P0": dc.cm.PROMPTS["P0"]}.items():
        try:
            if path.read_text(encoding="utf-8").strip() == (system or "").strip():
                return name
        except OSError:
            continue
    return "anderer"


def _number(text: object) -> Optional[Decimal]:
    try:
        return Decimal(str(text).strip())
    except (InvalidOperation, ValueError):
        return None


def protocol_deviations(events: list[dict], question: str) -> Optional[list[str]]:
    """Abweichungen vom erwarteten Ablauf für (a + b) * (c + d): ADD(a, b) und ADD(c, d), danach MUL
    mit den beiden Tool-Werten, alle Calls im Reasoning. Leere Liste = protokolltreu; None, wenn die
    Frage nicht dieses Muster hat.

    Quellen: ausgeführte Calls aus tool_request (Argumente nach <DEP>), Kanal und geschriebene Tags
    aus instantrag_block, Fehler-Elemente aus tool_response. Ein Tool-Wert gilt erst nach seiner Runde
    (tool_batch). „MUL ohne ADD“: vor dem MUL lagen noch nicht zwei ADD-Ergebnisse vor (auch ADD und
    MUL im selben Block); ein ADD mit falschen Operanden zählt dabei mit und steht unter „falsche
    Operanden“. Wiederholte identische Calls (Cache-Treffer) sind keine Abweichung."""
    match = QUESTION_RE.search(question or "")
    if match is None:
        return None
    a, b, c, d = (Decimal(group) for group in match.groups())
    pairs = (tuple(sorted((a, b))), tuple(sorted((c, d))))
    found: set = set()
    published: dict = {}      # erwartetes Summanden-Paar -> Tool-Wert, sobald seine Runde fertig ist
    pending: dict = {}        # ID -> Summanden der ADD-Aufrufe der laufenden Runde
    values: dict = {}         # ID -> Zahl aus der Tool-Antwort
    added = 0                 # veröffentlichte ADD-Ergebnisse, auch mit falschen Operanden
    multiplied = False
    for event in events:
        kind = event.get("event")
        if kind == "instantrag_block":
            if event.get("channel") == "content":
                found.add("Call im Content")
            if any("<DEP>" in str(raw) for raw in event.get("calls") or []):
                found.add("DEP")
        elif kind == "tool_request":
            numbers = [_number(value) for value in (event.get("arguments") or {}).values()]
            operands = tuple(sorted(numbers)) if None not in numbers else None
            if event.get("name") == "ADD":
                pending[event.get("id")] = operands
                if operands not in pairs:
                    found.add("falsche Operanden")
            elif event.get("name") == "MUL":
                multiplied = True
                if added < len(set(pairs)):
                    found.add("MUL ohne ADD")
                if operands != tuple(sorted(published.get(pair, pair[0] + pair[1]) for pair in pairs)):
                    found.add("falsche Operanden")
            else:
                found.add("fremder Call")
        elif kind == "tool_response":
            element = str(event.get("results") or "")
            if ' error="' in element:
                found.add("Tool-Fehler")
            elif event.get("id") in pending:
                value = ELEMENT_VALUE_RE.search(element)
                number = _number(value.group(1)) if value else None
                if number is not None:
                    values[event["id"]] = number
        elif kind == "tool_batch":
            for tool_id, operands in pending.items():
                if tool_id in values:
                    added += 1
                    if operands in pairs:
                        published.setdefault(operands, values[tool_id])
            pending.clear()
    if not all(pair in published for pair in pairs):
        found.add("ADD fehlt")
    if not multiplied:
        found.add("MUL fehlt")
    return [label for label in DEVIATIONS if label in found]


def measure(events: list[dict]) -> dict:
    """Die Messwerte eines Laufs aus seinen Trace-Ereignissen (ohne upstream_sse)."""
    of = lambda kind: [e for e in events if e.get("event") == kind]  # noqa: E731
    request = (of("client_request") or [{}])[0]
    response = (of("client_response") or [{}])[-1]
    body = response.get("body") or {}
    message = ((body.get("choices") or [{}])[0] or {}).get("message") or {}
    answer = str(message.get("content") or "")
    stats = body.get("de2generator") or {}
    messages = (request.get("body") or {}).get("messages") or []
    question = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "")
    system = next((m.get("content") for m in messages if m.get("role") == "system"), "")
    expected = expected_value(question)

    requests, ends, decisions = of("upstream_request"), of("upstream_end"), of("decision")
    blocks, batches, resumes = of("instantrag_block"), of("tool_batch"), of("instantrag_resume")
    cut_at = {_key(b): b.get("cut_ms") for b in blocks}
    end_at = {_key(e): e.get("ms") for e in ends}
    llm_ms = 0.0
    for sent in requests:
        stop = cut_at.get(_key(sent)) or end_at.get(_key(sent))
        if isinstance(stop, (int, float)):
            llm_ms += stop - sent["ms"]
    gaps = 0.0
    if requests and request:
        gaps += requests[0]["ms"] - request.get("ms", 0.0)
        for previous, sent in zip(decisions, requests[1:]):
            gaps += sent["ms"] - previous["ms"]
    pre_tool = _sum(b.get("pre_tool_ms") for b in blocks)
    reasons = [str(r.get("reason") or "") for r in requests]
    usage = [e.get("usage") or {} for e in ends]
    deltas = [e.get("deltas") or {} for e in ends]
    first_end = ends[0] if ends else {}
    replay = bool(first_end and first_end.get("end") == "complete"
                  and not (first_end.get("deltas") or {}).get("reasoning")
                  and not first_end.get("reasoning")
                  and (first_end.get("duration_ms") or 0) < REPLAY_MS)
    settings = next((e for e in events if e.get("event") == "instantrag_settings"), {})
    shown = {k: settings.get(k) for k in ("resume", "content_call", "block_window", "parallel") if k in settings}
    calls = [len(b.get("calls") or []) for b in blocks]
    # Die Bedingung gilt nicht mehr, wenn das Backend die Fortsetzung ablehnte (4xx-Rückfall)
    violation = next((str(r["fallback"]) for r in resumes
                      if str(r.get("fallback") or "").startswith("continuation rejected")), "")
    hold = bool(HOLD_RE.search(answer))
    right = expected is not None and expected in answer_numbers(answer)
    deviations = protocol_deviations(events, question)
    forged = of("instantrag_forged")
    return {
        "request_id": stats.get("request_id", ""),
        "prompt": _detect_prompt(system),
        "frage": question,
        "erwartet": expected if expected is not None else "",
        "antwort": answer.strip().replace("\n", " ")[:300],
        "korrekt": int(right) if expected is not None else "",
        "nur_wartesatz": int(hold and not right),
        "wartesatz_und_antwort": int(hold and right) if expected is not None else "",
        "protokolltreu": int(not deviations) if deviations is not None else "",
        "abweichungen": "|".join(deviations or []),
        "gesamt_ms": round(response.get("ms", 0.0), 1),
        "llm_anfragen": len(requests),
        "runden": len(blocks),
        "recoveries": stats.get("recovery_attempts", sum(1 for r in reasons if r not in FIRST_FORMS)),
        "gruende": "|".join(reasons),
        "calls_je_block": "|".join(str(n) for n in calls),
        "runde1_gebuendelt": int(bool(calls) and calls[0] >= 2),
        "formen": "|".join(":".join(str(r[k]) for k in ("mode", "content_call") if r.get(k))
                           + (f"!{r['fallback']}" if r.get("fallback") else "") for r in resumes),
        "rueckfaelle": sum(1 for r in resumes if r.get("fallback")),
        "forged": sum(1 for e in forged if e.get("cut")),
        "results_erwaehnt": sum(1 for e in forged if not e.get("cut")),
        "platzhalter": len(of("instantrag_placeholder")),
        "cache_treffer": sum(1 for e in of("tool_response") if e.get("cached")),
        "llm_ms": round(llm_ms, 1),
        "overhead_ms": round(gaps + pre_tool, 1),
        "client_ms": _sum([r.get("client_ms") for r in requests] + [b.get("client_ms") for b in batches]),
        "pre_tool_ms": pre_tool,
        "fenster_wartezeit_ms": _sum(b.get("window_wait_ms") for b in blocks),
        "tool_wand_ms": _sum(b.get("wall_ms") for b in batches),
        "tool_summe_ms": _sum(b.get("sum_ms") for b in batches),
        "deltas_reasoning": sum(d.get("reasoning", 0) for d in deltas),
        "deltas_content": sum(d.get("content", 0) for d in deltas),
        "deltas_je_runde": "|".join(f"{d.get('reasoning', '')}/{d.get('content', '')}" for d in deltas),
        "prompt_tokens": sum(u.get("prompt_tokens") or 0 for u in usage),
        "cached_tokens": sum((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0 for u in usage),
        "completion_tokens": sum(u.get("completion_tokens") or 0 for u in usage),
        "replay_verdacht": int(replay),
        "einstellungen": json.dumps(shown, ensure_ascii=False) if shown else "",
        "bedingung_verletzt": int(bool(violation)),
        "verletzung": violation,
    }


# --- Tabelle -----------------------------------------------------------------------------------


def _median(rows: list[dict], key: str, scale: float = 1.0) -> str:
    values = [float(row[key]) / scale for row in rows if row.get(key) not in ("", None)]
    return f"{statistics.median(values):.1f}" if values else "–"


def _mean(rows: list[dict], key: str) -> str:
    values = [float(row[key]) for row in rows if row.get(key) not in ("", None)]
    return f"{statistics.mean(values):.1f}" if values else "–"


def _count(rows: list[dict], key: str) -> int:
    return sum(int(row[key]) for row in rows if str(row.get(key, "")).strip().lstrip("-").isdigit())


def _flag(row: dict, key: str) -> str:
    value = row.get(key)
    return "" if value is None else str(value).strip()


def _clean(rows: list[dict]) -> int:
    """Sauber korrekt: richtige Zahl ohne Wartesatz in der Antwort."""
    return sum(1 for row in rows if _flag(row, "korrekt") == "1" and _flag(row, "wartesatz_und_antwort") != "1")


def _ratio(rows: list[dict], key: str) -> str:
    """„treffer/bekannt“; Zeilen ohne Wert (kein Trace) als „?“ dahinter."""
    known = [row for row in rows if _flag(row, key) in ("0", "1")]
    text = f"{sum(1 for row in known if _flag(row, key) == '1')}/{len(known)}"
    return text if len(known) == len(rows) else f"{text} (? {len(rows) - len(known)})"


def _total(rows: list[dict], key: str) -> str:
    """Summe, oder „?“, sobald einer Zeile der Wert fehlt (ältere CSV ohne Trace)."""
    values = [_flag(row, key) for row in rows]
    return "?" if any(not value.isdigit() for value in values) else str(sum(int(v) for v in values))


def counts_as_measured(row: dict) -> bool:
    """Nur gültige Läufe: ohne Fehler (Abbruch) und ohne verletzte Bedingung."""
    return not str(row.get("fehler") or "").strip() and str(row.get("bedingung_verletzt") or "0") != "1"


def table(rows: list[dict]) -> str:
    """Eine Zeile je Bedingung: Mediane und Summen nur über gültige Läufe; verletzte und
    abgebrochene Läufe getrennt gezählt."""
    header = ("| Bedingung | n | verletzt | abgebrochen | sauber korrekt | Wartesatz + Antw. | protokolltreu "
              "| Runde 1 gebündelt | Runden | LLM-Anfr. | Recov. | Rückfälle | forged | RESULTS erwähnt "
              "| gesamt s | LLM s | Overhead s | Fenster ms | Tool-Wand ms | Deltas R | Replay? |")
    lines = [header, "|" + "---|" * (header.count("|") - 1)]
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row.get("bedingung") or "?", []).append(row)
    for name in sorted(groups):
        everything = groups[name]
        group = [row for row in everything if counts_as_measured(row)]
        aborted = sum(1 for row in everything if str(row.get("fehler") or "").strip())
        violated = sum(1 for row in everything if not str(row.get("fehler") or "").strip()
                       and str(row.get("bedingung_verletzt") or "0") == "1")
        lines.append(
            f"| {name} | {len(group)} | {violated} | {aborted} | {_clean(group)}/{len(group)} "
            f"| {_count(group, 'wartesatz_und_antwort')} | {_ratio(group, 'protokolltreu')} "
            f"| {_count(group, 'runde1_gebuendelt')}/{len(group)} | {_median(group, 'runden')} "
            f"| {_mean(group, 'llm_anfragen')} | {_count(group, 'recoveries')} | {_count(group, 'rueckfaelle')} "
            f"| {_total(group, 'forged')} | {_total(group, 'results_erwaehnt')} "
            f"| {_median(group, 'gesamt_ms', 1000)} | {_median(group, 'llm_ms', 1000)} "
            f"| {_median(group, 'overhead_ms', 1000)} | {_median(group, 'fenster_wartezeit_ms')} "
            f"| {_median(group, 'tool_wand_ms')} | {_median(group, 'deltas_reasoning')} "
            f"| {_count(group, 'replay_verdacht')} |")
    return "\n".join(lines)


def run_notes(rows: list[dict]) -> list[str]:
    """Je auffälligem Lauf eine Zeile: Abbruch, verletzte Bedingung, Antwort, Abweichungen, forged."""
    lines = []
    for row in rows:
        notes = []
        error = str(row.get("fehler") or "").strip()
        if error:
            notes.append(f"abgebrochen ({error[:80]})")
        if _flag(row, "bedingung_verletzt") == "1":
            notes.append("Bedingung verletzt")
        if _flag(row, "korrekt") == "0":
            notes.append("nur Wartesatz" if _flag(row, "nur_wartesatz") == "1" else "nicht korrekt")
        if _flag(row, "wartesatz_und_antwort") == "1":
            notes.append("Wartesatz + Antwort")
        if _flag(row, "abweichungen"):
            notes.append(_flag(row, "abweichungen").replace("|", ", "))
        if _flag(row, "forged").isdigit() and int(_flag(row, "forged")) > 0:
            notes.append(f"forged {_flag(row, 'forged')}")
        if notes:
            lines.append(f"- Lauf {row.get('lauf') or '?'} ({row.get('bedingung') or '?'}): " + "; ".join(notes))
    return lines


class Output:
    """CSV und Tabelle in results/, die CSV-Zeilen sofort geschrieben (ein Abbruch verliert nichts)."""

    def __init__(self, stem: str, directory: Path = RESULTS_DIR, study: str = DEFAULT_STUDY):
        directory.mkdir(parents=True, exist_ok=True)
        self.study = study
        self.csv_path = directory / f"{stem}.csv"
        self.table_path = directory / f"{stem}.md"
        self.rows: list[dict] = []
        with self.csv_path.open("w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, FIELDS).writeheader()

    def add(self, row: dict) -> None:
        row = {**row, "studie": self.study}
        self.rows.append(row)
        with self.csv_path.open("a", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, FIELDS, extrasaction="ignore").writerow(row)

    def finish(self) -> str:
        text = table_text(self.rows, self.study)
        self.table_path.write_text(text + "\n", encoding="utf-8")
        return text


LEGEND = ("Ausgewertet nur gültige Läufe; verletzte Bedingung (4xx-Rückfall) und Abbrüche stehen in der CSV "
          "und hier getrennt. sauber korrekt = richtige Zahl ohne Wartesatz in der Antwort; protokolltreu = "
          "ADD(a, b), ADD(c, d), danach MUL mit den Tool-Werten, alle Calls im Reasoning; forged = "
          "geschnittenes `<RESULTS` bei offenem Block; RESULTS erwähnt = `<RESULTS` ohne offenen Block "
          "(nur im Trace).")


def table_text(rows: list[dict], study: str, source: str = "") -> str:
    note = f"{PILOT_NOTE}\n\n" if "pilot" in study.lower() else ""
    notes = run_notes(rows)
    listing = "\n\nAuffällige Läufe:\n\n" + "\n".join(notes) if notes else ""
    return f"# {study}\n\n{note}{source}{LEGEND}\n\n" + table(rows) + listing


def reevaluate(row: dict, trace_root: Path = TRACE_ROOT) -> tuple[dict, bool]:
    """Die Spalten aus EVALUATION einer CSV-Zeile neu ableiten, nur im Speicher: aus dem Trace der
    Anfrage, sonst Wartesatz + Antwort aus der Antwort in der CSV. Ältere CSVs zählten unter forged
    auch Erwähnungen; ohne Trace bleibt forged dort offen. Rückgabe: Zeile, Trace gefunden."""
    row = dict(row)
    path = find_trace(row["request_id"], trace_root, wait=0) if row.get("request_id") else None
    if path is not None:
        measured = measure(read_trace(path))
        row.update({key: measured[key] for key in EVALUATION})
        return row, True
    if "results_erwaehnt" not in row:
        row["forged"] = row["results_erwaehnt"] = ""
    if not _flag(row, "wartesatz_und_antwort") and _flag(row, "korrekt") in ("0", "1"):
        row["wartesatz_und_antwort"] = int(_flag(row, "korrekt") == "1"
                                           and bool(HOLD_RE.search(row.get("antwort") or "")))
    return row, False


def retable(csv_path: Path, trace_root: Path = TRACE_ROOT) -> Path:
    """Die Tabelle einer vorhandenen CSV neu bauen (ohne Anfragen): Messwerte aus der CSV, die
    Auswertungsspalten neu aus den Traces (reevaluate); die CSV bleibt unverändert."""
    with csv_path.open(newline="", encoding="utf-8") as handle:
        evaluated = [reevaluate(row, trace_root) for row in csv.DictReader(handle)]
    rows = [row for row, _ in evaluated]
    traced = sum(1 for _, found in evaluated if found)
    study = next((row.get("studie") for row in rows if row.get("studie")), DEFAULT_STUDY)
    source = (f"Neu gebaut mit --table: Messwerte aus der CSV (unverändert), Auswertungsspalten aus "
              f"{traced} von {len(rows)} Traces neu abgeleitet.\n\n")
    table_path = csv_path.with_suffix(".md")
    table_path.write_text(table_text(rows, study, source) + "\n", encoding="utf-8")
    return table_path


# --- Lauf --------------------------------------------------------------------------------------


Sender = Callable[[Run, str], dict]


def run_all(runs: list[Run], send: Sender, prompts: dict, output: Output, *, max_requests: int,
            trace_lookup: Callable[[str], Optional[Path]] = find_trace,
            remember: Callable[[str], None] = note_used, say: Callable[[str], None] = print) -> int:
    """Führt die Läufe nacheinander aus; Rückgabe 0, oder 1 nach einem Abbruch."""
    used_requests = 0
    for run in runs:
        if used_requests + RUN_RESERVE > max_requests:
            say(f"Stopp vor Lauf {run.index}: {used_requests} von {max_requests} LLM-Anfragen verbraucht.")
            return 1
        remember(run.question)  # auch ein fehlgeschlagener Versuch macht die Frage für den Cache bekannt
        result = send(run, prompts[run.condition.prompt])
        base = {"lauf": run.index, "block": run.block, "bedingung": run.condition.name,
                "prompt": run.condition.prompt, "form": run.condition.form, "fenster": run.condition.window,
                "frage": run.question, "erwartet": run.expected}
        if result.get("error"):
            output.add({**base, "request_id": result.get("request_id", ""), "fehler": result["error"]})
            say(f"Abbruch in Lauf {run.index} ({run.condition.name}): {result['error']}")
            return 1
        path = trace_lookup(result.get("request_id", ""))
        if path is None:
            output.add({**base, "request_id": result.get("request_id", ""), "fehler": "kein Trace"})
            say(f"Abbruch in Lauf {run.index}: kein Trace gefunden (läuft de²generator mit --trace?)")
            return 1
        events = read_trace(path)
        row = {**measure(events), **base}
        used_requests += row["llm_anfragen"]
        problem = settings_problem(events, run.condition)
        if problem:
            output.add({**row, "fehler": problem})
            say(f"Abbruch in Lauf {run.index} ({run.condition.name}): {problem}")
            return 1
        output.add(row)
        mark = "✓" if row["korrekt"] == 1 else "✗"
        if row["wartesatz_und_antwort"] == 1:
            mark += " Wartesatz + Antwort"
        if row["bedingung_verletzt"]:
            mark += " Bedingung verletzt (" + row["verletzung"] + ", nicht ausgewertet)"
        deviations = f" | {row['abweichungen'].replace('|', ', ')}" if row["abweichungen"] else ""
        say(f"[{run.index}/{len(runs)}] {run.condition.name:<18} {mark} {row['antwort'][:50]!r} "
            f"| {row['llm_anfragen']} Anfr., {row['runden']} Runden, {row['gesamt_ms'] / 1000:.1f} s "
            f"| gesamt {used_requests} Anfr.{deviations}")
    return 0


def console_sender(config: dict, model: str) -> Sender:
    def send(run: Run, prompt_text: str) -> dict:
        return dc.send_question(config, model, prompt_text, run.question, agent_name=AGENT_NAME,
                                extension={"instantrag": run.condition.overrides()}, fetch_ui=False)
    return send


def trace_files(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for text in paths:
        path = Path(text)
        found.extend(sorted(path.rglob("*.jsonl")) if path.is_dir() else [path])
    return found


def from_traces(paths: list[str], output: Output, say: Callable[[str], None] = print) -> int:
    """Tabelle aus vorhandenen Traces, ohne Anfragen; die Bedingung aus instantrag_settings."""
    files = trace_files(paths)
    for number, path in enumerate(files, 1):
        events = read_trace(path)
        row = measure(events)
        settings = next((e for e in events if e.get("event") == "instantrag_settings"), None)
        form = window = "?"
        if settings:
            form = "continue" if settings.get("resume") == "continue" else "restart"
            window = settings.get("block_window", "?")
        output.add({**row, "lauf": number, "bedingung": f"{row['prompt']}-{form}-w{window}",
                    "form": form, "fenster": window, "fehler": "" if settings else "ohne instantrag_settings"})
    say(f"{len(files)} Trace(s) ausgewertet.")
    return 0


def dry_run_text(runs: list[Run], args: argparse.Namespace) -> str:
    estimate_low = sum(3 if run.condition.window else 4 for run in runs)
    lines = [
        f"Studie: {args.studie}" + (f" – {PILOT_NOTE}" if "pilot" in args.studie.lower() else ""),
        f"Plan: {len(runs)} Läufe = {len({r.condition for r in runs})} Bedingungen × n={args.n}, Seed {args.seed}, "
        f"Modell {args.model}",
        f"LLM-Anfragen: etwa {estimate_low} ohne Recoveries (3 je Lauf mit Fenster 200, 4 mit 0); "
        f"Obergrenze --max-requests {args.max_requests}",
        "Bedingungen (de2generator.instantrag je Anfrage):",
        *(f"  {c.name:<18} {json.dumps(c.overrides())}" for c in CONDITIONS
          if c in {run.condition for run in runs}),
        "",
        "| Lauf | Block | Bedingung | Frage | Erwartung |",
        "|---|---|---|---|---|",
        *(f"| {r.index} | {r.block} | {r.condition.name} | {r.question} | {r.expected} |" for r in runs),
    ]
    return "\n".join(lines)


def selected_conditions(names: Optional[list[str]]) -> tuple[Condition, ...]:
    """Alle Bedingungen, oder die genannten in der festen Reihenfolge; unbekannte Namen: Fehler."""
    if not names:
        return CONDITIONS
    known = {condition.name: condition for condition in CONDITIONS}
    unknown = [name for name in names if name not in known]
    if unknown:
        raise ValueError(f"unbekannte Bedingung(en) {unknown}; möglich: {', '.join(known)}")
    return tuple(condition for condition in CONDITIONS if condition.name in names)


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--n", type=int, default=DEFAULT_N, help="Läufe je Bedingung (Blöcke)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--studie", default=DEFAULT_STUDY,
                        help=f"Kennzeichnung jeder Zeile (Standard {DEFAULT_STUDY}: Pilot, nicht Hauptmessung)")
    parser.add_argument("--dry-run", action="store_true", help="nur Plan und Fragen, keine Anfrage")
    parser.add_argument("--from-traces", nargs="+", metavar="PFAD", help="Traces auswerten, keine Anfrage")
    parser.add_argument("--conditions", nargs="+", metavar="NAME",
                        help="nur diese Bedingungen, z. B. P1-restart-w200 (Standard: alle 8)")
    parser.add_argument("--table", metavar="CSV", help="Tabelle einer vorhandenen CSV neu bauen, keine Anfrage")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse_args(argv)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.from_traces:
        output = Output(f"measure_rounds_traces_{stamp}", study=args.studie)
        from_traces(args.from_traces, output)
        print(output.finish())
        print(f"\nCSV: {dc.shown_path(output.csv_path)}")
        return 0
    if args.table:
        path = retable(Path(args.table))
        print(path.read_text(encoding="utf-8"))
        print(f"Tabelle: {dc.shown_path(path)}")
        return 0
    try:
        conditions = selected_conditions(args.conditions)
    except ValueError as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 2
    runs = plan_runs(args.n, args.seed, read_used(), conditions)
    if args.dry_run:
        print(dry_run_text(runs, args))
        print("\nKeine Anfrage gesendet.")
        return 0
    prompts = {name: dc.read_prompt(path)[0] for name, path in PROMPTS.items()}
    try:
        config = dc.cm.load_cli_config(dc.cm.CLI_CONFIG)
    except Exception as exc:  # noqa: BLE001 - Konfigurationsfehler nur mit Grund melden
        print(f"Fehler: test/config.json: {type(exc).__name__}", file=sys.stderr)
        return 2
    problem = dc.check_config(config, args.model)
    if problem:
        print(f"Fehler: {problem}", file=sys.stderr)
        return 2
    output = Output(f"measure_rounds_{stamp}", study=args.studie)
    code = run_all(runs, console_sender(config, args.model), prompts, output, max_requests=args.max_requests)
    print()
    print(output.finish())
    print(f"\nCSV: {dc.shown_path(output.csv_path)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
