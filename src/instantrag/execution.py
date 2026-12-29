"""Runs a planned block of tool calls (instantrag.calls) and measures it (PROTOCOL.md 11.4, 11.11).

``http`` sends MUL/ADD/RAG to the tool service (``POST /mul``, ``/add``, ``/rag``), all calls of
the block at once over one client (``parallel=True``) or one after the other. ``mock`` computes
MUL/ADD locally like the tool service and answers RAG for the Bob the Cat series from its story
file. Identical calls are cache hits: not run, duration 0, not counted in the sum of durations.

Trace (--trace): ``tool_request`` when a call starts and ``tool_response`` when it ends (their
``ms`` are start and end since the request began), and one ``tool_batch`` per block with wall
time and the sum of the single durations, the basis of the efficiency measurements. The wall time
runs from the first call's start to the last call's end; building the HTTP client before it is
``client_ms``, reported apart. The ``tool_response`` of a search names the sections passed on
(``passed_sections``), the ``tool_request`` to Thalabus whether it re-ranks (``rerank``), the
``tool_response`` from Thalabus where the query's time went (``timing``).

Mode v2.2 (PROTOCOL.md section 12) runs a block as a dependency graph: calls without an open
input start at once, a call that refers to calls of the block starts as soon as their values are
in, with the values set in by the proxy; a failed input makes it a dep_value_error that names
the first failure of the chain. Trace: ``instantrag_dependencies`` per block with references.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

from instantrag import thalabus_query_client
from instantrag.thalabus_query_client import ThalabusCaller
from instantrag.calls import (
    ARITHMETIC_TOOLS, BlockPlan, CallRegistry, DepOutcome, DepPlan, PlannedCall, arithmetic_element,
    call_key, compute, dep_failure, error_element, is_thalabus_call, rag_element, results_line,
)
from instantrag.instantrag import (
    HTTP_TIMEOUT, MOCK_SOURCE, instantrag_url, mock_passage, rag_dedup, rag_sections,
)
from utils import trace
from utils.tls import shared_ssl_context

ENDPOINTS = {"MUL": "/mul", "ADD": "/add", "RAG": "/rag"}


@dataclass
class CallTiming:
    tool_id: str
    name: str
    duration_ms: float
    cached: bool = False
    local: bool = False   # answered without the backend (error element)
    started_at: Optional[float] = None   # time.time() of start and end, executed calls only
    ended_at: Optional[float] = None
    thalabus_ms: Optional[float] = None   # duration of a query sent to Thalabus


@dataclass
class BlockOutcome:
    """One finished round: its <RESULTS> line and the measurements."""

    round: int
    elements: list[str]
    timings: list[CallTiming] = field(default_factory=list)
    wall_ms: float = 0.0          # first start to last end of the executed calls
    sum_ms: float = 0.0
    parallel: bool = True
    client_ms: Optional[float] = None    # building the HTTP client (http backend only)
    first_start: Optional[float] = None  # time.time() of the first call's start
    dependencies: list = field(default_factory=list)  # mode v2.2: references and their values

    @property
    def line(self) -> str:
        return results_line(self.elements)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


async def _run_http(client: httpx.AsyncClient, item: PlannedCall, request_id: Optional[str],
                    base_url: str) -> tuple[str, Optional[str], CallTiming]:
    """One call against the tool service: (element, number, timing)."""
    path = ENDPOINTS[item.call.name]
    trace.event(request_id, "tool_request", backend="http", id=item.tool_id, name=item.call.name,
                url=f"{base_url}{path}", arguments=item.arguments)
    started_at = time.time()
    started = time.monotonic()
    status: Optional[int] = None
    answer: object = None
    passed: list[dict] = []
    try:
        response = await client.post(path, json=item.arguments)
        status = response.status_code
        if status != 200:
            element = error_element(item.call.name, item.tool_id, "tool_unavailable",
                                    f"tool service answered HTTP {status}")
            number = None
        else:
            try:
                answer = response.json()
            except ValueError:
                answer = None
            element, number, passed = _element(item, answer)
    except httpx.HTTPError as exc:
        element, number = error_element(item.call.name, item.tool_id, "tool_unavailable",
                                         f"tool service not reachable ({type(exc).__name__})"), None
    duration = _ms(time.monotonic() - started)
    selection = {"passed_sections": passed} if item.call.name == "RAG" else {}
    trace.event(request_id, "tool_response", backend="http", id=item.tool_id, name=item.call.name,
                status=status, answer=answer, results=element, **selection, duration_ms=duration, cached=False)
    return element, number, CallTiming(item.tool_id, item.call.name, duration,
                                       started_at=started_at, ended_at=time.time())


async def _run_mock(item: PlannedCall, request_id: Optional[str]) -> tuple[str, Optional[str], CallTiming]:
    """One call answered locally: MUL/ADD like the tool service, RAG from the Bob story file."""
    trace.event(request_id, "tool_request", backend="mock", id=item.tool_id, name=item.call.name,
                arguments=item.arguments)
    started_at = time.time()
    started = time.monotonic()
    if item.call.name in ARITHMETIC_TOOLS:
        element, number = arithmetic_element(item.call.name, item.tool_id,
                                             compute(item.call.name, item.arguments))
    else:
        passage = mock_passage(item.call.raw)
        number = None
        element = (f'<RAG id="{item.tool_id}" source="{MOCK_SOURCE}">{passage}</RAG>' if passage
                   else error_element("RAG", item.tool_id, "no_results", "no matching section"))
    await asyncio.sleep(0)  # a real await, like the http backend
    duration = _ms(time.monotonic() - started)
    trace.event(request_id, "tool_response", backend="mock", id=item.tool_id, name=item.call.name,
                results=element, duration_ms=duration, cached=False)
    return element, number, CallTiming(item.tool_id, item.call.name, duration,
                                       started_at=started_at, ended_at=time.time())


async def _run_thalabus(item: PlannedCall, request_id: Optional[str],
                        caller: Optional[ThalabusCaller]) -> tuple[str, Optional[str], CallTiming]:
    """One RAG call with only id and query, answered by the Thalabus query API. The dataset is
    named like the call's id; the token and the address are not traced."""
    query = item.arguments.get("query", "")
    dataset = item.call.rag_id
    settings, problem = thalabus_query_client.resolve_settings(caller)   # once: the trace names what is sent
    trace.event(request_id, "tool_request", backend="thalabus", id=item.tool_id, name="RAG",
                arguments={"query": query, "dataset": dataset}, rerank=settings.rerank if settings else None)
    started_at = time.time()
    started = time.monotonic()
    timing: dict = {}
    answer = (await thalabus_query_client.query(query, dataset, settings, timing=timing) if settings
              else thalabus_query_client.unavailable(problem))
    element, _, passed = _element(item, answer)
    duration = _ms(time.monotonic() - started)
    trace.event(request_id, "tool_response", backend="thalabus", id=item.tool_id, name="RAG",
                answer=answer, results=element, passed_sections=passed, duration_ms=duration, cached=False,
                timing=timing)
    return element, None, CallTiming(item.tool_id, "RAG", duration,
                                     started_at=started_at, ended_at=time.time(),
                                     thalabus_ms=duration if settings else None)


