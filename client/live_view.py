"""Live-Anzeige der Tool-Schleife im Terminal (Modus „tools“, Option --show-reasoning).

Zeigt je Runde eine Kopfzeile, das Reasoning live und gedimmt, die Antwort in normaler
Schrift, den erkannten Tag hervorgehoben, die gesendeten <RESULTS> in einer Zeile und den
Korrekturhinweis deutlich markiert. Gezeigt werden nur die Deltas des Streams; den
mitgeschickten Präfix fasst eine Zeile zusammen.

Farben sind ANSI-Sequenzen; ohne Terminal, mit --no-color oder NO_COLOR entfallen sie, die
Beschriftungen bleiben. Ereignisse kommen als emit(kind, text) aus toolloop.run_question.
"""

import os
import re

from toolloop import find_call

RESET = "\x1b[0m"
STYLES = {
    "reasoning": "90",  # grau
    "content": "",  # normale Schrift
    "header": "1;36",
    "label": "2",
    "call": "1;33",
    "stop": "33",
    "tool": "32",
    "results": "36",
    "correction": "1;35",
    "hint": "35",
    "prefix": "90",
}
LABELS = {"reasoning": "· Reasoning", "content": "· Antwort"}

# Möglicher Anfang eines Aufrufs am Ende des Puffers: zurückhalten, bis klar ist, ob ein
# vollständiger Aufruf daraus wird (sonst stünde der Tag schon grau auf dem Bildschirm).
PENDING_TAG_RE = re.compile(r"<(?:MUL|ADD|RAG|SUB|DIV)(?:(?!/>).)*\Z|<[A-Z]{0,2}\Z", re.S)
MAX_HOLD = 400  # längere Reste sind kein Aufruf mehr und werden ausgegeben
RESULTS_WIDTH = 240
REFERENCE_END_RE = re.compile(r'<[A-Z]+ id="[^"]*"/>\Z')


def enable_ansi(stream) -> bool:
    """True, wenn der Stream ANSI-Farben darstellt; schaltet sie in der Windows-Konsole ein."""
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt

        kernel32 = ctypes.windll.kernel32
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        vt_processing = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(mode.value & vt_processing) or bool(kernel32.SetConsoleMode(handle, mode.value | vt_processing))
    except (AttributeError, OSError, ValueError):
        return False


def use_color(stream, no_color: bool = False) -> bool:
    return not no_color and "NO_COLOR" not in os.environ and enable_ansi(stream)


def one_line(text: str, width: int = RESULTS_WIDTH) -> str:
    text = " ".join(text.split())
    if len(text) <= width:
        return text
    return f"{text[:width]}… (+{len(text) - width} Zeichen)"


class LiveView:
    def __init__(self, out, err, color: bool = False):
        self.out = out
        self.err = err
        self.color = color
        self.channel = ""  # "reasoning" oder "content", solange ein Stream läuft
        self.pending = ""  # zurückgehaltener Text des laufenden Kanals
        self.labeled = False  # Beschriftung des laufenden Kanals steht schon da
        self.answer_shown = False  # Endantwort stand schon live auf dem Bildschirm
        self.column0 = True

    # --- Ausgabe -----------------------------------------------------------------------

    def paint(self, text: str, style: str) -> str:
        code = STYLES.get(style, "")
        return f"\x1b[{code}m{text}{RESET}" if self.color and code and text else text

    def write(self, text: str, style: str = "") -> None:
        if not text:
            return
        self.out.write(self.paint(text, style))
        self.out.flush()
        self.column0 = text.endswith("\n")

    def newline(self) -> None:
        if not self.column0:
            self.write("\n")

    def line(self, text: str, style: str = "") -> None:
        self.newline()
        self.write(text, style)
        self.write("\n")

    # --- Ereignisse --------------------------------------------------------------------

    def handle(self, kind: str, text: str) -> None:
        if kind in ("reasoning", "content"):
            self.delta(kind, text)
            return
        if kind == "call":
            self.show_call(text)  # braucht den zurückgehaltenen Tag noch
            return
        self.flush()
        if kind == "round":
            self.channel = ""
            self.answer_shown = False  # zählt nur für die letzte Runde
            self.line(f"── Runde {text} ──", "header")
        elif kind == "results":
            self.line(f"» gesendet: {one_line(text)}", "results")
        elif kind == "hint":
            self.line(f"» gesendet (Korrekturhinweis): {text}", "hint")
        elif kind == "prefix":
            reference = REFERENCE_END_RE.search(text)
            tail = f" + {reference.group(0)}" if reference else ""
            size = len(text) - len(reference.group(0)) if reference else len(text)
            self.line(f"» Präfix mitgeschickt: {size} Zeichen bisheriges Reasoning{tail} (nicht erneut gezeigt)", "prefix")
        elif kind == "tool":
            self.line(text, "tool")
        elif kind == "correction":
            self.line(f"‼ Wartesatz ohne Tool-Aufruf – {text.removeprefix('→ ')}", "correction")
        else:
            self.newline()
            print(f"[Warnung] {text}", file=self.err, flush=True)

    def delta(self, channel: str, text: str) -> None:
        if channel != self.channel:
            self.flush()
            self.channel = channel
            self.labeled = False
        if not self.labeled:
            # Beschriftung erst beim ersten sichtbaren Zeichen; führende Leerzeilen entfallen.
            text = text.lstrip()
            if not text:
                return
            self.line(LABELS[channel], "label")
            self.labeled = True
        self.pending += text
        cut = len(self.pending)
        # Ein vollständiger Aufruf bleibt stehen; das Ereignis "call" zeigt ihn hervorgehoben.
        call = find_call(self.pending)
        if call is not None:
            cut = call.start
        else:
            match = PENDING_TAG_RE.search(self.pending)
            if match and len(self.pending) - match.start() <= MAX_HOLD:
                cut = match.start()
        self.write(self.pending[:cut], channel)
        self.pending = self.pending[cut:]
        if channel == "content":
            self.answer_shown = True

    def flush(self) -> None:
        if self.pending:
            self.write(self.pending, self.channel)
            self.pending = ""

    def show_call(self, raw: str) -> None:
        index = self.pending.find(raw)
        if index >= 0:
            self.write(self.pending[:index], self.channel)
            self.write(raw, "call")
        else:
            self.line(f"Tag erkannt: {raw}", "call")
        self.pending = ""  # Rest des Stücks hinter dem Aufruf wird verworfen
        self.answer_shown = False  # Text vor dem Aufruf ist keine Endantwort
        self.line("■ Stream angehalten", "stop")

    def finish(self) -> None:
        self.flush()
        self.newline()
        self.channel = ""
