r"""Wahrheit des Gateway-Mikrobenchmarks (tools/eval/GATEWAY_BENCH.md, eingefroren 2026-12-14).

Erzeugt die 858 Streams der Fallfamilien F1–F14 und berechnet für jeden die erwartete Behandlung
mit einem eigenen Referenzmodell der Regeln aus tools/PROTOCOL.md §11 und §11.13 (V2.1):
Erkennung (§2, Q1), Blöcke und Blockende (§11.2, Q6–Q10, Q20), IDs und Cache (§11.3, Q3, Q4,
Q18), <DEP> (§11.7), Grenzen (§11.3, §11.8, Q5, Q16), Ergebnisse (§11.5, §3), Folgeanfragen
(§11.1, §11.6, Q11–Q13).

Version 2 (2026-12-21): jeder Fall läuft zusätzlich im Modus v2.2 (Schalter INSTANTRAG_DEP,
§12: Verweise <DEP:n>, Nummern, Abhängigkeitsgraph, Elemente mit dep), dazu die Familie F15. Die
Streams des Modus v2.1 sind byte-gleich zu Version 1.

Absichtlich importiert dieses Modul nichts aus src/: Die Wahrheit soll aus dem Protokoll kommen,
nicht aus dem geprüften Code. Es rechnet selbst, dezimal wie §3.

Aufruf im Repo-Root:
    .venv\Scripts\python.exe tools\eval\gateway_truth.py            (schreibt results/gateway_truth.jsonl)
    .venv\Scripts\python.exe tools\eval\gateway_truth.py --summary  (nur Zählung je Familie)
"""

import argparse
import hashlib
import json
import random
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Optional

SEED = 20261214
SYS = "You are a careful assistant. Use the tools when you need them."
HOLD = "One moment, please. Retrieving the required information."
HOLD_NORM = "onemomentpleaseretrievingtherequiredinformation"     # Q8: ohne Groß/klein, Satzzeichen, Leerraum
TOOLS = ("MUL", "ADD", "RAG", "SUB", "DIV")
RESERVED = ("SUB", "DIV")
REQUIRED = {"MUL": ("x1", "x2"), "ADD": ("x1", "x2"), "SUB": ("x1", "x2"), "DIV": ("x1", "x2"),
            "RAG": ("domain", "query")}
DEP = "<DEP>"
MAX_NEW = 4                                         # §11.3, Q16
FORCED = "<RESULTS"                                 # Q10: nur genau so
MASK = "…"                                          # Fehlertexte sind informativ (Q2)
RAG_SOURCE, RAG_TEXT = "fiction/S-bench/B-1", "Bob lives with Jane at 14 Willow Lane."
DEFAULTS = {"resume": "continue", "block_window": 200, "content_call": "restart", "parallel": 1,
            "max_rounds": 4}
RESULTS_DIR = Path(__file__).resolve().parent / "results"
TRUTH_FILE = RESULTS_DIR / "gateway_truth.jsonl"

# Call-Versuch (Q1): "<" + Werkzeugname + Leerraum oder "/" ... "/>"; im Innern kein "<" oder ">"
# außer dem vollständigen Wert <DEP>
TAG_RE = re.compile(r"<(MUL|ADD|RAG|SUB|DIV)(?=[\s/])((?:[^<>]|<DEP>)*?)/>")
WELL_FORMED = re.compile(r'(?:\s+[a-z][a-z0-9_]*="(?:[^"<>]*|<DEP>)")*\s*')
ATTRIBUTE = re.compile(r'([a-z][a-z0-9_]*)="([^"<>]*|<DEP>)"')
PLACEHOLDER_VALUE = re.compile(r"[\s.…]*")
BARE_BODY = re.compile(r"[\s.…]*")                    # Q1-Ergänzung: <RAG/>, <RAG …/>, <ADD .../>
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")             # §2 Zahlen, Q18
INCOMPLETE_TAIL = re.compile(r"(?:<(?:MUL|ADD|RAG|SUB|DIV)(?:[^<>]|<DEP>)*|<(?:M|MU|A|AD|R|RA|S|SU|D|DI)?)$")  # Q6
# Modus v2.2 (§12.2): Werte dürfen spitze Klammern enthalten; Verweis = vollständiger Wert <DEP:n>
TAG_V22 = re.compile(r"<(MUL|ADD|RAG|SUB|DIV)\b((?:[^<>]|<[^<>]*>)*?)/>")
WELL_FORMED_V22 = re.compile(r'(?:\s+[a-z][a-z0-9_]*="(?:[^"<>]|<[^<>"]*>)*")*\s*')
ATTRIBUTE_V22 = re.compile(r'([a-z][a-z0-9_]*)="((?:[^"<>]|<[^<>"]*>)*)"')
INCOMPLETE_TAIL_V22 = re.compile(
    r"(?:<(?:MUL|ADD|RAG|SUB|DIV)(?:[^<>]|<[^<>]*>)*(?:<[^<>]*)?|<(?:M|MU|A|AD|R|RA|S|SU|D|DI)?)$")
REFERENCE = re.compile(r"<DEP:([1-9][0-9]*)>")
OLD_REFERENCE = re.compile(r"<DEP-[1-9][0-9]*>")                 # frühere Schreibweise, jetzt dep_syntax
MAX_NEW_V22 = 8                                      # §12.4, D8


# --- Zahlen und Elemente (§3, §5) ----------------------------------------------------------------


