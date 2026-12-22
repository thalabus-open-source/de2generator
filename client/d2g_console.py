r"""Konsole für de²generator: Fragen stellen, Modell und Prompt wechseln, Ablauf ansehen.

Kette wie test/de2generator_cli.py (Modus „chat“): Konsole -> de²generator -> Gateway -> Modell.
Der Request ist der der CLI: Konfiguration und Token-Auflösung über deren load_config aus
test/config.json, llm_endpoint als de2generator.model_endpoint, max_tokens 2048, Bearer-Token.
Abweichend sind nur agent_name („d2g-console“), das Modell (Standard qwen-4.0-35b) und der
wählbare System-Prompt. Jede Frage ist eine eigene Anfrage ohne Verlauf.

Aufruf (im Repo-Root; de²generator läuft, für InstantRAG mit --instantrag):
    .venv\Scripts\python.exe client\d2g_console.py [--model <id>] [--prompt P0|P1|<datei>]
                                                [--max-tokens N] [--timeout S] [--no-color]

Befehle: /model <id>, /prompt P0|P1|<datei>, /show, /ui, /help, /quit

Nach jeder Antwort: Reasoning (gedimmt), Antwort, Statistik mit recovery_attempts, request_id
und aus der UI-History (/ui/events, beantwortet de²generator ohne LLM) die Versuche mit Grund
sowie die InstantRAG-Karten mit dem erkannten Aufruf. Die Prompt-Datei wird vor jeder Frage neu
gelesen; hat sich ihr SHA-256 geändert, kommt ein Hinweis. Token und Gateway-Adresse werden nie
ausgegeben, Fehlertexte laufen durch redact aus minimal_client.py.
"""

import argparse
import hashlib
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tools" / "eval"))

# Wiederverwenden statt kopieren: CLI-Konfiguration, Request, UI-History, Fehlertexte, Farben
import compare_models as cm  # noqa: E402
from live_view import LABELS, RESET, STYLES, use_color  # noqa: E402
from minimal_client import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_OK,
    config_problem,
    error_text,
    print_stats,
    redact,
)

AGENT_NAME = "d2g-console"
DEFAULT_MODEL = "qwen-4.0-35b"
MODELS = (DEFAULT_MODEL, "inkling-2-mini")  # Auswahl im Playground; enthält immer das Standardmodell
DEFAULT_PROMPT = "P0"
MAX_TOKENS = 2048  # wie test/de2generator_cli.py
TIMEOUT_SECONDS = 600.0  # InstantRAG-Neustart und Recovery brauchen länger als die 120 s der CLI
CONNECT_SECONDS = 10.0


class PromptError(Exception):
    """Prompt-Datei fehlt, ist nicht lesbar oder leer; der Text nennt nur den Grund."""


def resolve_prompt(spec: str) -> tuple[str, Path]:
    """P0/P1 (Groß-/Kleinschreibung egal) oder ein Dateipfad; liefert Kurzname und Pfad."""
    key = spec.strip().upper()
    if key in cm.PROMPTS:
        return key, cm.PROMPTS[key]
    path_text = spec.strip().strip("\"'")
    return Path(path_text).name, Path(path_text)


def read_prompt_file(path: Path) -> str:
    """Dateitext unverändert (UTF-8, Zeilenenden wie beim Lesen in compare_models)."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PromptError(f"nicht lesbar ({type(exc).__name__})") from None


def prompt_sha(raw: str) -> str:
    """SHA-256 über den Prompt-Text wie compare_models (prompt_sha256 der Eval-JSONL)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def read_prompt(path: Path) -> tuple[str, str]:
    """Text wie die CLI (UTF-8, strip, nicht leer) und SHA-256 über den Dateitext wie compare_models."""
    raw = read_prompt_file(path)
    text = raw.strip()
    if not text:
        raise PromptError("Datei ist leer")
    return text, prompt_sha(raw)


def thousands(number: int) -> str:
    return f"{number:,}".replace(",", ".")


def shown_path(path: Path) -> str:
    """Dateien im Repo relativ anzeigen, andere wie angegeben."""
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def help_text() -> str:
    variants = ", ".join(f"{key} = {shown_path(path)}" for key, path in cm.PROMPTS.items())
    return f"""Befehle:
  /model <id>             Modell wechseln (Standard: {DEFAULT_MODEL}); ohne <id>: aktuelles Modell
  /prompt P0|P1|<datei>   System-Prompt wählen ({variants}); ohne Angabe: aktueller Prompt
  /show                   Einstellungen und SHA-256 des Prompts
  /ui                     Live-Ansicht von de²generator im Browser öffnen
  /help                   diese Hilfe
  /quit                   beenden (auch Strg+C oder Strg+Z/Strg+D)
Alles andere geht als Frage an das Modell, jede Frage einzeln ohne Verlauf.
Die Prompt-Datei wird vor jeder Frage neu gelesen; ändert sie sich, kommt ein Hinweis."""


