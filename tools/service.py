r"""Tool service following tools/PROTOCOL.md, section 8.

Stateless REST service for the mode "tools" of the chat client. It knows no IDs and no XML;
the element for <RESULTS> is built by the client.

    POST /mul   {"x1": "3", "x2": "4"}   -> {"value": "12"}
    POST /add   {"x1": "2", "x2": "3"}   -> {"value": "5"}
    POST /rag   {"domain": "fiction", "query": "...", "book_series_id": "...", "book_id": "..."}
                -> {"sections": [{"source": "fiction/S-.../B-...", "text": "..."}]}
    GET  /health                         -> {"status": "ok"}

Domain errors come with HTTP 200 as {"error": "<code>", "message": "..."}.
Arithmetic is decimal, so that 0.1 + 0.2 is exactly 0.3.

Measurement aid (tools/PROTOCOL.md 11.4): TOOL_DELAY_MS (default 0) delays every response of
/mul, /add and /rag by that many milliseconds, to imitate slow tools in a controlled way. The
value is read per request; invalid or negative values count as 0.

Start (in the repo root, only on 127.0.0.1:8357):
    .venv\Scripts\python.exe -m tools.service

Plugging in the RAG function: set_rag_handler(function). The function gets the attributes of
the call as a dict and returns the response dict, i.e. {"sections": [...]} or
{"error": ..., "message": ...}. The service maps exceptions to "tool_unavailable".
At startup the service plugs in the mini RAG from tools/rag (build the index first:
python -m tools.rag.build_index); without a startup, for example in the TestClient, the
placeholder stays.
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

# Numbers as in the protocol: optional minus, digits, optional point with decimal places.
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
MAX_NUMBER_CHARS = 100  # protects against huge inputs; the result stays exact
ARITHMETIC_ARGS = ("x1", "x2")
DELAY_ENV = "TOOL_DELAY_MS"

RagHandler = Callable[[dict], dict]
_rag_handler: RagHandler | None = None


def set_rag_handler(handler: RagHandler | None) -> None:
    """Plugs in the RAG function (None removes it again)."""
    global _rag_handler
    _rag_handler = handler


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """At startup plug in the mini RAG and preload the index and the embedding model."""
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
    """Artificial delay per response in ms from TOOL_DELAY_MS; invalid or negative = 0."""
    try:
        return max(0, int(os.environ.get(DELAY_ENV, "0").strip() or "0"))
    except ValueError:
        return 0


async def tool_delay() -> None:
    """Waits TOOL_DELAY_MS without blocking other requests (parallel calls can be measured)."""
    delay = tool_delay_ms()
    if delay:
        await asyncio.sleep(delay / 1000)


def error(code: str, message: str) -> dict:
    return {"error": code, "message": message}


def parse_number(name: str, value: object) -> Decimal | dict:
    """Converts an argument value to Decimal or returns an error dict."""
    if not isinstance(value, str) or len(value) > MAX_NUMBER_CHARS or not NUMBER_RE.fullmatch(value):
        return error("invalid_arguments", f"{name} is not a number")
    return Decimal(value)


def format_number(value: Decimal) -> str:
    """Integers without decimal places, otherwise a point without superfluous zeros, never an exponent."""
    if value == 0:
        return "0"  # also -0 and 0.00
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def arithmetic_args(payload: object) -> tuple[Decimal, Decimal] | dict:
    """Checks for exactly x1 and x2 and returns both numbers or an error dict."""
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
    """Computes MUL or ADD exactly; the precision is enough for all permitted inputs."""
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
    """JSON body or None; a broken body is a domain error, not an HTTP error."""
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
    except Exception:  # noqa: BLE001 - internal errors are reported as the protocol says
        return error("tool_unavailable", "internal error in rag")


def main() -> None:
    import uvicorn

    # Fixed to localhost: the service has no authentication.
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
