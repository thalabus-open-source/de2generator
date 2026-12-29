r"""Interactive chat client for de²generator with tool loop.

Mode "chat":  client -> de²generator -> gateway -> model (finished JSON, as minimal_client.py)
Mode "tools": client -> gateway directly (stream); tool calls go to the tool service
              on 127.0.0.1:8357, protocol in tools/PROTOCOL.md (logic in toolloop.py)

Call (in the repo root):
    .venv\Scripts\python.exe client\chat.py [--mode tools] [--model <model>] [--system <file>]
                                         [--no-show-reasoning] [--no-color]

Commands: /mode chat|tools, /reasoning on|off, /reset, /system load <file>, /system show,
          /help, /quit

In mode "tools" the client shows the reasoning live and dimmed by default, per round with a
header line, the recognised tag and the <RESULTS> sent (display in live_view.py).

Environment variables (fallback: .env in the repo root), as in minimal_client.py:
    DE2_BASE_URL   address of de²generator (mode "chat")
    LLM_MODEL      model name, overridable with --model
    LLM_API_KEY    bearer key; never printed
    SSL_CERT_FILE  CA bundle for the direct stream to the gateway, only if needed
The gateway address for mode "tools" comes at runtime from config/llm_config.json
(base_url + endpoint) and is never printed.
"""

import argparse
import json
import ssl
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from minimal_client import (  # noqa: E402 - reuse functions instead of copying them
    DEFAULT_BASE_URL,
    EXIT_CONFIG,
    EXIT_OK,
    config_problem,
    error_text,
    print_stats,
    read_env_file,
    redact,
    setting,
)
from live_view import LiveView, use_color  # noqa: E402
from toolloop import MAX_REQUESTS, iter_sse_deltas, run_question  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LLM_CONFIG_PATH = ROOT / "config" / "llm_config.json"
TOOLS_BASE_URL = "http://127.0.0.1:8357"
CHAT_SUFFIX = "/chat/completions"
MODES = ("chat", "tools")
TOOL_TIMEOUT_SECONDS = 30.0

HELP_TEXT = """Befehle:
  /mode               aktuellen Modus anzeigen
  /mode chat|tools    Modus wechseln (chat: über de²generator; tools: Gateway direkt mit Tool-Schleife)
  /reasoning on|off   Reasoning und Runden im Modus tools live zeigen oder ausblenden
  /reset              Verlauf löschen (System-Prompt bleibt)
  /system load <datei> System-Prompt aus Datei laden
  /system show        System-Prompt anzeigen
  /help               diese Hilfe
  /quit               beenden (auch Strg+C oder Strg+Z/Strg+D)
Alles andere geht als Frage an das Modell."""


class ChatError(Exception):
    """Error of a request; the text contains neither key nor URL."""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Interaktiver Chat-Client für de²generator")
    parser.add_argument("--mode", choices=MODES, default="chat")
    parser.add_argument("--model", default="", help="überschreibt LLM_MODEL")
    parser.add_argument("--base-url", default="", help="überschreibt DE2_BASE_URL (Modus chat)")
    parser.add_argument("--system", default="", help="System-Prompt aus Datei")
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--temperature", type=float, default=0.1)
    parser.add_argument("--timeout", type=float, default=300.0, help="Sekunden (Standard: 300)")
    parser.add_argument(
        "--show-reasoning",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Modus tools: Reasoning und Runden live zeigen (Standard: an)",
    )
    parser.add_argument("--no-color", action="store_true", help="keine ANSI-Farben (auch über NO_COLOR)")
    return parser.parse_args(argv)


