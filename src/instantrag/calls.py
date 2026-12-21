"""Tool calls of the proxy mode (tools/PROTOCOL.md section 11, V2): detection, placeholders,
ids per request, planning of a block and the result elements.

Two rules for data dependencies, chosen per request by INSTANTRAG_DEP: ``v2.1`` (default) keeps
<DEP> as in section 11.7, exactly as before; ``v2.2`` uses numbered references <DEP-n> and runs a
block as a dependency graph (section 12). Every v2.2 path below is behind ``mode == "v2.2"``.

Everything here is pure: no I/O, no clock. ``instantrag.execution`` runs a planned block
against the tool service (or the mock) and hands the outcome back to ``CallRegistry.commit``.

A block's calls are planned in text order:

- ``execute``: a new call, run by the backend; it gets the next id of its tool;
- ``cached``: identical (same name, same arguments after <DEP>) to a call already answered in
  this request; it keeps that id and result and is not run again;
- ``error``: answered locally with an error element (malformed tag, reserved tool, ambiguous
  <DEP>, more than MAX_CALLS_PER_BLOCK new calls).

Placeholder calls (a required argument empty or only dots and ellipses, e.g. a quoted prompt
example) and references (only an ``id``) are never planned.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from typing import Optional

TOOL_NAMES = ("MUL", "ADD", "RAG", "SUB", "DIV")
ARITHMETIC_TOOLS = ("MUL", "ADD")
RESERVED_TOOLS = ("SUB", "DIV")
REQUIRED_ARGUMENTS = {"MUL": ("x1", "x2"), "ADD": ("x1", "x2"), "SUB": ("x1", "x2"),
                      "DIV": ("x1", "x2"), "RAG": ("domain", "query")}
DEP = "<DEP>"
DEP_MODES = ("v2.1", "v2.2")
MAX_CALLS_PER_BLOCK = 4            # new calls per block (section 11.3)
MAX_CALLS_PER_BLOCK_V22 = 8        # in mode v2.2 (section 12.4, D8)
# A dependency reference of mode v2.2 (section 12.2): the complete value <DEP-n>, n from 1
DEP_REFERENCE_RE = re.compile(r"<DEP-([1-9][0-9]*)>")
MAX_RAG_SECTIONS = 2               # section 6

# A tool tag: name, then anything but angle brackets (or a literal <DEP>), then "/>". Loose on
# purpose: a call with broken attribute syntax is still a call and gets an invalid_tag error.
_TAG = re.compile(r"<(MUL|ADD|RAG|SUB|DIV)\b((?:[^<>]|<DEP>)*?)/>")
# Well-formed attributes only (section 2): name="value" pairs, values without quotes/brackets.
_WELL_FORMED = re.compile(r'(?:\s+[a-z][a-z0-9_]*="(?:[^"<>]*|<DEP>)")*\s*')
_ATTRIBUTE = re.compile(r'([a-z][a-z0-9_]*)="([^"<>]*|<DEP>)"')
# Something that looks like an argument; a tag without one ("<RAG …/>") is prose, not a call.
# Attribute names in capitals are an attempted call with broken syntax (PROTOCOL.md 11.13 Q1).
_ASSIGNMENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*\s*=")
_PLACEHOLDER_VALUE = re.compile(r"[\s.…]*")
# The prompts' hold message; once it is complete, the block it follows has ended (section 11.2)
HOLD_MESSAGE_RE = re.compile(r"one moment,?\s*please\W*\s*retrieving the required information", re.I)
# A call still being written at the end of the text (PROTOCOL.md 11.13 Q6): "<" followed by the
# start of a tool name, or "<" as the last character; the collection window waits for it
_OPEN_CALL_AT_END = re.compile(r"<(?:(?:MUL|ADD|RAG|SUB|DIV)(?:[^<>]|<DEP>)*|MU?|AD?|RA?|SU?|DI?)?\Z")
# Mode v2.2 (section 12.2): values may hold angle brackets (<DEP-n>, and broken forms that are
# answered with invalid_arguments); the tag stays an attempted call. Nothing nests.
_TAG_V22 = re.compile(r"<(MUL|ADD|RAG|SUB|DIV)\b((?:[^<>]|<[^<>]*>)*?)/>")
_WELL_FORMED_V22 = re.compile(r'(?:\s+[a-z][a-z0-9_]*="(?:[^"<>]|<[^<>"]*>)*")*\s*')
_ATTRIBUTE_V22 = re.compile(r'([a-z][a-z0-9_]*)="((?:[^"<>]|<[^<>"]*>)*)"')
_OPEN_CALL_AT_END_V22 = re.compile(
    r"<(?:(?:MUL|ADD|RAG|SUB|DIV)(?:[^<>]|<[^<>]*>)*(?:<[^<>]*)?|MU?|AD?|RA?|SU?|DI?)?\Z")
# Only the system writes <RESULTS>; the model writing it forges results (PROTOCOL.md 11.2). Only
# "<RESULTS" exactly as written counts; "<results", "< RESULTS" or "</RESULTS>" are mentions
# (PROTOCOL.md 11.13 Q10)
FORGED_RESULTS_RE = re.compile(r"<RESULTS")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_MAX_NUMBER_CHARS = 100            # as tools/service.py


# --- detection ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class FoundCall:
    """A tool tag that is a call (not a reference), with its position in the searched text."""

    name: str
    raw: str
    start: int
    end: int
    arguments: Optional[tuple[tuple[str, str], ...]]  # None: broken attribute syntax
    problem: str = ""   # "", "malformed", "id_with_arguments" or "bare" (no arguments, a placeholder)

    @property
    def args(self) -> dict[str, str]:
        return dict(self.arguments or ())


def find_calls(text: str, base: int = 0, mode: str = "v2.1") -> list[FoundCall]:
    """All calls in ``text`` in order; ``base`` is added to the positions. ``mode`` "v2.2" also
    reads values with angle brackets such as <DEP-n> (section 12.2)."""
    v22 = mode == "v2.2"
    tag, well_formed, attribute = ((_TAG_V22, _WELL_FORMED_V22, _ATTRIBUTE_V22) if v22
                                   else (_TAG, _WELL_FORMED, _ATTRIBUTE))
    calls = []
    for match in tag.finditer(text):
        name, body = match.group(1), match.group(2)
        start, end = base + match.start(), base + match.end()
        if well_formed.fullmatch(body):
            pairs = attribute.findall(body)
            arguments = dict(pairs)
            if len(arguments) != len(pairs):
                calls.append(FoundCall(name, match.group(0), start, end, None, "malformed"))
            elif not arguments:  # "<RAG/>": a placeholder (PROTOCOL.md 11.13 Q1)
                calls.append(FoundCall(name, match.group(0), start, end, (), "bare"))
            elif set(arguments) == {"id"}:
                continue  # a reference: never executed
            elif "id" in arguments:
                calls.append(FoundCall(name, match.group(0), start, end, tuple(pairs), "id_with_arguments"))
            else:
                calls.append(FoundCall(name, match.group(0), start, end, tuple(pairs)))
        elif _PLACEHOLDER_VALUE.fullmatch(body):  # "<RAG …/>", "<ADD .../>": a placeholder (11.13 Q1)
            calls.append(FoundCall(name, match.group(0), start, end, (), "bare"))
        elif _ASSIGNMENT.search(body):
            calls.append(FoundCall(name, match.group(0), start, end, None, "malformed"))
    return calls


def ends_in_open_call(text: str, mode: str = "v2.1") -> bool:
    """The text stops inside a call that may still complete (PROTOCOL.md 11.13 Q6); in mode v2.2
    also inside a value with angle brackets, e.g. a reference being written (section 12.2)."""
    pattern = _OPEN_CALL_AT_END_V22 if mode == "v2.2" else _OPEN_CALL_AT_END
    return pattern.search(text) is not None


def dep_value_kind(value: str) -> str:
    """Mode v2.2 (section 12.2): "plain" (no angle brackets), "reference" (<DEP-n>), "old" (<DEP>,
    answered with dep_syntax) or "invalid" (any other form with angle brackets, D13)."""
    if value == DEP:
        return "old"
    if DEP_REFERENCE_RE.fullmatch(value):
        return "reference"
    return "invalid" if "<" in value or ">" in value else "plain"


def is_placeholder(call: FoundCall) -> bool:
    """A required argument is empty or only dots, ellipses and spaces (section 11.3), or the tag
    has no arguments at all (11.13 Q1: "<RAG/>", "<RAG …/>"). It is ignored and traced."""
    if call.problem == "bare":
        return True
    if call.arguments is None:
        return False
    args = call.args
    return any(name in args and _PLACEHOLDER_VALUE.fullmatch(args[name])
               for name in REQUIRED_ARGUMENTS.get(call.name, ()))


def _number_key(value: str) -> str:
    """A number in its normalized form (2 = 2.0 = 02), anything else as written."""
    if len(value) <= _MAX_NUMBER_CHARS and _NUMBER.fullmatch(value):
        return _format_number(Decimal(value))
    return value


def call_key(call: FoundCall, arguments: Optional[dict[str, str]] = None) -> tuple:
    """Identity of a call within a request: name and arguments (after <DEP>), or the raw tag.
    MUL, ADD, SUB and DIV compare their numbers by value, RAG its texts (PROTOCOL.md 11.13 Q18)."""
    if call.arguments is None or call.problem:
        return ("raw", call.raw)
    args = arguments if arguments is not None else call.args
    if call.name in REQUIRED_ARGUMENTS and call.name != "RAG":
        args = {name: _number_key(value) for name, value in args.items()}
    return (call.name, tuple(sorted(args.items())))


# --- elements (sections 3 and 5) ----------------------------------------------------------------


def clean(text: str) -> str:
    """Element text and attribute values carry no angle brackets or double quotes."""
    return str(text).replace("<", "(").replace(">", ")").replace('"', "'")


def error_element(name: str, tool_id: str, code: str, message: str) -> str:
    return f'<{name} id="{tool_id}" error="{clean(code)}">{clean(message) or clean(code)}</{name}>'


def value_element(name: str, tool_id: str, value: str) -> str:
    return f'<{name} id="{tool_id}">{clean(value)}</{name}>'


def rag_element(tool_id: str, answer: object) -> str:
    """{"sections": [...]} or {"error": ..., "message": ...} from the tool service as an element."""
    if not isinstance(answer, dict):
        return error_element("RAG", tool_id, "tool_unavailable", "tool service sent no JSON object")
    if answer.get("error"):
        code = str(answer["error"])
        return error_element("RAG", tool_id, code, str(answer.get("message") or code))
    sections = answer.get("sections")
    if not isinstance(sections, list) or not all(
            isinstance(section, dict) and isinstance(section.get("source"), str)
            and isinstance(section.get("text"), str) for section in sections):
        return error_element("RAG", tool_id, "tool_unavailable", "tool service sent an unexpected answer")
    sections = [section for section in sections if section["text"].strip()][:MAX_RAG_SECTIONS]
    if not sections:
        return error_element("RAG", tool_id, "no_results", "no matching section")
    # Several sections: blank line between texts, sources space-separated in their order
    sources = list(dict.fromkeys(clean(section["source"].strip()) for section in sections))
    text = "\n\n".join(clean(section["text"].strip()) for section in sections)
    return f'<RAG id="{tool_id}" source="{" ".join(sources)}">{text}</RAG>'


def arithmetic_element(name: str, tool_id: str, answer: object) -> tuple[str, Optional[str]]:
    """{"value": ...} or {"error": ...} from /mul or /add as an element, plus the number."""
    if not isinstance(answer, dict):
        return error_element(name, tool_id, "tool_unavailable", "tool service sent no JSON object"), None
    if answer.get("error"):
        code = str(answer["error"])
        return error_element(name, tool_id, code, str(answer.get("message") or code)), None
    value = answer.get("value")
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        return error_element(name, tool_id, "tool_unavailable", "tool service sent an unexpected answer"), None
    return value_element(name, tool_id, value), value


def results_line(elements: list[str]) -> str:
    return "<RESULTS>" + " ".join(elements) + "</RESULTS>"


# --- arithmetic as tools/service.py (for the mock backend) ---------------------------------------


def _format_number(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def compute(name: str, arguments: dict[str, str]) -> dict:
    """MUL or ADD like the tool service: exactly x1 and x2, decimal, same error texts."""
    for argument in ("x1", "x2"):
        if argument not in arguments:
            return {"error": "invalid_arguments", "message": f"missing argument {argument}"}
    extra = sorted(key for key in arguments if key not in ("x1", "x2"))
    if extra:
        return {"error": "invalid_arguments", "message": f"unexpected argument {extra[0]}"}
    numbers = []
    for argument in ("x1", "x2"):
        value = arguments[argument]
        if len(value) > _MAX_NUMBER_CHARS or not _NUMBER.fullmatch(value):
            return {"error": "invalid_arguments", "message": f"{argument} is not a number"}
        numbers.append(Decimal(value))
    with localcontext() as context:
        context.prec = 4 * _MAX_NUMBER_CHARS
        try:
            value = numbers[0] * numbers[1] if name == "MUL" else numbers[0] + numbers[1]
        except InvalidOperation:
            return {"error": "invalid_arguments", "message": "numbers out of range"}
    return {"value": _format_number(value)}


# --- ids, planning, registry ---------------------------------------------------------------------


@dataclass
class Entry:
    """A call answered in this request."""

    tool_id: str
    name: str
    element: str
    number: Optional[str] = None   # result of a successful MUL/ADD
    round: int = 0


@dataclass
class PlannedCall:
    call: FoundCall
    kind: str                       # "execute", "cached" or "error"
    tool_id: str
    arguments: dict[str, str] = field(default_factory=dict)  # after <DEP>
    element: str = ""               # for "cached" and "error"
    key: tuple = ()
    cacheable: bool = True          # False for errors that depend on the round (DEP, limits)


@dataclass
class BlockPlan:
    """The block's calls in text order; a call written twice appears twice (same item)."""

    items: list[PlannedCall]

    def _unique(self, kinds: tuple[str, ...]) -> list[PlannedCall]:
        seen, unique = set(), []
        for item in self.items:
            if item.kind in kinds and item.tool_id not in seen:
                seen.add(item.tool_id)
                unique.append(item)
        return unique

    @property
    def new_calls(self) -> list[PlannedCall]:
        """Calls that get a new id (executed or answered locally), each once."""
        return self._unique(("execute", "error"))

    @property
    def to_execute(self) -> list[PlannedCall]:
        """Calls for the backend, each once, in text order."""
        return self._unique(("execute",))


