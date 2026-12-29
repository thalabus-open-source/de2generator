r"""Minimal client for de²generator: one request, one answer.

Chain: client -> de²generator -> LLM. The client sends model and bearer key along,
de²generator passes both through to the LLM. The answer always comes as finished
JSON; there is no token stream to the client.

Call (in the repo root):
    .venv\Scripts\python.exe client\minimal_client.py --model <model> "Say hello briefly."

Environment variables (fallback: .env in the repo root):
    DE2_BASE_URL   address of de²generator (default: http://127.0.0.1:8356)
    LLM_MODEL      model name, overridable with --model
    LLM_API_KEY    bearer key; never printed

Answer on stdout, statistics and errors on stderr.
Exit codes: 0 ok, 1 configuration missing, 2 server not reachable,
3 HTTP error, 4 empty answer.
"""

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

try:
    import httpx
except ImportError:
    print("Fehler: httpx fehlt. Bitte mit .venv\\Scripts\\python.exe aufrufen.", file=sys.stderr)
    sys.exit(1)

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_UNREACHABLE = 2
EXIT_HTTP = 3
EXIT_EMPTY = 4

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
DEFAULT_BASE_URL = "http://127.0.0.1:8356"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
HEALTH_TIMEOUT_SECONDS = 5.0
MAX_ERROR_CHARS = 300


class _Parser(argparse.ArgumentParser):
    """Usage errors end with exit code 1 (argparse would use 2)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_CONFIG, f"Fehler: {message}\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    # Deliberately no argument for the key: it would end up in history and process list.
    parser = _Parser(description="Minimaler Client für de²generator")
    parser.add_argument("prompt", help="Frage an das Modell")
    parser.add_argument("--model", default="", help="überschreibt LLM_MODEL")
    parser.add_argument("--base-url", default="", help="überschreibt DE2_BASE_URL")
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--timeout", type=float, default=120.0, help="Sekunden (Standard: 120)")
    return parser.parse_args(argv)


def read_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    """Reads KEY=value lines from a .env file (empty if it is missing)."""
    if not path.is_file():
        return {}
    values = {}
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("\"'")
    return values


def setting(name: str, env_file: dict[str, str], default: str = "") -> str:
    """Environment variable before .env before default value."""
    return (os.environ.get(name) or env_file.get(name) or default).strip()


def config_problem(base_url: str, model: str, api_key: str) -> str:
    """Describes the first configuration error, otherwise empty text."""
    if not model:
        return "LLM_MODEL fehlt (Umgebung, .env oder --model)"
    if not api_key:
        return "LLM_API_KEY fehlt (Umgebung oder .env)"
    # Invalid characters would otherwise end up in a header error message together with the key.
    if not api_key.isascii() or not api_key.isprintable() or " " in api_key:
        return "LLM_API_KEY enthält ungültige Zeichen"
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "DE2_BASE_URL ist keine gültige http(s)-Adresse"
    # The key must not go onto the network unencrypted.
    if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
        return "DE2_BASE_URL muss bei http auf localhost zeigen"
    return ""


def redact(text: str, api_key: str) -> str:
    """Removes key and URLs from an error text and truncates it afterwards."""
    if api_key:
        text = text.replace(api_key, "***")
    text = re.sub(r"https?://[^\s'\"<>]+", "<URL>", text)
    return " ".join(text.split())[:MAX_ERROR_CHARS]


def error_text(response: httpx.Response) -> str:
    """Message from {"error": {"message": ...}}, otherwise the raw text."""
    try:
        return str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return response.text


def fail(code: int, message: str) -> int:
    print(f"Fehler: {message}", file=sys.stderr)
    return code


def print_stats(data: dict, message: dict, duration: float) -> None:
    stats = data.get("de2generator") or {}
    ttft = stats.get("ttft_seconds")
    ttft_text = "-" if ttft is None else f"{ttft}s"
    print(
        f"[Statistik] modell={data.get('model')} dauer={duration:.1f}s "
        f"recovery_attempts={stats.get('recovery_attempts')} "
        f"ttft={ttft_text} "
        f"tokens_ein={stats.get('input_tokens')} "
        f"tokens_aus={stats.get('total_output_tokens')} "
        f"denktext_zeichen={len(message.get('reasoning_content') or '')} "
        f"truncation={stats.get('truncation_status')}",
        file=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # special characters must not abort the output

    args = parse_args(argv)
    env_file = read_env_file()
    base_url = (args.base_url or setting("DE2_BASE_URL", env_file, DEFAULT_BASE_URL)).rstrip("/")
    model = args.model.strip() or setting("LLM_MODEL", env_file)
    api_key = setting("LLM_API_KEY", env_file)

    problem = config_problem(base_url, model, api_key)
    if problem:
        return fail(EXIT_CONFIG, problem)

    body = {
        "model": model,
        "messages": [{"role": "user", "content": args.prompt}],
        "max_tokens": args.max_tokens,
        # Is consumed by de²generator and not passed on to the LLM.
        "de2generator": {"agent_name": "minimal-client"},
    }
    headers = {"Authorization": f"Bearer {api_key}"}

    try:
        # trust_env=False: never route requests with a key through a system proxy.
        with httpx.Client(base_url=base_url, timeout=args.timeout, trust_env=False) as client:
            health = client.get("/health", timeout=HEALTH_TIMEOUT_SECONDS)
            if health.status_code != 200:
                return fail(EXIT_HTTP, f"/health antwortet mit HTTP {health.status_code}")
            started = time.perf_counter()
            response = client.post("/v1/chat/completions", json=body, headers=headers)
            duration = time.perf_counter() - started
    except httpx.TimeoutException as exc:
        return fail(EXIT_UNREACHABLE, f"Zeitüberschreitung ({type(exc).__name__})")
    except httpx.HTTPError as exc:
        # Only the type: the message text could contain header contents.
        return fail(EXIT_UNREACHABLE, f"de²generator nicht erreichbar ({type(exc).__name__})")

    if response.status_code != 200:
        detail = redact(error_text(response), api_key)
        return fail(EXIT_HTTP, f"HTTP {response.status_code} nach {duration:.1f}s: {detail}")

    try:
        data = response.json()
        message = data["choices"][0]["message"]
        answer = (message.get("content") or "").strip()
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return fail(EXIT_HTTP, "Antwort hat nicht die erwartete Form")

    print_stats(data, message, duration)
    if not answer:
        return fail(EXIT_EMPTY, "leere Antwort (HTTP 200)")
    print(answer)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
