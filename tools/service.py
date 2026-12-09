r"""Tool-Dienst nach tools/PROTOCOL.md, Abschnitt 8.

Zustandsloser REST-Dienst für den Modus „tools“ des Chat-Clients. Er kennt keine IDs und
kein XML; das Element für <RESULTS> baut der Client.

    POST /mul   {"x1": "3", "x2": "4"}   -> {"value": "12"}
    POST /add   {"x1": "2", "x2": "3"}   -> {"value": "5"}
    POST /rag   {"domain": "fiction", "query": "...", "book_series_id": "...", "book_id": "..."}
                -> {"sections": [{"source": "fiction/S-.../B-...", "text": "..."}]}
    GET  /health                         -> {"status": "ok"}

Fachliche Fehler kommen mit HTTP 200 als {"error": "<code>", "message": "..."}.
Gerechnet wird dezimal, damit 0.1 + 0.2 genau 0.3 ergibt.

Messhilfe (tools/PROTOCOL.md 11.4): TOOL_DELAY_MS (Standard 0) verzögert jede Antwort von
/mul, /add und /rag um so viele Millisekunden, um langsame Werkzeuge kontrolliert
nachzubilden. Der Wert wird je Anfrage gelesen; ungültige oder negative Werte gelten als 0.

Start (im Repo-Root, nur an 127.0.0.1:8357):
    .venv\Scripts\python.exe -m tools.service

Einhängen der RAG-Funktion: set_rag_handler(funktion). Die Funktion bekommt die Attribute
des Aufrufs als dict und gibt das Antwort-dict zurück, also {"sections": [...]} oder
{"error": ..., "message": ...}. Ausnahmen bildet der Dienst auf "tool_unavailable" ab.
Beim Start hängt der Dienst die Mini-RAG aus tools/rag ein (Index vorher bauen:
python -m tools.rag.build_index); ohne Start, etwa im TestClient, bleibt der Platzhalter.
"""

import asyncio
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, localcontext

from fastapi import FastAPI, Request

HOST = "127.0.0.1"
PORT = 8357

# Zahlen nach Protokoll: optionales Minus, Ziffern, optional Punkt mit Nachkommastellen.
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
MAX_NUMBER_CHARS = 100  # Schutz vor riesigen Eingaben; das Ergebnis bleibt exakt
ARITHMETIC_ARGS = ("x1", "x2")
DELAY_ENV = "TOOL_DELAY_MS"

RagHandler = Callable[[dict], dict]
_rag_handler: RagHandler | None = None


def set_rag_handler(handler: RagHandler | None) -> None:
    """Hängt die RAG-Funktion ein (None entfernt sie wieder)."""
    global _rag_handler
    _rag_handler = handler


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Beim Start die Mini-RAG einhängen und Index samt Embedding-Modell vorladen."""
    from tools.rag import handle_request, warm_up

    set_rag_handler(handle_request)
    warm_up()
    yield


app = FastAPI(
    title="de2generator Tool-Dienst",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


def tool_delay_ms() -> int:
    """Künstliche Verzögerung je Antwort in ms aus TOOL_DELAY_MS; ungültig oder negativ = 0."""
    try:
        return max(0, int(os.environ.get(DELAY_ENV, "0").strip() or "0"))
    except ValueError:
        return 0


async def tool_delay() -> None:
    """Wartet TOOL_DELAY_MS, ohne andere Anfragen zu blockieren (gleichzeitige Aufrufe messbar)."""
    delay = tool_delay_ms()
    if delay:
        await asyncio.sleep(delay / 1000)


def error(code: str, message: str) -> dict:
    return {"error": code, "message": message}


def parse_number(name: str, value: object) -> Decimal | dict:
    """Wandelt einen Argumentwert in Decimal oder liefert ein Fehler-dict."""
    if not isinstance(value, str) or len(value) > MAX_NUMBER_CHARS or not NUMBER_RE.fullmatch(value):
        return error("invalid_arguments", f"{name} is not a number")
    return Decimal(value)


def format_number(value: Decimal) -> str:
    """Ganze Zahlen ohne Nachkommastellen, sonst Punkt ohne überflüssige Nullen, nie Exponent."""
    if value == 0:
        return "0"  # auch -0 und 0.00
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def arithmetic_args(payload: object) -> tuple[Decimal, Decimal] | dict:
    """Prüft auf genau x1 und x2 und liefert beide Zahlen oder ein Fehler-dict."""
    if not isinstance(payload, dict):
        return error("invalid_arguments", "body must be a JSON object")
    for name in ARITHMETIC_ARGS:
        if name not in payload:
            return error("invalid_arguments", f"missing argument {name}")
    extra = sorted(str(key) for key in payload if key not in ARITHMETIC_ARGS)
    if extra:
        return error("invalid_arguments", f"unexpected argument {extra[0]}")
    numbers = []
    for name in ARITHMETIC_ARGS:
        number = parse_number(name, payload[name])
        if isinstance(number, dict):
            return number
        numbers.append(number)
    return numbers[0], numbers[1]


def compute(operation: str, payload: object) -> dict:
    """Rechnet MUL oder ADD exakt; die Genauigkeit reicht für alle zulässigen Eingaben."""
    args = arithmetic_args(payload)
    if isinstance(args, dict):
        return args
    x1, x2 = args
    with localcontext() as ctx:
        ctx.prec = 4 * MAX_NUMBER_CHARS
        try:
            value = x1 * x2 if operation == "mul" else x1 + x2
        except InvalidOperation:
            return error("invalid_arguments", "numbers out of range")
    return {"value": format_number(value)}


async def read_json(request: Request) -> object:
    """JSON-Body oder None; ein kaputter Body ist ein fachlicher Fehler, kein HTTP-Fehler."""
    try:
        return await request.json()
    except ValueError:
        return None


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/mul")
async def mul(request: Request) -> dict:
    await tool_delay()
    return compute("mul", await read_json(request))


@app.post("/add")
async def add(request: Request) -> dict:
    await tool_delay()
    return compute("add", await read_json(request))


@app.post("/rag")
async def rag(request: Request) -> dict:
    await tool_delay()
    payload = await read_json(request)
    handler = _rag_handler
    if handler is None:
        return error("tool_unavailable", "rag is not available yet")
    if not isinstance(payload, dict):
        return error("invalid_arguments", "body must be a JSON object")
    try:
        return handler(payload)
    except Exception:  # noqa: BLE001 - interner Fehler wird nach Protokoll gemeldet
        return error("tool_unavailable", "internal error in rag")


def main() -> None:
    import uvicorn

    # Fest an localhost: der Dienst hat keine Authentifizierung.
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