class CallRegistry:
    """Ids and results of one request (section 11.3): ids per tool in order of appearance,
    identical calls answered from here, every result of the request (restart form, <DEP>)."""

    def __init__(self) -> None:
        self._counters: dict[str, int] = {}
        self._by_key: dict[tuple, Entry] = {}
        self.entries: list[Entry] = []
        self.round = 0

    def _next_id(self, name: str) -> str:
        self._counters[name] = self._counters.get(name, 0) + 1
        return f"{name.lower()}-{self._counters[name]}"

    def known(self, call: FoundCall) -> Optional[Entry]:
        """The entry of an identical call answered earlier (calls with <DEP> never match)."""
        if DEP in (call.args.values() if call.arguments else ()):
            return None
        return self._by_key.get(call_key(call))

    def new_call_count(self, calls: list[FoundCall]) -> int:
        """Distinct calls of a block that are not answered yet (each <DEP> call counts)."""
        distinct, with_dep = set(), 0
        for call in calls:
            if self.known(call) is not None:
                continue
            if call.arguments is not None and DEP in call.args.values():
                with_dep += 1
            else:
                distinct.add(call_key(call))
        return len(distinct) + with_dep

    def plan(self, calls: list[FoundCall], max_new: int = MAX_CALLS_PER_BLOCK,
             limit_reached: bool = False) -> BlockPlan:
        """Ids and kinds for a block's calls in text order; placeholders must be filtered out.

        ``limit_reached``: the round limit is used up, every new call is answered with a
        ``round_limit`` error (section 11.8); identical calls are still answered from here.
        """
        new_count = self.new_call_count(calls)
        items: list[PlannedCall] = []
        planned: dict[tuple, PlannedCall] = {}
        new_seen = 0
        for call in calls:
            arguments = call.args
            dep_problem = ""
            if call.arguments is not None and not call.problem and DEP in arguments.values():
                arguments, dep_problem = self._substitute(call, new_count)
            # A <DEP> error depends on the round: never reused, never merged
            key = ("dep", call.raw, call.start) if dep_problem else call_key(call, arguments)
            if key in planned:                          # same call twice in this block
                items.append(planned[key])
                continue
            entry = None if dep_problem else self._by_key.get(key)
            if entry is not None:
                item = PlannedCall(call, "cached", entry.tool_id, arguments, entry.element, key)
            else:
                new_seen += 1
                tool_id = self._next_id(call.name)
                problem, cacheable = self._local_problem(call, dep_problem, new_seen > max_new,
                                                         limit_reached)
                if problem:
                    item = PlannedCall(call, "error", tool_id, arguments,
                                       error_element(call.name, tool_id, *problem), key, cacheable)
                else:
                    item = PlannedCall(call, "execute", tool_id, arguments, "", key)
            planned[key] = item
            items.append(item)
        return BlockPlan(items)

    def _substitute(self, call: FoundCall, new_count: int) -> tuple[dict[str, str], str]:
        """<DEP> per section 11.7: the whole request so far holds exactly one result (every
        element of <RESULTS> counts, errors too) and it is a number, the call has at most one
        <DEP> and the block exactly one new call. One number in the last round is not enough:
        after one sum per round, <MUL x1="<DEP>" x2="<DEP>"/> means both sums."""
        arguments = call.args
        if call.name == "RAG":
            return arguments, "DEP is not allowed in RAG"
        if not self.entries:
            return arguments, "no previous result for DEP"
        deps = sum(1 for item in arguments.values() if item == DEP)
        if len(self.entries) != 1 or self.entries[0].number is None or deps > 1 or new_count != 1:
            return arguments, "DEP is ambiguous, use the numbers from RESULTS"
        value = self.entries[0].number
        return {key: (value if item == DEP else item) for key, item in arguments.items()}, ""

    @staticmethod
    def _local_problem(call: FoundCall, dep_problem: str, too_many: bool,
                       limit_reached: bool) -> tuple[Optional[tuple[str, str]], bool]:
        """(code, message) of an error answered without the backend, and whether it may be
        reused for an identical call later (only errors that do not depend on the round)."""
        if limit_reached:
            return ("round_limit", "no more tool rounds; answer with the results you have"), False
        if too_many:
            return ("too_many_calls", f"more than {MAX_CALLS_PER_BLOCK} new calls in one block"), False
        if call.problem == "malformed":
            return ("invalid_tag", f"malformed attributes in the {call.name} tag"), True
        if call.problem == "id_with_arguments":
            return ("invalid_tag", "id together with arguments"), True
        if call.name in RESERVED_TOOLS:
            return ("unknown_tool", f"{call.name} is reserved and not available"), True
        if dep_problem:
            return ("invalid_arguments", dep_problem), False
        return None, True

    def commit(self, plan: BlockPlan, outcomes: dict[str, tuple[str, Optional[str]]]) -> list[str]:
        """Store a finished round; ``outcomes`` maps the executed ids to (element, number).

        Returns the round's elements in text order, each id once (section 11.5).
        """
        self.round += 1
        elements, listed = [], set()
        for item in plan.items:
            if item.tool_id in listed:
                continue
            listed.add(item.tool_id)
            if item.kind == "cached":
                entry = self._by_key[item.key]
            else:
                element, number = outcomes.get(item.tool_id, (item.element, None))
                if not element:  # an executed call without outcome: never leave a gap
                    element = error_element(item.call.name, item.tool_id, "tool_unavailable",
                                            "no answer from the tool service")
                entry = Entry(item.tool_id, item.call.name, element, number, self.round)
                self.entries.append(entry)
                # Only results are reused; an error element never is: repeating the call is a new
                # call with a new id (PROTOCOL.md 11.13 Q3)
                if item.cacheable and ' error="' not in element:
                    self._by_key[item.key] = entry
            elements.append(entry.element)
        return elements

    def all_results_line(self) -> str:
        """Every result of the request in the order of its id (restart form, section 11.5)."""
        return results_line([entry.element for entry in self.entries])