# --- Gemeinsamer Kern von Konsole und Playground ------------------------------------------


def check_config(config: dict, model: str = DEFAULT_MODEL) -> str:
    """Erster Konfigurationsfehler, sonst leerer Text (Prüfung aus minimal_client.py)."""
    if not config["token"]:
        return "Token aus test/config.json ist leer"
    if not config["llm_endpoint"].strip():
        return "llm_endpoint in test/config.json ist leer"
    problem = config_problem(config["de2generator_endpoint"].rstrip("/"), model, config["token"])
    return (problem.replace("LLM_API_KEY", "Token aus test/config.json")
            .replace("DE2_BASE_URL", "de2generator.endpoint in test/config.json"))


def clean_error(text: str, config: dict) -> str:
    """Fehlertext ohne Token und URLs (redact), zusätzlich ohne den Host des Gateways."""
    text = redact(text, config["token"])
    host = urlsplit(config["llm_endpoint"]).hostname
    return text.replace(host, "<GATEWAY>") if host else text


def send_question(config: dict, model: str, system_prompt: str, question: str, *,
                  max_tokens: int = MAX_TOKENS, timeout: float = TIMEOUT_SECONDS,
                  agent_name: str = AGENT_NAME, extension: dict | None = None,
                  fetch_ui: bool = True) -> dict:
    """Eine Frage über de²generator wie test/de2generator_cli.py, danach die Interaktion aus der UI-History.

    Ergebnis: error (Text ohne Token, URLs und Gateway-Host; leer, wenn alles geklappt hat),
    http_status, duration, data und message (Antwort-JSON), request_id und ui (cm.ui_summary).
    ``extension``: weitere Schlüssel für das Feld de2generator (z. B. instantrag, PROTOCOL.md 11.10);
    ``fetch_ui=False`` lässt die Abfrage der UI-History weg (Messläufe).
    """
    result = {"error": "", "http_status": None, "duration": None, "data": {}, "message": {},
              "request_id": "", "ui": {"available": False}}
    # Request wie test/de2generator_cli.py; temperature schickt die CLI nicht
    body = cm.request_body(model, system_prompt, question, max_tokens, None,
                           model_endpoint=config["llm_endpoint"], agent_name=agent_name)
    if extension:
        body["de2generator"] = {**body["de2generator"], **extension}
    headers = {"Authorization": f"Bearer {config['token']}"}
    started = time.perf_counter()
    try:
        # trust_env=False: Anfragen mit Token nie über einen System-Proxy leiten
        with httpx.Client(base_url=config["de2generator_endpoint"].rstrip("/"),
                          timeout=httpx.Timeout(timeout, connect=CONNECT_SECONDS), trust_env=False) as client:
            response = client.post("/v1/chat/completions", json=body, headers=headers)
            result["duration"] = time.perf_counter() - started
            result["http_status"] = response.status_code
            if response.status_code != 200:
                result["error"] = f"HTTP {response.status_code}: {clean_error(error_text(response), config)}"
                return result
            try:
                data = response.json()
                message = data["choices"][0]["message"]
                stats = data.get("de2generator") or {}
                request_id = str(stats.get("request_id") or "")
                if not isinstance(message, dict):
                    raise TypeError("message ist kein Objekt")
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                result["error"] = "Antwort hat nicht die erwartete Form"
                return result
            result.update(data=data, message=message, request_id=request_id)
            # Die History schickt /ui/events ohne Token; de²generator beantwortet sie selbst
            if fetch_ui:
                result["ui"] = cm.ui_summary(cm.fetch_interaction(client, request_id))
    except httpx.HTTPError as exc:
        result["error"] = f"de²generator nicht erreichbar ({type(exc).__name__})"
    return result


def attempt_info(ui: dict) -> dict:
    """Gründe der Versuche und, in Kartenreihenfolge, erkannte InstantRAG-Aufrufe (kind „call“),
    eingespielte Ergebnisse (kind „result“; chars ist None bei ausgeblendeten Inhalten) und die
    Abhängigkeiten eines Blocks im Modus v2.2 (kind „deps“, Text der InstantDEP-Karte)."""
    if not ui.get("available"):
        return {"available": False, "reasons": [], "instantrag": []}
    events = []
    for card in ui.get("cards") or []:
        if card.get("instantrag"):
            events.append({"kind": "call", "call": card.get("instantrag_call") or "",
                           "label": card.get("label") or ""})
        elif card.get("kind") == "instantrag_dependencies":
            # V2.2 (PROTOCOL.md 12.7): Verweise des Blocks und die eingesetzten Werte
            events.append({"kind": "deps", "text": str(card.get("text") or "")})
        elif card.get("kind") == "instantrag_result":
            # Bei ausgeblendeten Inhalten steht statt der Ergebnisse ein Platzhalter im Text
            text = str(card.get("text") or "")
            events.append({"kind": "result", "chars": len(text) if text.startswith("<RESULTS>") else None})
    reasons = [str(entry.get("reason") or "?") for entry in ui.get("llm_inputs") or []]
    return {"available": True, "reasons": reasons, "instantrag": events}


