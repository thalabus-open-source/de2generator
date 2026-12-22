"""Tests für prompts/check_prompt.py: der echte Prompt besteht, gezielte Fehler fallen auf."""

import json
from pathlib import Path

import pytest

import check_prompt as cp

PROMPT_TEXT = cp.DEFAULT_PROMPT.read_text(encoding="utf-8")


def run(tmp_path: Path, text: str, catalog: dict | None = None) -> int:
    prompt = tmp_path / "prompt.xml"
    prompt.write_text(text, encoding="utf-8")
    catalog_path = tmp_path / "catalog.json"
    if catalog is not None:
        catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    return cp.main([str(prompt), "--catalog", str(catalog_path)])


def test_echter_prompt_besteht():
    assert cp.main([]) == 0


def test_muster_kommt_aus_protocol():
    pattern = cp.load_pattern(cp.DEFAULT_PROTOCOL)
    assert pattern.fullmatch('<ADD x1="5" x2="<DEP>"/>')
    assert pattern.fullmatch('<MUL id="mul-1"/>')
    assert not pattern.fullmatch('<MUL id="mul-1">12</MUL>')


@pytest.mark.parametrize(
    "old, new",
    [
        # Anführungszeichen bzw. Apostroph in query
        ('query="where does Bob sleep"', 'query="where does Bob&quot;s cat sleep"'),
        ('query="where does Bob sleep"', "query=\"where is Bob's bed\""),
        # Buch nicht im Katalog
        ('book_id="B-2" query="where does Bob sleep"', 'book_id="B-9" query="where does Bob sleep"'),
        # Reihe nicht im Katalog
        ('book_series_id="S-bob_the_cat" book_id="B-2" query=', 'book_series_id="S-bob" book_id="B-2" query='),
        # book_id ohne book_series_id
        ('book_series_id="S-bob_the_cat" book_id="B-2" query=', 'book_id="B-2" query='),
        # Verweis mit weiterem Attribut
        ('I must obtain <MUL id="mul-1"/> and then', 'I must obtain <MUL id="mul-1" x1="3"/> and then'),
        # Verweis ohne vorheriges Ergebnis im Beispiel
        ('I must <MUL id="mul-1"/> and then <ADD id="add-1"/>', 'I must <MUL id="mul-2"/> and then <ADD id="add-1"/>'),
        # Zahl mit Tausendertrennzeichen
        ('<MUL x1="3" x2="6"/>', '<MUL x1="3,000" x2="6"/>'),
        # drittes Argument
        ('<MUL x1="3" x2="6"/>', '<MUL x1="3" x2="6" x3="2"/>'),
        # <DEP> in RAG
        ('query="where does Bob sleep"', 'query="<DEP>"'),
        # reservierter Name
        ('<MUL x1="3" x2="6"/>', '<SUB x1="3" x2="6"/>'),
        # vom Muster nicht erkannt: einfache Anführungszeichen
        ('<MUL x1="3" x2="6"/>', "<MUL x1='3' x2='6'/>"),
        # Ergebnis außerhalb von <RESULTS>
        ("User: Please calculate 5 + (3 x 6)\nAssistant:", 'User: Please calculate 5 + (3 x 6) <MUL id="mul-1">18</MUL>\nAssistant:'),
    ],
)
def test_fehler_werden_erkannt(tmp_path, old, new):
    assert old in PROMPT_TEXT
    assert run(tmp_path, PROMPT_TEXT.replace(old, new, 1)) == 1


def test_katalog_abweichung(tmp_path):
    catalog = json.loads(cp.DEFAULT_CATALOG.read_text(encoding="utf-8")) if cp.DEFAULT_CATALOG.exists() else None
    if catalog is None:
        pytest.skip("data/catalog.json fehlt")
    assert run(tmp_path, PROMPT_TEXT, catalog) == 0
    catalog["domains"][0]["book_series"][0]["books"][1]["title"] = "Another Title"
    assert run(tmp_path, PROMPT_TEXT, catalog) == 1


V22_PROMPT = cp.REPO_ROOT / "prompts" / "system_v2_2_neutral.xml"
V22_TEXT = V22_PROMPT.read_text(encoding="utf-8")


def run_v22(tmp_path: Path, text: str) -> int:
    prompt = tmp_path / "system_v2_2_test.xml"
    prompt.write_text(text, encoding="utf-8")
    return cp.main([str(prompt)])


def test_v22_prompt_besteht():
    assert cp.main([str(V22_PROMPT)]) == 0


@pytest.mark.parametrize(
    "old, new",
    [
        # Ergebnis mit dep-Attribut
        ('<MUL id="1">32</MUL>', '<MUL id="1" dep="1">32</MUL>'),
        # Ergebnis-id nicht numerisch
        ('<MUL id="2">45</MUL>', '<MUL id="mul-2">45</MUL>'),
        # Aufruf mit nicht numerischer id
        ('<MUL id="1" x1="4" x2="8"/>', '<MUL id="mul-1" x1="4" x2="8"/>'),
        # Verweis auf den eigenen oder einen späteren Aufruf
        ('<ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>', '<ADD id="3" x1="<DEP:3>" x2="<DEP:2>"/>'),
        # altes <DEP> ohne Nummer
        ('<ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>', '<ADD id="3" x1="<DEP>" x2="<DEP:2>"/>'),
        # frühere Schreibweise mit Bindestrich
        ('<ADD id="3" x1="<DEP:1>" x2="<DEP:2>"/>', '<ADD id="3" x1="<DEP-1>" x2="<DEP:2>"/>'),
        # id an einem RAG-Aufruf
        ('<RAG domain="fiction" book_series_id="S-charly_the_dog" book_id="B-1"',
         '<RAG id="1" domain="fiction" book_series_id="S-charly_the_dog" book_id="B-1"'),
    ],
)
def test_v22_fehler_werden_erkannt(tmp_path, old, new):
    assert old in V22_TEXT
    assert run_v22(tmp_path, V22_TEXT.replace(old, new, 1)) == 1
