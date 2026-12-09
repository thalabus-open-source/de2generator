"""Prompt-Kopie `prompts/system_v2_multi.xml` für mehrere Aufrufe je Block (PROTOCOL.md, Abschnitt 11).

Basis ist P1 (`prompts/system_v1_neutral.xml`); P0 und P1 bleiben unverändert. Geprüft wird ohne
LLM: statische Prüfung, gleicher Katalog wie P1, bekannte Fallen (Satz „I must obtain“, Platzhalter
in Tags, Tags in der sichtbaren Antwort) und dass der Proxy die Beispiele wie gedacht liest.
"""

import re
import sys
from pathlib import Path

import check_prompt as cp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from instantrag.calls import (  # noqa: E402
    HOLD_MESSAGE_RE, CallRegistry, find_calls, is_placeholder,
)

V2 = ROOT / "prompts" / "system_v2_multi.xml"
P1 = ROOT / "prompts" / "system_v1_neutral.xml"
TEXT = V2.read_text(encoding="utf-8")


def block(text: str, tag: str) -> str:
    """Das Element am Zeilenanfang (nicht die Erwähnung von <DOMAIN> im Fließtext)."""
    match = re.search(rf"^<{tag}\b.*?</{tag}>", text, re.S | re.M)
    assert match, tag
    return match.group(0)


def examples() -> dict[str, str]:
    return dict(re.findall(r'<EXAMPLE name="([^"]+)">(.*?)</EXAMPLE>', TEXT, re.S))


def test_statische_pruefung_besteht():
    assert cp.main([str(V2)]) == 0


def test_katalog_wie_p1():
    assert block(TEXT, "DOMAIN") == block(P1.read_text(encoding="utf-8"), "DOMAIN")


def test_keine_bekannten_fallen():
    assert "I must obtain" not in TEXT, "kein Satz, der als Antworttext gespiegelt werden kann"
    assert not re.search(r'="[\s.…]*"', TEXT), "keine Platzhalterwerte in Tags"
    assert not any(is_placeholder(call) for call in find_calls(TEXT))
    assert "MUST begin with" not in block(TEXT, "FINAL_REMINDER")
    for name, body in examples().items():
        for answer in re.findall(r"Assistant, visible answer:\n(.*?)(?:\n|$)", body):
            assert "<" not in answer, f"Tag in der sichtbaren Antwort von {name!r}: {answer}"


def test_v2_regeln_und_wartesatz():
    rules = block(TEXT, "INSTRUCTIONS")
    assert "belong in ONE block" in rules and "comes in the next step" in rules
    assert "Do not use <DEP> when more than one result is new." in rules
    assert "inserts their results into your reasoning phase" in rules
    assert HOLD_MESSAGE_RE.search(rules), "der Proxy erkennt den Wartesatz als Blockende"


def test_beispiele_wie_der_proxy_sie_liest():
    named = examples()
    parallel = named["two independent calculations in one block"]
    calls = find_calls(parallel)
    assert [call.name for call in calls] == ["ADD", "ADD"]
    registry = CallRegistry()
    plan = registry.plan(calls)
    assert [item.kind for item in plan.items] == ["execute", "execute"], "ein Block, zwei Aufrufe"

    dependent = named["a dependent calculation in the next step, then the answer"]
    rounds = dependent.split("System, inserted into the reasoning phase:")
    assert len(rounds) == 3, "Block 1, Runde 2 mit MUL, Antwort"
    (mul,) = find_calls(rounds[1].split("</RESULTS>", 1)[1])
    assert mul.args == {"x1": "5", "x2": "7"}, "MUL mit den Zahlen aus <RESULTS>, kein <DEP>"
    assert "<DEP>" not in block(TEXT, "EXAMPLES")
