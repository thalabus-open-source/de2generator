"""P1-Prompt `prompts/system_v1_neutral.xml` für den Modellvergleich.

P1 unterscheidet sich von P0 (`test/system_prompt.txt`) in genau einer Sache: Die Denkphase
wird modellneutral beschrieben statt mit <think>…</think>. Alles andere bleibt gleich,
auch der FINAL_REMINDER (nur dessen <think>-Formulierung ist neutral).
"""

from pathlib import Path

import check_prompt as cp

ROOT = Path(__file__).resolve().parent.parent
P0 = ROOT / "test" / "system_prompt.txt"
P1 = ROOT / "prompts" / "system_v1_neutral.xml"

# Reihenfolge wichtig: erst die Regeln, dann die Beispiele.
ERSETZUNGEN = [
    ("You must use such tools during your internal reasoning, that is during the <think>...</think> phase.",
     "You must use such tools during your internal reasoning, that is in your reasoning phase "
     "(your internal thinking before the visible answer)."),
    ("4) Tool tags belong only inside <think>...</think>; after </think> write only the hold message "
     "or the final answer.",
     "4) Tool tags belong only in your reasoning phase (internal thinking); in the visible answer "
     "write only the hold message or the final answer."),
    ("9) To read the books you MUST write a RAG tag inside <think>.",
     "9) To read the books you MUST write a RAG tag in your reasoning phase."),
    ("after a tool tag that you wrote in the same <think>.",
     "after a tool tag that you wrote in the same reasoning phase."),
    ("only use your tools inside the <think></think> and the available results.",
     "only use your tools in your reasoning phase and the available results."),
    ("1) Your <think> MUST begin with the words: I must obtain <",
     "1) Your reasoning phase MUST begin with the words: I must obtain <"),
    # Beispiele: Rollenbeschriftung statt Tags
    ("Assistant:\n<think>\n", "Assistant, reasoning phase (internal thinking):\n"),
    ("\n</think>\n", "\nAssistant, visible answer:\n"),
]


def neutral(p0_text: str) -> str:
    """Wendet die Ersetzungen auf P0 an; jede muss mindestens einmal greifen."""
    text = p0_text
    for alt, neu in ERSETZUNGEN:
        assert alt in text, f"nicht in P0 gefunden: {alt[:50]!r}"
        text = text.replace(alt, neu)
    return text


def test_p1_ist_p0_mit_neutraler_denkphase():
    p0 = P0.read_text(encoding="utf-8")
    assert P1.read_text(encoding="utf-8") == neutral(p0), (
        "P1 weicht ab oder P0 wurde geändert: P1 mit neutral() neu erzeugen"
    )


def test_p1_ohne_think_tags_mit_final_reminder():
    text = P1.read_text(encoding="utf-8")
    assert "<think>" not in text and "</think>" not in text
    assert "<FINAL_REMINDER>" in text and "</FINAL_REMINDER>" in text
    assert "1) Your reasoning phase MUST begin with the words: I must obtain <" in text


def test_p1_besteht_statische_pruefung():
    assert cp.main([str(P1)]) == 0
