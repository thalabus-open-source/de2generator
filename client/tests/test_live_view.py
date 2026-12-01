"""Tests der Live-Anzeige (client/live_view.py) mit Fake-Stream, ohne echte Anfragen."""

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))
sys.path.insert(0, str(ROOT))

import live_view  # noqa: E402
from live_view import LiveView, one_line  # noqa: E402
from toolloop import CORRECTION_HINT, HOLD_MESSAGE, run_question  # noqa: E402
from tools import service  # noqa: E402


def chunked(*rounds):
    """Fake-Stream: je Runde eine Liste von (reasoning, content)-Stücken."""
    requests = []

    def stream(messages):
        requests.append(messages)
        yield from rounds[len(requests) - 1]

    return stream, requests


def fake_tools(tool, payload):
    return service.compute(tool, payload)


def run(*rounds, color=False):
    out, err = io.StringIO(), io.StringIO()
    view = LiveView(out, err, color)
    stream, requests = chunked(*rounds)
    result = run_question([{"role": "user", "content": "q"}], stream, fake_tools, view.handle)
    view.finish()
    return result, view, out.getvalue(), err.getvalue(), requests


def test_rounds_tag_results_prefix_and_answer():
    result, view, text, err, requests = run(
        [("Need the product. ", ""), ("<MU", ""), ('L x1="3" x2="4"/> tail after the call', "")],
        [("Now add. ", ""), ('<ADD x1="<DEP>" x2="5"/>', "")],
        [("Done.", ""), ("", "The answer is 17.")],
    )
    assert result.status == "answer" and result.answer == "The answer is 17."
    order = [
        "── Runde 1/6 ──",
        "· Reasoning",
        "Need the product. ",
        '<MUL x1="3" x2="4"/>',
        "■ Stream angehalten",
        "→ [mul-1] MUL(3, 4) = 12",
        "── Runde 2/6 ──",
        '» gesendet: <RESULTS><MUL id="mul-1">12</MUL></RESULTS>',
        '» Präfix mitgeschickt: 18 Zeichen bisheriges Reasoning + <MUL id="mul-1"/>',
        "Now add. ",
        '<ADD x1="<DEP>" x2="5"/>',
        "→ [add-1] ADD(<DEP>=12, 5) = 17",
        "── Runde 3/6 ──",
        "· Antwort",
        "The answer is 17.",
    ]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    # Tag genau einmal, Rest hinter dem Aufruf verworfen, Präfix nicht erneut gezeigt
    assert text.count('<MUL x1="3" x2="4"/>') == 1
    assert "tail after the call" not in text
    assert text.count("Need the product.") == 1
    assert view.answer_shown and err == ""
    assert "\x1b" not in text
    # Der Präfix ging trotzdem an das Modell
    assert requests[1][-1]["content"].endswith('Need the product. <MUL id="mul-1"/>')


def test_colors_when_enabled():
    _, _, text, _, _ = run([("think ", ""), ('<MUL x1="2" x2="2"/>', "")], [("", "Four.")], color=True)
    assert "\x1b[90mthink \x1b[0m" in text
    assert '\x1b[1;33m<MUL x1="2" x2="2"/>\x1b[0m' in text
    assert "\x1b[1;36m── Runde 1/6 ──\x1b[0m" in text
    assert "Four." in text and "\x1b[mFour." not in text  # Antwort ohne Farbcode


def test_correction_is_marked_and_hold_is_no_answer():
    result, view, text, _, requests = run(
        [("x", ""), ("", HOLD_MESSAGE)],
        [('I must obtain <MUL x1="3" x2="4"/>', "")],
        [("", "12")],
    )
    assert result.corrections == 1
    assert "‼ Wartesatz ohne Tool-Aufruf – Korrekturhinweis gesendet (1/2)" in text
    assert f"» gesendet (Korrekturhinweis): {CORRECTION_HINT}" in text
    assert text.index("‼ Wartesatz") < text.index("── Runde 2/6 ──") < text.index("» gesendet (Korrekturhinweis)")
    assert "Präfix mitgeschickt" not in text.split("── Runde 3/6 ──")[0]  # Korrekturrunde ohne Präfix
    assert requests[1][-1] == {"role": "user", "content": CORRECTION_HINT}
    assert view.answer_shown


def test_no_call_shows_each_hold_message_live():
    result, _, text, err, _ = run([("", HOLD_MESSAGE)], [("", HOLD_MESSAGE)], [("", HOLD_MESSAGE)])
    assert result.status == "no_call"
    assert text.count(HOLD_MESSAGE) == 3 and text.count("‼ Wartesatz") == 2
    assert "[Warnung] no_call" in err


def test_call_in_content_is_highlighted():
    _, _, text, err, _ = run([("plan", ""), ("", 'Sure: <MUL x1="3" x2="4"/> rest')], [("", "12")])
    assert "· Antwort\nSure: <MUL" in text and " rest" not in text
    assert "■ Stream angehalten" in text
    assert "Kanalfehler" in err


def test_leading_blank_lines_and_empty_channels_are_skipped():
    _, _, text, _, _ = run([("Plan.", ""), ("", "\n\n"), ("", "  Twelve.")])
    assert "· Antwort\nTwelve." in text
    _, _, text, _, _ = run([("", "\n"), ('<MUL x1="1" x2="2"/>', "")], [("x", "Done.")])
    assert text.count("· Antwort") == 1  # Runde 1 hatte nur Leerraum: keine Beschriftung


def test_hold_back_only_while_a_tag_is_possible():
    out = io.StringIO()
    view = LiveView(out, io.StringIO())
    view.handle("reasoning", "a < b and <")
    assert out.getvalue().endswith("a < b and ")  # mögliches Tag-Ende zurückgehalten
    view.handle("reasoning", 'RAG domain="fiction"')
    assert "RAG" not in out.getvalue()
    view.handle("reasoning", " x" * 250)  # zu lang für einen Aufruf: wird ausgegeben
    assert 'RAG domain="fiction"' in out.getvalue()
    view.handle("reasoning", ' see <MUL id="mul-1"/> ok')  # Verweis ist kein Aufruf
    assert '<MUL id="mul-1"/> ok' in out.getvalue()
    view.handle("reasoning", " tail <")
    view.finish()
    assert out.getvalue().endswith(" tail <\n")


def test_one_line_and_color_detection(monkeypatch):
    assert one_line("<RESULTS>a\n\n  b</RESULTS>") == "<RESULTS>a b</RESULTS>"
    long = one_line("x" * 300)
    assert long.startswith("x" * 240 + "…") and long.endswith("(+60 Zeichen)")
    assert live_view.enable_ansi(io.StringIO()) is False

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(live_view, "enable_ansi", lambda stream: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert live_view.use_color(Tty()) is True
    assert live_view.use_color(Tty(), no_color=True) is False
    monkeypatch.setenv("NO_COLOR", "1")
    assert live_view.use_color(Tty()) is False