async def _run_local(item: PlannedCall, request_id: Optional[str],
                     caller: Optional[ThalabusCaller]) -> tuple[str, Optional[str], CallTiming]:
    """The calls of the mock backend: Thalabus calls still go to Thalabus."""
    if is_thalabus_call(item.call):
        return await _run_thalabus(item, request_id, caller)
    return await _run_mock(item, request_id)


def _element(item: PlannedCall, answer: object) -> tuple[str, Optional[str], list[dict]]:
    """(element, number of MUL/ADD, sections passed on of RAG) for an answer of the backend."""
    if item.call.name in ARITHMETIC_TOOLS:
        return (*arithmetic_element(item.call.name, item.tool_id, answer), [])
    element, passed = rag_element(item.tool_id, answer, rag_sections(), rag_dedup())
    return element, None, passed


async def run_block(plan, registry: CallRegistry, *, backend: str = "http",
                    parallel: bool = True, request_id: Optional[str] = None,
                    timeout: httpx.Timeout = HTTP_TIMEOUT,
                    caller: Optional[ThalabusCaller] = None) -> BlockOutcome:
    """Execute the block's new calls, commit the round to ``registry`` and measure it."""
    if isinstance(plan, DepPlan):
        return await _run_dep_block(plan, registry, backend=backend, parallel=parallel,
                                    request_id=request_id, timeout=timeout, caller=caller)
    timings: list[CallTiming] = []
    listed: set[str] = set()
    for item in plan.items:
        if item.kind == "execute" or item.tool_id in listed:
            continue
        listed.add(item.tool_id)
        cached = item.kind == "cached"
        timings.append(CallTiming(item.tool_id, item.call.name, 0.0, cached=cached, local=not cached))
        trace.event(request_id, "tool_response", backend="cache" if cached else "local",
                    id=item.tool_id, name=item.call.name, results=item.element, duration_ms=0.0,
                    cached=cached)

    to_run = plan.to_execute
    outcomes: dict[str, tuple[str, Optional[str]]] = {}
    client_ms: Optional[float] = None
    if to_run:
        if backend == "mock" or all(is_thalabus_call(item.call) for item in to_run):
            runs = [lambda item=item: _run_local(item, request_id, caller) for item in to_run]
            results = await _gather(runs, parallel)
        else:
            base_url = instantrag_url()
            building = time.monotonic()
            client = httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False,
                                       verify=shared_ssl_context())
            client_ms = _ms(time.monotonic() - building)
            async with client:
                runs = [(lambda item=item: _run_thalabus(item, request_id, caller)) if is_thalabus_call(item.call)
                        else (lambda item=item: _run_http(client, item, request_id, base_url))
                        for item in to_run]
                results = await _gather(runs, parallel)
        for item, (element, number, timing) in zip(to_run, results):
            outcomes[item.tool_id] = (element, number)
            timings.append(timing)

    elements = registry.commit(plan, outcomes)
    executed = [timing for timing in timings if not timing.cached and not timing.local]
    starts = [timing.started_at for timing in executed if timing.started_at is not None]
    ends = [timing.ended_at for timing in executed if timing.ended_at is not None]
    outcome = BlockOutcome(round=registry.round, elements=elements, timings=timings,
                           wall_ms=_ms(max(ends) - min(starts)) if starts and ends else 0.0,
                           sum_ms=round(sum(timing.duration_ms for timing in executed), 1),
                           parallel=parallel, client_ms=client_ms,
                           first_start=min(starts) if starts else None)
    trace.event(request_id, "tool_batch", round=outcome.round, calls=len(elements),
                executed=len(executed), cached=sum(1 for t in timings if t.cached),
                local_errors=sum(1 for t in timings if t.local), parallel=parallel,
                wall_ms=outcome.wall_ms, sum_ms=outcome.sum_ms, client_ms=client_ms,
                results=outcome.line)
    return outcome


