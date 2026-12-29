"""Tool loop of the chat client according to tools/PROTOCOL.md (protocol V1).

Without network code: the stream to the gateway and the tool service are passed in as
functions, so that the loop can be tested with fakes.

    stream_fn(messages) -> Iterator[(reasoning_delta, content_delta)]
    tool_fn(tool, payload) -> dict   answer of the tool service (section 8)

The loop aborts the stream at the first complete call (closing the generator = closing the
connection), assigns IDs per question, inserts <DEP>, does not execute identical calls
again and builds the follow-up request from <RESULTS> and the partial prefix.
"""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

TOOL_NAMES = ("MUL", "ADD", "RAG", "SUB", "DIV")
RESERVED_TOOLS = ("SUB", "DIV")
NUMERIC_TOOLS = ("MUL", "ADD")
DEP = "<DEP>"
MAX_REQUESTS = 6
MAX_CORRECTIONS = 2  # correction hints per user question
PREFIX_START = "<|im_start|>"

# Recognition pattern from section 2, unchanged.
CALL_RE = re.compile(r'<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="(?:[^"<>]*|<DEP>)")*)\s*/>')
ATTR_RE = re.compile(r'\s+([a-z][a-z0-9_]*)="([^"<>]*|<DEP>)"')
# Element with content in the model output: forged result, unless a verbatim repetition.
ELEMENT_RE = re.compile(r'<(MUL|ADD|RAG|SUB|DIV)((?:\s+[a-z][a-z0-9_]*="[^"<>]*")*)\s*>([^<]*)</\1>')
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")

# Hold sentence from prompts/system_v1.xml and correction hint (PROTOCOL.md, "Correction hint").
HOLD_MESSAGE = "One moment, please. Retrieving the required information."
CORRECTION_HINT = (
    "Continue: write the tool-call tag you need now, in the form I must obtain <TOOL …/>, "
    "or give the final answer using only results inside <RESULTS>."
)

StreamFn = Callable[[list[dict]], Iterator[tuple[str, str]]]
ToolFn = Callable[[str, dict], dict]
EmitFn = Callable[[str, str], None]


@dataclass
class Call:
    name: str
    attrs: list[tuple[str, str]]
    start: int
    end: int
    raw: str


@dataclass
class StreamResult:
    reasoning: str  # on abort up to and including the call
    content: str
    call: Call | None = None
    channel: str = ""  # "reasoning" or "content" if a call was found


@dataclass
class Resolution:
    tool_id: str
    element: str
    reused: bool
    display: str


@dataclass
class QuestionResult:
    status: str  # "answer", "empty", "round_limit" or "no_call"
    answer: str
    requests: int
    entries: list[str] = field(default_factory=list)
    corrections: int = 0  # correction hints sent; 0 = "strict", otherwise "lenient"

    @property
    def corrected(self) -> bool:
        return self.corrections > 0

    @property
    def mode(self) -> str:
        return "lenient" if self.corrections else "strict"


def parse_attrs(text: str) -> list[tuple[str, str]]:
    return ATTR_RE.findall(text)


def is_reference(attrs: list[tuple[str, str]]) -> bool:
    """Reference = exactly one attribute, and that is id."""
    return len(attrs) == 1 and attrs[0][0] == "id"


def find_call(text: str) -> Call | None:
    """First complete call in the text; references are skipped."""
    for match in CALL_RE.finditer(text):
        attrs = parse_attrs(match.group(2))
        if not is_reference(attrs):
            return Call(match.group(1), attrs, match.start(), match.end(), match.group(0))
    return None


def reference_tag(name: str, tool_id: str) -> str:
    return f'<{name} id="{tool_id}"/>'


def clean(text: str) -> str:
    """Keeps contents free of angle brackets, so that no element arises inside the content."""
    return str(text).replace("<", "(").replace(">", ")").replace('"', "'")


def result_element(name: str, tool_id: str, value: str) -> str:
    return f'<{name} id="{tool_id}">{value}</{name}>'


def rag_element(tool_id: str, sections: list[dict]) -> str:
    sources: list[str] = []
    for section in sections:
        source = clean(section.get("source", ""))
        if source and source not in sources:
            sources.append(source)
    text = "\n\n".join(clean(section.get("text", "")) for section in sections)
    return f'<RAG id="{tool_id}" source="{" ".join(sources)}">{text}</RAG>'


def error_element(name: str, tool_id: str, code: str, message: str) -> str:
    return f'<{name} id="{tool_id}" error="{clean(code)}">{clean(message) or clean(code)}</{name}>'


def results_message(entries: list[str]) -> dict:
    return {"role": "user", "content": "<RESULTS>" + " ".join(entries) + "</RESULTS>"}


def partial_assistant(prefix: str) -> dict:
    return {"role": "assistant", "content": PREFIX_START + prefix}


