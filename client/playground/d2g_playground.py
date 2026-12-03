r"""Playground: kleine Web-Oberfläche für de²generator zum Testen und Vorführen.

Links Modell, System-Prompt (P0, P1, Dateien aus prompts/; im Browser bearbeitbar), Frage und das
Ergebnis mit Versuchen und erkanntem Aufruf, darunter die Läufe seit dem Start; rechts die
Live-Ansicht von de²generator (iframe auf <de²generator>/ui).

Der Request kommt aus client/d2g_console.py (send_question) und entspricht test/de2generator_cli.py;
abweichend sind nur agent_name „d2g-playground“ und der Prompt-Text aus dem Browser. Token und
Gateway-Adresse bleiben in diesem Prozess und gehen nie an den Browser. Jeder Lauf wird als
JSONL-Zeile in client/playground/runs/ geschrieben (nicht versioniert), der Prompt-Text unter
seinem SHA-256 in runs/prompts/. Der SHA wird wie in compare_models über den Text gebildet, ein
unveränderter P0/P1 hat also denselben SHA wie in der Eval-JSONL; gesendet wird strip() wie bei
der CLI.

Aufruf (im Repo-Root; de²generator läuft unter der Adresse aus test/config.json):
    .venv\Scripts\python.exe client\playground\d2g_playground.py [--port 8360] [--open]

Nur 127.0.0.1. Anfragen mit fremdem Host- oder Origin-Header werden abgewiesen, damit keine
andere Webseite im selben Browser mit dem Token Anfragen auslösen kann.
"""

import argparse
import json
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # client/

import d2g_console as dc  # noqa: E402 - Request, Prompt-Dateien und UI-History wie in der Konsole
import compare_models as cm  # noqa: E402 - d2g_console hängt tools/eval an sys.path
from minimal_client import EXIT_CONFIG, EXIT_OK  # noqa: E402

AGENT_NAME = "d2g-playground"
HOST = "127.0.0.1"
PORT = 8360
RUNS_DIR = HERE / "runs"
PROMPTS_DIR = dc.ROOT / "prompts"
PROMPT_SUFFIXES = (".xml", ".txt", ".md")
STATUS_TIMEOUT_SECONDS = 2.0


class AskBody(BaseModel):
    model: str
    prompt_name: str
    prompt_text: str  # Text aus dem Browser, gegebenenfalls bearbeitet
    question: str


def prompt_choices() -> dict[str, Path]:
    """P0 und P1 wie in compare_models, dazu die Prompt-Dateien aus prompts/ ohne Doppelte."""
    choices = dict(cm.PROMPTS)
    known = {path.resolve() for path in choices.values()}
    files = sorted(PROMPTS_DIR.iterdir()) if PROMPTS_DIR.is_dir() else []
    for path in files:
        if path.is_file() and path.suffix.lower() in PROMPT_SUFFIXES and path.resolve() not in known:
            choices[dc.shown_path(path)] = path
    return choices


class Runs:
    """Läufe seit dem Start: im Speicher für den Verlauf, auf der Platte als JSONL und Prompt-Texte."""

    def __init__(self, runs_dir: Path):
        self.dir = runs_dir
        self.file = runs_dir / f"session_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        self.items: list[dict] = []
        self.lock = threading.Lock()

    def store_prompt(self, sha: str, text: str) -> None:
        target = self.dir / "prompts" / f"{sha}.txt"
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # newline="": Text byte-genau ablegen, damit sha256sum der Datei den Namen ergibt
            target.write_text(text, encoding="utf-8", newline="")

    def add(self, record: dict) -> dict:
        with self.lock:
            record["seq"] = len(self.items) + 1
            self.dir.mkdir(parents=True, exist_ok=True)
            with self.file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.items.append(record)
        return record