def gateway_url(path: Path = LLM_CONFIG_PATH) -> str:
    """Full chat URL of the gateway from base_url + endpoint; errors without values."""
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        url = str(config["base_url"]).rstrip("/") + str(config["endpoint"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ChatError(f"config/llm_config.json nicht lesbar ({type(exc).__name__})") from None
    url = url.rstrip("/")
    if not url.endswith(CHAT_SUFFIX):
        raise ChatError(f"base_url + endpoint endet nicht auf {CHAT_SUFFIX}")
    return url


def tls_verify() -> ssl.SSLContext | bool:
    """CA bundle from SSL_CERT_FILE (like .vscode/start.py), otherwise the default check."""
    ca_bundle = setting("SSL_CERT_FILE", {})
    if not ca_bundle:
        return True
    if not Path(ca_bundle).is_file():
        raise ChatError("SSL_CERT_FILE zeigt auf keine Datei")
    return ssl.create_default_context(cafile=ca_bundle)


def http_tool_fn(client: httpx.Client) -> Callable[[str, dict], dict]:
    """Tool call via the tool service; transport and server errors become tool_unavailable."""

    def call(tool: str, payload: dict) -> dict:
        try:
            response = client.post(f"/{tool}", json=payload)
        except httpx.HTTPError as exc:
            return {"error": "tool_unavailable", "message": f"tool service unreachable ({type(exc).__name__})"}
        if response.status_code != 200:
            return {"error": "tool_unavailable", "message": f"tool service HTTP {response.status_code}"}
        try:
            data = response.json()
        except ValueError:
            return {"error": "tool_unavailable", "message": "tool service sent no JSON"}
        return data if isinstance(data, dict) else {"error": "tool_unavailable", "message": "unexpected response"}

    return call


class ChatSession:
    def __init__(self, args: argparse.Namespace, env_file: dict[str, str], out=sys.stdout, err=sys.stderr):
        self.args = args
        self.mode = args.mode
        self.model = args.model.strip() or setting("LLM_MODEL", env_file)
        self.api_key = setting("LLM_API_KEY", env_file)
        self.de2_url = (args.base_url or setting("DE2_BASE_URL", env_file, DEFAULT_BASE_URL)).rstrip("/")
        self.system_prompt = ""
        self.history: list[dict] = []
        self.out = out
        self.err = err
        # Replaceable for tests: (messages) -> Iterator[(reasoning, content)] or (tool, payload) -> dict
        self.stream_fn = None
        self.tool_fn = None
        self.last_result = None  # QuestionResult of the last question in mode "tools"
        self.show_reasoning = args.show_reasoning
        self.color = use_color(out, args.no_color)
        self.answer_shown = False  # Endantwort wurde schon live ausgegeben

    # --- Ausgabe ---------------------------------------------------------------------

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def note(self, text: str) -> None:
        print(text, file=self.err, flush=True)

    # --- Nachrichten -----------------------------------------------------------------

    def base_messages(self, question: str) -> list[dict]:
        messages = [{"role": "system", "content": self.system_prompt}] if self.system_prompt else []
        return messages + self.history + [{"role": "user", "content": question}]

    def remember(self, question: str, answer: str) -> None:
        """Only question and final answer go into the history."""
        self.history += [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]

    # --- Befehle ---------------------------------------------------------------------

    def command(self, line: str) -> bool:
        """Runs a / command; False ends the chat."""
        parts = line.split(maxsplit=2)
        name = parts[0].lower()
        if name in ("/quit", "/exit"):
            return False
        if name == "/help":
            self.say(HELP_TEXT)
        elif name == "/reset":
            self.history = []
            self.say("Verlauf gelöscht.")
        elif name == "/mode":
            if len(parts) == 1:
                self.say(f"Modus: {self.mode}")
            elif parts[1].lower() in MODES and len(parts) == 2:
                self.mode = parts[1].lower()
                self.say(f"Modus: {self.mode}")
            else:
                self.say("Aufruf: /mode chat|tools")
        elif name == "/system":
            self.system_command(parts[1:])
        elif name == "/reasoning":
            if len(parts) == 2 and parts[1].lower() in ("on", "off"):
                self.show_reasoning = parts[1].lower() == "on"
            elif len(parts) != 1:
                self.say("Aufruf: /reasoning on|off")
                return True
            self.say(f"Reasoning-Anzeige: {'an' if self.show_reasoning else 'aus'}")
        else:
            self.say(f"Unbekannter Befehl {parts[0]}; /help zeigt alle.")
        return True

    def system_command(self, args: list[str]) -> None:
        if args[:1] == ["show"] and len(args) == 1:
            self.say(self.system_prompt if self.system_prompt else "(kein System-Prompt)")
        elif args[:1] == ["load"] and len(args) == 2:
            self.load_system(args[1].strip().strip("\"'"))
        else:
            self.say("Aufruf: /system load <datei> | /system show")

    def load_system(self, path_text: str) -> bool:
        path = Path(path_text)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            self.say(f"System-Prompt nicht lesbar: {path_text} ({type(exc).__name__})")
            return False
        self.system_prompt = text.strip()
        self.say(f"System-Prompt geladen: {path_text} ({len(self.system_prompt)} Zeichen)")
        return True

    # --- Fragen ----------------------------------------------------------------------

    def ask(self, question: str) -> None:
        problem = "LLM_MODEL fehlt (Umgebung, .env oder --model)" if not self.model else ""
        self.answer_shown = False
        try:
            if problem:
                raise ChatError(problem)
            answer = self.ask_chat(question) if self.mode == "chat" else self.ask_tools(question)
        except ChatError as exc:
            self.note(f"Fehler: {exc}")
            return
        if answer:
            if not self.answer_shown:
                self.say(answer)
            self.remember(question, answer)

    def ask_chat(self, question: str) -> str:
        """Mode "chat": one request via de²generator, answer as finished JSON."""
        problem = config_problem(self.de2_url, self.model, self.api_key)
        if problem:
            raise ChatError(problem)
        body = {
            "model": self.model,
            "messages": self.base_messages(question),
            "max_tokens": self.args.max_tokens,
            "de2generator": {"agent_name": "chat-client"},
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        started = time.perf_counter()
        try:
            with httpx.Client(base_url=self.de2_url, timeout=self.args.timeout, trust_env=False) as client:
                response = client.post("/v1/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ChatError(f"de²generator nicht erreichbar ({type(exc).__name__})") from None
        duration = time.perf_counter() - started
        if response.status_code != 200:
            raise ChatError(f"HTTP {response.status_code}: {redact(error_text(response), self.api_key)}")
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            answer = (message.get("content") or "").strip()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ChatError("Antwort hat nicht die erwartete Form") from None
        print_stats(data, message, duration)
        if not answer:
            raise ChatError("leere Antwort (HTTP 200)")
        return answer

    def ask_tools(self, question: str) -> str:
        """Mode "tools": stream directly to the gateway, tool loop according to tools/PROTOCOL.md."""
        if self.stream_fn is not None:
            return self.run_loop(question, self.stream_fn, self.tool_fn)
        url = gateway_url()
        problem = config_problem(url, self.model, self.api_key)
        if problem:
            raise ChatError(problem.replace("DE2_BASE_URL", "Gateway-Adresse aus config/llm_config.json"))
        timeout = httpx.Timeout(self.args.timeout, connect=15.0)
        # trust_env=False: never route requests with a key through a system proxy.
        with (
            httpx.Client(timeout=timeout, verify=tls_verify(), trust_env=False) as gateway,
            httpx.Client(base_url=TOOLS_BASE_URL, timeout=TOOL_TIMEOUT_SECONDS, trust_env=False) as tools,
        ):
            stream_fn = self.gateway_stream_fn(gateway, url)
            return self.run_loop(question, stream_fn, self.tool_fn or http_tool_fn(tools))

    def gateway_stream_fn(self, gateway: httpx.Client, url: str):
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "text/event-stream"}

        def stream(messages: list[dict]) -> Iterator[tuple[str, str]]:
            body = {
                "model": self.model,
                "messages": messages,
                "max_tokens": self.args.max_tokens,
                "temperature": self.args.temperature,
                "stream": True,
                "stream_options": {"include_usage": True},
                "chat_template_kwargs": {"enable_thinking": True},
            }
            try:
                with gateway.stream("POST", url, json=body, headers=headers) as response:
                    if response.status_code != 200:
                        response.read()
                        detail = redact(error_text(response), self.api_key)
                        raise ChatError(f"Gateway HTTP {response.status_code}: {detail}")
                    # Aborting the generator leaves the with block and closes the connection.
                    yield from iter_sse_deltas(response.iter_lines())
            except httpx.HTTPError as exc:
                raise ChatError(f"Gateway nicht erreichbar ({type(exc).__name__})") from None

        return stream

    def run_loop(self, question: str, stream_fn, tool_fn) -> str:
        view = LiveView(self.out, self.err, self.color) if self.show_reasoning else None

        def compact(kind: str, text: str) -> None:
            """Without reasoning display: only tool lines, corrections, request counter, warnings."""
            if kind in ("tool", "correction"):
                self.say(text)
            elif kind == "round":
                self.note(f"[tools] Anfrage {text}")
            elif kind in ("warning", "channel"):
                self.note(f"[Warnung] {text}")

        try:
            result = run_question(
                self.base_messages(question), stream_fn, tool_fn, view.handle if view else compact, MAX_REQUESTS
            )
        finally:
            if view is not None:
                view.finish()
        self.answer_shown = bool(view and view.answer_shown and result.status == "answer")
        self.last_result = result  # for recordings: status, requests, with/without correction
        if result.status == "round_limit":
            raise ChatError(f"round_limit: keine Antwort nach {result.requests} Anfragen")
        if result.status == "no_call":
            raise ChatError(f"no_call: nur Wartesatz, kein Tool-Aufruf ({result.requests} Anfragen)")
        if result.status == "empty":
            raise ChatError("leere Antwort")
        return result.answer

    # --- Schleife --------------------------------------------------------------------

    def repl(self, read=input) -> int:
        self.say(f"de²generator-Chat | Modus: {self.mode} | Modell: {self.model or '(fehlt)'} | /help für Befehle")
        while True:
            try:
                # PowerShell puts a BOM before the first line of a pipe; otherwise a command
                # such as /system show would go to the model as a question.
                line = read(f"[{self.mode}] du> ").lstrip("﻿").strip()
            except (EOFError, KeyboardInterrupt):
                self.say("")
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


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # special characters must not abort the output
    args = parse_args(argv)
    session = ChatSession(args, read_env_file())
    if args.system and not session.load_system(args.system):
        return EXIT_CONFIG
    return session.repl()


if __name__ == "__main__":
    sys.exit(main())
