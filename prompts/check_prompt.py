"""Statische Prüfung des System-Prompts gegen Protokoll V1 (tools/PROTOCOL.md).

Prüft ohne LLM-Anfrage:
- Jedes Vorkommen von <MUL, <ADD, <RAG, <SUB oder <DIV ist genau eines von:
  Aufruf, Verweis (Erkennungsmuster aus PROTOCOL.md) oder Ergebniselement in <RESULTS>.
- Aufrufe haben gültige Argumente (MUL/ADD: genau x1 und x2 als Zahl oder <DEP>;
  RAG: domain und query, optional book_series_id und book_id, kein <DEP>).
  Im Modus v2.2 (--v22 oder Dateiname mit v2_2): x1/x2 Zahl oder <DEP:id> mit einer id kleiner als die
  Nummer des Aufrufs, ADD/MUL tragen ihre Nummer als id, Ergebnisse von ADD/MUL haben die
  Nummer als id, RAG-Ergebnisse rag-N, kein dep.
- query hat höchstens 200 Zeichen und keine Anführungszeichen oder Apostrophe.
- Verweise tragen nur eine gültige id, zu der vorher ein Ergebnis in <RESULTS> steht
  (innerhalb eines <EXAMPLE> im selben Beispiel).
- Alle Domänen-, Reihen- und Buch-IDs existieren im Katalog des Prompts (<DOMAIN>).
- Liegt data/catalog.json vor, stimmt der Katalog im Prompt damit überein.

Aufruf aus dem Repo-Root:
    .venv\\Scripts\\python.exe prompts\\check_prompt.py [prompt] [--catalog data/catalog.json]
Exit-Code 0 ohne Fehler, 1 bei Fehlern, 2 bei fehlenden Dateien.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT = REPO_ROOT / "prompts" / "system_v1.xml"
DEFAULT_PROTOCOL = REPO_ROOT / "tools" / "PROTOCOL.md"
DEFAULT_CATALOG = REPO_ROOT / "data" / "catalog.json"

TOOL_NAMES = ("MUL", "ADD", "RAG", "SUB", "DIV")
RESERVED = {"SUB", "DIV"}
DEP = "<DEP>"
DEP_REF_RE = re.compile(r"<DEP:([1-9][0-9]*)>")
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
ATTR_RE = re.compile(r'([a-z][a-z0-9_]*)="((?:[^"<>]*|<DEP>))"')
# Modus v2.2 (PROTOCOL.md §12): Werte dürfen <DEP:id> enthalten, ADD/MUL tragen die Nummer ihres Aufrufs als id.
ATTR_V22_RE = re.compile(r'([a-z][a-z0-9_]*)="((?:[^"<>]|<[^<>"]*>)*)"')
CALL_V22_RE = re.compile(
    r'<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="(?:[^"<>]|<[^<>"]*>)*")*)\s*/>'
)
CALL_NUMBER_RE = re.compile(r"[1-9][0-9]*")
OPEN_RE = re.compile(r"<(" + "|".join(TOOL_NAMES) + r")\b")
# Ergebniselement: öffnender Tag mit id (und optional source/error), Inhalt, schließender Tag.
RESULT_RE = re.compile(
    r'<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="[^"<>]*")+)\s*>([^<]+)</\1>'
)
RESULTS_BLOCK_RE = re.compile(r"<RESULTS>(.*?)</RESULTS>", re.S)
EXAMPLE_RE = re.compile(r"<EXAMPLE\b[^>]*>.*?</EXAMPLE>", re.S)
QUOTE_CHARS = "\"'‘’‚‛“”„«»`"
MAX_QUERY = 200


@dataclass
class Tag:
    line: int
    pos: int
    text: str
    name: str
    kind: str  # call | reference | result | unknown
    attrs: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class Catalog:
    domain: str | None = None
    description: str | None = None
    # book_series_id -> {"title": str | None, "books": {book_id: title | None}}
    series: dict[str, dict] = field(default_factory=dict)


def load_pattern(protocol_path: Path) -> re.Pattern:
    """Liest das Erkennungsmuster aus dem Abschnitt 'Erkennungsmuster' in PROTOCOL.md."""
    text = protocol_path.read_text(encoding="utf-8")
    m = re.search(r"### Erkennungsmuster.*?```text\s*\n(.*?)\n```", text, re.S)
    if not m:
        raise ValueError(f"Erkennungsmuster nicht gefunden in {protocol_path}")
    return re.compile(m.group(1).strip())


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def parse_attrs(raw: str, v22: bool = False) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for key, value in (ATTR_V22_RE if v22 else ATTR_RE).findall(raw):
        attrs[key] = value
    return attrs


def parse_prompt_catalog(text: str) -> Catalog:
    """Katalog aus dem Abschnitt <DOMAIN> des Prompts."""
    cat = Catalog()
    dom = re.search(r'<DOMAIN\s+id="([^"]+)"[^>]*>(.*?)</DOMAIN>', text, re.S)
    if not dom:
        return cat
    cat.domain = dom.group(1)
    desc = re.search(r'<DOMAIN\s[^>]*\bdescription="([^"]*)"', text)
    cat.description = desc.group(1) if desc else None
    for sm in re.finditer(
        r'<BOOK_SERIES\s+book_series_id="([^"]+)"\s*>(.*?)</BOOK_SERIES>', dom.group(2), re.S
    ):
        body = sm.group(2)
        title = re.search(r"^\s*<title>(.*?)</title>", body, re.S)
        books = {
            bm.group(1): (re.search(r"<title>(.*?)</title>", bm.group(2), re.S) or [None, None])[1]
            for bm in re.finditer(r'<BOOK\s+book_id="([^"]+)"\s*>(.*?)</BOOK>', body, re.S)
        }
        cat.series[sm.group(1)] = {"title": title.group(1) if title else None, "books": books}
    return cat


def parse_json_catalog(data) -> Catalog:
    """Tolerantes Einlesen von data/catalog.json, da das Schema aus S2 stammt.

    Sucht rekursiv nach Objekten mit einer Reihen-ID (Wert 'S-...') und Buch-IDs
    (Wert 'B-<Zahl>'); 'title' im selben Objekt gilt als Titel.
    """
    cat = Catalog()
    series_re = re.compile(r"^S-[a-z0-9_]+$")
    book_re = re.compile(r"^B-\d+$")

    def walk(obj, series: str | None) -> None:
        if isinstance(obj, list):
            for item in obj:
                walk(item, series)
            return
        if not isinstance(obj, dict):
            return
        for key in ("domain", "domain_id"):
            if isinstance(obj.get(key), str) and cat.domain is None:
                cat.domain = obj[key]
                if isinstance(obj.get("description"), str):
                    cat.description = obj["description"]
        if obj.get("type") == "domain" and isinstance(obj.get("id"), str) and cat.domain is None:
            cat.domain = obj["id"]
        values = {k: v for k, v in obj.items() if isinstance(v, str)}
        own_series = next((v for v in values.values() if series_re.match(v)), None)
        own_book = next((v for v in values.values() if book_re.match(v)), None)
        title = values.get("title")
        current = own_series or series
        if own_series and not own_book:
            entry = cat.series.setdefault(own_series, {"title": None, "books": {}})
            entry["title"] = entry["title"] or title
        if own_book and current:
            entry = cat.series.setdefault(current, {"title": None, "books": {}})
            if entry["books"].get(own_book) is None:
                entry["books"][own_book] = title
        for value in obj.values():
            if isinstance(value, (dict, list)):
                walk(value, current)

    walk(data, None)
    return cat


def compare_catalogs(prompt_cat: Catalog, json_cat: Catalog) -> list[str]:
    errors: list[str] = []
    if json_cat.domain and json_cat.domain != prompt_cat.domain:
        errors.append(f"Domäne: Prompt {prompt_cat.domain!r}, catalog.json {json_cat.domain!r}")
    if json_cat.description and json_cat.description != prompt_cat.description:
        errors.append(
            f"Beschreibung: Prompt {prompt_cat.description!r}, catalog.json {json_cat.description!r}"
        )
    if set(prompt_cat.series) != set(json_cat.series):
        errors.append(
            f"Reihen: Prompt {sorted(prompt_cat.series)}, catalog.json {sorted(json_cat.series)}"
        )
    for sid in sorted(set(prompt_cat.series) & set(json_cat.series)):
        p, j = prompt_cat.series[sid], json_cat.series[sid]
        if j["title"] and p["title"] != j["title"]:
            errors.append(f"Titel {sid}: Prompt {p['title']!r}, catalog.json {j['title']!r}")
        if set(p["books"]) != set(j["books"]):
            errors.append(f"Bücher {sid}: Prompt {sorted(p['books'])}, catalog.json {sorted(j['books'])}")
        for bid in sorted(set(p["books"]) & set(j["books"])):
            if j["books"][bid] and p["books"][bid] != j["books"][bid]:
                errors.append(
                    f"Titel {sid}/{bid}: Prompt {p['books'][bid]!r}, catalog.json {j['books'][bid]!r}"
                )
    return errors


def validate_call(tag: Tag, cat: Catalog, v22: bool = False) -> None:
    a = tag.attrs
    if tag.name in RESERVED:
        tag.errors.append(f"{tag.name} ist reserviert und in V1 nicht umgesetzt")
        return
    own = None
    if "id" in a:
        if not (v22 and tag.name in ("MUL", "ADD") and CALL_NUMBER_RE.fullmatch(a["id"])):
            tag.errors.append("id zusammen mit weiteren Attributen (invalid_tag)")
            return
        own = int(a["id"])
        a = {key: value for key, value in a.items() if key != "id"}
    if tag.name in ("MUL", "ADD"):
        if set(a) != {"x1", "x2"}:
            tag.errors.append(f"Argumente {sorted(a)} statt genau x1 und x2")
        for key in ("x1", "x2"):
            value = a.get(key)
            if value is None or NUMBER_RE.fullmatch(value):
                continue
            ref = DEP_REF_RE.fullmatch(value) if v22 else None
            if ref is None and (v22 or value != DEP):
                tag.errors.append(f"{key}={value!r} ist keine Zahl und kein Verweis <DEP:id>" if v22
                                  else f"{key}={value!r} ist keine Zahl und nicht <DEP>")
            elif ref is not None and own is not None and int(ref.group(1)) >= own:
                tag.errors.append(f"{key}={value!r} verweist nicht auf einen früheren Aufruf")
        return
    # RAG
    allowed = {"domain", "query", "book_series_id", "book_id"}
    if extra := set(a) - allowed:
        tag.errors.append(f"unbekannte Attribute {sorted(extra)}")
    for key in ("domain", "query"):
        if key not in a:
            tag.errors.append(f"{key} fehlt")
    if any(v == DEP or DEP_REF_RE.search(v) for v in a.values()):
        tag.errors.append("<DEP> in RAG")
    if "domain" in a and a["domain"] != cat.domain:
        tag.errors.append(f"Domäne {a['domain']!r} nicht im Katalog")
    if "book_id" in a and "book_series_id" not in a:
        tag.errors.append("book_id ohne book_series_id")
    sid = a.get("book_series_id")
    if sid is not None:
        if sid not in cat.series:
            tag.errors.append(f"Reihe {sid!r} nicht im Katalog")
        elif "book_id" in a and a["book_id"] not in cat.series[sid]["books"]:
            tag.errors.append(f"Buch {a['book_id']!r} nicht in Reihe {sid!r}")
    query = a.get("query", "")
    if len(query) > MAX_QUERY:
        tag.errors.append(f"query hat {len(query)} Zeichen (max. {MAX_QUERY})")
    if not query.strip() and "query" in a:
        tag.errors.append("query ist leer")
    if bad := sorted({c for c in query if c in QUOTE_CHARS}):
        tag.errors.append(f"query enthält Anführungszeichen/Apostrophe {bad}")
    if entities := re.findall(r"&[A-Za-z#0-9]+;", query):
        # Entities werden nicht ausgewertet (PROTOCOL.md, Schreibregeln) und kämen wörtlich an.
        tag.errors.append(f"query enthält Entities {entities}")


def id_ok(name: str, value: str, v22: bool = False) -> bool:
    if v22 and name in ("MUL", "ADD"):
        return CALL_NUMBER_RE.fullmatch(value) is not None
    return re.fullmatch(rf"{'rag' if v22 else name.lower()}-[1-9]\d*", value) is not None


def scan(text: str, pattern: re.Pattern, cat: Catalog, v22: bool = False) -> list[Tag]:
    tags: list[Tag] = []
    if v22:
        pattern = CALL_V22_RE
    results_spans = [m.span() for m in RESULTS_BLOCK_RE.finditer(text)]
    example_spans = [m.span() for m in EXAMPLE_RE.finditer(text)]
    # Ergebnis-IDs mit Position: (Name, id) -> Liste der Positionen
    result_positions: dict[tuple[str, str], list[int]] = {}

    for om in OPEN_RE.finditer(text):
        pos, name = om.start(), om.group(1)
        line = line_of(text, pos)
        call = pattern.match(text, pos)
        if call:
            attrs = parse_attrs(call.group(2), v22)
            is_ref = list(attrs) == ["id"]
            tag = Tag(line, pos, call.group(0), name, "reference" if is_ref else "call", attrs)
            if is_ref:
                if not id_ok(name, attrs["id"], v22):
                    tag.errors.append(f"id {attrs['id']!r} passt nicht zu {name}")
            else:
                validate_call(tag, cat, v22)
            tags.append(tag)
            continue
        res = RESULT_RE.match(text, pos)
        if res:
            attrs = parse_attrs(res.group(2))
            tag = Tag(line, pos, res.group(0)[:60], name, "result", attrs)
            if not any(s <= pos < e for s, e in results_spans):
                tag.errors.append("Ergebniselement außerhalb von <RESULTS>")
            if "id" not in attrs or not id_ok(name, attrs["id"], v22):
                tag.errors.append(f"Ergebnis ohne gültige id: {attrs.get('id')!r}")
            if extra := set(attrs) - {"id", "source", "error"}:
                tag.errors.append(f"unbekannte Attribute {sorted(extra)}")
            if "source" in attrs:
                parts = attrs["source"].split("/")
                if (
                    len(parts) != 3
                    or parts[0] != cat.domain
                    or parts[1] not in cat.series
                    or parts[2] not in cat.series[parts[1]]["books"]
                ):
                    tag.errors.append(f"source {attrs['source']!r} nicht im Katalog")
            if "id" in attrs:
                result_positions.setdefault((name, attrs["id"]), []).append(pos)
            tags.append(tag)
            continue
        snippet = text[pos : text.find(">", pos) + 1 or pos + 60]
        tags.append(Tag(line, pos, snippet, name, "unknown", errors=["vom Muster nicht erkannt"]))

    # Verweise: zugehöriges Ergebnis muss vorher stehen, im Beispiel im selben Beispiel.
    for tag in tags:
        if tag.kind != "reference" or tag.errors:
            continue
        positions = result_positions.get((tag.name, tag.attrs["id"]), [])
        span = next(((s, e) for s, e in example_spans if s <= tag.pos < e), None)
        if span:
            ok = any(span[0] <= p < tag.pos for p in positions)
            where = "im selben Beispiel davor"
        else:
            ok = bool(positions)
            where = "im Prompt"
        if not ok:
            tag.errors.append(f"kein Ergebnis {tag.name} id={tag.attrs['id']!r} {where}")
    return tags


def check(prompt_path: Path, protocol_path: Path, catalog_path: Path | None,
          v22: bool = False) -> tuple[list[Tag], list[str], list[str]]:
    """Gibt Tags, allgemeine Fehler und Hinweise zurück."""
    text = prompt_path.read_text(encoding="utf-8")
    pattern = load_pattern(protocol_path)
    cat = parse_prompt_catalog(text)
    errors: list[str] = []
    notes: list[str] = []

    for section in ("INSTRUCTIONS", "AVAILABLE_TOOLS", "DOMAIN", "EXAMPLES"):
        if not re.search(rf"<{section}\b[^>]*>.*?</{section}>", text, re.S):
            errors.append(f"Abschnitt <{section}> fehlt")
    if cat.domain is None or not cat.series:
        errors.append("Katalog in <DOMAIN> leer oder nicht lesbar")

    if catalog_path is not None and catalog_path.exists():
        try:
            json_cat = parse_json_catalog(json.loads(catalog_path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            errors.append(f"{catalog_path.name} ist kein gültiges JSON: {exc}")
        else:
            if not json_cat.series:
                errors.append(f"{catalog_path.name}: keine Reihen erkannt (Schema prüfen)")
            else:
                errors.extend(compare_catalogs(cat, json_cat))
                notes.append(f"Katalog mit {catalog_path.name} abgeglichen")
    else:
        notes.append("data/catalog.json fehlt: nur gegen den Katalog im Prompt geprüft")

    tags = scan(text, pattern, cat, v22)
    return tags, errors, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("prompt", nargs="?", type=Path, default=DEFAULT_PROMPT)
    parser.add_argument("--protocol", type=Path, default=DEFAULT_PROTOCOL)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--v22", action="store_true",
                        help="Modus v2.2 (PROTOCOL.md §12); automatisch bei Dateinamen mit v2_2")
    args = parser.parse_args(argv)

    for path in (args.prompt, args.protocol):
        if not path.exists():
            print(f"Datei fehlt: {path}", file=sys.stderr)
            return 2

    v22 = args.v22 or "v2_2" in args.prompt.name
    tags, errors, notes = check(args.prompt, args.protocol, args.catalog, v22)
    counts: dict[str, int] = {}
    for tag in tags:
        counts[tag.kind] = counts.get(tag.kind, 0) + 1
        status = "ok" if not tag.errors else "FEHLER: " + "; ".join(tag.errors)
        print(f"{tag.line:4d}  {tag.kind:<9}  {tag.text}  -> {status}")
    print()
    print("Zusammenfassung: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for note in notes:
        print(f"Hinweis: {note}")
    tag_errors = sum(1 for t in tags if t.errors)
    for err in errors:
        print(f"FEHLER: {err}")
    total = tag_errors + len(errors)
    print(f"Ergebnis: {'OK' if total == 0 else f'{total} Fehler'}")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
