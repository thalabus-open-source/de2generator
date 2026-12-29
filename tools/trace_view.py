r"""Reads a trace file of de²generator (``--trace`` or ``DE2_TRACE=1``) as a timeline.

Each trace file lies under ``logs/trace/<YYYY-MM-DD>/<HHMMSS>_<request_id>.jsonl``; each line
is an event with ``ms`` since the start of the request (format: src/utils/trace.py). The
timeline shows per event ms, attempt, event and the essentials:

    upstream_request   reason and roles of the messages sent
    upstream_end       usage, duration and tokens/s (a replay from the gateway cache is noticeably fast)
    checkpoint         label and the first 120 characters of text
    otherwise          reason / where / verdict / label / outcome / fallback, where present

The raw SSE lines (``upstream_sse``) are hidden; ``--sse N`` shows them for attempt N.
The script only reads, it sends nothing and changes nothing. The trace contains no keys and
``<GATEWAY>`` instead of the gateway address; besides, only shortened texts are printed.

Call in the repo root:
    .venv\Scripts\python.exe tools\trace_view.py --latest
    .venv\Scripts\python.exe tools\trace_view.py logs\trace\<date>\<file>.jsonl
    .venv\Scripts\python.exe tools\trace_view.py --latest --sse 2          raw SSE of attempt 2
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = ROOT / "logs" / "trace"
TEXT_CHARS = 120      # text of a checkpoint in the timeline
SHORT_CHARS = 80      # Aufrufe, Ergebnisse, Argumente
CORE_FIELDS = ("reason", "where", "verdict", "label", "outcome", "fallback")
EXIT_OK, EXIT_NO_TRACE = 0, 2


# --- Einlesen ---------------------------------------------------------------------------------


def latest_trace(trace_dir: Path = TRACE_DIR) -> Path | None:
    """The newest trace file: date folder and file name start with the date and the time."""
    files = sorted(trace_dir.glob("*/*.jsonl"), key=lambda p: (p.parent.name, p.name))
    return files[-1] if files else None


def load_events(path: Path) -> tuple[list[dict], int]:
    """All events of the file and the number of unreadable lines (e.g. written only partly)."""
    events, broken = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            broken += 1
            continue
        if isinstance(event, dict):
            events.append(event)
        else:
            broken += 1
    return events, broken


# --- Darstellung ------------------------------------------------------------------------------


def short(text, limit: int = SHORT_CHARS) -> str:
    """On one line and shortened; line breaks as ⏎."""
    flat = str(text if text is not None else "").replace("\r\n", "\n").replace("\n", "⏎")
    return flat if len(flat) <= limit else flat[:limit] + " …"


def attempt_label(event: dict) -> str:
    """Attempt as in the UI (1-based), for a full restart with its number."""
    if "attempt" not in event:
        return "–"
    label = str(int(event["attempt"]) + 1)
    restart = int(event.get("restart") or 0)
    return f"{label} (N{restart})" if restart else label


def roles(messages) -> str:
    return ",".join(str(m.get("role", "?")) for m in messages or [] if isinstance(m, dict)) or "–"


def usage_text(usage: dict | None) -> str:
    if not isinstance(usage, dict):
        return "usage –"
    parts = [f"prompt={usage.get('prompt_tokens', '–')}", f"completion={usage.get('completion_tokens', '–')}"]
    details = usage.get("completion_tokens_details") or {}
    reasoning = usage.get("reasoning_tokens", details.get("reasoning_tokens") if isinstance(details, dict) else None)
    if reasoning is not None:
        parts.append(f"reasoning={reasoning}")
    return "usage " + " ".join(parts)


def tokens_per_second(usage: dict | None, duration_ms) -> int | None:
    completion = (usage or {}).get("completion_tokens") if isinstance(usage, dict) else None
    if not completion or not duration_ms:
        return None
    return round(completion / (duration_ms / 1000))


def core_fields(event: dict, skip: tuple[str, ...] = ()) -> list[str]:
    return [f"{key}={short(event[key])}" for key in CORE_FIELDS
            if key not in skip and event.get(key) not in (None, "")]


def details(event: dict) -> str:
    """The essentials of an event in one line."""
    kind = event.get("event")
    if kind == "client_request":
        body = event.get("body") or {}
        return f"model={body.get('model', '–')}, messages={roles(body.get('messages'))}"
    if kind == "upstream_request":
        payload = event.get("payload") or {}
        parts = [f"reason={event.get('reason', '–')}", f"messages={roles(payload.get('messages'))}"]
        for key in ("continue_final_message", "add_generation_prompt"):
            if key in payload:
                parts.append(f"{key}={payload[key]}")
        if event.get("retry"):
            parts.append(f"retry={short(event['retry'])}")
        if event.get("client_ms") is not None:
            parts.append(f"Client-Aufbau {event['client_ms']} ms")
        return ", ".join(parts)
    if kind == "upstream_end":
        duration = event.get("duration_ms")
        rate = tokens_per_second(event.get("usage"), duration)
        parts = [usage_text(event.get("usage")),
                 f"Dauer {duration / 1000:.2f} s" if isinstance(duration, (int, float)) else "Dauer –",
                 f"{rate} Tok/s" if rate is not None else "Tok/s –",
                 f"reasoning {len(event.get('reasoning') or '')} Z.",
                 f"content {len(event.get('content') or '')} Z.",
                 *([f"Deltas reasoning {event['deltas'].get('reasoning')}, "
                    f"content {event['deltas'].get('content')}"] if event.get("deltas") else []),
                 f"end={event.get('end', '–')}", f"finish={event.get('finish_reason') or '–'}"]
        if event.get("status") not in (None, 200):
            parts.append(f"HTTP {event['status']}")
        if event.get("error"):
            parts.append(f"error={short(event['error'])}")
        return ", ".join(parts)
    if kind == "checkpoint":
        return (f"{event.get('channel', '–')} label={short(event.get('label'))} "
                f"[{event.get('start', '–')}:{event.get('end', '–')}] | {short(event.get('text'), TEXT_CHARS)}")
    if kind == "decision":
        return ", ".join([f"verdict={event.get('verdict', '–')}"] + core_fields(event, skip=("verdict",)))
    if kind == "instantrag":
        return ", ".join(core_fields(event) + [f"call={short(event.get('call'))}"])
    if kind == "instantrag_placeholder":
        return f"Platzhalter ignoriert, where={event.get('where', '–')}, call={short(event.get('call'))}"
    if kind == "instantrag_settings":
        keys = ("resume", "content_call", "block_window", "parallel", "dep", "prefill", "cut",
                "continue_final", "max_rounds", "backend", "overrides")
        return ", ".join(f"{key}={event[key]}" for key in keys if key in event)
    if kind == "instantrag_forged":
        action = "Schnitt" if event.get("cut") else "kein Block, kein Schnitt"
        return (f"Ergebnisse vom Modell gefälscht, Runde {event.get('round', '–')}, "
                f"{event.get('channel', '–')}, Zeichen {event.get('at', '–')}: {action} | "
                f"{short(event.get('text'))}")
    if kind == "instantrag_dependencies":
        parts = []
        for call in event.get("calls") or []:
            values = call.get("values") or {}
            references = ", ".join(f"{ref} = {values[ref]}" if ref in values else ref
                                   for ref in call.get("references") or [])
            parts.append(f"id {call.get('dep', '–')} ({call.get('id', '–')}) ← {references}: "
                         f"{call.get('status', '–')}")
        return f"Runde {event.get('round', '–')}, Abhängigkeiten: " + "; ".join(parts)
    if kind == "instantrag_block":
        calls = event.get("calls") or []
        mode = "gleichzeitig" if event.get("parallel") else "seriell"
        return (f"Runde {event.get('round', '–')}, {event.get('channel', '–')}, Ende={event.get('reason', '–')}, "
                f"{len(calls)} Aufruf(e), Fenster-Wartezeit {event.get('window_wait_ms', '–')} ms "
                f"(erster Aufruf {event.get('first_call_ms', '–')} ms, Schnitt {event.get('cut_ms', '–')} ms), "
                f"Schnitt bis Tool-Start {event.get('pre_tool_ms', '–')} ms, "
                f"Tools {mode}: Wandzeit {event.get('wall_ms', '–')} ms vs. Summe {event.get('sum_ms', '–')} ms")
    if kind == "tool_batch":
        mode = "gleichzeitig" if event.get("parallel") else "seriell"
        return (f"Runde {event.get('round', '–')}: {event.get('calls', '–')} Ergebnis(se), "
                f"{event.get('executed', '–')} ausgeführt, {event.get('cached', '–')} Cache-Treffer, "
                f"{event.get('local_errors', '–')} lokale Fehler; {mode}, Wandzeit {event.get('wall_ms', '–')} ms "
                f"vs. Summe {event.get('sum_ms', '–')} ms, Client-Aufbau {event.get('client_ms', '–')} ms "
                f"| {short(event.get('results'), TEXT_CHARS)}")
    if kind == "instantrag_resume":
        extra = [f"{key}={event[key]}" for key in ("mode", "round", "channel", "prefill", "content_call",
                                                    "cut", "continue_final", "prefix_chars")
                 if event.get(key) not in (None, "")]
        return ", ".join(extra + core_fields(event))
    if kind == "tool_request":
        arguments = json.dumps(event.get("arguments"), ensure_ascii=False)
        tool = f"{event['id']} " if event.get("id") else ""
        return f"{tool}backend={event.get('backend', '–')}, arguments={short(arguments)}"
    if kind == "tool_response":
        tool = [str(event["id"])] if event.get("id") else []
        parts = tool + [f"backend={event.get('backend', '–')}", f"status={event.get('status', '–')}"]
        if event.get("duration_ms") is not None:
            parts.append(f"{event['duration_ms']} ms")
        if event.get("timing"):
            timing = event["timing"]
            parts.append(f"POST {timing.get('post_ms', '–')} ms, pending {timing.get('pending_ms', '–')} ms, "
                         f"job {timing.get('job_ms', '–')} ms ({timing.get('polls', 0)} polls), "
                         f"contents {timing.get('contents_ms', '–')} ms")
        if event.get("cached"):
            parts.append("Cache-Treffer")
        parts.append(f"results={short(event.get('results'))}")
        return ", ".join(parts)
    if kind == "client_response":
        body = event.get("body") or {}
        message = ((body.get("choices") or [{}])[0] or {}).get("message") or {}
        stats = body.get("de2generator") or {}
        parts = [f"status={event.get('status', '–')}"]
        for key in ("recovery_attempts", "instantrag_rounds"):
            if key in stats:
                parts.append(f"{key}={stats[key]}")
        if event.get("note"):
            parts.append(f"note={short(event['note'])}")
        parts.append(f"content={short(message.get('content'), TEXT_CHARS)}")
        return ", ".join(parts)
    return ", ".join(core_fields(event)) or "–"


def timeline(events: list[dict]) -> list[str]:
    """Header line and one line per event (without upstream_sse)."""
    lines = [f"{'ms':>9}  {'Versuch':<8} {'Ereignis':<18} Details"]
    for event in events:
        if event.get("event") == "upstream_sse":
            continue
        ms = event.get("ms")
        ms_text = f"{ms:>9.1f}" if isinstance(ms, (int, float)) else f"{'–':>9}"
        lines.append(f"{ms_text}  {attempt_label(event):<8} {str(event.get('event')):<18} {details(event)}")
    return lines


def sse_lines(events: list[dict], attempt: int, restart: int = 0) -> list[str]:
    """Raw SSE lines of attempt ``attempt`` (1-based as in the timeline)."""
    lines = []
    for event in events:
        if (event.get("event") == "upstream_sse" and event.get("attempt") == attempt - 1
                and int(event.get("restart") or 0) == restart):
            ms = event.get("ms")
            ms_text = f"{ms:>9.1f}" if isinstance(ms, (int, float)) else f"{'–':>9}"
            lines.append(f"{ms_text}  {event.get('line', '')}")
    return lines


# --- Ablauf -----------------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Trace-Datei von de²generator als Zeitleiste lesen")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("file", nargs="?", help="Trace-Datei (.jsonl)")
    source.add_argument("--latest", action="store_true", help="neueste Datei unter logs/trace/")
    parser.add_argument("--sse", type=int, metavar="N", help="rohe SSE-Zeilen von Versuch N statt der Zeitleiste")
    parser.add_argument("--restart", type=int, default=0, help="Neustart, zu dem Versuch N gehört (Standard 0)")
    parser.add_argument("--dir", default=str(TRACE_DIR), help="Ordner für --latest (Standard: logs/trace)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    if hasattr(out, "reconfigure"):
        out.reconfigure(errors="replace")  # Windows console: never fail on special characters
    args = parse_args(argv)
    path = latest_trace(Path(args.dir)) if args.latest else Path(args.file)
    if path is None or not path.is_file():
        where = args.dir if args.latest else args.file
        print(f"Keine Trace-Datei gefunden: {where}", file=sys.stderr)
        return EXIT_NO_TRACE
    events, broken = load_events(path)
    sse_count = sum(1 for event in events if event.get("event") == "upstream_sse")
    print(f"Datei: {path}", file=out)
    note = f", {broken} unlesbare Zeile(n)" if broken else ""
    if args.sse is not None:
        lines = sse_lines(events, args.sse, args.restart)
        print(f"Rohe SSE-Zeilen von Versuch {args.sse} (Neustart {args.restart}): {len(lines)}{note}", file=out)
        for line in lines:
            print(line, file=out)
        return EXIT_OK
    print(f"{len(events)} Ereignisse, davon {sse_count} SSE-Zeilen ausgeblendet{note}", file=out)
    for line in timeline(events):
        print(line, file=out)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