def create_app(config: dict, runs_dir: Path = RUNS_DIR, port: int = PORT) -> FastAPI:
    """App mit fester Konfiguration (test/config.json, Token aufgelöst; bleibt im Backend)."""
    app = FastAPI(title="d2g Playground", docs_url=None, redoc_url=None, openapi_url=None)
    base_url = config["de2generator_endpoint"].rstrip("/")
    ui_url = f"{base_url}/ui"
    runs = Runs(runs_dir)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{host}" for host in hosts}

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        """Nur Aufrufe an 127.0.0.1/localhost (gegen DNS-Rebinding) und von dieser Seite (Origin)."""
        origin = request.headers.get("origin")
        if request.headers.get("host") not in hosts or (origin is not None and origin not in origins):
            return JSONResponse({"detail": "nur lokal erlaubt"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    def index():
        return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/config")
    def settings():
        """Was der Browser braucht; Token und Gateway-Adresse gehören nicht dazu."""
        return {
            "models": list(cm.MODELS),
            "default_model": dc.DEFAULT_MODEL,
            "prompts": [{"name": name, "file": dc.shown_path(path)} for name, path in prompt_choices().items()],
            "default_prompt": dc.DEFAULT_PROMPT,
            "ui_url": ui_url,
            "agent_name": AGENT_NAME,
            "max_tokens": dc.MAX_TOKENS,
        }

    @app.get("/api/prompt")
    def prompt(name: str):
        path = prompt_choices().get(name)  # nur Dateien aus der Liste, keine freien Pfade
        if path is None:
            raise HTTPException(404, "unbekannter Prompt")
        try:
            text = dc.read_prompt_file(path)
        except dc.PromptError as exc:
            raise HTTPException(422, f"Prompt {name}: {exc}") from None
        return {"name": name, "file": dc.shown_path(path), "text": text, "sha256": dc.prompt_sha(text)}

    @app.get("/api/status")
    def status():
        """Nur die Liveness-Prüfung /health von de²generator: ohne Token, ohne LLM."""
        try:
            with httpx.Client(timeout=STATUS_TIMEOUT_SECONDS, trust_env=False) as client:
                running = client.get(f"{base_url}/health").status_code == 200
        except httpx.HTTPError:
            running = False
        return {"de2generator": running, "ui_url": ui_url}

    @app.get("/api/runs")
    def history():
        return runs.items

    @app.post("/api/ask")
    def ask(body: AskBody):
        model, question = body.model.strip(), body.question.strip()
        system_prompt = body.prompt_text.strip()  # gesendet wird strip() wie bei der CLI
        path = prompt_choices().get(body.prompt_name)
        if not model or len(model.split()) > 1:
            raise HTTPException(400, "Modell fehlt oder enthält Leerzeichen")
        if path is None:
            raise HTTPException(400, "unbekannter Prompt")
        if not system_prompt:
            raise HTTPException(400, "Prompt ist leer")
        if not question:
            raise HTTPException(400, "Frage fehlt")
        sha = dc.prompt_sha(body.prompt_text)
        try:
            file_sha = dc.prompt_sha(dc.read_prompt_file(path))
        except dc.PromptError:
            file_sha = ""  # Datei nicht lesbar: der Lauf zählt als geändert
        runs.store_prompt(sha, body.prompt_text)
        result = dc.send_question(config, model, system_prompt, question, agent_name=AGENT_NAME)
        info = dc.attempt_info(result["ui"])
        message, stats = result["message"], result["data"].get("de2generator") or {}
        return runs.add({
            "seq": None,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "model": model,
            "agent_name": AGENT_NAME,
            "max_tokens": dc.MAX_TOKENS,
            "prompt_name": body.prompt_name,
            "prompt_file": dc.shown_path(path),
            "prompt_sha256": sha,
            "prompt_edited": sha != file_sha,
            "file_sha256": file_sha,
            "question": question,
            "answer": str(message.get("content") or "").strip(),
            "reasoning": str(message.get("reasoning_content") or "").strip(),
            "attempts": info["reasons"],
            "calls": [event["call"] for event in info["instantrag"] if event["kind"] == "call"],
            "instantrag": info["instantrag"],
            "ui_available": info["available"],
            "recovery_attempts": stats.get("recovery_attempts"),
            "duration_s": round(result["duration"], 2) if result["duration"] is not None else None,
            "request_id": result["request_id"],
            "http_status": result["http_status"],
            "error": result["error"],
        })

    return app


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Playground für de²generator (Request wie test/de2generator_cli.py)")
    parser.add_argument("--port", type=int, default=PORT, help=f"Port auf 127.0.0.1 (Standard: {PORT})")
    parser.add_argument("--open", action="store_true", help="Playground nach dem Start im Browser öffnen")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # Sonderzeichen dürfen die Ausgabe nicht abbrechen
    args = parse_args(argv)
    try:
        config = cm.load_cli_config(cm.CLI_CONFIG)  # löst den Token-Verweis {{VAR}} wie die CLI auf
    except (OSError, ValueError) as exc:
        print(f"Fehler: test/config.json: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    problem = dc.check_config(config)
    if problem:
        print(f"Fehler: {problem}", file=sys.stderr)
        return EXIT_CONFIG
    url = f"http://{HOST}:{args.port}"
    print(f"Playground: {url} | de²generator: {config['de2generator_endpoint'].rstrip('/')} | "
          f"Läufe: {dc.shown_path(RUNS_DIR)}/", flush=True)
    if args.open:
        threading.Timer(1.5, webbrowser.open, (url,)).start()
    # access_log=False: die Statusabfrage alle 5 s würde das Terminal füllen
    uvicorn.run(create_app(config, port=args.port), host=HOST, port=args.port, access_log=False)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