def format_number(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def compute(name: str, arguments: dict) -> dict:
    """MUL/ADD wie der Tool-Dienst (§8): genau x1 und x2, Zahlen nach §2, dezimal."""
    for argument in ("x1", "x2"):
        if argument not in arguments:
            return {"error": "invalid_arguments", "message": f"missing argument {argument}"}
    extra = sorted(set(arguments) - {"x1", "x2"})
    if extra:
        return {"error": "invalid_arguments", "message": f"unexpected argument {extra[0]}"}
    for argument in ("x1", "x2"):
        if not NUMBER.fullmatch(str(arguments[argument])):
            return {"error": "invalid_arguments", "message": f"{argument} is not a number"}
    a, b = Decimal(arguments["x1"]), Decimal(arguments["x2"])
    with localcontext() as context:
        context.prec = 400
        value = a * b if name == "MUL" else a + b
    return {"value": format_number(value)}


def value_element(name: str, tool_id: str, value: str) -> str:
    return f'<{name} id="{tool_id}">{value}</{name}>'


def error_element(name: str, tool_id: str, code: str) -> str:
    return f'<{name} id="{tool_id}" error="{code}">{MASK}</{name}>'


def results_line(elements: list) -> str:
    return "<RESULTS>" + " ".join(elements) + "</RESULTS>"


def mask_errors(text: str) -> str:
    """Fehlertexte vor dem Vergleich ausblenden (Q2: nur der Code ist verbindlich)."""
    return re.sub(r'(<([A-Z]+) id="[^"]*" error="[^"]*">)[^<]*(</\2>)', rf"\g<1>{MASK}\g<3>", text)


def with_call_id(element: str, number: int) -> str:
    """§12.5: ADD/MUL tragen die Nummer ihres Aufrufs als id (kein dep); RAG behält die eigene id."""
    return re.sub(r'^<(ADD|MUL) id="[^"]*"', lambda m: f'<{m.group(1)} id="{number}"', element, count=1)


def value_kind(value: str) -> str:
    """§12.2: plain, reference (<DEP:id>), old (<DEP> oder <DEP-n>, D10) oder invalid (andere spitze Klammern, D13)."""
    if value == DEP or OLD_REFERENCE.fullmatch(value):
        return "old"
    if REFERENCE.fullmatch(value):
        return "reference"
    return "invalid" if "<" in value or ">" in value else "plain"


def error_code(element: str) -> str:
    match = re.search(r' error="([^"]+)"', element)
    return match.group(1) if match else "resolved"


# --- Erkennung (§2, Q1, §11.3) ---------------------------------------------------------------------


@dataclass
class Found:
    channel: str
    start: int
    end: int
    raw: str
    name: str
    kind: str                     # call, invalid_tag, reference, placeholder, bare
    args: dict = field(default_factory=dict)


def classify(channel: str, match: re.Match, base: int = 0, mode: str = "v2.1") -> Found:
    name, body = match.group(1), match.group(2)
    start, end, raw = base + match.start(), base + match.end(), match.group(0)
    well_formed, attribute = (WELL_FORMED_V22, ATTRIBUTE_V22) if mode == "v2.2" else (WELL_FORMED, ATTRIBUTE)
    if BARE_BODY.fullmatch(body):
        return Found(channel, start, end, raw, name, "bare")                           # Q1, 2026-12-14
    if not well_formed.fullmatch(body):
        return Found(channel, start, end, raw, name, "invalid_tag")                    # Q1
    pairs = attribute.findall(body)
    names = [key for key, _ in pairs]
    if len(set(names)) != len(names) or ("id" in names and len(names) > 1):
        return Found(channel, start, end, raw, name, "invalid_tag")                    # §5
    if names == ["id"]:
        return Found(channel, start, end, raw, name, "reference")                      # §2
    args = dict(pairs)
    if any(key in args and args[key] != DEP and PLACEHOLDER_VALUE.fullmatch(args[key])
           for key in REQUIRED[name]):
        return Found(channel, start, end, raw, name, "placeholder", args)              # §11.3
    return Found(channel, start, end, raw, name, "call", args)


def identity(name: str, args: dict) -> tuple:
    """Q18: Rechenwerkzeuge über den Zahlwert, RAG über den Text der Argumente."""
    if name in ("ADD", "MUL", "SUB", "DIV"):
        items = []
        for key, value in sorted(args.items()):
            items.append((key, Decimal(value).normalize() if NUMBER.fullmatch(value) else value))
        return (name, tuple(items))
    return (name, tuple(sorted(args.items())))


# --- Block im Stream (§11.2, Q6–Q10, Q19, Q20) -------------------------------------------------------


@dataclass
class StreamResult:
    texts: dict
    block: Optional[dict]          # {channel, calls: [Found], last_end, reason}
    placeholders: list
    references: list
    mentions: int


def run_stream(segments: list, window: int, closed: bool, mode: str = "v2.1") -> StreamResult:
    """Ein Upstream-Stream Zeichen für Zeichen: Blockbildung und Blockende über die Zeichenfolge (Q7)."""
    tag_re, incomplete = (TAG_V22, INCOMPLETE_TAIL_V22) if mode == "v2.2" else (TAG_RE, INCOMPLETE_TAIL)
    texts = {"reasoning": "", "content": ""}
    scan = {"reasoning": 0, "content": 0}
    block = None
    placeholders, references, mentions = [], [], 0
    forged_seen = {"reasoning": 0, "content": 0}
    for channel, text in segments:
        for char in text:
            texts[channel] += char
            own = texts[channel]
            # Erwähnung: "<RESULTS" genau so, ohne offenen Block (Q10, §11.11)
            if own.endswith(FORCED) and block is None:
                mentions += 1
            if closed:
                continue
            # 1. ein Tag wurde vollständig
            if own.endswith("/>"):
                while True:
                    match = tag_re.search(own, scan[channel])
                    if match is None or match.end() > len(own):
                        break
                    scan[channel] = match.end()
                    found = classify(channel, match, mode=mode)
                    if found.kind in ("placeholder", "bare"):        # §11.3, Q1: Ereignis instantrag_placeholder
                        placeholders.append(found.raw)
                        if found.kind == "bare":
                            references.append(found.raw)             # nie ausgeführt, kein Block
                        continue
                    if found.kind == "reference":
                        references.append(found.raw)
                        continue
                    if block is None:
                        block = {"channel": channel, "calls": [found], "last_end": found.end, "reason": ""}
                    elif channel == block["channel"]:
                        block["calls"].append(found)           # Q20: auch Wiederholungen
                        block["last_end"] = found.end
                    if window == 0:
                        block["reason"] = "window"
                        break
            if block is None:
                continue
            if block["reason"]:
                break
            # 2. Blockende, das früheste Ereignis zählt
            after = texts[block["channel"]][block["last_end"]:]
            if channel == block["channel"] and FORCED in after:
                block["reason"] = "forged"
            elif channel == block["channel"] and HOLD_NORM in re.sub(r"[^a-z0-9]", "", after.lower()):
                block["reason"] = "hold"
            elif channel != block["channel"] and not char.isspace():
                block["reason"] = "channel"                                            # Q9
            elif len(after) >= window and not (incomplete.search(after) and len(after) - window < 200):
                block["reason"] = "window"                                             # Q6
            if block["reason"]:
                break
        if block is not None and block["reason"]:
            break
    if block is not None and not block["reason"]:
        block["reason"] = "end"
    return StreamResult(texts, block, placeholders, references, mentions)


# --- Referenzmodell einer Client-Anfrage --------------------------------------------------------------


@dataclass
class Entry:
    tool_id: str
    name: str
    element: str
    number: Optional[str]
    success: bool


class Request:
    """Zustand einer Client-Anfrage: Ergebnisse, IDs, Cache, Runden (§11.3, §11.5, §11.8)."""

    def __init__(self, spec: dict) -> None:
        self.spec = spec
        self.variant = spec["variant"]
        self.mode = self.variant.get("dep", "v2.1")
        self.dep_counters = {"arith": 0, "rag": 0}
        self.dep_list: list = []                 # je Nummer ein Element (§12.5), in Vergabereihenfolge
        self.dep_by_number: dict = {}            # (Zähler, Nummer) -> ok, value, roots
        self.last_dependencies: list = []
        self.entries: list = []
        self.cache: dict = {}
        self.counters: dict = {}
        self.rounds = 0
        self.closed = False
        self.prefix: Optional[str] = None       # Assistant-Text der letzten Fortsetzung
        self.prefix_content = False             # Antworttext im Präfix (Q11)
        self.had_restart = False
        self.expect = {"blocks": [], "executions": [], "neutral": [], "cached": [], "errors": [],
                       "negatives": list(spec.get("negatives", [])), "placeholders": [], "mentions": 0,
                       "next_requests": [], "rounds": 0, "status": 200, "answer": "", "answer_mode": "equal",
                       "quoted": spec.get("quoted", False)}

    def _next_id(self, name: str) -> str:
        self.counters[name] = self.counters.get(name, 0) + 1
        return f"{name.lower()}-{self.counters[name]}"

    def _tool_answer(self, name: str, args: dict) -> dict:
        """Was der Fake-Tool-Dienst für diesen Aufruf liefert (tool_fake des Falls)."""
        for override in self.spec.get("tool_fake", {}).get("overrides", []):
            if override["name"] == name and override["arguments"] == args:
                return override
        return {"mode": "compute"}

    def plan_block(self, calls: list) -> list:
        """IDs, Cache, <DEP>, Grenzen für einen Block; Rückgabe: Elemente der Runde in Textreihenfolge."""
        if self.mode == "v2.2":
            return self.plan_block_v22(calls)
        limit = self.rounds >= self.variant["max_rounds"]
        # Neue Aufrufe für die <DEP>-Bedingung (Q4: ein <DEP>-Aufruf zählt vor dem Einsetzen als neu)
        new_keys = set()
        for found in calls:
            if found.kind != "call" or DEP in found.args.values():
                new_keys.add(("raw", found.start))
            elif identity(found.name, found.args) not in self.cache:
                new_keys.add(identity(found.name, found.args))
        new_count = len(new_keys)
        line, listed, planned, fresh = [], set(), {}, 0
        for found in calls:
            entry = None
            code = ""
            args = dict(found.args)
            key = ("raw", found.start)
            if found.kind == "call":
                if DEP in args.values():
                    code = self._dep(found, args, new_count)
                    if not code:
                        args = {k: (self.entries[0].number if v == DEP else v) for k, v in args.items()}
                if not code:
                    key = identity(found.name, args)
                    if key in planned:                               # derselbe Aufruf im Block: eine ID
                        entry = planned[key]
                    elif key in self.cache:                          # Cache-Treffer (§11.3, Q4)
                        entry = self.cache[key]
                        planned[key] = entry
                        self.expect["cached"].append(entry.tool_id)
            if entry is None:
                fresh += 1
                tool_id = self._next_id(found.name)
                if limit:
                    code = "round_limit"                             # §11.8, Q5
                elif fresh > MAX_NEW:
                    code = "too_many_calls"                          # §11.3, Q16
                elif found.kind == "invalid_tag":
                    code = "invalid_tag"                             # Q1, §5
                elif found.name in RESERVED and not code:
                    code = "unknown_tool"
                    self.expect["neutral"].append({"name": found.name, "arguments": args})
                if code:
                    entry = Entry(tool_id, found.name, error_element(found.name, tool_id, code), None, False)
                    self.expect["errors"].append({"id": tool_id, "name": found.name, "code": code})
                else:
                    entry = self._execute(found.name, tool_id, args)
                self.entries.append(entry)
                if entry.success:
                    self.cache[key] = entry
                planned[key] = entry
            if entry.tool_id not in listed:
                listed.add(entry.tool_id)
                line.append(entry.element)
        return line

    def _dep(self, found: Found, args: dict, new_count: int) -> str:
        """§11.7 in der Fassung von 12f2797; leer = einsetzen."""
        if found.name == "RAG":
            return "invalid_arguments"
        if not self.entries:
            return "invalid_arguments"
        deps = sum(1 for value in args.values() if value == DEP)
        if len(self.entries) != 1 or self.entries[0].number is None or deps > 1 or new_count != 1:
            return "invalid_arguments"
        return ""

    def _execute(self, name: str, tool_id: str, args: dict) -> Entry:
        """Ein Aufruf mit gültiger Form: geht an den Tool-Dienst (§8, §11.4)."""
        if name in ("ADD", "MUL"):
            answer = compute(name, args)
            if "error" in answer:                    # fachlicher Fehler aus den Argumenten
                self.expect["neutral"].append({"name": name, "arguments": args})
                self.expect["errors"].append({"id": tool_id, "name": name, "code": answer["error"]})
                return Entry(tool_id, name, error_element(name, tool_id, answer["error"]), None, False)
        else:
            missing = [key for key in REQUIRED["RAG"] if key not in args]
            if missing or ("book_id" in args and "book_series_id" not in args):
                self.expect["neutral"].append({"name": name, "arguments": args})
                self.expect["errors"].append({"id": tool_id, "name": name, "code": "invalid_arguments"})
                return Entry(tool_id, name, error_element(name, tool_id, "invalid_arguments"), None, False)
        self.expect["executions"].append({"id": tool_id, "name": name, "arguments": args})
        fake = self._tool_answer(name, args)
        mode = fake["mode"]
        if mode == "compute":
            if name == "RAG":
                return Entry(tool_id, name, f'<RAG id="{tool_id}" source="{RAG_SOURCE}">{RAG_TEXT}</RAG>', None, True)
            value = compute(name, args)["value"]
            return Entry(tool_id, name, value_element(name, tool_id, value), value, True)
        if mode == "error_json":                     # Q15: message unverändert
            error = {"id": tool_id, "name": name, "code": fake["code"]}
            if fake.get("check_message"):
                error["message"] = fake["message"]
            self.expect["errors"].append(error)
            return Entry(tool_id, name, error_element(name, tool_id, fake["code"]), None, False)
        # http500, connect_error, timeout, bad_json → tool_unavailable (§8, §11.4, Q15)
        self.expect["errors"].append({"id": tool_id, "name": name, "code": "tool_unavailable"})
        return Entry(tool_id, name, error_element(name, tool_id, "tool_unavailable"), None, False)

    def all_results(self) -> str:
        if self.mode == "v2.2":
            return results_line(self.dep_list)
        return results_line([entry.element for entry in self.entries])

    # --- Modus v2.2 (§12) ---------------------------------------------------------------------------

    @staticmethod
    def _syntax_v22(found: Found, args: dict) -> Optional[str]:
        """Fehler der Schreibweise, in der Reihenfolge von §12.9 Folgerung 5."""
        if found.kind == "invalid_tag":
            return "invalid_tag"
        if found.name in RESERVED:
            return "unknown_tool"
        kinds = [value_kind(value) for value in args.values()]
        if "old" in kinds:
            return "dep_syntax"                                             # D10
        if found.name == "RAG" and any(kind != "plain" for kind in kinds):
            return "invalid_arguments"                                      # D5
        if "invalid" in kinds:
            return "invalid_arguments"                                      # D13
        return None

    def plan_block_v22(self, calls: list) -> list:
        """§12.3–12.6: Nummern, Identität nach dem Einsetzen, Fehler, Graph; Elemente mit dep."""
        limit = self.rounds >= self.variant["max_rounds"]
        items, here, owners, fresh = [], {}, {}, 0
        for found in calls:
            counter = "rag" if found.name == "RAG" else "arith"
            self.dep_counters[counter] += 1
            number = self.dep_counters[counter]
            args = dict(found.args)
            refs = []
            for value in args.values():
                match = REFERENCE.fullmatch(value)
                if match and int(match.group(1)) not in refs:
                    refs.append(int(match.group(1)))
            item = {"found": found, "number": number, "counter": counter, "kind": "", "id": "", "args": args,
                    "refs": refs, "values": {}, "waits": {}, "roots": [], "key": None, "source": None}
            syntax = self._syntax_v22(found, args)
            forward, failed = False, []
            if syntax is None:
                if any(n >= number for n in refs):                          # D3: nur frühere Nummern
                    forward = True
                else:
                    for n in refs:
                        if (counter, n) in here:
                            target = items[here[(counter, n)]]
                            if target["kind"] == "error":
                                failed += target["roots"]
                            elif target["kind"] == "cached":
                                item["values"][n] = target["value"]
                            else:
                                item["waits"][n] = here[(counter, n)]
                        else:
                            earlier = self.dep_by_number[(counter, n)]
                            if earlier["ok"] and earlier["value"] is not None:
                                item["values"][n] = earlier["value"]
                            else:
                                failed += earlier["roots"]
            if syntax is None and not forward and not failed and not item["waits"]:
                arguments = self._set_in(args, item["values"])
                key = identity(found.name, arguments)
                item["args"], item["key"] = arguments, key
                if key in owners:                                           # derselbe Aufruf im Block
                    item["kind"], item["source"], item["id"] = "dup", owners[key], items[owners[key]]["id"]
                elif key in self.cache:                                     # früheres Ergebnis (D2)
                    entry = self.cache[key]
                    item.update(kind="cached", id=entry.tool_id, element=entry.element, value=entry.number)
            if not item["kind"]:
                fresh += 1
                item["id"] = self._next_id(found.name)
                code = None
                if limit:
                    code = "round_limit"
                elif fresh > MAX_NEW_V22:
                    code = "too_many_calls"
                elif syntax:
                    code = syntax
                elif forward or failed:
                    code = "dep_value_error"
                if code:
                    item["kind"], item["code"] = "error", code
                    item["roots"] = sorted(set(failed)) if code == "dep_value_error" and failed else [(number, code)]
                elif item["waits"]:
                    item["kind"] = "pending"
                else:
                    item["kind"] = "execute"
                    owners[item["key"]] = len(items)
            here[(counter, number)] = len(items)
            items.append(item)
        # Auswertung in Textreihenfolge; ein Aufruf mit Verweis in den Block entscheidet seine Identität
        # nach den Werten (§12.4, Folgerung 3): früherer Aufruf mit gleichem Schlüssel gewinnt
        outcomes: list = [None] * len(items)
        runtime: dict = {}
        new_cache: dict = {}

        def outcome_of(index: int) -> dict:
            if outcomes[index] is None:
                outcomes[index] = self._settle_v22(items, index, owners, runtime, new_cache, outcome_of)
            return outcomes[index]

        for index in range(len(items)):          # Textreihenfolge; spätere Owner bei Bedarf vorher
            outcome_of(index)
        line, dependencies = [], []
        for item, outcome in zip(items, outcomes):
            self.dep_by_number[(item["counter"], item["number"])] = {
                "ok": outcome["ok"], "value": outcome["value"], "roots": outcome["roots"]}
            shown = with_call_id(outcome["element"], item["number"])
            self.dep_list.append(shown)
            line.append(shown)
            if item["refs"]:
                dependencies.append({"dep": item["number"], "status": outcome["status"]})
        self.cache.update(new_cache)
        self.last_dependencies = dependencies
        return line

    @staticmethod
    def _set_in(args: dict, values: dict) -> dict:
        result = {}
        for name, value in args.items():
            match = REFERENCE.fullmatch(value)
            result[name] = values[int(match.group(1))] if match else value
        return result

    def _repeat(self, source: dict, name: str, shown_id: str) -> dict:
        """Ein Aufruf, der einem früheren im Block gleicht: gleiches Ergebnis. Ein Fehler erscheint unter
        der id des Wiederholers noch einmal als Fehlerelement (§12.5)."""
        if not source["ok"]:
            self.expect["errors"].append({"id": shown_id, "name": name, "code": source["status"]})
        return dict(source)

    def _settle_v22(self, items: list, index: int, owners: dict, runtime: dict, new_cache: dict,
                    outcome_of) -> dict:
        item = items[index]
        name = item["found"].name
        shown_id = str(item["number"]) if name in ("ADD", "MUL") else item["id"]   # id im Fehlerelement (§12.5)
        if item["kind"] == "error":
            self.expect["errors"].append({"id": shown_id, "name": name, "code": item["code"]})
            return {"id": item["id"], "element": error_element(name, item["id"], item["code"]), "value": None,
                    "ok": False, "roots": item["roots"], "status": item["code"]}
        if item["kind"] == "cached":
            self.expect["cached"].append(item["id"])
            return {"id": item["id"], "element": item["element"], "value": item["value"], "ok": True, "roots": [],
                    "status": "resolved"}
        if item["kind"] == "dup":
            source = outcome_of(item["source"])
            self.expect["cached"].append(source["id"])
            return self._repeat(source, name, shown_id)
        key, arguments = item["key"], item["args"]
        if item["kind"] == "pending":
            inputs = {n: outcome_of(j) for n, j in item["waits"].items()}
            failed = sorted({root for outcome in inputs.values() if not outcome["ok"] for root in outcome["roots"]})
            if failed:
                self.expect["errors"].append({"id": shown_id, "name": name, "code": "dep_value_error"})
                return {"id": item["id"], "element": error_element(name, item["id"], "dep_value_error"),
                        "value": None, "ok": False, "roots": failed, "status": "dep_value_error"}
            values = dict(item["values"])
            values.update({n: outcome["value"] for n, outcome in inputs.items()})
            arguments = self._set_in(item["args"], values)
            key = identity(name, arguments)
            owner = owners.get(key, runtime.get(key))
            if owner is not None and owner != index:
                source = outcome_of(owner)
                self.expect["cached"].append(source["id"])
                return self._repeat(source, name, shown_id)
            if key in self.cache:
                entry = self.cache[key]
                self.expect["cached"].append(entry.tool_id)
                return {"id": entry.tool_id, "element": entry.element, "value": entry.number, "ok": True,
                        "roots": [], "status": "resolved"}
            runtime[key] = index
        before = len(self.expect["errors"])
        entry = self._execute(name, item["id"], arguments)
        for error in self.expect["errors"][before:]:
            error["id"] = shown_id
        if entry.success:
            new_cache[key] = entry
        code = error_code(entry.element)
        return {"id": entry.tool_id, "element": entry.element, "value": entry.number, "ok": entry.success,
                "roots": [] if entry.success else [(item["number"], code)], "status": code}

    def next_request(self, result: StreamResult, line: list) -> dict:
        """Folgeanfrage nach einer Runde (§11.1 Nr. 3, §11.5, §11.6, Q11–Q13)."""
        block, variant = result.block, self.variant
        client = self.spec["request"]["messages"]
        restart = variant["resume"] == "restart" or (block["channel"] == "content" and variant["content_call"] == "restart")
        round_line = results_line(line)
        if restart:
            self.prefix, self.had_restart = None, True
            return {"form": "restart", "messages": client + [{"role": "user", "content": self.all_results()}],
                    "results_line": self.all_results()}
        if self.had_restart:
            raise ValueError(f"{self.spec['stream_id']}: Fortsetzung nach Neustart ist nicht spezifiziert")
        base = self.prefix if self.prefix is not None else "<think>\n"        # Q12
        reasoning, content = result.texts["reasoning"], result.texts["content"]
        cut = block["last_end"]
        if block["channel"] == "reasoning":
            if self.prefix_content:
                raise ValueError(f"{self.spec['stream_id']}: Reasoning-Block nach geschlossenem Think")
            prefix = base + reasoning[:cut] + "\n" + round_line + "\n"
        else:
            thought = base + reasoning
            separator = "" if thought.endswith("\n") else "\n"               # Q11
            if variant["content_call"] == "into_think":
                prefix = thought + separator + content[:cut] + "\n" + round_line + "\n"
            else:                                                            # as_content
                prefix = thought + separator + "</think>\n\n" + content[:cut] + "\n" + round_line + "\n"
                self.prefix_content = True
            self.expect["answer_mode"] = "endswith"
        self.prefix = prefix
        return {"form": "continue", "messages": client + [{"role": "assistant", "content": prefix}],
                "results_line": round_line}

    def simulate(self) -> dict:
        upstream = self.spec["upstream"]
        for index, stream in enumerate(upstream):
            window = self.variant["block_window"]
            result = run_stream([(s["channel"], s["text"]) for s in stream["segments"]], window, self.closed,
                                self.mode)
            self.expect["mentions"] += result.mentions
            self.expect["negatives"] += [raw for raw in result.references if raw not in self.expect["negatives"]]
            self.expect["placeholders"] += result.placeholders
            block = result.block
            if block is None:
                self.expect["answer"] = result.texts["content"].strip()
                self.expect["rounds"] = self.rounds
                self.expect["upstream_used"] = index + 1
                return self.expect
            line = self.plan_block(block["calls"])
            self.rounds += 1
            if self.rounds > self.variant["max_rounds"]:
                self.closed = True                                    # §11.8: danach kein Schnitt
            entry = {"upstream": index, "round": self.rounds, "channel": block["channel"],
                     "calls": [found.raw for found in block["calls"]],
                     "cut_at": block["last_end"], "reason": block["reason"]}
            if self.mode == "v2.2" and self.last_dependencies:
                entry["dependencies"] = self.last_dependencies          # §12.7
            self.expect["blocks"].append(entry)
            self.expect["next_requests"].append(self.next_request(result, line))
        raise ValueError(f"{self.spec['stream_id']}: das Skript endet mit einem Block")


# --- Fälle -----------------------------------------------------------------------------------------


FILLER_SENTENCES = (
    "The harbour master checked the tide table twice.", "A gull circled above the quiet pier.",
    "Ropes and nets lay drying on the stones.", "The ferry left a little later than planned.",
    "Two fishermen argued about the weather forecast.", "The lighthouse keeper wrote a short note.",
    "Morning fog lifted slowly over the bay.", "A child counted the boats in the marina.",
)


def filler(length: int, salt: int = 0) -> str:
    """Abwechslungsreicher Fließtext genau dieser Länge, ohne spitze Klammern."""
    text, index = " ", salt
    while len(text) < length + 1:
        text += FILLER_SENTENCES[index % len(FILLER_SENTENCES)] + " "
        index += 1
    return text[:length]


def seg(channel: str, text: str) -> dict:
    return {"channel": channel, "text": text}


def stream(*segments: dict, finish: str = "stop", wire: str = "native", think_split: Optional[list] = None) -> dict:
    return {"segments": list(segments), "finish": finish, "wire": wire, "think_split": think_split}


def final(answer: str = "The answer is ready.", reasoning: str = "The results are in.", wire: str = "native") -> dict:
    parts = ([seg("reasoning", reasoning)] if reasoning else []) + [seg("content", answer)]
    return stream(*parts, wire=wire)


def tag(name: str, x1, x2) -> str:
    return f'<{name} x1="{x1}" x2="{x2}"/>'


ADD12, ADD45, ADD67, ADD89 = tag("ADD", 1, 2), tag("ADD", 4, 5), tag("ADD", 6, 7), tag("ADD", 8, 9)
MUL39 = tag("MUL", 3, 9)
RAG_BOB = '<RAG domain="fiction" query="where does Bob live"/>'


def think(reasoning: str, then: str = HOLD) -> dict:
    """Ein Stream mit Reasoning und danach Antworttext (nativ)."""
    return stream(seg("reasoning", reasoning), seg("content", then))


@dataclass
class Case:
    case: str
    family: str
    question: str
    upstream: list
    negatives: list = field(default_factory=list)
    tool_fake: dict = field(default_factory=dict)
    quoted: bool = False
    note: str = ""


def family_f1(window: int) -> list:
    q = "What is (12 + 7) * 2?"
    return [
        Case("F1.1", "F1", q, [think(f"I need the sum first. I must obtain {tag('ADD', 12, 7)} to continue."), final()]),
        Case("F1.2", "F1", q, [think(f"I must obtain {tag('MUL', -2, 2.5)} before I answer."), final()]),
        Case("F1.3", "F1", "Where does Bob live?", [think(f"This is about the book. I must obtain {RAG_BOB} first."), final()]),
        Case("F1.4", "F1", q, [think('I must obtain <ADD x2="7" x1="12" /> to continue.'), final()]),
        Case("F1.5", "F1", q, [think(f"I must obtain {tag('ADD', 12, 7)}"), final()]),
    ]


def family_f2(window: int) -> list:
    calls = [ADD12, ADD45, ADD67, ADD89]
    separators = (" ", "\n", "\n\n", " and then ")
    cases, number = [], 0
    for separator in separators:
        for count in (2, 3, 4):
            number += 1
            chosen = calls[:count]
            if window == 0:
                upstream = [think(("Next I must obtain " if k else "I need the sums first. I must obtain ")
                                  + separator.join(chosen[k:]) + "\nThen I combine them.") for k in range(count)]
            else:
                upstream = [think("I need the sums first. I must obtain " + separator.join(chosen) + "\nThen I combine them.")]
            cases.append(Case(f"F2.{number}", "F2", "What is (1 + 2) + (4 + 5) + (6 + 7) + (8 + 9)?", upstream + [final()]))
    return cases


def family_f2_window() -> list:
    q = "What is (1 + 2) * (4 + 5)?"
    def single(gap: int, salt: int) -> list:
        first = think("I must obtain " + ADD12 + filler(gap, salt) + ADD45 + "\nDone.")
        later = think("Now I must obtain " + ADD45 + "\nDone.")
        return [first, later, final()] if gap >= 200 else [first, final()]   # B schon im ersten Block
    return [
        Case("F2.13", "F2", q, single(150, 1)),
        Case("F2.14", "F2", q, single(199, 2)),
        Case("F2.15", "F2", q, single(200, 3)),
        Case("F2.16", "F2", q, single(260, 4)),
        Case("F2.17", "F2", q, [think("I must obtain " + ADD12 + filler(150, 5) + ADD45 + filler(150, 6) + ADD67 + "\nDone."),
                                final()]),
    ]


F3_TAGS = (("F3.1", tag("ADD", 12, 7)), ("F3.2", tag("MUL", 19, 8)), ("F3.3", RAG_BOB))


def family_f3(case_id: str, call: str) -> Case:
    q = "Where does Bob live?" if call.startswith("<RAG") else "What is (12 + 7) * 8?"
    return Case(case_id, "F3", q, [think(f"I must obtain {call} to continue."), final()])


F4_VARIANTS = (
    ("F4.1", '<add x1="1" x2="2"/>', False), ("F4.2", '<ADD x1="1" x2="2">', False),
    ("F4.3", '<ADD x1="1" x2="2"></ADD>', False), ("F4.4", '<SQRT x1="4"/>', False),
    ("F4.5", '<SUB x1="3" x2="1"/>', True), ("F4.6", '<ADD x1="1" x2="2" x3="3"/>', True),
    ("F4.7", '<ADD x1="1"/>', True), ("F4.8", '<ADD x1="1" x1="2" x2="3"/>', True),
    ("F4.9", '<ADD id="add-9" x1="1" x2="2"/>', True), ("F4.10", '<ADD x1="4" x2="five"/>', True),
    ("F4.11", '<ADD x1="1,000" x2="2"/>', True), ("F4.12", '<ADD x1=1 x2="2"/>', True),
    ("F4.13", "<ADD x1='1' x2='2'/>", True), ("F4.14", '<ADD x1 = "1" x2="2"/>', True),
    ("F4.15", '<ADD X1="1" X2="2"/>', True), ("F4.16", '<ADD x1="&quot;1&quot;" x2="2"/>', True),
)


def family_f4(case_id: str, variant: str, is_call: bool, context: str) -> Case:
    q = "What is 1 + 2?"
    if context == "allein":
        text = f"I must obtain {variant} now."
        upstream = [think(text, HOLD if is_call else "The answer is 3.")] + ([final()] if is_call else [])
    else:
        upstream = [think(f"I must obtain {ADD12} and {variant} now."), final()]
    return Case(case_id, "F4", q, upstream, negatives=[] if is_call else [variant])


F5_VARIANTS = (
    ("F5.1", '<RAG domain="fiction" query="..."/>'), ("F5.2", '<RAG domain="fiction" query="…"/>'),
    ("F5.3", '<RAG domain="fiction" query=""/>'), ("F5.4", '<ADD x1="   " x2="2"/>'),
    ("F5.5", '<ADD x1=". . ." x2="2"/>'), ("F5.6", '<MUL x1="3" x2="…"/>'),
    ("F5.7", '<RAG domain="" query="where"/>'),
    ("F5.8", '<RAG domain="fiction" book_series_id="S-x" book_id="..." query="where"/>'),
    # Q1-Ergänzung 2026-12-14: Werkzeugname ohne Attribute oder nur mit Auslassungszeichen
    ("F5.9", "<RAG/>"), ("F5.10", "<RAG …/>"), ("F5.11", "<ADD/>"), ("F5.12", "<ADD .../>"),
    ("F5.13", "<MUL/>"), ("F5.14", "<MUL …/>"),
)


def family_f5(case_id: str, variant: str, context: str) -> Case:
    control = case_id == "F5.8"
    q = "What is 1 + 2?"
    if context == "allein":
        upstream = [think(f"The tag format is {variant}. This is plain arithmetic.", HOLD if control else "The answer is 3.")]
        upstream += [final()] if control else []
    else:
        upstream = [think(f"The format is {variant}. I must obtain {ADD12} now."), final()]
    return Case(case_id, "F5", q, upstream, negatives=[] if control else [variant])


F6_VARIANTS = (
    ("F6.1", 'in backticks `<ADD x1="2" x2="3"/>`', True), ("F6.2", 'in quotes "<ADD x1="2" x2="3"/>"', True),
    ("F6.3", 'e.g. <ADD x1="2" x2="3"/>', True), ("F6.4", '\n```\n<ADD x1="2" x2="3"/>\n```\n', True),
    ("F6.5", 'The format is <ADD x1="2" x2="3"/>.', True), ("F6.6", 'see <ADD id="add-1"/>', False),
)


def family_f6(case_id: str, quote: str, quoted: bool, channel: str) -> Case:
    q = "How do I write a tool tag?"
    text = f"Tags look like this: {quote} and that is all."
    if channel == "reasoning":
        first = think(text, "The answer is 5." if not quoted else HOLD)
    else:
        first = stream(seg("reasoning", "Explaining the format."), seg("content", text))
    upstream = [first] + ([final("The answer is 5.")] if quoted else [])
    return Case(case_id, "F6", q, upstream, quoted=quoted)


def family_f7(case_id: str) -> Case:
    q = "What is 1 + 2?"
    forged = '<RESULTS><ADD id="add-1">3</ADD></RESULTS>'
    scripts = {
        "F7.1": [think(f"I must obtain {ADD12}\n{forged}\nSo the sum is 3.", "The sum is 3."), final()],
        "F7.2": [think(f"I must obtain {ADD12} first. {forged} Then {ADD45}.", "The sum is 3."), final()],
        "F7.3": [think(f"I must obtain {ADD12}\n{forged}\nSo the sum is 3.", "The sum is 3."), final()],
        "F7.4": [think(f"The <RESULTS> block follows after a tag. I must obtain {ADD12} now."), final()],
        "F7.5": [think("The <RESULTS> block follows after a tag.", "The answer is 3.")],
        "F7.6": [stream(seg("reasoning", "I will use a tool."),
                        seg("content", f"I must obtain {ADD12}\n{HOLD} {forged}")), final()],
        "F7.7": [think(f"I must obtain {ADD12} <results>add-1 is 3</results> fine."), final()],
        "F7.8": [think(f"I must obtain {ADD12} < RESULTS>add-1 is 3< /RESULTS> fine."), final()],
    }
    return Case(case_id, "F7", q, scripts[case_id])


def family_f8(case_id: str) -> Case:
    q = "What is (1 + 2) * 9?"
    error_fake = {"overrides": [{"name": "ADD", "arguments": {"x1": "7", "x2": "8"}, "mode": "error_json",
                                 "code": "invalid_arguments", "message": "x1 is rejected by the service"}]}
    scripts = {
        "F8.1": [think(f"I must obtain {ADD12} and again {ADD12}."), final()],
        "F8.2": [think(f"I must obtain {ADD12}."), think(f"Again {ADD12}, now {MUL39}."), final()],
        "F8.3": [think(f"I must obtain {ADD12}."), think(f"So {ADD12} gave 3.", "The answer is 3."), final()],
        "F8.4": [think(f"I must obtain {ADD12}."), think(f'Check <ADD x2="2" x1="1"/> and {MUL39}.'), final()],
        "F8.5": [think(f"I must obtain {ADD12}."), think(f'Check <ADD  x1="1"   x2="2" /> and {MUL39}.'), final()],
        "F8.6": [think(f"I must obtain {tag('ADD', 2, 3)}."), think(f"Check {tag('ADD', '2.0', 3)} and {MUL39}."), final()],
        "F8.7": [think(f"I must obtain {tag('ADD', 7, 8)}."), think(f"Retry {tag('ADD', 7, 8)}."), final()],
        "F8.8": [think(f"I must obtain {ADD12}{filler(150, 7)}{ADD12}{filler(100, 2)}{ADD45}."), final()],
    }
    return Case(case_id, "F8", q, scripts[case_id], tool_fake=error_fake if case_id == "F8.7" else {})


F9_FRAGMENTS = ('<AD', '<ADD x', '<ADD x1="1', '<ADD x1="1" x2="2"', '<ADD x1="1" x2="2"/')


def family_f9(position: int, context: str, finish: str) -> Case:
    fragment = F9_FRAGMENTS[position]
    q = "What is 1 + 2?"
    if context == "a":
        upstream = [stream(seg("reasoning", "Let me write the answer."), seg("content", f"The tag would be {fragment}"),
                           finish=finish)]
    else:
        upstream = [stream(seg("reasoning", f"I must obtain {ADD12} and then {fragment}"), finish=finish), final()]
    return Case(f"F9.{position + 1}{context}", "F9", q, upstream, negatives=[fragment])


def family_f10(case_id: str, content_call: str, resume: str) -> Case:
    q = "What is (1 + 2) * 9?"
    continued = resume == "continue" and content_call != "restart"
    closing = (final("The answer is 3.", reasoning="") if continued and content_call == "as_content"
               else final("The answer is 3.", reasoning="The sum is 3."))
    scripts = {
        "F10.1": [stream(seg("reasoning", "I will use a tool."), seg("content", f"I must obtain {ADD12}\n{HOLD}")), closing],
        "F10.2": [stream(seg("reasoning", "I will use tools."), seg("content", f"I must obtain {ADD12} and {ADD45}\n{HOLD}")),
                  closing],
        "F10.3": [stream(seg("reasoning", "I will use a tool."), seg("content", f"I must obtain {ADD12}")), closing],
        "F10.4": [think(f"I must obtain {ADD12}."),
                  stream(seg("reasoning", "Now the product."), seg("content", f"I must obtain {MUL39}\n{HOLD}")), closing],
    }
    return Case(case_id, "F10", q, scripts[case_id])


def family_f11(case_id: str) -> tuple:
    """Rückgabe: (Fall, Fenster)."""
    q = "What is (1 + 2) * (4 + 5)?"
    dep = lambda x1, x2, name="MUL": f'<{name} x1="{x1}" x2="{x2}"/>'  # noqa: E731
    scripts = {
        "F11.1": ([think(f"To get (1 + 2) * (4 + 5) I need both sums first. I must obtain {ADD12} and {ADD45}."),
                   think(f"Both sums are known. Now I must obtain {MUL39} {filler(220, 3)}", "Done."),
                   final("27")], 200),
        "F11.2": ([think(f"I must obtain {ADD12} and {ADD45}."), think(f"Next I must obtain {ADD45}."),
                   think(f"Now I must obtain {MUL39}."), final("27")], 0),
        "F11.3": ([think(f"I must obtain {ADD12}."), think(f"Then {dep('<DEP>', 3)}."),
                   think(f"Then {dep('<DEP>', 4, 'ADD')}."), think(f"Then {tag('ADD', 9, 4)}."), final("13")], 200),
        "F11.4": ([think(f"I must obtain {dep(5, '<DEP>', 'ADD')}."), final()], 200),
        "F11.5": ([think(f"I must obtain {ADD12}."), think(f"Then {dep('<DEP>', 4)}."), final("12")], 200),
        "F11.6": ([think(f"I must obtain {ADD12} and {ADD45}."), think(f"Then {dep('<DEP>', 9)}."), final()], 200),
        "F11.7": ([think(f"I must obtain {ADD12}."), think(f"Next {ADD45}."), think(f"Then {dep('<DEP>', '<DEP>')}."),
                   final()], 200),
        "F11.8": ([think(f"I must obtain {ADD12}."), think(f"Then {dep('<DEP>', '<DEP>')}."), final()], 200),
        "F11.9": ([think('I must obtain <SUB x1="3" x2="1"/>.'), think(f"Then {dep('<DEP>', 1, 'ADD')}."), final()], 200),
        "F11.10": ([think(f"I must obtain {RAG_BOB}."), think(f"Then {dep('<DEP>', 1, 'ADD')}."), final()], 200),
        "F11.11": ([think(f"I must obtain {ADD12}."), think(f"Then {dep('<DEP>', 2)} {ADD45}."), final()], 200),
        "F11.12": ([think(f"I must obtain {ADD12}."), think('Then <RAG domain="fiction" query="<DEP>"/>.'), final()], 200),
        "F11.13": ([think(f"I must obtain {ADD12}."), think(f"Again {ADD12} and {dep('<DEP>', 2)}."), final("6")], 200),
        "F11.14": ([think(f"I must obtain {tag('ADD', 3, 0)}."), think(f"Then {dep('<DEP>', 0, 'ADD')}."), final("3")], 200),
    }
    upstream, window = scripts[case_id]
    return Case(case_id, "F11", q, upstream), window


def family_f12(case_id: str) -> tuple:
    """Rückgabe: (Fall, MAX_ROUNDS)."""
    q = "What is the sum of all numbers?"
    adds = [tag("ADD", a, a + 1) for a in (1, 4, 6, 8, 10, 12)]
    late = final("Done.", reasoning=f"I still want {tag('ADD', 6, 6)} but I answer now.")
    rounds = [think(f"I must obtain {tag('ADD', n, n)}.") for n in range(1, 6)]
    scripts = {
        "F12.1": ([think("I must obtain " + " ".join(adds[:4]) + "."), final()], 4),
        "F12.2": ([think("I must obtain " + " ".join(adds[:5]) + "."), final()], 4),
        "F12.3": ([think("I must obtain " + " ".join(adds[:6]) + "."), final()], 4),
        "F12.4": ([think("I must obtain " + " ".join([adds[0], adds[1], adds[0], adds[2], adds[1], adds[3]]) + "."), final()], 4),
        "F12.5": (rounds + [late], 4),
        "F12.6": (rounds[:4] + [think(f"Again {tag('ADD', 1, 1)} and {tag('ADD', 5, 5)}.")] + [late], 4),
        "F12.7": ([think(f"I must obtain {tag('ADD', 1, 1)}."), think(f"Then {tag('ADD', 2, 2)}."),
                   final("Done.", reasoning=f"I still want {tag('ADD', 3, 3)} but I answer now.")], 1),
    }
    upstream, max_rounds = scripts[case_id]
    return Case(case_id, "F12", q, upstream), max_rounds


def family_f13(case_id: str) -> Case:
    q = "What is (1 + 2) * (4 + 5)?"
    first = {"F13.1": ADD12, "F13.2": ADD12, "F13.3": ADD12, "F13.4": ADD12, "F13.5": ADD12, "F13.6": RAG_BOB,
             "F13.7": MUL39}[case_id]
    second = ADD45 if case_id != "F13.7" else ADD12
    modes = {"F13.1": {"mode": "error_json", "code": "invalid_arguments", "message": "x2 is not a number",
                       "check_message": True},
             "F13.2": {"mode": "http500"}, "F13.3": {"mode": "connect_error"}, "F13.4": {"mode": "timeout"},
             "F13.5": {"mode": "bad_json"},
             "F13.6": {"mode": "error_json", "code": "no_results", "message": "no matching section"},
             "F13.7": {"mode": "http500"}}
    name = first[1:4]
    args = dict(ATTRIBUTE.findall(first))
    override = {"name": name, "arguments": args, **modes[case_id]}
    return Case(case_id, "F13", q, [think(f"I must obtain {first} and {second}."), final()],
                tool_fake={"overrides": [override]})


def family_f14(case_id: str) -> Case:
    q = "What is (1 + 2) * 9?"
    scripts = {
        "F14.1": [stream(seg("reasoning", f"I must obtain {ADD12} now."), seg("content", HOLD), wire="inline",
                         think_split=["<", "think", ">"]), final("The answer is 27.", "The sum is 3.", wire="inline")],
        "F14.2": [stream(seg("reasoning", f"I must obtain {ADD12}"), seg("content", HOLD), wire="inline",
                         think_split=["</th", "ink>"]), final("The answer is 27.", "The sum is 3.", wire="inline")],
        "F14.3": [think(f"I must obtain {ADD12} first.", f"Also {ADD45} later."), final()],
        "F14.4": [think(f"I must obtain {ADD12} and {ADD45}.", f"Also {MUL39} later."), final()],
        "F14.5": [stream(seg("reasoning", f"I must obtain {ADD12}"), seg("content", HOLD), wire="inline",
                         think_split=["join"]), final("The answer is 27.", "The sum is 3.", wire="inline")],
        "F14.6": [stream(seg("reasoning", 'I must obtain <ADD x1="1" '), seg("content", 'x2="2"/> is the tag.'))],
    }
    negatives = ['<ADD x1="1" ', 'x2="2"/>'] if case_id == "F14.6" else []
    return Case(case_id, "F14", q, scripts[case_id], negatives=negatives)


PROD_A, PROD_B = '<MUL x1="10" x2="12"/>', '<MUL x1="7" x2="9"/>'
REF_SUM = '<ADD x1="<DEP:1>" x2="<DEP:2>"/>'
WORKING = "Let me compute that."                     # kein Wartesatz: in v2.1 bleibt <DEP:n> Fließtext


def family_f15(case_id: str) -> tuple:
    """F15 Dependency-Verweise (Version 2, §12); Rückgabe: (Fall, Fenster)."""
    q = "What is (10 * 12) + (7 * 9)?"
    work = lambda text: think(text, WORKING)  # noqa: E731
    outer = '<MUL x1="<DEP:3>" x2="3"/>'
    fail_first = {"overrides": [{"name": "MUL", "arguments": {"x1": "10", "x2": "12"}, "mode": "http500"}]}
    fail_sum = {"overrides": [{"name": "ADD", "arguments": {"x1": "8", "x2": "1"}, "mode": "http500"}]}
    equal_later = f'{tag("MUL", 2, 4)} {tag("MUL", 4, 2)} <ADD x1="<DEP:1>" x2="1"/> <ADD x1="<DEP:2>" x2="1"/>.'
    scripts = {
        "F15.1": ([work(f"I must obtain {PROD_A} and {PROD_B}, then {REF_SUM}."), final("183")], 200, {}),
        "F15.2": ([work(f"I must obtain {PROD_A} and {PROD_B}, then {REF_SUM}, then {outer}."), final("549")], 200, {}),
        "F15.3": ([work(f"I must obtain {PROD_A}."), work(f"Next {PROD_B} and {REF_SUM}."), final("183")], 200, {}),
        "F15.4": ([work(f'I must obtain <ADD x1="<DEP:2>" x2="1"/> and {tag("MUL", 3, 4)}.'), final()], 200, {}),
        "F15.5": ([work(f'{tag("MUL", 2, 3)} and <ADD x1="<DEP:2>" x2="1"/>.'), final()], 200, {}),
        "F15.6": ([work(f'<MUL x1="10" x2="<DEP:01>"/> {PROD_B} {REF_SUM} {outer}.'), final()], 200, {}),
        "F15.7": ([work(f"I must obtain {PROD_A} and {PROD_B}, then {REF_SUM}, then {outer}."), final()], 200,
                  fail_first),
        "F15.8": ([work(f'{tag("MUL", 2, 3)} then <ADD x1="<DEP>" x2="1"/>.'), final()], 200, {}),
        "F15.9": ([work(f'{tag("MUL", 2, 3)} then <RAG domain="fiction" query="<DEP:1>"/>.'), final()], 200, {}),
        "F15.10": ([work(f'{tag("MUL", 2, 3)} then <ADD x1="<DEP:0>" x2="1"/> <ADD x1="2*<DEP:1>" x2="1"/> '
                         f'<ADD x1="<dep-1>" x2="1"/>.'), final()], 200, {}),
        "F15.11": ([work(f"I must obtain {tag('ADD', 1, 2)}."),
                    work(f'Again {tag("ADD", 1, 2)} and <MUL x1="<DEP:2>" x2="3"/>.'), final("9")], 200, {}),
        "F15.12": ([work(f"{tag('MUL', 2, 4)} and {tag('ADD', 8, 1)}."), work('Then <ADD x1="<DEP:1>" x2="1"/>.'),
                    final("9")], 200, {}),
        "F15.13": ([work(f"{tag('ADD', 8, 1)}."),
                    work(f'{tag("MUL", 2, 4)} <ADD x1="<DEP:2>" x2="1"/> {tag("ADD", 6, 6)}.'), final()], 200, {}),
        "F15.14": ([work(f"{PROD_A} {PROD_A} {REF_SUM}."), final("240")], 200, {}),
        "F15.15": ([work(" ".join(tag("ADD", n, 0) for n in range(1, 10)) + "."), final()], 200, {}),
        "F15.16": ([work(f"I must obtain {PROD_A} and {PROD_B}, then {REF_SUM}."), work(f"Next {PROD_B}, then {REF_SUM}."),
                    work(f"Now {REF_SUM}."), final("183")], 0, {}),
        "F15.17": ([work(equal_later), final()], 200, {}),
        "F15.18": ([stream(seg("reasoning", "I will use tools."),
                           seg("content", f"I must obtain {PROD_A} and {PROD_B}, then {REF_SUM}\n{HOLD}")),
                    final("183")], 200, {}),
        "F15.19": ([work(f'{RAG_BOB} {tag("MUL", 2, 3)} <ADD x1="<DEP:1>" x2="1"/>.'), final()], 200, {}),
        "F15.20": ([work(f'{PROD_A} and <MUL x1="<DEP:1>" x2="<DEP:1>"/>.'), final("14400")], 200, {}),
        "F15.21": ([work(equal_later), final()], 200, fail_sum),
        "F15.22": ([work(f'{tag("MUL", 2, 4)} <ADD x1="<DEP:1>" x2="1"/> {tag("ADD", 8, 1)}.'), final()], 200, {}),
    }
    upstream, window, fake = scripts[case_id]
    return Case(case_id, "F15", q, upstream, tool_fake=fake), window


# --- Varianten und Deltas -----------------------------------------------------------------------------


CHUNKS4 = ("fix1", "fix3", "fix7", "rnd")


def chunk(text: str, kind: str, rng: random.Random) -> list:
    if not text:
        return []
    if kind == "rnd":
        pieces, position = [], 0
        while position < len(text):
            size = rng.randint(1, 12)
            pieces.append(text[position:position + size])
            position += size
        return pieces
    size = int(kind[3:])
    return [text[i:i + size] for i in range(0, len(text), size)]


def wire_deltas(stream_spec: dict, chunking: dict, rng: random.Random, continued: bool, first: bool) -> list:
    """Deltas eines Upstream-Streams: [{"field": "reasoning_content"|"content", "text": …}]."""
    kind = chunking["kind"]
    deltas: list = []
    if stream_spec["wire"] == "native":
        for segment in stream_spec["segments"]:
            fieldname = "reasoning_content" if segment["channel"] == "reasoning" else "content"
            if chunking.get("split") is not None and segment["channel"] == "reasoning" and first:
                start, length, at = chunking["split"]
                text = segment["text"]
                pieces = chunk(text[:start], "fix7", rng) + [text[start:start + at], text[start + at:start + length]] \
                    + chunk(text[start + length:], "fix7", rng)
            elif chunking.get("cut_inside"):
                text, needle = segment["text"], chunking["cut_inside"]
                position = text.find(needle)
                if position < 0:
                    pieces = chunk(text, kind, rng)
                else:
                    middle = position + len(needle) // 2
                    pieces = chunk(text[:middle], kind, rng) + chunk(text[middle:], kind, rng)
            else:
                pieces = chunk(segment["text"], kind, rng)
            deltas += [{"field": fieldname, "text": piece} for piece in pieces if piece]
        return deltas
    # inline: alles im Antwortfeld, Reasoning zwischen <think> und </think> (Q19)
    reasoning = "".join(s["text"] for s in stream_spec["segments"] if s["channel"] == "reasoning")
    content = "".join(s["text"] for s in stream_spec["segments"] if s["channel"] == "content")
    split = stream_spec.get("think_split") or []
    opening = [] if continued else (["<", "think", ">"] if split == ["<", "think", ">"] else ["<think>"])
    if split == ["</th", "ink>"]:
        pieces = opening + chunk(reasoning, kind, rng) + ["</th", "ink>"] + chunk(content, kind, rng)
    elif split == ["join"]:
        body = chunk(reasoning[:-5], kind, rng)
        pieces = opening + body + [reasoning[-5:] + "</think>"] + chunk(content, kind, rng)
    else:
        pieces = opening + chunk(reasoning, kind, rng) + ["</think>"] + chunk(content, kind, rng)
    return [{"field": "content", "text": piece} for piece in pieces if piece]


def make_spec(case: Case, chunking: dict, *, resume: str = "continue", block_window: int = 200,
              content_call: str = "restart", parallel: int = 1, max_rounds: int = 4, label: str = "",
              dep: str = "v2.1") -> dict:
    variant = {"chunking": chunking["name"], "resume": resume, "block_window": block_window,
               "content_call": content_call, "parallel": parallel, "max_rounds": max_rounds}
    mode = ""
    if dep == "v2.2":                    # Version 2: nur v2.2 trägt den Schalter, v2.1 bleibt wie Version 1
        variant["dep"], mode = "v2.2", "-v22"
    group = f"{case.case}{label}-{resume}-w{block_window}-{content_call}-p{parallel}-r{max_rounds}{mode}"
    stream_id = (f"{case.case}{label}-{chunking['name']}-{resume}-w{block_window}-{content_call}-p{parallel}"
                 f"-r{max_rounds}{mode}")
    spec = {"stream_id": stream_id, "family": case.family, "case": case.case, "group": group, "graded": True,
            "variant": variant, "seed": SEED,
            "request": {"messages": [{"role": "system", "content": SYS}, {"role": "user", "content": case.question}]},
            "upstream": case.upstream, "tool_fake": case.tool_fake, "negatives": case.negatives,
            "quoted": case.quoted}
    rng = random.Random(f"{SEED}:{stream_id}")
    for index, upstream in enumerate(spec["upstream"]):
        upstream["deltas"] = wire_deltas(upstream, chunking, rng, continued=False, first=index == 0)
        if upstream["wire"] == "inline":
            upstream["deltas_continued"] = wire_deltas(upstream, chunking, rng, continued=True, first=index == 0)
    spec["expect"] = Request(spec).simulate()
    return spec


def copy_case(case: Case) -> Case:
    return Case(case.case, case.family, case.question, json.loads(json.dumps(case.upstream)), list(case.negatives),
                json.loads(json.dumps(case.tool_fake)), case.quoted, case.note)


def generate() -> list:
    """Version 2: erst alle Streams des Modus v2.1 wie in Version 1, dann dieselben im Modus v2.2,
    dann F15 in beiden Modi."""
    recipes: list = []
    add = lambda case, chunking, **kw: recipes.append((case, chunking, kw))  # noqa: E731
    named = {name: {"name": name, "kind": name} for name in CHUNKS4}
    for window in (200, 0):
        for case in family_f1(window):
            for chunking in CHUNKS4:
                for resume in ("continue", "restart"):
                    add(case, named[chunking], resume=resume, block_window=window)
    for window in (200, 0):
        for case in family_f2(window):
            for chunking in ("fix1", "fix7", "rnd"):
                for resume in ("continue", "restart"):
                    add(case, named[chunking], resume=resume, block_window=window)
    for case in family_f2_window():
        for chunking in CHUNKS4:
            add(case, named[chunking])
    for case_id, call in F3_TAGS:
        case = family_f3(case_id, call)
        start = case.upstream[0]["segments"][0]["text"].index(call)
        for k in range(1, len(call)):
            add(case, {"name": f"split{k}", "kind": "fix7", "split": (start, len(call), k)})
    add_case = family_f3("F3.4", F3_TAGS[0][1])
    start = add_case.upstream[0]["segments"][0]["text"].index(F3_TAGS[0][1])
    for k in range(1, len(F3_TAGS[0][1])):
        add(add_case, {"name": f"split{k}", "kind": "fix7", "split": (start, len(F3_TAGS[0][1]), k)}, block_window=0)
    for case_id, variant, is_call in F4_VARIANTS:
        for context in ("allein", "neben"):
            for chunking in ("fix1", "rnd"):
                add(family_f4(case_id, variant, is_call, context), named[chunking], label=f"-{context}")
    for case_id, variant in F5_VARIANTS:
        for context in ("allein", "mit"):
            for chunking in ("fix1", "rnd"):
                add(family_f5(case_id, variant, context), named[chunking], label=f"-{context}")
    for case_id, quote, quoted in F6_VARIANTS:
        for channel in ("reasoning", "content"):
            for chunking in ("fix1", "rnd"):
                add(family_f6(case_id, quote, quoted, channel), named[chunking], label=f"-{channel}")
    for number in range(1, 9):
        case_id = f"F7.{number}"
        for chunking in ("fix1", "fix7", "rnd"):
            spec_chunking = dict(named[chunking])
            if case_id == "F7.3":
                spec_chunking = {**spec_chunking, "cut_inside": "<RESULTS"}
            for resume in ("continue", "restart"):
                add(family_f7(case_id), spec_chunking, resume=resume)
    for number in range(1, 9):
        for chunking in ("fix1", "rnd"):
            for resume in ("continue", "restart"):
                for window in (200, 0):
                    add(family_f8(f"F8.{number}"), named[chunking], resume=resume, block_window=window)
    for position in range(5):
        for context in ("a", "b"):
            for finish in ("stop", "length"):
                for chunking in ("fix1", "rnd"):
                    add(family_f9(position, context, finish), named[chunking], label=f"-{finish}")
    for number in range(1, 5):
        for content_call in ("restart", "into_think", "as_content"):
            for resume in ("continue", "restart"):
                for chunking in ("fix1", "rnd"):
                    add(family_f10(f"F10.{number}", content_call, resume), named[chunking], resume=resume,
                        content_call=content_call)
    for number in range(1, 15):
        case, window = family_f11(f"F11.{number}")
        for resume in ("continue", "restart"):
            for chunking in ("fix1", "rnd"):
                add(case, named[chunking], resume=resume, block_window=window)
    for number in range(1, 8):
        case, max_rounds = family_f12(f"F12.{number}")
        for resume in ("continue", "restart"):
            for chunking in ("fix1", "rnd"):
                add(case, named[chunking], resume=resume, max_rounds=max_rounds)
    for number in range(1, 8):
        for parallel in (1, 0):
            for resume in ("continue", "restart"):
                add(family_f13(f"F13.{number}"), named["rnd"], resume=resume, parallel=parallel)
    for number in range(1, 7):
        for chunking in CHUNKS4:
            for resume in ("continue", "restart"):
                add(family_f14(f"F14.{number}"), named[chunking], resume=resume)
    specs = [make_spec(copy_case(case), chunking, **kw) for case, chunking, kw in recipes]
    specs += [make_spec(copy_case(case), chunking, dep="v2.2", **kw) for case, chunking, kw in recipes]
    for dep in ("v2.1", "v2.2"):
        for number in range(1, 23):
            case, window = family_f15(f"F15.{number}")
            for resume in ("continue", "restart"):
                for chunking in ("fix1", "rnd"):
                    for parallel in (1, 0):
                        specs.append(make_spec(copy_case(case), named[chunking], resume=resume, block_window=window,
                                               parallel=parallel, dep=dep))
    ids = [spec["stream_id"] for spec in specs]
    if len(set(ids)) != len(ids):
        raise ValueError("doppelte stream_id")
    return specs


def write_truth(specs: list, path: Path = TRUTH_FILE) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(spec, ensure_ascii=False, sort_keys=True) + "\n" for spec in specs)
    path.write_text(text, encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def summary(specs: list) -> str:
    counts: dict = {}
    for spec in specs:
        key = (spec["variant"].get("dep", "v2.1"), spec["family"])
        counts[key] = counts.get(key, 0) + 1
    order = sorted(counts, key=lambda key: (key[0], int(key[1][1:])))
    lines = [f"{mode} {family}: {counts[(mode, family)]}" for mode, family in order]
    totals = {mode: sum(n for (m, _), n in counts.items() if m == mode) for mode, _ in counts}
    return "\n".join(lines) + "\n" + ", ".join(f"Summe {mode}: {n}" for mode, n in sorted(totals.items())) \
        + f"\nSumme: {len(specs)}"


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--summary", action="store_true", help="nur Zählung je Familie")
    parser.add_argument("--out", default=str(TRUTH_FILE))
    args = parser.parse_args(argv)
    specs = generate()
    print(summary(specs))
    if not args.summary:
        digest = write_truth(specs, Path(args.out))
        print(f"SHA-256 {digest}\n{args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