def _letters(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def is_hold_message(text: str) -> bool:
    """Tolerant comparison with the hold sentence: case, punctuation, whitespace do not matter."""
    return bool(text.strip()) and _letters(text) == _letters(HOLD_MESSAGE)


def forged_elements(text: str, published: set[str]) -> list[str]:
    """Elements with content that do not repeat a published result verbatim."""
    return [m.group(0) for m in ELEMENT_RE.finditer(text) if m.group(0) not in published]


def watch_stream(
    deltas: Iterable[tuple[str, str]], on_delta: Callable[[str, str], None] | None = None
) -> StreamResult:
    """Reads the stream up to the first complete call; after that the rest is discarded.

    on_delta(reasoning, content) sees every piece before it is searched for a call
    (live display); the piece with the end of the call may therefore still contain text behind it.
    """
    reasoning = ""
    content = ""
    iterator = iter(deltas)
    try:
        for delta_reasoning, delta_content in iterator:
            if on_delta is not None:
                on_delta(delta_reasoning or "", delta_content or "")
            reasoning += delta_reasoning or ""
            content += delta_content or ""
            if ">" not in (delta_reasoning or "") + (delta_content or ""):
                continue
            call = find_call(reasoning)
            if call is not None:
                return StreamResult(reasoning[: call.end], content, call, "reasoning")
            call = find_call(content)
            if call is not None:
                return StreamResult(reasoning, content, call, "content")
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()  # ends the connection to the gateway
    return StreamResult(reasoning, content)


class Question:
    """State of one user question: IDs, results, <DEP> and known calls."""

    def __init__(self, tool_fn: ToolFn):
        self.tool_fn = tool_fn
        self.counters: dict[str, int] = {}
        self.entries: list[str] = []
        self.published: set[str] = set()
        self.last_number: str | None = None
        self.has_result = False
        self.known: dict[tuple, Resolution] = {}

    def _next_id(self, name: str) -> str:
        key = name.lower()
        self.counters[key] = self.counters.get(key, 0) + 1
        return f"{key}-{self.counters[key]}"

    def _substitute(self, call: Call) -> tuple[list[tuple[str, str]], str]:
        """Inserts <DEP>; returns the arguments and possibly an error message."""
        if not any(value == DEP for _, value in call.attrs):
            return call.attrs, ""
        if call.name == "RAG":
            return call.attrs, "DEP is not allowed in RAG"
        if not self.has_result:
            return call.attrs, "no previous result for DEP"
        if self.last_number is None:
            return call.attrs, "previous result is not a number"
        return [(key, self.last_number if value == DEP else value) for key, value in call.attrs], ""

    def _check(self, call: Call, dep_error: str) -> tuple[str, str]:
        """Errors the client detects itself: (code, message) or ("", "")."""
        names = [key for key, _ in call.attrs]
        if call.name in RESERVED_TOOLS:
            return "unknown_tool", f"{call.name} is not available in V1"
        if "id" in names:
            return "invalid_tag", "id together with other attributes"
        duplicates = sorted({key for key in names if names.count(key) > 1})
        if duplicates:
            return "invalid_arguments", f"duplicate argument {duplicates[0]}"
        if dep_error:
            return "invalid_arguments", dep_error
        return "", ""

    def _execute(self, call: Call, tool_id: str, attrs: list[tuple[str, str]]) -> tuple[str, str | None, str]:
        """Calls the tool service; returns element, numeric value (or None) and display text."""
        try:
            response = self.tool_fn(call.name.lower(), dict(attrs))
        except Exception:  # noqa: BLE001 - every error of the service is tool_unavailable
            response = {"error": "tool_unavailable", "message": "tool service failed"}
        if not isinstance(response, dict):
            response = {}
        if "error" in response:
            code = str(response.get("error") or "tool_unavailable")
            message = str(response.get("message") or code)
            return error_element(call.name, tool_id, code, message), None, f"✗ {code}: {message}"
        if call.name in NUMERIC_TOOLS:
            value = response.get("value")
            if isinstance(value, str) and NUMBER_RE.fullmatch(value):
                return result_element(call.name, tool_id, value), value, f"= {value}"
        elif call.name == "RAG":
            sections = response.get("sections")
            if isinstance(sections, list) and sections and all(isinstance(s, dict) for s in sections):
                element = rag_element(tool_id, sections)
                sources = re.search(r'source="([^"]*)"', element).group(1)
                return element, None, f"= {len(sections)} Abschnitt(e) aus {sources}"
            if isinstance(sections, list) and not sections:
                message = "no matching section"
                return error_element("RAG", tool_id, "no_results", message), None, f"✗ no_results: {message}"
        message = "unexpected response from tool service"
        return error_element(call.name, tool_id, "tool_unavailable", message), None, f"✗ tool_unavailable: {message}"

    def resolve(self, call: Call) -> Resolution:
        attrs, dep_error = self._substitute(call)
        key = (call.name, tuple(sorted(attrs)))
        if key in self.known:
            known = self.known[key]
            return Resolution(known.tool_id, known.element, True, known.display)
        tool_id = self._next_id(call.name)
        code, message = self._check(call, dep_error)
        if code:
            element, number, outcome = error_element(call.name, tool_id, code, message), None, f"✗ {code}: {message}"
        else:
            element, number, outcome = self._execute(call, tool_id, attrs)
        self.entries.append(element)
        self.published.add(element)
        self.has_result = True
        self.last_number = number
        display = f"[{tool_id}] {format_call(call, attrs)} {outcome}"
        resolution = Resolution(tool_id, element, False, display)
        self.known[key] = resolution
        return resolution


def format_call(call: Call, attrs: list[tuple[str, str]]) -> str:
    """Display like MUL(3, 4) or RAG(domain=fiction, query=...); <DEP> with the inserted value."""
    parts = []
    for (key, raw), (_, value) in zip(call.attrs, attrs):
        shown = f"<DEP>={value}" if raw == DEP and value != DEP else value
        if call.name in NUMERIC_TOOLS and key in ("x1", "x2"):
            parts.append(shown)
        else:
            parts.append(f"{key}={shown}")
    return f"{call.name}({', '.join(parts)})"


def run_question(
    base_messages: list[dict],
    stream_fn: StreamFn,
    tool_fn: ToolFn,
    emit: EmitFn = lambda kind, text: None,
    max_requests: int = MAX_REQUESTS,
    max_corrections: int = MAX_CORRECTIONS,
) -> QuestionResult:
    """Runs one user question in mode "tools" (section 1, steps 1–5).

    base_messages: system prompt, history and question. emit(kind, text) reports events:
    "tool", "warning", "channel", "correction" and for the display of the rounds:
    "round" ("n/max"), "results" (<RESULTS> message sent), "hint" (correction hint
    sent), "prefix" (prefix sent along without <|im_start|>), "reasoning" and
    "content" (stream pieces, only new deltas), "call" (recognised call, stream stopped).

    Correction hint (lenient, as in the preliminary study): if a round ends without a call with the
    hold sentence, a request with CORRECTION_HINT as user message and without prefix follows,
    at most max_corrections times per question. If only the hold sentence arrives again after that,
    the question ends with status "no_call".
    """
    question = Question(tool_fn)
    prefix: str | None = None
    correct_now = False  # next request is a correction request
    corrections = 0  # in dieser Frage gesendete Korrekturhinweise
    def on_delta(reasoning: str, content: str) -> None:
        if reasoning:
            emit("reasoning", reasoning)
        if content:
            emit("content", content)

    for request_no in range(1, max_requests + 1):
        emit("round", f"{request_no}/{max_requests}")
        messages = list(base_messages)
        if question.entries:
            messages.append(results_message(question.entries))
            emit("results", messages[-1]["content"])
        if correct_now:
            # Fresh turn as in the preliminary study: hint as user message, no prefix.
            messages.append({"role": "user", "content": CORRECTION_HINT})
            emit("hint", CORRECTION_HINT)
            correct_now = False
        elif prefix is not None:
            messages.append(partial_assistant(prefix))
            emit("prefix", prefix)
        result = watch_stream(stream_fn(messages), on_delta)
        if result.call is not None:
            emit("call", result.call.raw)

        for forged in forged_elements(result.reasoning + "\n" + result.content, question.published):
            emit("warning", f"gefälschtes Ergebnis in der Modellausgabe, ignoriert: {forged}")

        if result.call is None:
            answer = result.content.strip()
            if is_hold_message(answer):
                if corrections >= max_corrections or request_no == max_requests:
                    emit("warning", "no_call: Wartesatz ohne Tool-Aufruf")
                    return QuestionResult("no_call", "", request_no, question.entries, corrections)
                corrections += 1
                correct_now = True
                emit("correction", f"→ Korrekturhinweis gesendet ({corrections}/{max_corrections})")
                continue
            status = "answer" if answer else "empty"
            return QuestionResult(status, answer, request_no, question.entries, corrections)

        if request_no == max_requests:
            emit("warning", f"round_limit: {max_requests} Anfragen erreicht, {result.call.raw} nicht ausgeführt")
            return QuestionResult("round_limit", "", request_no, question.entries, corrections)

        resolution = question.resolve(result.call)
        note = f" (wiederverwendet, nicht erneut ausgeführt)" if resolution.reused else ""
        emit("tool", f"→ {resolution.display}{note}")
        reference = reference_tag(result.call.name, resolution.tool_id)
        if result.channel == "content":
            emit("channel", f"Kanalfehler: Aufruf in der sichtbaren Antwort: {result.call.raw}")
            prefix = result.reasoning + reference
        else:
            prefix = result.reasoning[: result.call.start] + reference
    raise AssertionError("unreachable")  # pragma: no cover


def iter_sse_deltas(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Splits an OpenAI-compatible SSE stream into (reasoning, answer) pieces."""
    for raw in lines:
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        choices = chunk.get("choices") or [] if isinstance(chunk, dict) else []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
        content = delta.get("content") or ""
        if reasoning or content:
            yield reasoning, content