class Console:
    def __init__(self, config: dict, args: argparse.Namespace):
        self.config = config  # aus test/config.json, Token aufgelöst; nie ausgeben
        self.base_url = config["de2generator_endpoint"].rstrip("/")
        self.ui_url = f"{self.base_url}/ui"
        self.model = args.model.strip() or DEFAULT_MODEL
        self.max_tokens = args.max_tokens
        self.timeout = args.timeout
        self.color = use_color(sys.stdout, args.no_color)
        self.prompt_name = ""
        self.prompt_file: Path | None = None
        self.prompt_sha = ""  # Fassung, die zuletzt geladen oder geschickt wurde

    # --- Ausgabe ---------------------------------------------------------------------

    def paint(self, text: str, style: str) -> str:
        code = STYLES.get(style, "")
        return f"\x1b[{code}m{text}{RESET}" if self.color and code and text else text

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def note(self, text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    # --- Einstellungen ---------------------------------------------------------------

    def problem(self) -> str:
        """Erster Konfigurationsfehler, sonst leerer Text."""
        return check_config(self.config, self.model)

    def prompt_label(self) -> str:
        if self.prompt_file is None:
            return "(keiner)"
        if self.prompt_name in cm.PROMPTS:
            return f"{self.prompt_name} ({shown_path(self.prompt_file)})"
        return shown_path(self.prompt_file)

    def set_prompt(self, spec: str) -> bool:
        """Prompt wechseln; bei einem Fehler bleibt der bisherige."""
        name, path = resolve_prompt(spec)
        try:
            text, sha = read_prompt(path)
        except PromptError as exc:
            self.note(f"Fehler: Prompt {spec.strip()}: {exc}")
            return False
        self.prompt_name, self.prompt_file, self.prompt_sha = name, path, sha
        self.say(f"Prompt {self.prompt_label()}: {thousands(len(text))} Zeichen, SHA-256 {sha[:12]}…")
        return True

    def current_prompt(self) -> str | None:
        """Liest die Prompt-Datei vor jeder Frage neu und meldet eine Änderung."""
        try:
            text, sha = read_prompt(self.prompt_file)
        except PromptError as exc:
            self.note(f"Fehler: Prompt {self.prompt_label()}: {exc}; Frage nicht gesendet")
            return None
        if sha != self.prompt_sha:
            self.say(self.paint(f"Hinweis: Prompt {self.prompt_label()} hat sich geändert "
                                f"(SHA-256 {self.prompt_sha[:12]}… → {sha[:12]}…); gesendet wird die neue Fassung",
                                "hint"))
            self.prompt_sha = sha
        return text

    def show(self) -> None:
        try:
            _, sha = read_prompt(self.prompt_file)
            state = "unverändert" if sha == self.prompt_sha else "geändert, gilt ab der nächsten Frage"
            sha_line = f"{sha} ({state})"
        except PromptError as exc:
            sha_line = f"– ({exc})"
        rows = (
            ("Modell", self.model),
            ("Prompt", self.prompt_label()),
            ("SHA-256", sha_line),
            ("max_tokens", str(self.max_tokens)),
            ("Timeout", f"{self.timeout:g} s"),
            ("agent_name", AGENT_NAME),
            ("de²generator", self.base_url),
            ("Gateway", "gesetzt (test/config.json, wird nicht angezeigt)"),
            ("Token", "gesetzt (wird nicht angezeigt)"),
            ("Live-Ansicht", self.ui_url),
        )
        for label, value in rows:
            self.say(f"  {label:<13} {value}")

    def open_ui(self) -> None:
        try:
            opened = webbrowser.open(self.ui_url)
        except webbrowser.Error:
            opened = False
        self.say(f"Browser: {self.ui_url}" if opened else f"Browser ließ sich nicht öffnen; Adresse: {self.ui_url}")

    # --- Befehle ---------------------------------------------------------------------

    def command(self, line: str) -> bool:
        """Führt einen /-Befehl aus; False beendet die Konsole."""
        parts = line.split(maxsplit=1)
        name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if name in ("/quit", "/exit"):
            return False
        if name == "/help":
            self.say(help_text())
        elif name == "/model":
            if len(arg.split()) > 1:
                self.say("Aufruf: /model <id>")
                return True
            self.model = arg or self.model
            self.say(f"Modell: {self.model}")
        elif name == "/prompt":
            if arg:
                self.set_prompt(arg)
            else:
                self.say(f"Prompt: {self.prompt_label()}, SHA-256 {self.prompt_sha[:12]}…")
        elif name == "/show":
            self.show()
        elif name == "/ui":
            self.open_ui()
        else:
            self.say(f"Unbekannter Befehl {parts[0]}; /help zeigt alle.")
        return True

    # --- Fragen ----------------------------------------------------------------------

    def ask(self, question: str) -> None:
        system_prompt = self.current_prompt()
        if system_prompt is None:
            return
        result = send_question(self.config, self.model, system_prompt, question,
                               max_tokens=self.max_tokens, timeout=self.timeout)
        if result["error"]:
            self.note(f"Fehler: {result['error']}")
            return
        self.report(result)

    def report(self, result: dict) -> None:
        message = result["message"]
        reasoning = str(message.get("reasoning_content") or "").strip()
        content = str(message.get("content") or "").strip()
        if reasoning:
            self.say(self.paint(LABELS["reasoning"], "label"))
            self.say(self.paint(reasoning, "reasoning"))
        self.say(self.paint(LABELS["content"], "label"))
        self.say(content or "(leer)")
        print_stats(result["data"], message, result["duration"])  # wie chat.py: Dauer, recovery_attempts, Tokens
        self.say(f"request_id: {result['request_id'] or '–'}")
        for line in self.ui_lines(attempt_info(result["ui"])):
            self.say(line)
        self.say(f"Details: {self.ui_url}")
        self.say()

    def ui_lines(self, info: dict) -> list[str]:
        """Versuche mit Grund und InstantRAG-Karten (attempt_info) als Textzeilen."""
        if not info["available"]:
            return ["UI-History: nicht verfügbar (Interaktion nicht gefunden)"]
        reasons = info["reasons"]
        lines = [f"Versuche: {len(reasons)} ({' → '.join(reasons)})" if reasons else "Versuche: keine Angaben"]
        for event in info["instantrag"]:
            if event["kind"] == "call":
                call = event["call"] or "(Aufruf ausgeblendet)"
                lines.append(f"InstantRAG: {self.paint(call, 'call')}  [{event['label']}]")
            elif event["kind"] == "deps":
                lines.append("InstantDEP: " + "; ".join(event["text"].splitlines()))
            else:
                size = f"{thousands(event['chars'])} Zeichen " if event["chars"] is not None else ""
                lines.append(f"InstantRESULT: {size}eingespielt")
        return lines

    # --- Schleife --------------------------------------------------------------------

    def run(self, prompt_spec: str, read=input) -> int:
        self.say(f"de²generator-Konsole | Modell: {self.model} | max_tokens {self.max_tokens} | /help für Befehle")
        if not self.set_prompt(prompt_spec):
            return EXIT_CONFIG
        self.say(f"Live-Ansicht im Browser: /ui öffnet {self.ui_url}")
        return self.repl(read)

    def repl(self, read=input) -> int:
        while True:
            try:
                # PowerShell setzt bei Pipes ein BOM vor die erste Zeile (wie client/chat.py);
                # sonst ginge ein Befehl wie /show als Frage an das Modell.
                line = read(f"[{self.model} | {self.prompt_name}] du> ").lstrip("﻿").strip()
            except (EOFError, KeyboardInterrupt):
                self.say()
                return EXIT_OK
            if not line:
                continue
            if line.startswith("/"):
                if not self.command(line):
                    return EXIT_OK
                continue
            try:
                self.ask(line)
            except KeyboardInterrupt:
                self.note("abgebrochen")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Konsole für de²generator (Request wie test/de2generator_cli.py)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Modell-ID (Standard: {DEFAULT_MODEL})")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="P0, P1 oder Pfad zu einer Prompt-Datei")
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS, help="Standard: 2048 wie die CLI")
    parser.add_argument("--timeout", type=float, default=TIMEOUT_SECONDS, help="Sekunden je Anfrage (Standard: 600)")
    parser.add_argument("--no-color", action="store_true", help="keine ANSI-Farben (auch über NO_COLOR)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, read=input) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # Sonderzeichen dürfen die Ausgabe nicht abbrechen
    args = parse_args(argv)
    try:
        config = cm.load_cli_config(cm.CLI_CONFIG)  # löst den Token-Verweis {{VAR}} wie die CLI auf
    except (OSError, ValueError) as exc:
        print(f"Fehler: test/config.json: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    console = Console(config, args)
    problem = console.problem()
    if problem:
        print(f"Fehler: {problem}", file=sys.stderr)
        return EXIT_CONFIG
    return console.run(args.prompt, read)


if __name__ == "__main__":
    sys.exit(main())