def _code(element: str) -> str:
    """The error code of an element, or "resolved" for a result."""
    start = element.find(' error="')
    return element[start + 8:element.index('"', start + 8)] if start >= 0 else "resolved"


async def _run_dep_block(plan: DepPlan, registry: CallRegistry, *, backend: str, parallel: bool,
                         request_id: Optional[str], timeout: httpx.Timeout,
                         caller: Optional[ThalabusCaller]) -> BlockOutcome:
    """Mode v2.2: the block as a dependency graph (PROTOCOL.md 12.4, 12.6).

    Every call has a future with its DepOutcome. Calls known when planning (error, cached,
    execute) settle at once; a dup waits for its source; a pending call waits for the calls it
    refers to, then sets in their values. Its identity is decided after those of earlier pending
    calls of the same tool, so ids do not depend on the tools' timing (12.9 item 3).
    """
    items = plan.items
    loop = asyncio.get_running_loop()
    done = [loop.create_future() for _ in items]
    decided = [loop.create_future() for _ in items]
    started = [False] * len(items)
    owners = dict(plan.owners)           # identity -> index of the call that runs it
    timings: list[CallTiming] = []
    client: Optional[httpx.AsyncClient] = None
    client_ms: Optional[float] = None
    base_url = instantrag_url()
    if backend != "mock" and any(item.kind in ("execute", "pending") and not is_thalabus_call(item.call)
                                 for item in items):
        building = time.monotonic()
        client = httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False,
                                   verify=shared_ssl_context())
        client_ms = _ms(time.monotonic() - building)

    async def call_backend(item, arguments: dict) -> tuple[str, Optional[str], CallTiming]:
        planned = PlannedCall(item.call, "execute", item.tool_id, arguments)
        if is_thalabus_call(item.call):
            return await _run_thalabus(planned, request_id, caller)
        if backend == "mock":
            return await _run_mock(planned, request_id)
        return await _run_http(client, planned, request_id, base_url)

    def answered_here(item, outcome: DepOutcome, cached: bool) -> DepOutcome:
        timings.append(CallTiming(outcome.tool_id, item.call.name, 0.0, cached=cached, local=not cached))
        trace.event(request_id, "tool_response", backend="cache" if cached else "local",
                    id=outcome.tool_id, name=item.call.name, results=outcome.element, duration_ms=0.0,
                    cached=cached)
        return outcome

    async def executed(item, arguments: dict, key: tuple, values: dict) -> DepOutcome:
        element, number, timing = await call_backend(item, arguments)
        timings.append(timing)
        code = _code(element)
        failed = [] if code == "resolved" else [(item.ident, code)]
        return DepOutcome(item.tool_id, element, number, code == "resolved", failed, True, key, values, code)

    async def ensure(index: int) -> DepOutcome:
        if not started[index]:           # serial: an identical call later in the text runs now
            started[index] = True
            await settle(index)
        return await done[index]

    async def settle(index: int) -> None:
        item = items[index]
        values = dict(item.values)
        if item.kind == "error":
            outcome = answered_here(item, DepOutcome(item.tool_id, item.element, None, False, item.roots,
                                                     values=values, status=_code(item.element)), cached=False)
        elif item.kind == "cached":
            outcome = answered_here(item, DepOutcome(item.tool_id, item.element, item.value, True, [], False,
                                                     item.key, values), cached=True)
        elif item.kind == "dup":
            source = await ensure(item.source)
            outcome = answered_here(item, DepOutcome(source.tool_id, source.element, source.value, source.ok,
                                                     source.roots, False, source.key, values, source.status),
                                    cached=True)
        elif item.kind == "execute":
            if not decided[index].done():
                decided[index].set_result(True)
            outcome = await executed(item, item.arguments, item.key, values)
        else:
            outcome = await settle_pending(index, item, values)
        if not decided[index].done():
            decided[index].set_result(True)
        done[index].set_result(outcome)

    async def settle_pending(index: int, item, values: dict) -> DepOutcome:
        inputs = {ident: await ensure(position) for ident, position in item.waits_on.items()}
        values.update({ident: outcome.value for ident, outcome in inputs.items() if outcome.ok})
        failed = sorted({root for outcome in inputs.values() if not outcome.ok for root in outcome.roots})
        if failed:
            element = error_element(item.call.name, item.tool_id, "dep_value_error", dep_failure(failed))
            return answered_here(item, DepOutcome(item.tool_id, element, None, False, failed, values=values,
                                                  status="dep_value_error"), cached=False)
        arguments = CallRegistry._dep_substituted(item.arguments, values)
        key = call_key(item.call, arguments)
        for earlier in range(index):     # earlier pending calls of the same tool decide first
            if items[earlier].kind == "pending" and items[earlier].call.name == item.call.name:
                await decided[earlier]
        owner = owners.get(key)
        if owner is not None and owner != index:
            decided[index].set_result(True)
            source = await ensure(owner)
            return answered_here(item, DepOutcome(source.tool_id, source.element, source.value, source.ok,
                                                  source.roots, False, key, values, source.status), cached=True)
        entry = registry.result_for(key)
        if entry is not None:            # identical to an earlier result (12.4, D2)
            decided[index].set_result(True)
            return answered_here(item, DepOutcome(entry.tool_id, entry.element, entry.number, True, [], False,
                                                  key, values), cached=True)
        owners[key] = index
        decided[index].set_result(True)
        return await executed(item, arguments, key, values)

    try:
        if parallel:
            for index in range(len(items)):
                started[index] = True
            await asyncio.gather(*(settle(index) for index in range(len(items))))
        else:
            for index in range(len(items)):
                await ensure(index)
    finally:
        if client is not None:
            await client.aclose()

    outcomes = [future.result() for future in done]
    elements = registry.commit_v22(plan, outcomes)
    dependencies = [{"id": outcome.tool_id, "dep": item.ident,
                     "references": [f"DEP:{ident}" for ident in item.references],
                     "values": {f"DEP:{ident}": value for ident, value in sorted(outcome.values.items())
                                if value is not None},
                     "status": outcome.status}
                    for item, outcome in zip(items, outcomes) if item.references]
    executed_timings = [timing for timing in timings if not timing.cached and not timing.local]
    starts = [timing.started_at for timing in executed_timings if timing.started_at is not None]
    ends = [timing.ended_at for timing in executed_timings if timing.ended_at is not None]
    outcome = BlockOutcome(round=registry.round, elements=elements, timings=timings,
                           wall_ms=_ms(max(ends) - min(starts)) if starts and ends else 0.0,
                           sum_ms=round(sum(timing.duration_ms for timing in executed_timings), 1),
                           parallel=parallel, client_ms=client_ms,
                           first_start=min(starts) if starts else None, dependencies=dependencies)
    if dependencies:
        trace.event(request_id, "instantrag_dependencies", round=outcome.round, calls=dependencies)
    trace.event(request_id, "tool_batch", round=outcome.round, calls=len(elements),
                executed=len(executed_timings), cached=sum(1 for t in timings if t.cached),
                local_errors=sum(1 for t in timings if t.local), parallel=parallel,
                wall_ms=outcome.wall_ms, sum_ms=outcome.sum_ms, client_ms=client_ms,
                results=outcome.line)
    return outcome


async def _gather(runs: list, parallel: bool) -> list:
    """All at once or one after the other, in the order of the block."""
    if parallel:
        return list(await asyncio.gather(*(run() for run in runs)))
    return [await run() for run in runs]


__all__ = ["BlockOutcome", "CallTiming", "ENDPOINTS", "run_block"]
