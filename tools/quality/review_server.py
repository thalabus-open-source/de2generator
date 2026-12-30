"""Review coordination server (Flask) for quality review checklists.

A review session is 1:1 with a checklist .md instance document. The server
tracks instances, exposes REST APIs for review agents (called via the CLI),
and renders each tracked document as HTML in a tabbed GUI.

Lifecycle: the CLI starts this server in the background when it is not yet
reachable; the server auto-terminates 2 hours after the last REST API call.
The tracked checklists are remembered in tmp/ and tracked again at the next start.

Location rules (QUALITY_CONCEPT.md §6.5): content is located by
SERVER-ANCHOR marker names, never by chapter or section numbers.

Usage:
    python review_server.py [--port 8765] [--idle-timeout 7200]
"""

import argparse
import copy
import fnmatch
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from html import escape, unescape
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from flask import Flask, jsonify, render_template_string, request, send_from_directory

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parents[1]
SUMMARY_START_RE = re.compile(r"<!--\s*SERVER-ANCHOR:summary-start.*?-->", re.DOTALL)
SUMMARY_END_RE = re.compile(r"<!--\s*SERVER-ANCHOR:summary-end.*?-->", re.DOTALL)
DETAILS_START_RE = re.compile(r"<!--\s*SERVER-ANCHOR:details-start.*?-->", re.DOTALL)
DETAILS_END_RE = re.compile(r"<!--\s*SERVER-ANCHOR:details-end.*?-->", re.DOTALL)
ITEM_DOCS_START_RE = re.compile(r"<!--\s*SERVER-ANCHOR:item-docs-start.*?-->", re.DOTALL)
ITEM_DOCS_END_RE = re.compile(r"<!--\s*SERVER-ANCHOR:item-docs-end.*?-->", re.DOTALL)
ITEM_DOCS_MARKER_START: str = (
    "<!-- SERVER-ANCHOR:item-docs-start kind=list schema=1 — server-managed:\n"
    "     the review documents of each item: read them to understand the item,\n"
    "     update them when the resolution changes them. Locate by marker name. -->")
ITEM_DOCS_MARKER_END: str = "<!-- SERVER-ANCHOR:item-docs-end -->"
_DOC_LINE_RE: "re.Pattern" = re.compile(r"^- \*\*Item (\d+)\*\*: (.*)$", re.MULTILINE)
_CODE_SPAN_RE: "re.Pattern" = re.compile(r"`([^`]+)`")
_SUMMARY_HEADER = "| # | Item | Change | Status | Agent | Findings | Open Issues |"
_SUMMARY_SEP = "|---|---|---|---|---|---|---|"
SUMMARY_HEADER = _SUMMARY_HEADER + "\n" + _SUMMARY_SEP

# Review-core dimensions manifest (QUALITY_CONCEPT.md §3): stable codes,
# the section number and the title shown in the Status column inner table.
_DIMENSIONS_RAW: List[Tuple[str, str, str]] = [
    ("corr", "3.1", "Correctness & Logic"),
    ("sec", "3.2", "Security & Data Safety"),
    ("acl", "3.3", "ACL & Permissions"),
    ("arch", "3.4", "Architectural Conventions"),
    ("perf", "3.5", "Performance"),
    ("test", "3.6", "Tests & Maintainability"),
]
DIMENSIONS: List[Tuple[str, str]] = [
    (code, f"{number} {title}") for code, number, title in _DIMENSIONS_RAW
]
_SEC_TO_CODE: Dict[str, str] = {number: code for code, number, _ in _DIMENSIONS_RAW}
_DIM_RESULTS: List[str] = ["pending", "analysed", "finding"]


def _dims_status_cell(states: Dict[str, str], status: str) -> str:
    """Render the Status column as the per-dimension record. While the item
    is pending and no dimension is checked it is just 'pending'; otherwise every
    dimension is listed explicitly, one per line (GUI) or per <br> (markdown):
    '3.1 Correctness & Logic: analysed', '3.2 Security & Data Safety: pending', …

    The markdown source embeds a borderless inner HTML table with three
    columns (section nr, title, status); its pipes are escaped as &#124; so
    the outer markdown table parser does not split them. The item status
    ('done', 'blocked', …) cannot be derived from the dimensions, so the table
    keeps it in its data-status attribute for the next server start."""
    if status == "pending" and all(state == "pending" for state in states.values()):
        return "pending"
    rows: List[str] = []
    for code, title in DIMENSIONS:
        state: str = states.get(code, "pending")
        number: str = title.split(" ", 1)[0]
        name: str = title.split(" ", 1)[1] if " " in title else title
        rows.append(f"<tr><td>{number}</td>"
                    f"<td>{name}</td>"
                    f"<td>{state}</td></tr>")
    inner: str = (f"<table class='dim-table' data-status='{escape(status)}'>"
                  + "".join(rows)
                  + "</table>")
    return inner.replace("|", "&#124;")


def _pending_dims(states: Dict[str, str]) -> List[str]:
    """Dimension titles not yet analysed (state 'pending')."""
    return [title for _, title in DIMENSIONS
            if states.get(_, "pending") == "pending"]

logger = logging.getLogger("review_server")

app = Flask(__name__)
# Werkzeug serves requests on multiple threads by default (app.run threaded=True),
# so every endpoint that reads or mutates _instances / tracked files holds _lock.

_instances: Dict[str, "TrackedDocument"] = {}
_lock = threading.Lock()
_last_request_ts: float = time.time()
_idle_timeout_seconds: int = 7200
# Where the tracked checklists are remembered; set by main(). None: memory only.
_state_file: Optional[Path] = None


# '<text> — <author>, <YYYY-MM-DD HH:MM UTC>' as written by api_issue_comment.
COMMENT_LINE_RE = re.compile(
    r"^(.*) — (.+?), (\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC)$")


# '<text> — <author>, <YYYY-MM-DD HH:MM UTC>' as written by api_issue_comment.
COMMENT_LINE_RE = re.compile(
    r"^(.*) — (.+?), (\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC)$")


def _extract_issues(text: str) -> List[Dict[str, Any]]:
    """Parse the issue detail entries between the details anchors back into
    issue dicts (the reverse of _upsert_issue_detail), so a restarted server
    keeps the issue state across tracking."""
    span = _find_anchor_span(text, DETAILS_START_RE, DETAILS_END_RE)
    if span is None:
        return []
    block_start, block_end = span
    block: str = text[block_start:block_end]
    heading_re = re.compile(r"^### (R\d+) — item (\d+) \((\w+)\)", re.MULTILINE)

    def field(entry: str, label: str) -> str:
        m = re.search(r"^- \*\*" + re.escape(label) + r"\*\*: (.*)$",
                      entry, re.MULTILINE)
        return m.group(1).strip() if m else ""

    def locations_of(entry: str) -> List[str]:
        # Several locations are rendered as a bullet list whose first bullet
        # shares the label line, so the whole list has to be read.
        found: List[str] = []
        multiple = re.search(
            r"^- \*\*Where \(multiple\)\*\*:((?:[ \t]*(?:\r?\n)?[ \t]+- .*)+)",
            entry, re.MULTILINE)
        if multiple is not None:
            found = [
                line.strip()[2:].replace("`", "").strip()
                for line in multiple.group(1).splitlines()
                if line.strip().startswith("- ")
            ]
        else:
            # Locations may be wrapped in one or more backticks (markdown
            # inline code); strip them so re-rendering stays idempotent.
            found = field(entry, "Where").replace("`", "").split()
        return found

    def comments_of(entry: str) -> List[Dict[str, str]]:
        found: List[Dict[str, str]] = []
        for raw in re.findall(r"^- \*\*Comment\*\*: (.*)$", entry, re.MULTILINE):
            parsed = COMMENT_LINE_RE.match(raw.strip())
            if parsed is not None:
                found.append({"text": parsed.group(1).strip(),
                              "author": parsed.group(2).strip(),
                              "at": parsed.group(3)})
            else:
                found.append({"text": raw.strip(), "author": "", "at": ""})
        return found

    issues: List[Dict[str, Any]] = []
    heads = list(heading_re.finditer(block))
    for idx, match in enumerate(heads):
        end: int = heads[idx + 1].start() if idx + 1 < len(heads) else len(block)
        entry: str = block[match.start():end]
        status_raw: str = field(entry, "Status")
        # The rendered status carries a leading severity pill emoji.
        status_text: str = status_raw.split(" ", 1)[1].strip() \
            if " " in status_raw else status_raw
        rec_raw: str = field(entry, "Recommendation")
        documents: List[str] = _CODE_SPAN_RE.findall(field(entry, "Documents"))
        issues.append({
            "id": match.group(1),
            "item": match.group(2),
            "severity": match.group(3),
            "where": locations_of(entry),
            "title": field(entry, "Title"),
            "scenario": field(entry, "Scenario"),
            "why": field(entry, "Why it matters"),
            "fix": field(entry, "Fix"),
            "recommendation": "" if rec_raw == "—" else rec_raw,
            "status": status_text or "open",
            "agent": field(entry, "Reported by") or "—",
            "decision": field(entry, "Decided"),
            "comments": comments_of(entry),
            "documents": documents,
        })
    return issues


_RUN_ID_PREFIX_RE = re.compile(r"^\s*\d{4}\.\d{2}\.\d{2}(?:\s*-\s*\d+)?\s*")


def _run_title(path: Path) -> str:
    """Meaningful title for a tracked run: the checklist filename without its
    leading date / run-id part ('2026.12.21', '2026.12.21-1') and without the
    '.md' extension. '2026.12.21 a2 whole-product feature review.md' becomes
    'a2 whole-product feature review'. The GUI shows it right of the run
    dropdown next to the date-run id."""
    stem: str = Path(path).stem
    title: str = _RUN_ID_PREFIX_RE.sub("", stem).strip()
    return title or stem


def _extract_strategies(text: str) -> List[str]:
    """Review strategies (a1/a2/b1/b2/c) named in the checklist title line
    '# Review Checklist: b1 + b2 — ...'. The run id is a date-run number and
    carries no strategy, so the GUI reads the strategies from here."""
    title: str = next((line for line in text.splitlines()
                       if line.lstrip("\ufeff").startswith("# Review Checklist")), "")
    head: str = title.split(":", 1)[1].split("—", 1)[0] if ":" in title else ""
    found: List[str] = re.findall(r"\b([abc][12]?)\b", head.lower())
    return list(dict.fromkeys(found))


def _existing_issue_numbers(doc: "TrackedDocument") -> List[int]:
    """Issue numbers (1-based, from ids like 'R3') present in the doc's issues
    list, used to assign the next free R-id after a server restart."""
    numbers: List[int] = []
    for issue in doc.issues:
        raw: str = str(issue.get("id", ""))
        if raw.startswith("R") and raw[1:].isdigit():
            numbers.append(int(raw[1:]))
    return sorted(set(numbers))


# The highest R-number of the tracked runs, cached: a new issue takes the one after
# it. Refreshed on start, on track and untrack, and after a renumbering. A deleted
# issue does not lower it, so its number is not handed out again while the server runs.
_issue_counter: int = 0


def _highest_issue_number() -> int:
    """The highest R-number among the issues of the tracked runs (archived runs are not tracked)."""
    highest: int = 0
    for doc in _instances.values():
        highest = max(highest, max(_existing_issue_numbers(doc), default=0))
    return highest


def _refresh_issue_counter() -> None:
    """Cache the highest R-number of the tracked runs. Call with _lock held."""
    global _issue_counter
    _issue_counter = _highest_issue_number()


def _next_issue_id() -> str:
    """The next free R-id: one above the cached highest number. Call with _lock held."""
    global _issue_counter
    _issue_counter += 1
    return f"R{_issue_counter}"


class TrackedDocument:
    """A checklist .md instance tracked by the server (document owner)."""

    def __init__(self, instance_id: str, path: Path):
        self.instance_id = instance_id
        self.path = path
        self.title = _run_title(path)
        self.items: List[Dict[str, str]] = []
        self.issues: List[Dict[str, Any]] = []
        self.strategies: List[str] = []

    def load(self) -> None:
        """Parse the summary table and the issue detail entries between the
        SERVER-ANCHOR markers. Findings and pill of an item with issues follow
        its issues, whatever the stored row says."""
        text: str = self.path.read_text(encoding="utf-8")
        self.items = _extract_summary_rows(text)
        self.issues = _extract_issues(text)
        item_docs: Dict[str, List[str]] = _extract_item_docs(text)
        for item in self.items:
            item["documents"] = item_docs.get(item["number"], [])
        self.strategies = _extract_strategies(text)
        for item in self.items:
            ids: List[str] = [issue["id"] for issue in _item_issues(self.issues, item["number"])]
            if ids:
                item["findings"] = ", ".join(ids)
                item["open_issues"] = _pill_for_item(self, item["number"])

    def render_html(self) -> str:
        """Return the document rendered as HTML for the GUI tab. The summary
        table is rendered separately so Item cells become filename links."""
        import markdown
        text: str = self.path.read_text(encoding="utf-8")
        start_match: Optional[re.Match] = SUMMARY_START_RE.search(text)
        end_match: Optional[re.Match] = SUMMARY_END_RE.search(text)
        if start_match is None or end_match is None:
            return markdown.markdown(text, extensions=["tables"])
        head: str = text[:start_match.end()]
        table_block: str = text[start_match.end():end_match.start()]
        rows: Dict[str, str] = {i["number"]: i for i in self.items}
        lines: List[str] = []
        for line in table_block.splitlines():
            cells: List[str] = [c.strip() for c in line.strip().strip("|").split("|")]
            item: Optional[Dict[str, str]] = rows.get(cells[0]) if cells else None
            if item is not None and item["number"] not in ("#", ""):
                cells[1] = _item_cell_html(item)
                cells[5] = _finding_cell_html(item, self.issues)
                lines.append("| " + " | ".join(cells) + " |")
            else:
                lines.append(line)
        table_html: str = "\n".join(lines)
        tail: str = text[end_match.start():]
        # The toc extension makes headings carry id= slugs, which the
        # Findings-cell links target.
        return markdown.markdown(head + "\n" + table_html + "\n" + tail,
                                 extensions=["tables", "toc"])


def _parse_dims_from_status(status_cell: str) -> Dict[str, str]:
    """Reconstruct the dimension states from a rendered Status cell. Started
    rows carry an inner borderless HTML table ('<td>3.1</td><td>Correctness…'
    per dimension); legacy rows may carry '<br>'-joined 'title: state' lines;
    a cell that is just 'pending' (or any unparseable legacy value) yields all
    dimensions pending. Unknown entries fail loudly (ValueError)."""
    states: Dict[str, str] = {dim: "pending" for dim, _ in DIMENSIONS}
    text: str = status_cell.strip().strip('"').strip()
    if not text or text.lower() == "pending":
        return states
    if "<table" in text:
        tr_re = re.compile(r"<tr>(.*?)</tr>", re.DOTALL)
        td_re = re.compile(r"<td>(.*?)</td>", re.DOTALL)
        for tr in tr_re.finditer(text):
            cells: List[str] = [c.strip() for c in td_re.findall(tr.group(1))]
            if len(cells) != 3:
                continue
            number: str = cells[0]
            state: str = cells[2].lower()
            if state not in _DIM_RESULTS:
                raise ValueError(f"unknown dimension state in Status cell: {cells[2]!r}")
            code: Optional[str] = next(
                (c for c, title in DIMENSIONS if title.startswith(number + " ")), None)
            if code is None:
                raise ValueError(f"unknown dimension row in Status cell: {number!r}")
            states[code] = state
        return states
    label_to_code: Dict[str, str] = {title: dim for dim, title in DIMENSIONS}
    legacy: str = text.replace("<br>", "\n")
    for line in legacy.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        title, _, state = line.partition(":")
        title = title.strip()
        state = state.strip().lower()
        code = label_to_code.get(title)
        if code is None:
            raise ValueError(f"unknown dimension line in Status cell: {line!r}")
        if state not in _DIM_RESULTS:
            raise ValueError(f"unknown dimension state in Status cell: {line!r}")
        states[code] = state
    return states


def _lifecycle_from_status(status_cell: str, dims: Dict[str, str]) -> str:
    """Item-level lifecycle state from the Status cell: the stored data-status
    of an inner table. Cells without it: 'pending' while every dimension is
    pending; otherwise for legacy text rows the first dimension line's state,
    and for inner-table rows the worst dimension state."""
    stored: Optional[re.Match] = re.search(r"data-status='([^']*)'", status_cell)
    if stored is not None:
        return unescape(stored.group(1))
    if all(s == "pending" for s in dims.values()):
        return "pending"
    text: str = status_cell.strip().strip('"').strip()
    if "<table" in text:
        order: List[str] = ["finding", "analysed"]
        worst: str = "pending"
        for state in dims.values():
            if state == "finding":
                return "finding"
            if state == "analysed":
                worst = "analysed"
        return worst if worst != "pending" else "analysis ongoing"
    first_line: str = text.replace("<br>", "\n").splitlines()[0] if text else ""
    state = first_line.split(":")[-1].strip() if ":" in first_line else "analysis ongoing"
    return state


def _extract_summary_rows(text: str) -> List[Dict[str, str]]:
    """Extract item rows from the summary table between the anchors."""
    start_match: Optional[re.Match] = SUMMARY_START_RE.search(text)
    end_match: Optional[re.Match] = SUMMARY_END_RE.search(text)
    if start_match is None or end_match is None or end_match.start() < start_match.end():
        logger.warning("Summary anchors missing or malformed; no rows parsed")
        return []

    block: str = text[start_match.end():end_match.start()]
    rows: List[Dict[str, str]] = []
    for line in block.splitlines():
        stripped: str = line.strip()
        if not stripped.startswith("|"):
            continue
        cells: List[str] = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 7:
            continue
        # Skip the header row and separator rows.
        if cells[0] in ("#", "") or set(cells[0]) <= set("-: "):
            continue
        status_cell: str = cells[3]
        try:
            dims: Dict[str, str] = _parse_dims_from_status(status_cell)
        except ValueError as exc:
            raise ValueError(f"row {cells[0]}: {exc}") from exc
        lifecycle: str = _lifecycle_from_status(status_cell, dims)
        rows.append({
            "number": cells[0],
            "item": cells[1],
            "change": cells[2],
            "status": lifecycle,
            "agent": cells[4],
            "findings": _strip_findings_arrow(cells[5]),
            "open_issues": cells[6],
            "dims": dims,
        })
    return rows


def _strip_findings_arrow(value: str) -> str:
    """Remove a leading '→' (and surrounding spaces) from a Findings cell so
    hand-edited legacy rows keep the same arrow-free rendering as managed rows."""
    return value.lstrip("→").strip()


def _item_cell_markdown(item: Dict[str, str]) -> str:
    """Render the Item cell for the .md: a full path to an existing source
    file becomes just the filename, since the row number and the checklist
    already identify which file is meant."""
    raw: str = item["item"].strip()
    candidate: Path = Path(raw)
    if not candidate.is_absolute() and "/" in raw and not raw.startswith("http"):
        full: Path = PROJECT_ROOT / raw
        if candidate.name and full.exists():
            return str(candidate.name)
    return raw


def _item_cell_html(item: Dict[str, str]) -> str:
    """Render the Item cell for the GUI: a full path becomes a clickable
    link showing only the filename, targeting the fully qualified path."""
    raw: str = item["item"].strip()
    candidate: Path = Path(raw)
    if not candidate.is_absolute() and "/" in raw and not raw.startswith("http"):
        full: Path = PROJECT_ROOT / raw
        if candidate.name and full.exists():
            uri: str = "vfs://" + quote(str(full).replace("\\", "/"))
            return f'<a href="{uri}">{candidate.name}</a>'
    return raw


def _issue_heading_slug(issue_id: str, item_number: str, severity: str) -> str:
    """Compute the python-markdown `toc` slug of a detail heading
    `### R1 — item 31 (high)`: the em dash is dropped (no space around it),
    parentheses are dropped, the remaining spaces become '-', and the text is
    lowercased with underscores."""
    heading: str = f"{issue_id} — item {item_number} ({severity})"
    stripped: str = heading.replace("—", "").replace("(", "").replace(")", "")
    slug: str = stripped.lower().replace(" ", "-").replace("_", "-")
    return re.sub(r"-+", "-", slug).strip("-")


def _item_issues(issues: List[Dict[str, Any]], item_number: str) -> List[Dict[str, Any]]:
    """The issues of one item, in the order of their ids."""
    mine: List[Dict[str, Any]] = [i for i in issues if str(i["item"]) == item_number]
    return sorted(mine, key=lambda i: int(i["id"][1:]))


def _finding_cell(item: Dict[str, str], issues: List[Dict[str, Any]], link: str) -> str:
    """The Findings cell: every issue of the item, each formatted by ``link``
    with its id and heading slug. A row without issues keeps its text."""
    links: List[str] = [
        link.format(id=issue["id"], slug=_issue_heading_slug(issue["id"], item["number"], issue["severity"]))
        for issue in _item_issues(issues, item["number"])
    ]
    return ", ".join(links) if links else item["findings"].strip()


def _finding_cell_markdown(item: Dict[str, str],
                           issues: List[Dict[str, Any]]) -> str:
    """Render the Findings cell for the .md: each finding id becomes an anchor
    link to the detail sub-chapter heading `### R1 — item N (severity)`."""
    return _finding_cell(item, issues, "[{id}](#{slug})")


def _finding_cell_html(item: Dict[str, str],
                       issues: List[Dict[str, Any]]) -> str:
    """Render the Findings cell for the GUI: each finding id becomes a link
    to the rendered detail heading."""
    return _finding_cell(item, issues, '<a href="#{slug}">{id}</a>')


def _summary_body_lines(items: List[Dict[str, str]],
                        issues: List[Dict[str, Any]],
                        finding_fn: Any = _finding_cell_markdown) -> List[str]:
    """Build the summary table header plus one line per item; finding_fn
    renders the Findings cell (markdown for the .md, HTML for the GUI)."""
    lines: List[str] = [SUMMARY_HEADER]
    for item in items:
        status_cell: str = _dims_status_cell(item.get("dims", {}), item["status"])
        lines.append(
            f"| {item['number']} | {_item_cell_markdown(item)} | {item['change']} "
            f"| {status_cell} | {item['agent']} | {finding_fn(item, issues)} "
            f"| {item['open_issues']} |"
        )
    return lines


def _normalize_documents(raw: Any) -> Tuple[List[str], List[str]]:
    """Repo-relative, forward-slash paths of the given documents, and those
    that are outside the repository or not on disk (the second list)."""
    values: List[str] = [str(v) for v in raw] if isinstance(raw, list) else str(raw or "").splitlines()
    clean: List[str] = []
    missing: List[str] = []
    for value in values:
        text_value: str = value.strip().strip('"')
        if text_value:
            candidate: Path = Path(text_value)
            if not candidate.is_absolute():
                candidate = PROJECT_ROOT / text_value
            relative: Optional[str] = None
            try:
                relative = candidate.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
            except ValueError:
                relative = None
            if relative is None or not candidate.exists():
                missing.append(text_value)
            if relative is not None and relative not in clean:
                clean.append(relative)
    return clean, missing


def _item_docs_block(items: List[Dict[str, Any]]) -> str:
    """The server-managed item documents block: one line per item that has documents."""
    lines: List[str] = []
    for item in sorted(items, key=lambda i: int(i["number"])):
        documents: List[str] = item.get("documents") or []
        if documents:
            shown: str = ", ".join(f"`{d}`" for d in documents)
            lines.append(f"- **Item {item['number']}**: {shown}")
    body: str = "\n".join(lines)
    return f"{ITEM_DOCS_MARKER_START}\n{body}\n{ITEM_DOCS_MARKER_END}"


def _rewrite_item_docs(doc: "TrackedDocument") -> None:
    """Write the item documents block after the summary table, or before the
    details anchors when the document has none yet. Nothing is written for a
    document without item documents."""
    text: str = doc.path.read_text(encoding="utf-8")
    start_match: Optional[re.Match] = ITEM_DOCS_START_RE.search(text)
    end_match: Optional[re.Match] = ITEM_DOCS_END_RE.search(text)
    has_block: bool = start_match is not None and end_match is not None
    wanted: bool = any(item.get("documents") for item in doc.items)
    new_text: str = text
    if has_block:
        new_text = text[:start_match.start()] + _item_docs_block(doc.items) + text[end_match.end():]
    elif wanted:
        details: Optional[re.Match] = DETAILS_START_RE.search(text)
        if details is None:
            logger.warning("Details anchors missing in %s; item documents not written", doc.path)
        else:
            new_text = text[:details.start()] + _item_docs_block(doc.items) + "\n\n" + text[details.start():]
    if new_text != text:
        doc.path.write_text(new_text, encoding="utf-8")


def _rewrite_summary_table(doc: "TrackedDocument") -> None:
    """Rewrite the summary table in the .md from the in-memory items."""
    text: str = doc.path.read_text(encoding="utf-8")
    start_match: Optional[re.Match] = SUMMARY_START_RE.search(text)
    end_match: Optional[re.Match] = SUMMARY_END_RE.search(text)
    if start_match is None or end_match is None:
        logger.warning("Summary anchors missing in %s; rewrite skipped", doc.path)
        return

    new_block: str = ("\n" + "\n".join(
        _summary_body_lines(doc.items, doc.issues, _finding_cell_markdown)) + "\n\n")
    new_text: str = text[:start_match.end()] + new_block + text[end_match.start():]
    doc.path.write_text(new_text, encoding="utf-8")
    _rewrite_item_docs(doc)


def _find_anchor_span(text: str, start_re: "re.Pattern", end_re: "re.Pattern") -> Optional[tuple]:
    """Return (start_match_end, end_match_start) of the anchor span, or None.
    The marker regexes are non-greedy (.*?-->), so a marker whose text merely
    mentions the other marker names does not extend past its own comment."""
    start_match: Optional[re.Match] = start_re.search(text)
    if start_match is None:
        return None
    end_match: Optional[re.Match] = end_re.search(text, start_match.end())
    if end_match is None:
        return None
    return start_match.end(), end_match.start()


def _normalize_where(where: Any) -> List[str]:
    """Normalize the --where field to a list of `file:line` locations.
    Accepts a string, a list, or a whitespace/comma-separated string."""
    if isinstance(where, list):
        return [str(w).strip() for w in where if str(w).strip()]
    text = str(where or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"[,\n]", text) if p.strip()]
    return parts if parts else [text]


def _render_where(where: List[str]) -> str:
    """Render one or more `file:line` locations as markdown."""
    if len(where) == 1:
        return f"`{where[0]}`"
    return "\n".join(f"  - `{w}`" for w in where)


_STATUS_PILL: Dict[str, str] = {
    "open": "🔴",
    "in progress": "🟡",
    "fix planned": "🟡",
    "fixed": "🟢",
    "won't fix": "🟢",
    "deferred": "⚪",
}

_ISSUE_STATUSES: List[str] = [
    "open",
    "in progress",
    "fix planned",
    "fixed",
    "won't fix",
    "deferred",
]

# Statuses that close an issue for the current run (no open-issue pill).
_CLOSED_STATUSES: Tuple[str, ...] = ("fixed", "won't fix", "wont fix", "deferred")


def _issue_status(status: str) -> str:
    """Return the status pill for an issue status, falling back to 🔴."""
    return _STATUS_PILL.get(status.strip().lower(), "🔴")


def _issue_entry_text(issue: Dict[str, Any]) -> str:
    """The issue's detail entry as written into the details anchors: heading,
    locations, scenario, fix, decision, comments, status and reporter."""
    where_label: str = "Where" if len(issue["where"]) == 1 else "Where (multiple)"
    recommendation: str = issue.get("recommendation") or "—"
    decision_line: str = ""
    if issue.get("decision"):
        decision_line = f"- **Decided**: {issue['decision']}\n"
    documents_line: str = ""
    if issue.get("documents"):
        documents_line = "- **Documents**: " + ", ".join(f"`{d}`" for d in issue["documents"]) + "\n"
    comment_lines: str = ""
    for comment in issue.get("comments") or []:
        comment_lines += (
            f"- **Comment**: {comment['text']} — "
            f"{comment['author'] or 'unknown'}, {comment['at']}\n")
    title_line: str = f"- **Title**: {issue['title']}\n" if issue.get("title") else ""
    entry: str = (
        f"### {issue['id']} — item {issue['item']} ({issue['severity']})\n\n"
        f"{title_line}"
        f"- **{where_label}**: {_render_where(issue['where'])}\n"
        f"- **Scenario**: {issue['scenario']}\n"
        f"- **Why it matters**: {issue['why']}\n"
        f"- **Fix**: {issue['fix']}\n"
        f"- **Recommendation**: {recommendation}\n"
        f"{documents_line}"
        f"{decision_line}"
        f"{comment_lines}"
        f"- **Status**: {_issue_status(issue['status'])} {issue['status']}\n"
        f"- **Reported by**: {issue['agent']}\n\n"
    )
    return entry


def _upsert_issue_detail(doc: TrackedDocument, issue: Dict[str, Any]) -> None:
    """Insert or replace the issue's detail entry inside the details anchors.
    The entry is keyed by its `### <id> — ` heading: an existing entry with
    the same id is replaced, a new one is appended before the end marker."""
    text: str = doc.path.read_text(encoding="utf-8")
    span = _find_anchor_span(text, DETAILS_START_RE, DETAILS_END_RE)
    if span is None:
        logger.warning("Details anchors missing in %s; detail upsert skipped", doc.path)
        return
    block_start, block_end = span

    entry_heading: str = f"### {issue['id']} — "
    entry: str = _issue_entry_text(issue)

    block: str = text[block_start:block_end]
    existing = re.search(
        re.escape(entry_heading) + r".*?(?=\n### |\Z)", block, flags=re.DOTALL)
    if existing is not None:
        new_block = block[:existing.start()] + entry + block[existing.end():]
    else:
        new_block = block + entry

    new_text = text[:block_start] + new_block + text[block_end:]
    doc.path.write_text(new_text, encoding="utf-8")


def _remove_issue_detail(doc: TrackedDocument, issue_id: str) -> bool:
    """Remove the issue's detail entry (`### <id> — ...` up to the next heading) from
    the details anchors. False when the entry is not there."""
    text: str = doc.path.read_text(encoding="utf-8")
    span = _find_anchor_span(text, DETAILS_START_RE, DETAILS_END_RE)
    removed: bool = False
    if span is None:
        logger.warning("Details anchors missing in %s; detail removal skipped", doc.path)
    else:
        block_start, block_end = span
        block: str = text[block_start:block_end]
        existing = re.search(
            re.escape(f"### {issue_id} — ") + r".*?(?=\n### |\Z)\n?", block, flags=re.DOTALL)
        if existing is not None:
            new_block: str = block[:existing.start()] + block[existing.end():]
            doc.path.write_text(text[:block_start] + new_block + text[block_end:], encoding="utf-8")
            removed = True

    return removed


def _extract_item_docs(text: str) -> Dict[str, List[str]]:
    """Read the item documents block: item number -> documents."""
    found: Dict[str, List[str]] = {}
    start_match: Optional[re.Match] = ITEM_DOCS_START_RE.search(text)
    end_match: Optional[re.Match] = ITEM_DOCS_END_RE.search(text)
    if start_match is not None and end_match is not None and end_match.start() > start_match.end():
        block: str = text[start_match.end():end_match.start()]
        for line_match in _DOC_LINE_RE.finditer(block):
            found[line_match.group(1)] = _CODE_SPAN_RE.findall(line_match.group(2))
    return found


def _pill_for_item(doc: TrackedDocument, item_number: str) -> str:
    """Open-issues pill of an item: with open issues the worst severity wins;
    without, '—' while no analysis has started (item pending and no dimension
    touched), else 🟢."""
    item: Optional[Dict[str, str]] = next(
        (i for i in doc.items if i["number"] == item_number), None)
    dims: Dict[str, str] = item.get("dims", {}) if item else {}
    open_issues: List[Dict[str, Any]] = [
        i for i in _item_issues(doc.issues, item_number)
        if i["status"].strip().lower() not in _CLOSED_STATUSES
    ]
    pill: str = "🟢"
    if open_issues:
        worst: Dict[str, Any] = max(open_issues, key=lambda i: _severity_rank(i["severity"]))
        pill = _SEVERITY_PILL.get(worst["severity"], "🟡")
    elif item is not None and item["status"] == "pending" and all(state == "pending" for state in dims.values()):
        pill = "—"
    return pill


def _sync_item_row(doc: TrackedDocument, issue: Dict[str, Any]) -> None:
    """Sync an issue's state into its summary row (findings link + pill)."""
    item: Optional[Dict[str, str]] = next(
        (i for i in doc.items if i["number"] == str(issue["item"])), None)
    if item is None:
        return

    item["findings"] = ", ".join(i["id"] for i in _item_issues(doc.issues, item["number"]))
    item["open_issues"] = _pill_for_item(doc, str(issue["item"]))
    if not item.get("dims") or all(s == "pending" for s in item["dims"].values()):
        item["dims"] = {dim: "pending" for dim, _ in DIMENSIONS}


# --- Moving items (with their issues) from one tracked run to another ---------

_SUMMARY_ANCHOR_COMMENT: str = (
    "<!-- SERVER-ANCHOR:summary-start kind=table schema=1 — server-managed content:\n"
    "     the summary table and its legend. Markers stay OUTSIDE the table so the\n"
    "     markdown table remains contiguous. Locate by marker name, not by chapter\n"
    "     or section number. -->")
_DETAILS_ANCHOR_COMMENT: str = (
    "<!-- SERVER-ANCHOR:details-start kind=subchapters schema=1 — server-managed\n"
    "     detail sub-chapters (one `### n.m — <item name>` block per item with\n"
    "     findings). Locate by marker name, not by chapter or section number. -->")
_DONE_ITEM_STATES: Tuple[str, ...] = ("analysed", "fixing", "done")


def _number_of(identifier: str) -> int:
    """The numeric part of an item number ('39') or an issue id ('R39'); a
    value without digits sorts last."""
    digits: str = identifier.lstrip("R")
    return int(digits) if digits.isdigit() else 10 ** 9


def _issue_list(ids: List[str]) -> str:
    """'R1, R2' or 'none'."""
    return ", ".join(ids) if ids else "none"


def _management_lines(doc: TrackedDocument) -> Dict[str, str]:
    """The dashboard figures of a run, computed from its items and issues:
    the text after the label of the 'Items reviewed', 'Findings' and 'Fixed'
    lines of the Management Summary."""
    total: int = len(doc.items)
    not_done: List[str] = [i["number"] for i in doc.items if i["status"] not in _DONE_ITEM_STATES]
    items_text: str = f"{total - len(not_done)} / {total}"
    items_text += " (all analysed)" if not not_done else f" (not analysed: {', '.join(not_done)})"

    def severities(issues: List[Dict[str, Any]]) -> str:
        counts: Dict[str, int] = {level: 0 for level in ("high", "medium", "low")}
        for issue in issues:
            counts[issue["severity"]] = counts.get(issue["severity"], 0) + 1
        return f"{counts['high']} high, {counts['medium']} medium, {counts['low']} low"

    def with_status(*names: str) -> List[Dict[str, Any]]:
        return [i for i in doc.issues if i["status"].strip().lower() in names]

    fixed: List[Dict[str, Any]] = with_status("fixed")
    wont: List[Dict[str, Any]] = with_status("won't fix", "wont fix")
    deferred: List[Dict[str, Any]] = with_status("deferred")
    closed_ids: List[str] = [i["id"] for i in fixed + wont + deferred]
    still: List[Dict[str, Any]] = [i for i in doc.issues if i["id"] not in closed_ids]
    fixed_text: str = (f"{len(fixed)} ({_issue_list([i['id'] for i in fixed])}) — "
                       f"**Won't fix**: {len(wont)} ({_issue_list([i['id'] for i in wont])}) — ")
    if deferred:
        fixed_text += f"**Deferred**: {len(deferred)} ({_issue_list([i['id'] for i in deferred])}) — "
    fixed_text += f"**Still open**: {len(still)} ({severities(still)})"

    return {
        "Items reviewed": items_text,
        "Findings": f"{len(doc.issues)} recorded ({severities(doc.issues)})",
        "Fixed": fixed_text,
    }


def _refresh_management(text: str, doc: TrackedDocument) -> Tuple[str, List[str]]:
    """Rewrite the dashboard lines of the Management Summary and the number of
    the 'Target items count' row from the run's current state. A line that is
    not there is reported, not invented."""
    warnings: List[str] = []
    for label, figures in _management_lines(doc).items():
        new_line: str = f"- **{label}**: {figures}"
        text, count = re.subn(r"^- \*\*" + re.escape(label) + r"\*\*:.*$", lambda _: new_line,
                              text, count=1, flags=re.MULTILINE)
        if count == 0:
            warnings.append(f"{doc.instance_id}: no '{label}' line in the Management Summary")
    text = re.sub(r"^(\| Target items count\s*\|\s*)\d+",
                  lambda match: match.group(1) + str(len(doc.items)),
                  text, count=1, flags=re.MULTILINE)
    return text, warnings


def _append_run_log(text: str, row: str) -> Tuple[str, bool]:
    """Append a row to the table of the 'Run log' chapter (found by its title).
    False when the chapter is not there."""
    heading: Optional[re.Match] = re.search(r"^## .*Run log.*$", text, flags=re.MULTILINE)
    if heading is None:
        return text, False
    following: Optional[re.Match] = re.search(r"^## ", text[heading.end():], flags=re.MULTILINE)
    end: int = heading.end() + following.start() if following is not None else len(text)
    lines: List[str] = text[heading.end():end].split("\n")
    table_rows: List[int] = [i for i, line in enumerate(lines) if line.startswith("|")]
    if table_rows:
        lines.insert(table_rows[-1] + 1, row)
        section: str = "\n".join(lines)
    else:
        section = ("\n".join(lines).rstrip("\n") + "\n\n| Timestamp | Pass | Items covered | Notes |\n"
                   "|-----------|------|---------------|-------|\n" + row + "\n")
    return text[:heading.end()] + section + text[end:], True


def _remove_issue_entries(text: str, issue_ids: List[str]) -> str:
    """Remove the detail entries of several issues in one pass."""
    span = _find_anchor_span(text, DETAILS_START_RE, DETAILS_END_RE)
    result: str = text
    if span is not None:
        block_start, block_end = span
        block: str = text[block_start:block_end]
        for issue_id in issue_ids:
            existing = re.search(re.escape(f"### {issue_id} — ") + r".*?(?=\n### |\Z)\n?",
                                 block, flags=re.DOTALL)
            if existing is not None:
                block = block[:existing.start()] + block[existing.end():]
        result = text[:block_start] + block + text[block_end:]
    return result


def _append_issue_entries(text: str, issues: List[Dict[str, Any]]) -> str:
    """Append the detail entries of several issues before the details end marker."""
    span = _find_anchor_span(text, DETAILS_START_RE, DETAILS_END_RE)
    result: str = text
    if span is not None:
        block_start, block_end = span
        entries: str = "".join(_issue_entry_text(issue) for issue in issues)
        result = text[:block_start] + text[block_start:block_end] + entries + text[block_end:]
    return result


def _new_run_text(instance_id: str, strategy: str, label: str, scope: str,
                  source_id: str, today: str) -> str:
    """The skeleton of a run that receives moved items: management summary,
    metadata, empty summary table and details between their anchors, run log.
    The dashboard figures are filled in by _refresh_management afterwards."""
    lines: List[str] = [
        f"# Review Checklist: {strategy} — {label} (review items extracted from the whole-product review, {source_id})",
        "",
        "## 1. Management Summary",
        "",
        "<!-- Dashboard: keep filled at all times; update after every pass. -->",
        "",
        "- **Items reviewed**: 0 / 0",
        "- **Findings**: 0 recorded (0 high, 0 medium, 0 low)",
        "- **Fixed**: 0 (none)",
        f"- **Not covered / not verified**: none in this extract; findings and statuses are carried over from {source_id}",
        "- **Verdict**: pending Pass 2 (fix round)",
        "",
        "## 2. Metadata",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Checklist ID | {instance_id} |",
        f"| Strategy | {strategy}: extract of the review items that review {label}, from {source_id} |",
        f"| Scope | Review items of {source_id}: {scope} |",
        "| Diff / base ref | — (extract, no diff) |",
        "| Target items count | 0 features |",
        f"| Created | {today} |",
        "| Reviewer agent/run | — |",
        f"| Origin | Items moved from {source_id}; item numbers and R-ids are unchanged |",
        "",
        "## 3. Review instructions (scope-specific)",
        "",
        f"- This run is an extract. The items and their findings were moved from {source_id}; item numbers and R-ids are unchanged.",
        "- Scope rule: findings of these items are kept whatever their dimension.",
        "- New findings on these features are recorded in this run.",
        "",
        "## 4. Passes",
        "",
        f"- **Pass 1 — Identify**: done as an extract from {source_id} (no new code reading).",
        "- **Pass 2 — Fix**: open; the origin fix round applies.",
        "",
        "## 5. Items",
        "",
        _SUMMARY_ANCHOR_COMMENT,
        SUMMARY_HEADER,
        "",
        "<!-- SERVER-ANCHOR:summary-end -->",
        "",
        _DETAILS_ANCHOR_COMMENT,
        "",
        "<!-- SERVER-ANCHOR:details-end -->",
        "",
        "## 6. Run log",
        "",
        "| Timestamp | Pass | Items covered | Notes |",
        "|-----------|------|---------------|-------|",
        "",
    ]
    return "\n".join(lines)


def _move_claims_in_the_way(source: TrackedDocument, moved_items: List[Dict[str, str]],
                            moved_issues: List[Dict[str, Any]]) -> List[str]:
    """Reasons why items cannot be moved right now: an issue an active agent is
    working on, or an item an active agent is analysing. The caller holds _lock."""
    reasons: List[str] = []
    claims: Dict[str, Dict[str, Any]] = _working_issues(source.instance_id)
    for issue in moved_issues:
        claim: Optional[Dict[str, Any]] = claims.get(issue["id"])
        if claim is not None:
            reasons.append(f"issue {issue['id']} is being worked on by {claim['agent']}")
    for item in moved_items:
        analysing: bool = item["status"] == "analysis ongoing" and item["agent"] not in ("—", "")
        if analysing and _agent_is_active(item["agent"]):
            reasons.append(f"item {item['number']} is being analysed by {item['agent']}")
    return reasons


def _move_items(source_id: str, target_id: str, numbers: List[str], moved_by: str,
                create_path: Optional[Path], label: str, scope: str,
                dry_run: bool) -> Tuple[Dict[str, Any], int]:
    """Move items and all their issues (with comments and decisions) from the
    run source_id to the run target_id, keeping item numbers and issue ids.
    Everything is checked first; a failure while writing puts both checklists
    and the in-memory state back as they were. The caller holds _lock."""
    source: Optional[TrackedDocument] = _instances.get(source_id)
    target: Optional[TrackedDocument] = _instances.get(target_id)
    if source is None:
        return {"error": f"instance not tracked: {source_id}"}, 404
    if source_id == target_id:
        return {"error": "source and target run are the same"}, 400
    if target is None and create_path is None:
        return {"error": f"instance not tracked: {target_id} (give a file to create it)"}, 404
    if target is not None and create_path is not None:
        return {"error": f"instance {target_id} is already tracked: do not give a file to create"}, 409
    if create_path is not None:
        if create_path.exists():
            return {"error": f"file already exists: {create_path}"}, 409
        if not label:
            return {"error": "label (what the new run reviews) is required to create a run"}, 400

    known: List[str] = [i["number"] for i in source.items]
    missing: List[str] = [n for n in numbers if n not in known]
    if missing:
        return {"error": f"items not in {source_id}: {', '.join(missing)}"}, 404
    moved_items: List[Dict[str, str]] = [i for i in source.items if i["number"] in numbers]
    moved_issues: List[Dict[str, Any]] = [i for i in source.issues if str(i["item"]) in numbers]
    if target is not None:
        item_clash: List[str] = [n for n in numbers if any(t["number"] == n for t in target.items)]
        id_clash: List[str] = [i["id"] for i in moved_issues if any(t["id"] == i["id"] for t in target.issues)]
        if item_clash or id_clash:
            return {"error": "nothing is renumbered, so these exist in the target already: "
                             f"items {_issue_list(item_clash)}; issues {_issue_list(id_clash)}"}, 409
    in_the_way: List[str] = _move_claims_in_the_way(source, moved_items, moved_issues)
    if in_the_way:
        return {"error": "; ".join(in_the_way) + " (release or wait, then move)"}, 409

    moved_ids: List[str] = [i["id"] for i in moved_issues]
    plan: Dict[str, Any] = {"source": source_id, "target": target_id, "items": numbers,
                            "issues": moved_ids, "creates_target": create_path is not None}
    if dry_run:
        plan["dry_run"] = True
        return plan, 200

    today: str = time.strftime("%Y-%m-%d", time.gmtime())
    snapshots: Dict[Path, str] = {source.path: source.path.read_text(encoding="utf-8")}
    if target is not None:
        snapshots[target.path] = target.path.read_text(encoding="utf-8")
    backups: Dict[str, Tuple[List[Dict[str, str]], List[Dict[str, Any]]]] = {
        source_id: (copy.deepcopy(source.items), copy.deepcopy(source.issues))}
    if target is not None:
        backups[target_id] = (copy.deepcopy(target.items), copy.deepcopy(target.issues))
    warnings: List[str] = []
    try:
        if create_path is not None:
            strategy: str = " + ".join(source.strategies) or "a2"
            create_path.parent.mkdir(parents=True, exist_ok=True)
            create_path.write_text(_new_run_text(target_id, strategy, label, scope or label, source_id, today),
                                   encoding="utf-8")
            target = TrackedDocument(target_id, create_path)
            target.load()
            _instances[target_id] = target

        source.items = [i for i in source.items if i["number"] not in numbers]
        source.issues = [i for i in source.issues if str(i["item"]) not in numbers]
        target.items = sorted(target.items + moved_items, key=lambda i: _number_of(i["number"]))
        target.issues = sorted(target.issues + moved_issues, key=lambda i: _number_of(i["id"]))
        for item in moved_items:
            item["findings"] = ", ".join(i["id"] for i in _item_issues(target.issues, item["number"])) or "—"
            item["open_issues"] = _pill_for_item(target, item["number"])
        for doc in (source, target):
            for item in doc.items:
                if not _item_issues(doc.issues, item["number"]) and not item["findings"].strip():
                    item["findings"] = "—"
            _rewrite_summary_table(doc)

        source.path.write_text(_remove_issue_entries(source.path.read_text(encoding="utf-8"), moved_ids),
                               encoding="utf-8")
        target.path.write_text(_append_issue_entries(target.path.read_text(encoding="utf-8"), moved_issues),
                               encoding="utf-8")
        item_word: str = "item" if len(numbers) == 1 else "items"
        finding_word: str = "finding" if len(moved_ids) == 1 else "findings"
        summary: str = f"{len(numbers)} {item_word} ({len(moved_ids)} {finding_word})"
        moved_text: str = f"{item_word} {', '.join(numbers)}"
        rows: Dict[TrackedDocument, str] = {
            source: f"| {today} | Move | {summary} | {moved_by}: {moved_text} moved to {target_id}; "
                    "numbers and R-ids kept |",
            target: f"| {today} | Move | {summary} | {moved_by}: {moved_text} moved from {source_id}; "
                    "numbers and R-ids kept |",
        }
        for doc, row in rows.items():
            refreshed, doc_warnings = _refresh_management(doc.path.read_text(encoding="utf-8"), doc)
            refreshed, logged = _append_run_log(refreshed, row)
            if not logged:
                doc_warnings.append(f"{doc.instance_id}: no 'Run log' chapter, no row added")
            warnings += doc_warnings
            doc.path.write_text(refreshed, encoding="utf-8")
    except Exception as error:
        logger.exception("Move of items %s from %s to %s failed; undoing it", numbers, source_id, target_id)
        for path, text in snapshots.items():
            path.write_text(text, encoding="utf-8")
        source.items, source.issues = backups[source_id]
        if create_path is not None:
            _instances.pop(target_id, None)
            create_path.unlink(missing_ok=True)
        elif target is not None:
            target.items, target.issues = backups[target_id]
        return {"error": f"move failed and was undone: {error}"}, 500

    if create_path is not None:
        _save_tracked()
    logger.info("%s moved items %s (%d issues) from %s to %s", moved_by, numbers, len(moved_ids),
                source_id, target_id)
    plan.update({"moved_by": moved_by, "created_target": create_path is not None, "warnings": warnings,
                 "source_counts": {"items": len(source.items), "issues": len(source.issues)},
                 "target_counts": {"items": len(target.items), "issues": len(target.issues)}})
    return plan, 201 if create_path is not None else 200


_SEVERITY_PILL: Dict[str, str] = {"low": "🟡", "medium": "🟠", "high": "🔴"}


def _severity_rank(severity: str) -> int:
    """Numeric rank of a severity string for max() comparison."""
    ranks: Dict[str, int] = {"low": 1, "medium": 2, "high": 3}
    return ranks.get(severity.lower(), 0)


def _reset_idle_timer() -> None:
    """Reset the idle auto-termination counter (called on every request)."""
    global _last_request_ts
    _last_request_ts = time.time()


def _idle_watchdog() -> None:
    """Background thread: terminate the process after idle timeout."""
    while True:
        time.sleep(60)
        idle: float = time.time() - _last_request_ts
        if idle > _idle_timeout_seconds:
            logger.info("Idle for %.0f s (> %d s); auto-terminating",
                        idle, _idle_timeout_seconds)
            os._exit(0)


@app.before_request
def _touch() -> None:
    _reset_idle_timer()
    _register_agent_activity()


# Agents seen in the last ACTIVITY_WINDOW seconds count as "active".
ACTIVITY_WINDOW_SECONDS = 3600


def _register_agent_activity() -> None:
    """Record the calling agent from this request in the activity map. The
    name comes from the JSON body or — for the A2A inbox GET poll, which
    carries no body — from the `agent` query parameter, so a watching agent
    stays active."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    agent: str = str(payload.get("agent") or request.args.get("agent") or "")
    if agent:
        with _lock:
            _agent_last_seen[agent] = time.time()


_agent_last_seen: Dict[str, float] = {}


def _active_agents() -> List[str]:
    """Return agent names seen within the activity window."""
    cutoff: float = time.time() - ACTIVITY_WINDOW_SECONDS
    with _lock:
        return [agent for agent, seen in _agent_last_seen.items()
                if seen >= cutoff]


# Issues an agent is working on right now: (instance id, issue id) ->
# {"agent", "since"}. Deliberately volatile (never written to the .md): it
# answers "who is busy with what at this moment". A claim only counts while
# its agent is active (any call carrying the agent name within the activity
# window), so an agent that stops or crashes drops out by itself; agents
# also release explicitly, and closing an issue releases it.
_working: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _agent_is_active(agent: str) -> bool:
    """True if the agent made a call within the activity window."""
    cutoff: float = time.time() - ACTIVITY_WINDOW_SECONDS
    return _agent_last_seen.get(agent, 0.0) >= cutoff


# --- A2A (agent-to-agent) messaging -------------------------------
# The review server is also the message hub of the inter-agent communication
# protocol (similar in scope to the .md log protocol in
# instructions/INTER_AGENT_COMMUNICATION_PROTOCOL.md, but structured): every
# message is an append-only entry {id, type, from, to, title, description,
# branch, directory, at}. Agents post and listen through the CLI
# (a2a-post / a2a-listen); the GUI shows the thread in its A2A tab. The log
# survives the 2 h idle termination in tmp/ next to the tracked-checklist
# memory; only the most recent A2A_KEEP messages are kept.
# Every received message is acknowledged (recorded on the message itself, see
# /api/a2a/ack) or answered with a `response` naming it in `reply_to`.
A2A_MESSAGE_TYPES = ("info", "status", "request", "response")
A2A_KEEP = 500
_a2a_messages: List[Dict[str, Any]] = []
_a2a_next_id: int = 1
# Set by main() to PROJECT_ROOT/tmp/review_server_<port>_a2a.json; None: memory only.
_a2a_state_file: Optional[Path] = None


def _a2a_is_inbox(message: Dict[str, Any], agent: str) -> bool:
    """True when the message addresses the agent: a broadcast or the agent is
    among its recipients (case-insensitive, like the sender check below). The
    caller holds _lock."""
    to: List[str] = message.get("to") or []
    agent_l: str = agent.lower()
    return not to or agent_l in [name.lower() for name in to]


def _a2a_line(message: Dict[str, Any]) -> str:
    """One append-only line of the message log, pipe-separated (the same
    compact shape as the .md protocol, without free pipes in the text fields):
    id | type | from | to | title | description | branch | directory | ISO timestamp."""
    to: str = ",".join(message.get("to") or []) or "broadcast"
    fields: List[str] = [
        str(message["id"]),
        str(message.get("type", "info")),
        str(message.get("from", "")),
        to,
        str(message.get("title", "")),
        str(message.get("description", "")),
        str(message.get("branch") or ""),
        str(message.get("directory") or ""),
        str(message.get("at", "")),
        ",".join(message.get("acks") or []),
        str(message.get("reply_to") or ""),
    ]
    # The blanks around an empty field must survive splitting on " | ".
    return " | ".join(field.replace("|", "/").replace("\n", " ") for field in fields)


def _a2a_parse(line: str) -> Optional[Dict[str, Any]]:
    """The inverse of _a2a_line: the message id is the first field. A
    malformed or dropped line is skipped (None)."""
    fields: List[str] = line.split(" | ")
    if len(fields) == 9:
        fields += ["", ""]
    if len(fields) != 11 or not fields[0].isdigit():
        return None
    to_raw: str = fields[3]
    to: List[str] = [] if to_raw == "broadcast" else [part for part in to_raw.split(",") if part]
    message: Dict[str, Any] = {
        "id": int(fields[0]),
        "type": fields[1],
        "from": fields[2],
        "to": to,
        "title": fields[4],
        "description": fields[5],
        "branch": fields[6],
        "directory": fields[7],
        "at": fields[8],
        "acks": [part for part in fields[9].split(",") if part],
        "reply_to": int(fields[10]) if fields[10].isdigit() else None,
    }
    return message


def _save_a2a() -> None:
    """Persist the message log to tmp/; called with _lock held."""
    if _a2a_state_file is None:
        return
    try:
        _a2a_state_file.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = [_a2a_line(m) for m in _a2a_messages]
        if not lines:
            # A cleared log keeps its id counter: listeners resume after an id.
            lines = [f"next | {_a2a_next_id}"]
        _a2a_state_file.write_text("\n".join(lines), encoding="utf-8")
    except OSError as error:
        logger.warning("A2A log not saved to %s: %s", _a2a_state_file, error)


def _restore_a2a() -> None:
    """Read back the message log written by a previous server run."""
    global _a2a_next_id
    if _a2a_state_file is None or not _a2a_state_file.is_file():
        return
    with _lock:
        try:
            lines: List[str] = _a2a_state_file.read_text(encoding="utf-8").splitlines()
        except OSError as error:
            logger.warning("A2A log not restored from %s: %s", _a2a_state_file, error)
            return

        next_id: int = 1
        for line in lines:
            if line.startswith("next | ") and line[7:].isdigit():
                _a2a_next_id = max(_a2a_next_id, int(line[7:]))
            message: Optional[Dict[str, Any]] = _a2a_parse(line)
            next_id += 1
            if message is not None:
                _a2a_messages.append(message)
                _a2a_next_id = max(_a2a_next_id, int(message["id"]) + 1)


def _working_issues(instance_id: str) -> Dict[str, Dict[str, Any]]:
    """Live claims of an instance: issue id -> {agent, since}. Claims of
    inactive agents are dropped. The caller holds _lock."""
    result: Dict[str, Dict[str, Any]] = {}
    for key, claim in list(_working.items()):
        if key[0] != instance_id:
            continue
        if _agent_is_active(claim["agent"]):
            result[key[1]] = dict(claim)
        else:
            del _working[key]

    return result


def _release_if_closed(instance_id: str, issue: Dict[str, Any]) -> None:
    """A closed issue needs no more work: drop its claim. Caller holds _lock."""
    if str(issue.get("status", "")).lower() in _CLOSED_STATUSES:
        _working.pop((instance_id, issue["id"]), None)


def _issue_ids_from(payload: Dict[str, Any]) -> List[str]:
    """Issue ids from 'issue_ids' (list or string) and/or 'issue_id'."""
    raw: Any = payload.get("issue_ids") or []
    ids: List[str] = [raw] if isinstance(raw, str) else list(raw)
    if payload.get("issue_id"):
        ids.append(payload["issue_id"])

    return [str(i) for i in ids]


@app.get("/api/instance/<instance_id>")
def api_instance_detail(instance_id: str):
    """Full state of a tracked instance: items (with dims and lifecycle),
    issues and activity window."""
    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        payload: Dict[str, Any] = {
            "instance_id": instance_id,
            "path": str(doc.path),
            "title": doc.title,
            "items": [dict(item) for item in doc.items],
            "issues": [dict(issue) for issue in doc.issues],
            "strategies": list(doc.strategies),
            "working": _working_issues(instance_id),
        }
    payload["activity_window_seconds"] = ACTIVITY_WINDOW_SECONDS
    return jsonify(payload)


@app.get("/api/dashboard")
def api_dashboard():
    """Per-session state for the Dashboard tab: items, issues, active agents."""
    cutoff: float = time.time() - ACTIVITY_WINDOW_SECONDS
    with _lock:
        docs: List[TrackedDocument] = list(_instances.values())
        sessions: List[Dict[str, Any]] = []
        for doc in docs:
            analysed: int = sum(1 for i in doc.items
                                if i["status"] in ("analysed", "fixing", "done"))
            open_issues: int = sum(1 for i in doc.issues if i["status"] == "open")
            active: Dict[str, Any] = {}
            for issue_id, claim in _working_issues(doc.instance_id).items():
                entry = active.setdefault(claim["agent"], {
                    "issues": [],
                    "active": True,
                    "last_seen": _agent_last_seen.get(claim["agent"], 0.0),
                })
                entry["issues"].append(issue_id)
            sessions.append({
                "instance_id": doc.instance_id,
                "title": doc.title,
                "path": str(doc.path),
                "items_total": len(doc.items),
                "items_analysed": analysed,
                "issues_open": open_issues,
                "issues_total": len(doc.issues),
                "agents": active,
            })
    return jsonify({"sessions": sessions,
                    "activity_window_seconds": ACTIVITY_WINDOW_SECONDS})


@app.get("/api/instance/<instance_id>/html")
def api_instance_html(instance_id: str):
    """Freshly rendered HTML of a tracked instance (for GUI auto-refresh)."""
    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        html: str = doc.render_html()
        items: int = len(doc.items)
        issues: int = len(doc.issues)
    return jsonify({"html": html, "items": items, "issues": issues})


@app.get("/api/health")
def api_health():
    """Liveness probe used by the CLI auto-start logic; also carries the
    friendly title of every tracked run, shown by the GUI beside the dropdown."""
    with _lock:
        ids: List[str] = list(_instances.keys())
        titles: Dict[str, str] = {iid: _instances[iid].title for iid in ids}
        next_id: str = f"R{_issue_counter + 1}"
    return jsonify({"status": "ok", "tracked_instances": ids, "titles": titles, "next_issue_id": next_id})


@app.post("/api/instance/track")
def api_track():
    """Track a review instance. Path is relative to the Flask cwd."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    raw_path: str = payload.get("path", "")
    if not raw_path:
        return jsonify({"error": "path is required"}), 400

    path: Path = Path(raw_path) if Path(raw_path).is_absolute() \
        else (SCRIPT_DIR / raw_path).resolve()
    if not path.is_file():
        return jsonify({"error": f"file not found: {path}"}), 404

    instance_id: str = payload.get("instance_id") or path.stem
    with _lock:
        if instance_id in _instances:
            return jsonify({"error": f"instance already tracked: {instance_id}"}), 409
        doc = TrackedDocument(instance_id, path)
        try:
            doc.load()
        except (OSError, ValueError) as exc:
            return jsonify({"error": f"cannot read document: {exc}"}), 500
        _instances[instance_id] = doc
        _save_tracked()
        _refresh_issue_counter()

    return jsonify({"instance_id": instance_id, "items": len(doc.items)}), 201


def _save_tracked() -> None:
    """Remember which checklists are tracked, for the next start. Call with _lock held."""
    if _state_file is None:
        return
    tracked: Dict[str, str] = {instance_id: str(doc.path) for instance_id, doc in _instances.items()}
    try:
        _state_file.parent.mkdir(parents=True, exist_ok=True)
        _state_file.write_text(json.dumps(tracked, indent=2), encoding="utf-8")
    except OSError as error:
        logger.warning("Tracked checklists not saved to %s: %s", _state_file, error)


def _restore_tracked() -> None:
    """Track again what the previous server tracked. A checklist that is gone or
    cannot be read is skipped."""
    if _state_file is None or not _state_file.is_file():
        return
    try:
        tracked: Dict[str, str] = json.loads(_state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("Tracked checklists not restored from %s: %s", _state_file, error)
        return

    with _lock:
        for instance_id, raw_path in tracked.items():
            doc = TrackedDocument(instance_id, Path(raw_path))
            try:
                doc.load()
                _instances[instance_id] = doc
            except (OSError, ValueError) as error:
                logger.warning("Checklist %s not restored from %s: %s", instance_id, raw_path, error)


@app.post("/api/instance/untrack")
def api_untrack():
    """Stop tracking an instance; ownership returns to agent/user."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    with _lock:
        removed: Optional[TrackedDocument] = _instances.pop(instance_id, None)
        if removed is not None:
            _save_tracked()
            _refresh_issue_counter()
    if removed is None:
        return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
    return jsonify({"instance_id": instance_id, "untracked": True})


@app.post("/api/issue/add")
def api_issue_add():
    """Add an item issue to a tracked instance."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    required: List[str] = ("item", "severity", "where", "scenario", "why", "fix", "agent")
    missing: List[str] = [k for k in required if not payload.get(k)]
    if missing:
        return jsonify({"error": f"missing fields: {missing}"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404

        clean_documents, missing_documents = _normalize_documents(payload.get("documents"))
        if missing_documents:
            return jsonify({"error": f"documents not found: {', '.join(missing_documents)}"}), 400
        issue: Dict[str, Any] = {
            # The cached highest number of the tracked runs, plus one: a number is never
            # handed out twice, across runs and after a deletion
            "id": _next_issue_id(),
            "item": payload["item"],
            "severity": payload["severity"],
            "where": _normalize_where(payload["where"]),
            "title": _one_line(payload.get("title")),
            "scenario": payload["scenario"],
            "why": payload["why"],
            "fix": payload["fix"],
            "recommendation": payload.get("recommendation", "fix"),
            "agent": payload["agent"],
            "status": "open",
            "documents": clean_documents,
        }
        doc.issues.append(issue)
        _sync_item_row(doc, issue)
        _rewrite_summary_table(doc)
        _upsert_issue_detail(doc, issue)

    return jsonify(issue), 201


@app.post("/api/docs/set")
def api_docs_set():
    """Set, add to or remove the review documents of an item or an issue."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    target: str = payload.get("target", "")
    target_id: str = str(payload.get("id", ""))
    mode: str = payload.get("mode", "set")
    if target not in ("item", "issue") or mode not in ("set", "add", "remove"):
        return jsonify({"error": "target must be item or issue; mode set, add or remove"}), 400
    clean, missing = _normalize_documents(payload.get("documents"))
    if missing and mode != "remove":
        return jsonify({"error": f"documents not found: {', '.join(missing)}"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        holder: Optional[Dict[str, Any]] = None
        if target == "item":
            holder = next((i for i in doc.items if i["number"] == target_id), None)
        if target == "issue":
            holder = next((i for i in doc.issues if i["id"] == target_id), None)
        if holder is None:
            return jsonify({"error": f"no {target} {target_id} in {instance_id}"}), 404
        current: List[str] = list(holder.get("documents") or [])
        updated: List[str] = current
        if mode == "set":
            updated = clean
        if mode == "add":
            updated = current + [d for d in clean if d not in current]
        if mode == "remove":
            updated = [d for d in current if d not in clean]
        holder["documents"] = updated
        if target == "issue":
            _upsert_issue_detail(doc, holder)
        _rewrite_summary_table(doc)

    return jsonify({"target": target, "id": target_id, "documents": updated}), 200


@app.post("/api/issue/update")
def api_issue_update():
    """Update an existing item issue (details, fix, verification)."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404

        for field in ("severity", "scenario", "why", "fix", "status", "recommendation"):
            if payload.get(field):
                issue[field] = payload[field]
        if payload.get("where"):
            issue["where"] = _normalize_where(payload["where"])
        if payload.get("title"):
            issue["title"] = _one_line(payload["title"])

        _release_if_closed(instance_id, issue)
        _sync_item_row(doc, issue)
        _rewrite_summary_table(doc)
        _upsert_issue_detail(doc, issue)

    return jsonify(issue)


@app.post("/api/issue/decide")
def api_issue_decide():
    """Record a human user decision on an issue (e.g. 'reject', 'defer',
    'accept'). The decision is stored verbatim with the decider name and a
    UTC timestamp, and appended to the detail entry's Recommendation line,
    so the .md keeps an auditable trail."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")
    decision: str = (payload.get("decision") or "").strip()
    decided_by: str = (payload.get("decided_by") or "").strip()
    if not issue_id:
        return jsonify({"error": "issue_id is required"}), 400
    if not decision:
        return jsonify({"error": "decision is required"}), 400
    if not decided_by:
        return jsonify({"error": "decided_by (the user recording the "
                                 "decision) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404

        timestamp: str = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        entry: str = f"{decision} by {decided_by} on {timestamp}"
        issue["decision"] = entry
        # Rejecting or deferring an issue closes it: the user decision is
        # authoritative and no further fix is expected for this run.
        # Deferring is kept distinct from rejecting ('deferred' status) so the
        # GUI board can show a separate Deferred column.
        decision_lower: str = decision.lower()
        if decision_lower.startswith("defer"):
            issue["recommendation"] = "defer"
            issue["status"] = "deferred"
        elif decision_lower.startswith(("reject", "don't fix",
                                        "won't fix", "wont fix")):
            issue["recommendation"] = "don't fix"
            issue["status"] = "won't fix"
        elif decision_lower.startswith(("accept", "will fix")):
            issue["recommendation"] = "fix"
            issue["status"] = "fix planned"
        elif decision_lower.startswith("reopen"):
            issue["status"] = "open"
        _release_if_closed(instance_id, issue)
        _sync_item_row(doc, issue)
        _rewrite_summary_table(doc)
        _upsert_issue_detail(doc, issue)

        result: Dict[str, Any] = dict(issue)
        result["decision_entry"] = entry
    return jsonify(result)


@app.post("/api/issue/delete")
def api_issue_delete():
    """Delete a closed issue (fixed, won't fix, deferred) for good: its summary
    reference, its detail entry with decisions and comments, and any claim. The
    id is not handed out again while a higher one exists. A person's cleanup of
    the board: who asked is logged, and the .md keeps no trace of the issue."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")
    deleted_by: str = " ".join(str(payload.get("deleted_by") or "").split())
    if not issue_id:
        return jsonify({"error": "issue_id is required"}), 400
    if not deleted_by:
        return jsonify({"error": "deleted_by (the person who asked for the "
                                 "deletion) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404
        if str(issue.get("status", "")).strip().lower() not in _CLOSED_STATUSES:
            return jsonify({"error": f"issue {issue_id} is {issue.get('status')}: only a closed "
                                     f"issue ({', '.join(_CLOSED_STATUSES)}) can be deleted"}), 409

        doc.issues.remove(issue)
        _working.pop((instance_id, issue_id), None)
        _sync_item_row(doc, issue)
        item: Optional[Dict[str, str]] = next(
            (i for i in doc.items if i["number"] == str(issue["item"])), None)
        if item is not None and not item["findings"].strip():
            item["findings"] = "—"
        _rewrite_summary_table(doc)
        detail_removed: bool = _remove_issue_detail(doc, issue_id)
        logger.info("Issue %s of %s deleted by %s (status %s, detail entry removed: %s)",
                    issue_id, instance_id, deleted_by, issue.get("status"), detail_removed)

    return jsonify({"instance_id": instance_id, "issue_id": issue_id, "deleted": True,
                    "detail_removed": detail_removed})


@app.post("/api/issue/comment")
def api_issue_comment():
    """Add a free-text comment from a person to an issue, e.g. "fix it, but
    in this way". Comments are an append-only thread stored as `Comment`
    lines in the issue's detail entry, so agents reading the checklist or the
    API see them. A comment never changes the issue status."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")
    text: str = " ".join(str(payload.get("comment") or "").split())
    author: str = " ".join(str(payload.get("author") or "").split())
    if not issue_id:
        return jsonify({"error": "issue_id is required"}), 400
    if not text:
        return jsonify({"error": "comment is required"}), 400
    if not author:
        return jsonify({"error": "author (who writes the comment) is "
                                 "required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404

        timestamp: str = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        comments: List[Dict[str, str]] = issue.setdefault("comments", [])
        comments.append({"text": text, "author": author, "at": timestamp})
        _upsert_issue_detail(doc, issue)

        result: Dict[str, Any] = dict(issue)
    return jsonify(result)


@app.post("/api/issue/comment/edit")
def api_issue_comment_edit():
    """Correct the text of one existing comment (an encoding artifact from a
    paste, for example). The comment keeps its position, author and time; only
    the text is rewritten and the editor is logged. This is the single
    exception to the append-only thread, and it never changes the issue
    status."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")
    text: str = " ".join(str(payload.get("comment") or "").split())
    editor: str = " ".join(str(payload.get("edited_by") or "").split())
    try:
        index: int = int(payload.get("index", -1))
    except (TypeError, ValueError):
        index = -1
    if not issue_id:
        return jsonify({"error": "issue_id is required"}), 400
    if not text:
        return jsonify({"error": "comment is required"}), 400
    if not editor:
        return jsonify({"error": "edited_by (who corrects the comment) is "
                                 "required"}), 400
    if index < 1:
        return jsonify({"error": "index (1-based position of the comment) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404
        comments: List[Dict[str, str]] = issue.get("comments") or []
        if index > len(comments):
            return jsonify({"error": f"issue {issue_id} has {len(comments)} comment(s), "
                                     f"no comment {index}"}), 404

        comment: Dict[str, str] = comments[index - 1]
        comment["text"] = text
        _upsert_issue_detail(doc, issue)

        result: Dict[str, Any] = dict(issue)
    logger.info("Comment %d of %s %s corrected by %s", index, instance_id, issue_id, editor)
    return jsonify(result)


@app.post("/api/issue/comment/delete")
def api_issue_comment_delete():
    """Remove one comment from an issue, only on a person's request. It never
    changes the issue status."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    issue_id: str = payload.get("issue_id", "")
    deleted_by: str = " ".join(str(payload.get("deleted_by") or "").split())
    try:
        index: int = int(payload.get("index", -1))
    except (TypeError, ValueError):
        index = -1
    if not issue_id:
        return jsonify({"error": "issue_id is required"}), 400
    if not deleted_by:
        return jsonify({"error": "deleted_by (who asked for the deletion) is "
                                 "required"}), 400
    if index < 1:
        return jsonify({"error": "index (1-based position of the comment) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        issue: Optional[Dict[str, Any]] = next(
            (i for i in doc.issues if i["id"] == issue_id), None)
        if issue is None:
            return jsonify({"error": f"issue not found: {issue_id}"}), 404
        comments: List[Dict[str, str]] = issue.get("comments") or []
        if index > len(comments):
            return jsonify({"error": f"issue {issue_id} has {len(comments)} comment(s), "
                                     f"no comment {index}"}), 404

        del comments[index - 1]
        _upsert_issue_detail(doc, issue)

        result: Dict[str, Any] = dict(issue)
    logger.info("Comment %d of %s %s deleted by %s", index, instance_id, issue_id, deleted_by)
    return jsonify(result)


@app.post("/api/issue/status")
def api_issue_status():
    """Set the status of an instance item issue (open/fixed) or of an item."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    status: str = payload.get("status", "")
    if not status:
        return jsonify({"error": "status is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        warnings: List[str] = []
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404

        issue_id: str = payload.get("issue_id", "")
        if issue_id:
            issue: Optional[Dict[str, Any]] = next(
                (i for i in doc.issues if i["id"] == issue_id), None)
            if issue is None:
                return jsonify({"error": f"issue not found: {issue_id}"}), 404
            issue["status"] = status
            _release_if_closed(instance_id, issue)
            _sync_item_row(doc, issue)
            _upsert_issue_detail(doc, issue)
        else:
            item_number: str = str(payload.get("item", ""))
            item: Optional[Dict[str, str]] = next(
                (i for i in doc.items if i["number"] == item_number), None)
            if item is None:
                return jsonify({"error": f"item not found: {item_number}"}), 404

            # Optional dimension check in the same call: --dims corr,sec --result analysed
            dims_payload: List[str] = payload.get("dims") or []
            dim_result: str = payload.get("result", "analysed")
            if dim_result not in _DIM_RESULTS:
                return jsonify({"error": f"result must be one of {_DIM_RESULTS}"}), 400
            valid_codes: List[str] = [code for code, _ in DIMENSIONS]
            unknown_dims: List[str] = [d for d in dims_payload if d not in valid_codes]
            if unknown_dims:
                return jsonify({"error": f"unknown dimension codes: {unknown_dims}; "
                                         f"valid: {valid_codes}"}), 400
            for dim in dims_payload:
                item["dims"][dim] = dim_result

            # 'analysed' requires all six dimensions analysed or recorded as findings.
            if status == "analysed":
                pending_titles: List[str] = _pending_dims(item["dims"])
                if pending_titles:
                    return jsonify({"error": f"cannot mark analysed: dimensions "
                                             f"still pending: {pending_titles}; use "
                                             f"set-dims or --dims/--result first"}), 409

            # A transient 'finding' marker must end as 'analysed' once the item
            # closes: the finding itself is visible via the Findings cell, not
            # via the dimension state. Warn when no issue exists for the item.
            if status == "analysed":
                recorded_items = {str(i.get("item")) for i in doc.issues}
                for dim, title in DIMENSIONS:
                    if item["dims"].get(dim) == "finding":
                        item["dims"][dim] = "analysed"
                        if item_number not in recorded_items:
                            warnings.append(f"dimension {title} was marked 'finding' "
                                            f"but no issue is recorded for item "
                                            f"{item_number}; resolved to 'analysed'")

            item["status"] = status
            if payload.get("agent") is not None:
                item["agent"] = payload["agent"] or "—"
            item["open_issues"] = _pill_for_item(doc, item_number)

        _rewrite_summary_table(doc)

    return jsonify({"instance_id": instance_id, "status": status,
                    "warnings": warnings})


@app.post("/api/item/dims")
def api_item_dims():
    """Set the review-core dimension states of an item (Dims column)."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    item_number: str = str(payload.get("item", ""))
    dims: List[str] = payload.get("dims") or []
    result: str = payload.get("result", "analysed")
    if result not in _DIM_RESULTS:
        return jsonify({"error": f"result must be one of {_DIM_RESULTS}"}), 400
    valid_codes: List[str] = [code for code, _ in DIMENSIONS]
    unknown: List[str] = [d for d in dims if d not in valid_codes]
    if unknown:
        return jsonify({"error": f"unknown dimension codes: {unknown}; "
                                 f"valid: {valid_codes}"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        item: Optional[Dict[str, str]] = next(
            (i for i in doc.items if i["number"] == item_number), None)
        if item is None:
            return jsonify({"error": f"item not found: {item_number}"}), 404

        states: Dict[str, str] = item["dims"]
        for dim in dims:
            states[dim] = result
        item["dims"] = states
        _rewrite_summary_table(doc)

    return jsonify({"item": item_number, "dims": states})


@app.post("/api/issue/work")
def api_issue_work():
    """An agent announces the issues it is working on now (repeat the call as
    a heartbeat). All-or-nothing: an issue held by another active agent gives
    409 and nothing is claimed."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    agent: str = (payload.get("agent") or "").strip()
    ids: List[str] = _issue_ids_from(payload)
    if not agent:
        return jsonify({"error": "agent name is required"}), 400
    if not ids:
        return jsonify({"error": "issue_id or issue_ids is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        by_id: Dict[str, Dict[str, Any]] = {i["id"]: i for i in doc.issues}
        unknown: List[str] = [i for i in ids if i not in by_id]
        if unknown:
            return jsonify({"error": f"issue not found: {unknown}"}), 404
        closed: List[str] = [i for i in ids if str(by_id[i]["status"]).lower()
                             in _CLOSED_STATUSES]
        if closed:
            return jsonify({"error": f"issue already closed: {closed}"}), 409
        held: Dict[str, Dict[str, Any]] = _working_issues(instance_id)
        conflicts: Dict[str, str] = {i: held[i]["agent"] for i in ids
                                     if i in held and held[i]["agent"] != agent}
        if conflicts:
            return jsonify({"error": f"already being worked on: {conflicts}"}), 409

        now: float = time.time()
        _agent_last_seen[agent] = now
        for issue_id in ids:
            claim = held.get(issue_id)
            since: float = claim["since"] if claim else now
            _working[(instance_id, issue_id)] = {"agent": agent, "since": since}

    return jsonify({"agent": agent, "working": ids})


@app.post("/api/issue/release")
def api_issue_release():
    """An agent stops working on issues: the given ones, or all of its own
    ('all': true). Only the agent's own claims are released."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    agent: str = (payload.get("agent") or "").strip()
    ids: List[str] = _issue_ids_from(payload)
    release_all: bool = bool(payload.get("all"))
    if not agent:
        return jsonify({"error": "agent name is required"}), 400
    if not ids and not release_all:
        return jsonify({"error": "issue_id, issue_ids or all is required"}), 400

    released: List[str] = []
    with _lock:
        for key, claim in list(_working.items()):
            mine: bool = key[0] == instance_id and claim["agent"] == agent
            if mine and (release_all or key[1] in ids):
                del _working[key]
                released.append(key[1])

    return jsonify({"agent": agent, "released": released})


@app.post("/api/agents/reset")
def api_agents_reset():
    """Delete all agent attribution of ONE run: the Agent column of every item
    and the 'Reported by' of every issue become '—', and the run's working
    claims are cleared. Other tracked runs are never touched."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    if not instance_id:
        return jsonify({"error": "instance_id is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404

        items_cleared: int = 0
        issues_cleared: int = 0
        for item in doc.items:
            if item["agent"] not in ("—", ""):
                item["agent"] = "—"
                items_cleared += 1
        for issue in doc.issues:
            if issue["agent"] not in ("—", ""):
                issue["agent"] = "—"
                issues_cleared += 1
                _upsert_issue_detail(doc, issue)
        _rewrite_summary_table(doc)
        claims_cleared: int = 0
        for key in [k for k in _working if k[0] == instance_id]:
            del _working[key]
            claims_cleared += 1

    return jsonify({"instance_id": instance_id,
                    "items_cleared": items_cleared,
                    "issues_cleared": issues_cleared,
                    "claims_cleared": claims_cleared})


@app.post("/api/items/move")
def api_items_move():
    """Move items with all their issues from one tracked run to another, keeping
    item numbers and issue ids (comments and decisions travel with the issues).
    The target is a tracked run, or a new one: give create_file and label. A
    person's reorganisation of the runs, so moved_by (who asked) is required.
    dry_run only checks and reports what would move."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    moved_by: str = " ".join(str(payload.get("moved_by") or "").split())
    raw_items: Any = payload.get("items") or []
    if isinstance(raw_items, (str, int)):
        raw_items = [raw_items]
    numbers: List[str] = list(dict.fromkeys(str(n).strip() for n in raw_items if str(n).strip()))
    if not numbers:
        return jsonify({"error": "items (the item numbers to move) is required"}), 400
    if not moved_by:
        return jsonify({"error": "moved_by (the person who asked for the move) is required"}), 400
    if not payload.get("target_id"):
        return jsonify({"error": "target_id is required"}), 400

    create_path: Optional[Path] = None
    raw_file: str = str(payload.get("create_file") or "")
    if raw_file:
        create_path = Path(raw_file) if Path(raw_file).is_absolute() else (SCRIPT_DIR / raw_file).resolve()

    with _lock:
        result, status = _move_items(
            payload.get("instance_id", ""), str(payload["target_id"]), numbers, moved_by, create_path,
            " ".join(str(payload.get("label") or "").split()),
            " ".join(str(payload.get("scope") or "").split()),
            bool(payload.get("dry_run")))
    return jsonify(result), status


# --- Renumbering for uniqueness ------------------------------------------

_NUMBERED_ID_RE: "re.Pattern[str]" = re.compile(r"^([A-Za-z]+)(\d+)$")
_RUN_LOG_HEADING_RE: "re.Pattern[str]" = re.compile(r"^## [^\n]*Run log[^\n]*$", re.MULTILINE)
_LEVEL_2_HEADING_RE: "re.Pattern[str]" = re.compile(r"^## ", re.MULTILINE)


def find_duplicate_ids(runs: List[Tuple[str, List[str]]]) -> Dict[str, List[str]]:
    """Issue ids that occur more than once in the group, each with the run id of
    every occurrence (a run that holds the id twice is listed twice)."""
    homes: Dict[str, List[str]] = {}
    for run_id, issue_ids in runs:
        for issue_id in issue_ids:
            homes.setdefault(issue_id, []).append(run_id)
    duplicates: Dict[str, List[str]] = {}
    for issue_id, occurrences in homes.items():
        if len(occurrences) > 1:
            duplicates[issue_id] = occurrences
    return duplicates


def _free_id(issue_id: str, used: Set[str], counters: Dict[str, int]) -> str:
    """The replacement for a duplicate id. XNNN takes the next number after the
    highest NNN of its letters in the group (the width of NNN is kept). Any other
    id gets .MM appended, MM = 01, 02, ... The first candidate not in use wins."""
    new_id: str = ""
    numbered: Optional["re.Match[str]"] = _NUMBERED_ID_RE.match(issue_id)
    if numbered is not None:
        prefix: str = numbered.group(1)
        width: int = len(numbered.group(2))
        number: int = counters.get(prefix, 0) + 1
        while f"{prefix}{number:0{width}d}" in used:
            number += 1
        new_id = f"{prefix}{number:0{width}d}"
        counters[prefix] = number
    else:
        sequence: int = 1
        while f"{issue_id}.{sequence:02d}" in used:
            sequence += 1
        new_id = f"{issue_id}.{sequence:02d}"
    used.add(new_id)
    return new_id


def plan_unique_ids(runs: List[Tuple[str, List[str]]],
                    reserved: Optional[Set[str]] = None) -> Dict[str, Dict[str, str]]:
    """The deterministic renumbering for uniqueness of a group of runs, given in
    run-id order, each with its issue ids in document order. The first occurrence
    of an id keeps it; every later occurrence gets a new id from _free_id. The ids
    in reserved (the ids of every tracked run, outside the group too) are never
    handed out. Returns only the changes, per run: {run id: {old id: new id}}."""
    used: Set[str] = set(reserved or set())
    counters: Dict[str, int] = {}
    for _run_id, issue_ids in runs:
        for issue_id in issue_ids:
            used.add(issue_id)
            numbered: Optional["re.Match[str]"] = _NUMBERED_ID_RE.match(issue_id)
            if numbered is not None:
                prefix: str = numbered.group(1)
                counters[prefix] = max(counters.get(prefix, 0), int(numbered.group(2)))
    seen: Set[str] = set()
    changes: Dict[str, Dict[str, str]] = {}
    for run_id, issue_ids in runs:
        changes[run_id] = {}
        for issue_id in issue_ids:
            if issue_id in seen:
                new_id: str = _free_id(issue_id, used, counters)
                changes[run_id][issue_id] = new_id
                seen.add(new_id)
            else:
                seen.add(issue_id)
    return {run_id: change for run_id, change in changes.items() if change}


def rewrite_ids(text: str, mapping: Dict[str, str]) -> str:
    """Replace whole issue ids (old -> new) in the text. An id is not matched inside
    a longer token, and R3 does not match the start of R3.01 or R30."""
    rewritten: str = text
    if mapping:
        alternatives: str = "|".join(re.escape(old) for old in sorted(mapping, key=len, reverse=True))
        pattern: "re.Pattern[str]" = re.compile(r"(?<![A-Za-z0-9_.-])(" + alternatives + r")(?![A-Za-z0-9]|\.\d)")
        rewritten = pattern.sub(lambda match: mapping[match.group(1)], text)
    return rewritten


def rewrite_ids_outside_run_log(text: str, mapping: Dict[str, str]) -> str:
    """rewrite_ids everywhere except the '## ... Run log' chapter: the Run log is
    history, so the old ids stay there, as the rename of a run keeps them."""
    rewritten: str = rewrite_ids(text, mapping)
    log_heading: Optional["re.Match[str]"] = _RUN_LOG_HEADING_RE.search(text)
    if log_heading is not None:
        next_heading: Optional["re.Match[str]"] = _LEVEL_2_HEADING_RE.search(text, log_heading.end())
        log_end: int = next_heading.start() if next_heading is not None else len(text)
        rewritten = (rewrite_ids(text[:log_heading.start()], mapping)
                     + text[log_heading.start():log_end]
                     + rewrite_ids(text[log_end:], mapping))
    return rewritten


def _write_renumbering(changes: Dict[str, Dict[str, str]], pattern: str,
                       renumbered_by: str) -> Tuple[List[str], Optional[str]]:
    """Rewrite the changed runs outside their Run logs and add a Run log row to
    each. A failed write puts every checklist back as it was. The caller holds
    _lock. Returns the runs written and the failure text, or None."""
    today: str = time.strftime("%Y-%m-%d", time.gmtime())
    snapshots: Dict[Path, str] = {}
    written: List[str] = []
    failure: Optional[str] = None
    try:
        for run_id in changes:
            path: Path = _instances[run_id].path
            snapshots[path] = path.read_text(encoding="utf-8")
        for run_id, mapping in changes.items():
            doc: TrackedDocument = _instances[run_id]
            text: str = rewrite_ids_outside_run_log(snapshots[doc.path], mapping)
            pairs: str = ", ".join(f"{old} -> {new}" for old, new in mapping.items())
            row: str = (f"| {today} | Renumber | {len(mapping)} issue(s) | "
                        f"{renumbered_by}: {pairs}; unique across {pattern} |")
            text, _logged = _append_run_log(text, row)
            doc.path.write_text(text, encoding="utf-8")
            written.append(run_id)
    except Exception as error:
        logger.exception("Renumbering for uniqueness of %s failed; undoing it", pattern)
        for path, text in snapshots.items():
            path.write_text(text, encoding="utf-8")
        written = []
        failure = f"renumbering failed and was undone: {error}"
    if failure is None:
        for run_id in written:
            _instances[run_id].load()
    return written, failure


def _renumber_unique(pattern: str, renumbered_by: str, dry_run: bool) -> Tuple[Dict[str, Any], int]:
    """Check the tracked runs matching the wildcard for duplicate issue ids and,
    unless dry_run, renumber them so every id is unique across the group (see
    plan_unique_ids). Nothing is written while an issue of a matched run is claimed
    or an id occurs twice in one run: the report says why. The caller holds _lock."""
    matched: List[str] = sorted(i for i in _instances if fnmatch.fnmatchcase(i, pattern))
    report: Dict[str, Any] = {"pattern": pattern, "runs": matched, "dry_run": dry_run}
    status: int = 200
    if not matched:
        report["error"] = f"no tracked run matches {pattern}"
        status = 404
    else:
        runs: List[Tuple[str, List[str]]] = [
            (instance_id, [str(issue["id"]) for issue in _instances[instance_id].issues])
            for instance_id in matched]
        duplicates: Dict[str, List[str]] = find_duplicate_ids(runs)
        every_id: Set[str] = {str(i["id"]) for doc in _instances.values() for i in doc.issues}
        changes: Dict[str, Dict[str, str]] = plan_unique_ids(runs, reserved=every_id)
        claimed: Dict[str, List[str]] = {}
        for instance_id in matched:
            held: List[str] = sorted(_working_issues(instance_id))
            if held:
                claimed[instance_id] = held
        repeated: List[str] = [run_id for run_id, ids in runs if len(ids) != len(set(ids))]
        blocked: bool = bool(changes) and (bool(claimed) or bool(repeated))
        report.update({"clean": not duplicates, "duplicates": duplicates, "changes": changes,
                       "claimed": claimed, "repeated_in_run": repeated, "blocked": blocked,
                       "written": []})
        if blocked and not dry_run:
            report["error"] = ("nothing is renumbered: "
                               + ("issues are being worked on: " + json.dumps(claimed) if claimed else "")
                               + ("an id occurs twice in one run: " + ", ".join(repeated) if repeated else "")
                               + " (release, fix or wait, then renumber)")
            status = 409
        elif not dry_run and changes:
            written, failure = _write_renumbering(changes, pattern, renumbered_by)
            _refresh_issue_counter()
            report["written"] = written
            if failure is not None:
                report["error"] = failure
                status = 500
    return report, status


@app.post("/api/issues/renumber")
def api_issues_renumber():
    """Check the tracked runs matching a wildcard (for example '2026.12.21-*') for
    duplicate issue ids and, unless dry_run, renumber them so that every id is
    unique across the group. dry_run only reports the duplicates, the conflicts and
    the changes that would be made. renumbered_by (who asked) is required to write."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    pattern: str = " ".join(str(payload.get("pattern") or "").split())
    renumbered_by: str = " ".join(str(payload.get("renumbered_by") or "").split())
    dry_run: bool = bool(payload.get("dry_run"))
    if not pattern:
        return jsonify({"error": "pattern (a wildcard over run ids, e.g. 2026.12.21-*) is required"}), 400
    if not dry_run and not renumbered_by:
        return jsonify({"error": "renumbered_by (the person who asked for the renumbering) is required"}), 400
    with _lock:
        result, status = _renumber_unique(pattern, renumbered_by, dry_run)
    return jsonify(result), status


# --- Moving single issues into an item of another run -----------------------

def _find_issue_holder(issue_id: str, target_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The tracked run (other than the target) that holds issue_id, with the issue dict."""
    holder: Optional[Tuple[str, Dict[str, Any]]] = None
    for instance_id, doc in _instances.items():
        if instance_id != target_id and holder is None:
            match: Optional[Dict[str, Any]] = next((i for i in doc.issues if i["id"] == issue_id), None)
            if match is not None:
                holder = (instance_id, match)
    return holder


def _refresh_item_rows(doc: TrackedDocument) -> None:
    """Recompute the Findings cell and the pill of every item row from the issues."""
    for item in doc.items:
        ids: List[str] = [i["id"] for i in _item_issues(doc.issues, item["number"])]
        item["findings"] = ", ".join(ids) if ids else "—"
        item["open_issues"] = _pill_for_item(doc, item["number"])


def _move_issues(issue_ids: List[str], target_id: str, target_item: str, moved_by: str,
                 dry_run: bool) -> Tuple[Dict[str, Any], int]:
    """Move single issues, with their comments and decisions and their ids kept, from
    the tracked runs that hold them into an existing item of the target run. Each
    moved issue takes the target item number. Everything is checked first; a failed
    write puts every checklist back as it was. The caller holds _lock."""
    target: Optional[TrackedDocument] = _instances.get(target_id)
    if target is None:
        return {"error": f"instance not tracked: {target_id}"}, 404
    if not any(item["number"] == target_item for item in target.items):
        return {"error": f"item {target_item} does not exist in {target_id}: add it first"}, 404
    holders: List[Tuple[str, Dict[str, Any]]] = []
    for issue_id in issue_ids:
        holder: Optional[Tuple[str, Dict[str, Any]]] = _find_issue_holder(issue_id, target_id)
        if holder is None:
            return {"error": f"issue not found in any tracked run: {issue_id}"}, 404
        if any(i["id"] == issue_id for i in target.issues):
            return {"error": f"{target_id} already has issue {issue_id}"}, 409
        if issue_id in _working_issues(holder[0]):
            return {"error": f"issue {issue_id} is being worked on in {holder[0]} (release or wait, then move)"}, 409
        holders.append(holder)

    plan: Dict[str, Any] = {"target": target_id, "item": target_item, "dry_run": dry_run,
                            "moves": [{"issue": issue["id"], "from": source_id, "from_item": str(issue["item"])}
                                      for source_id, issue in holders]}
    if dry_run:
        return plan, 200

    today: str = time.strftime("%Y-%m-%d", time.gmtime())
    sources: Dict[str, TrackedDocument] = {source_id: _instances[source_id] for source_id, _ in holders}
    affected: List[TrackedDocument] = list(sources.values()) + [target]
    snapshots: Dict[Path, str] = {doc.path: doc.path.read_text(encoding="utf-8") for doc in affected}
    backups: Dict[str, Tuple[List[Dict[str, str]], List[Dict[str, Any]]]] = {
        doc.instance_id: (copy.deepcopy(doc.items), copy.deepcopy(doc.issues)) for doc in affected}
    origins: Dict[str, str] = {}
    removed_by_source: Dict[str, List[str]] = {source_id: [] for source_id in sources}
    for source_id, issue in holders:
        origins[issue["id"]] = f"{source_id} item {issue['item']}"
        removed_by_source[source_id].append(issue["id"])
        sources[source_id].issues = [i for i in sources[source_id].issues if i["id"] != issue["id"]]
        issue["item"] = target_item
    moved_issues: List[Dict[str, Any]] = [issue for _, issue in holders]
    target.issues = sorted(target.issues + moved_issues, key=lambda i: _number_of(i["id"]))
    for doc in affected:
        _refresh_item_rows(doc)
    warnings: List[str] = []
    try:
        for doc in affected:
            _rewrite_summary_table(doc)
        for source_id, ids in removed_by_source.items():
            doc = sources[source_id]
            doc.path.write_text(_remove_issue_entries(doc.path.read_text(encoding="utf-8"), ids), encoding="utf-8")
        target.path.write_text(_append_issue_entries(target.path.read_text(encoding="utf-8"), moved_issues),
                               encoding="utf-8")
        for doc in affected:
            if doc is target:
                ids_text: str = ", ".join(i["id"] for i in moved_issues)
                row: str = (f"| {today} | Move | {len(moved_issues)} issue(s) | {moved_by}: {ids_text} moved in "
                            f"from {', '.join(sources)} to item {target_item}; ids kept |")
            else:
                ids_text = ", ".join(removed_by_source[doc.instance_id])
                row = (f"| {today} | Move | {len(removed_by_source[doc.instance_id])} issue(s) | {moved_by}: "
                       f"{ids_text} moved to {target_id} item {target_item}; ids kept |")
            refreshed, doc_warnings = _refresh_management(doc.path.read_text(encoding="utf-8"), doc)
            refreshed, logged = _append_run_log(refreshed, row)
            if not logged:
                doc_warnings.append(f"{doc.instance_id}: no 'Run log' chapter, no row added")
            warnings += doc_warnings
            doc.path.write_text(refreshed, encoding="utf-8")
    except Exception as error:
        logger.exception("Move of issues %s to %s failed; undoing it", issue_ids, target_id)
        for path, text in snapshots.items():
            path.write_text(text, encoding="utf-8")
        for doc in affected:
            doc.items, doc.issues = backups[doc.instance_id]
        return {"error": f"move failed and was undone: {error}"}, 500

    for doc in affected:
        doc.load()
    logger.info("%s moved issues %s to %s item %s", moved_by, issue_ids, target_id, target_item)
    plan.update({"moved_by": moved_by, "moved": [i["id"] for i in moved_issues],
                 "origins": origins, "warnings": warnings})
    return plan, 200


@app.post("/api/issues/move")
def api_issues_move():
    """Move single issues (ids kept, comments and decisions included) from the
    tracked runs that hold them into an existing item of target_id. target_item is
    the item number in the target run; create it first with add-item. moved_by (who
    asked) is required. dry_run only checks and reports."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    raw_ids: Any = payload.get("issue_ids") or []
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    issue_ids: List[str] = list(dict.fromkeys(str(i).strip() for i in raw_ids if str(i).strip()))
    target_id: str = str(payload.get("target_id") or "").strip()
    target_item: str = str(payload.get("target_item") or "").strip()
    moved_by: str = " ".join(str(payload.get("moved_by") or "").split())
    dry_run: bool = bool(payload.get("dry_run"))
    if not issue_ids:
        return jsonify({"error": "issue_ids (the issues to move) is required"}), 400
    if not target_id or not target_item:
        return jsonify({"error": "target_id and target_item are required"}), 400
    if not dry_run and not moved_by:
        return jsonify({"error": "moved_by (the person who asked for the move) is required"}), 400
    with _lock:
        result, status = _move_issues(issue_ids, target_id, target_item, moved_by, dry_run)
    return jsonify(result), status


def _one_line(value: Any) -> str:
    """A value as one line of text that cannot break a table row."""
    return " ".join(str(value or "").replace("|", "/").split())


@app.post("/api/instance/refresh")
def api_instance_refresh():
    """Recompute the dashboard figures of the Management Summary (Items
    reviewed, Findings, Fixed) and the 'Target items count' from the current
    items and issues of the run, and write them into the checklist. For the
    summary of a run that was changed in bulk or by a person."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = str(payload.get("instance_id") or "")
    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        try:
            refreshed, warnings = _refresh_management(doc.path.read_text(encoding="utf-8"), doc)
            doc.path.write_text(refreshed, encoding="utf-8")
        except OSError as error:
            return jsonify({"error": f"cannot write the checklist: {error}"}), 500
        figures: Dict[str, str] = _management_lines(doc)

    return jsonify({"instance_id": instance_id, "figures": figures, "warnings": warnings})


@app.post("/api/item/add")
def api_item_add():
    """Add a review item (a pending row of the summary table) to a tracked run,
    for example a reminder to look at something later. The item number is
    chosen by the caller and must be free; the figures of the Management
    Summary and the Run log are updated. added_by (who asked) is required."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = str(payload.get("instance_id") or "")
    number: str = str(payload.get("number") or "").strip()
    title: str = _one_line(payload.get("title"))
    change: str = _one_line(payload.get("change")) or "—"
    added_by: str = _one_line(payload.get("added_by"))
    if not number.isdigit():
        return jsonify({"error": "number (the item number, digits only) is required"}), 400
    if not title:
        return jsonify({"error": "title (what the item reviews) is required"}), 400
    if not added_by:
        return jsonify({"error": "added_by (the person who asked for the item) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        if any(item["number"] == number for item in doc.items):
            return jsonify({"error": f"item {number} exists in {instance_id} already"}), 409

        snapshot: str = doc.path.read_text(encoding="utf-8")
        backup_items: List[Dict[str, str]] = copy.deepcopy(doc.items)
        today: str = time.strftime("%Y-%m-%d", time.gmtime())
        warnings: List[str] = []
        try:
            doc.items.append({"number": number, "item": title, "change": change, "status": "pending",
                              "agent": "—", "findings": "—", "open_issues": "—",
                              "dims": {code: "pending" for code, _ in DIMENSIONS}})
            doc.items.sort(key=lambda item: _number_of(item["number"]))
            _rewrite_summary_table(doc)
            refreshed, warnings = _refresh_management(doc.path.read_text(encoding="utf-8"), doc)
            refreshed, logged = _append_run_log(
                refreshed, f"| {today} | Add item | item {number} | {added_by}: {title} |")
            if not logged:
                warnings.append(f"{instance_id}: no 'Run log' chapter, no row added")
            doc.path.write_text(refreshed, encoding="utf-8")
        except Exception as error:
            logger.exception("Adding item %s to %s failed; undoing it", number, instance_id)
            doc.path.write_text(snapshot, encoding="utf-8")
            doc.items = backup_items
            return jsonify({"error": f"adding the item failed and was undone: {error}"}), 500

    logger.info("%s added item %s to %s", added_by, number, instance_id)
    return jsonify({"instance_id": instance_id, "number": number, "items": len(doc.items),
                    "warnings": warnings}), 201


_CHECKLIST_ID_ROW_RE = re.compile(r"^(\|\s*Checklist ID\s*\|\s*)(\S+)([ \t]*)\|", re.MULTILINE)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@app.post("/api/instance/rename")
def api_instance_rename():
    """Give a tracked run another id: the Checklist ID row of its metadata, the
    key the server tracks it under and the GUI address change; comments and
    older Run log rows keep the old id (they are history). Refused while an
    agent works on an issue of the run. renamed_by (who asked) is required."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = str(payload.get("instance_id") or "")
    new_id: str = str(payload.get("new_id") or "").strip()
    renamed_by: str = _one_line(payload.get("renamed_by"))
    if not renamed_by:
        return jsonify({"error": "renamed_by (the person who asked for the rename) is required"}), 400
    if not _RUN_ID_RE.match(new_id):
        return jsonify({"error": "new_id must start with a letter or digit and contain only letters, digits, '.', '_' and '-'"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        if new_id == instance_id:
            return jsonify({"error": "the new id is the old id"}), 400
        if new_id in _instances:
            return jsonify({"error": f"instance already tracked: {new_id}"}), 409
        claimed: List[str] = sorted(_working_issues(instance_id))
        if claimed:
            return jsonify({"error": f"issues {', '.join(claimed)} are being worked on (release or wait, then rename)"}), 409

        snapshot: str = doc.path.read_text(encoding="utf-8")
        match: Optional[re.Match] = _CHECKLIST_ID_ROW_RE.search(snapshot)
        if match is None:
            return jsonify({"error": "the checklist has no 'Checklist ID' row in its metadata"}), 409
        width: int = len(match.group(2)) + len(match.group(3))
        cell: str = new_id + " " * max(1, width - len(new_id))
        renamed: str = snapshot[:match.start(2)] + cell + "|" + snapshot[match.end():]
        today: str = time.strftime("%Y-%m-%d", time.gmtime())
        renamed, logged = _append_run_log(renamed, f"| {today} | Rename | all items | {renamed_by}: {instance_id} renamed to {new_id} |")
        try:
            doc.path.write_text(renamed, encoding="utf-8")
        except OSError as error:
            return jsonify({"error": f"cannot write the checklist: {error}"}), 500
        del _instances[instance_id]
        doc.instance_id = new_id
        _instances[new_id] = doc
        _save_tracked()

    logger.info("%s renamed %s to %s", renamed_by, instance_id, new_id)
    return jsonify({"instance_id": new_id, "old_id": instance_id, "run_log_row": logged})


_VERDICT_LINE_RE = re.compile(r"^(- \*\*Verdict\*\*:)[^\n]*$", re.MULTILINE)


@app.post("/api/instance/verdict")
def api_instance_verdict():
    """Write the verdict of a run: the '- **Verdict**:' line of its Management
    Summary (for example 'Ready to Merge, residual risks: ...'), and a Run log
    row. The text is the person's decision; set_by (who decided) is required."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = str(payload.get("instance_id") or "")
    verdict: str = _one_line(payload.get("verdict"))
    set_by: str = _one_line(payload.get("set_by"))
    if not verdict:
        return jsonify({"error": "verdict (the text of the verdict) is required"}), 400
    if not set_by:
        return jsonify({"error": "set_by (the person who decided the verdict) is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404
        snapshot: str = doc.path.read_text(encoding="utf-8")
        if _VERDICT_LINE_RE.search(snapshot) is None:
            return jsonify({"error": "the checklist has no '- **Verdict**:' line in its Management Summary"}), 409

        today: str = time.strftime("%Y-%m-%d", time.gmtime())
        written: str = _VERDICT_LINE_RE.sub(lambda match: f"{match.group(1)} {verdict}", snapshot, count=1)
        written, logged = _append_run_log(written, f"| {today} | Verdict | all items | {set_by}: verdict written |")
        try:
            doc.path.write_text(written, encoding="utf-8")
        except OSError as error:
            return jsonify({"error": f"cannot write the checklist: {error}"}), 500

    logger.info("%s set the verdict of %s", set_by, instance_id)
    return jsonify({"instance_id": instance_id, "verdict": verdict, "run_log_row": logged})


@app.post("/api/item/claim")
def api_item_claim():
    """An agent claims an item: status → 'analysis ongoing', Agent = name."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    instance_id: str = payload.get("instance_id", "")
    item_number: str = str(payload.get("item", ""))
    agent: str = payload.get("agent", "")
    if not agent:
        return jsonify({"error": "agent name is required"}), 400

    with _lock:
        doc: Optional[TrackedDocument] = _instances.get(instance_id)
        if doc is None:
            return jsonify({"error": f"instance not tracked: {instance_id}"}), 404

        item: Optional[Dict[str, str]] = next(
            (i for i in doc.items if i["number"] == item_number), None)
        if item is None:
            return jsonify({"error": f"item not found: {item_number}"}), 404
        if item["agent"] not in ("—", "", agent):
            return jsonify({"error": f"item {item_number} already claimed by "
                                     f"{item['agent']}"}), 409

        item["agent"] = agent
        if item["status"] == "pending":
            item["status"] = "analysis ongoing"
            item["dims"] = {dim: "pending" for dim, _ in DIMENSIONS}
        _rewrite_summary_table(doc)

    return jsonify(item)


def _a2a_public(message: Dict[str, Any]) -> Dict[str, Any]:
    """The externally visible form of a message (currently the whole dict)."""
    return dict(message)


def _a2a_after_id(raw: str) -> Optional[int]:
    """The `after` filter value of a non-empty raw string: a `7` or `M7`
    becomes its number, anything else None (rejected)."""
    try:
        value: int = int(raw.lstrip("#Mm"))
    except ValueError:
        return None

    return value


@app.post("/api/a2a/post")
def api_a2a_post():
    """Append an A2A message to the agent-to-agent log. `from` is the sending
    agent, `to` names its recipients (an empty list is a broadcast). The
    server assigns the next id and the timestamp; the message is kept in
    memory and in tmp/, and every agent's inbox (broadcasts + addressed
    messages) is served by GET /api/a2a/messages."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    agent: str = str(payload.get("from") or "").strip()
    msg_type: str = str(payload.get("type") or "info").strip()
    title: str = " ".join(str(payload.get("title") or "").split())
    raw_to: Any = payload.get("to") or []

    if not agent:
        return jsonify({"error": "from (the sending agent) is required"}), 400
    if not isinstance(raw_to, list):
        return jsonify({"error": "to must be a list of agent names"}), 400
    # Recipient names are matched case-insensitively against the inbox query,
    # so sender and recipients are normalised to lowercase and kept in one
    # spelling; a message addressed to "Master" reaches the listener "master".
    to: List[str] = sorted({str(t).strip().lower() for t in raw_to if str(t).strip()},
                           key=lambda name: name.lower())
    if agent.lower() in to:
        return jsonify({"error": f"from: the sender cannot address itself: {agent.lower()}"}), 400
    if not title:
        return jsonify({"error": "title is required"}), 400
    if msg_type not in A2A_MESSAGE_TYPES:
        return jsonify({"error": f"type must be one of {', '.join(A2A_MESSAGE_TYPES)}"}), 400
    reply_raw: str = str(payload.get("reply_to") or "").strip()
    reply_to: Optional[int] = _a2a_after_id(reply_raw) if reply_raw else None
    if (msg_type == "response") != bool(reply_raw):
        return jsonify({"error": "a response, and only a response, names the message it answers (reply_to)"}), 400
    if reply_raw:
        with _lock:
            answered: Optional[Dict[str, Any]] = next((m for m in _a2a_messages if m["id"] == reply_to), None)
        if answered is None or not _a2a_is_inbox(answered, agent) or answered["from"] == agent.lower():
            return jsonify({"error": f"reply_to: {agent} did not receive a message {reply_raw}"}), 400

    message: Dict[str, Any] = {
        "id": 0,
        "type": msg_type,
        "from": agent.lower(),
        "to": to,
        "title": title,
        "description": " ".join(str(payload.get("description") or "").split()),
        "branch": " ".join(str(payload.get("branch") or "").split()),
        "directory": " ".join(str(payload.get("directory") or "").split()),
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "acks": [],
        "reply_to": reply_to,
    }

    with _lock:
        global _a2a_next_id
        message["id"] = _a2a_next_id
        _a2a_next_id += 1
        _a2a_messages.append(message)
        if len(_a2a_messages) > A2A_KEEP:
            del _a2a_messages[:len(_a2a_messages) - A2A_KEEP]
        _save_a2a()
        result: Dict[str, Any] = _a2a_public(message)

    logger.info("A2A %s %s from %s to %s: %s", result["id"], msg_type, agent,
                ",".join(to) or "broadcast", title)
    return jsonify(result)


@app.post("/api/a2a/ack")
def api_a2a_ack():
    """Record on the messages `ids` that `agent` has read them. All or nothing."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    agent: str = str(payload.get("agent") or "").strip().lower()
    ids: Any = payload.get("ids") or []
    if not agent or not isinstance(ids, list) or not ids:
        return jsonify({"error": "agent and a list of message ids are required"}), 400

    with _lock:
        by_id: Dict[int, Dict[str, Any]] = {m["id"]: m for m in _a2a_messages}
        messages: List[Dict[str, Any]] = []
        for raw in ids:
            message: Optional[Dict[str, Any]] = by_id.get(_a2a_after_id(str(raw)))
            if message is None or not _a2a_is_inbox(message, agent) or message["from"] == agent:
                return jsonify({"error": f"{agent} did not receive a message {raw}"}), 400
            messages.append(message)
        for message in messages:
            acks: List[str] = message.setdefault("acks", [])
            if agent not in acks:
                acks.append(agent)
        _save_a2a()

    return jsonify({"acked": [message["id"] for message in messages]})


def _a2a_time(raw: str) -> Optional[datetime]:
    """An ISO date or date-time as an aware datetime (without an offset: local
    time; a date: its midnight), None when it is not one."""
    try:
        value: datetime = datetime.fromisoformat(raw)
    except ValueError:
        return None

    return value.astimezone()


def _a2a_selected_ids(before: Optional[datetime], ids: Optional[Set[int]], keep_responses: bool) -> Set[int]:
    """The message ids a removal takes: the listed ids, and those sent before
    `before`. With neither, every message. Unless keep_responses, a response to
    a removed message goes too, and so does a response to that response."""
    everything: bool = before is None and ids is None
    selected: Set[int] = set()
    for message in _a2a_messages:
        message_id: int = int(message["id"])
        if everything:
            selected.add(message_id)
        elif ids is not None and message_id in ids:
            selected.add(message_id)
        elif before is not None:
            sent: Optional[datetime] = _a2a_time(str(message.get("at", "")))
            if sent is not None and sent < before:
                selected.add(message_id)
    if not keep_responses:
        grown: bool = True
        while grown:
            grown = False
            for message in _a2a_messages:
                message_id = int(message["id"])
                reply: Any = message.get("reply_to")
                if message_id not in selected and reply in selected:
                    selected.add(message_id)
                    grown = True
    return selected


def _a2a_remove_request(require_ids: bool) -> Any:
    """Remove A2A messages on a person's request. The body names the person
    (cleared_by) and any of: before (ISO date or date-time: older messages),
    ids (a list like [7, "M8"]), keep_responses (default false) and dry_run
    (default false: report only). Without before or ids, every message goes.
    Ids are not reused."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    person: str = str(payload.get("cleared_by") or "").strip()
    if not person:
        return jsonify({"error": "cleared_by (the person who asked) is required"}), 400

    before: Optional[datetime] = None
    if "before" in payload:
        before = _a2a_time(str(payload["before"]))
        if before is None:
            return jsonify({"error": f"before must be an ISO date or date-time, got: {payload['before']}"}), 400

    ids: Optional[Set[int]] = None
    if "ids" in payload:
        raw_ids: Any = payload["ids"]
        if not isinstance(raw_ids, list) or not raw_ids:
            return jsonify({"error": "ids must be a non-empty list like [7, \"M8\"]"}), 400
        parsed: Set[int] = set()
        for raw_id in raw_ids:
            value: Optional[int] = _a2a_after_id(str(raw_id))
            if value is None:
                return jsonify({"error": f"ids must be message numbers like 7 or M7, got: {raw_id}"}), 400
            parsed.add(value)
        ids = parsed
    elif require_ids:
        return jsonify({"error": "ids is required: a list of message numbers like [7, \"M8\"]"}), 400

    keep_responses: bool = bool(payload.get("keep_responses", False))
    dry_run: bool = bool(payload.get("dry_run", False))
    with _lock:
        selected: Set[int] = _a2a_selected_ids(before, ids, keep_responses)
        known: Set[int] = {int(message["id"]) for message in _a2a_messages}
        unknown: List[str] = [f"M{value}" for value in sorted((ids or set()) - known)]
        remaining: List[Dict[str, Any]] = [m for m in _a2a_messages if int(m["id"]) not in selected]
        if not dry_run:
            _a2a_messages[:] = remaining
            _save_a2a()

    logger.info("A2A messages removed by %s (ids %s, before %s, responses %s, dry run %s): %d message(s)",
                person, sorted(ids or []), before, not keep_responses, dry_run, len(selected))
    return jsonify({"removed": len(selected), "kept": len(remaining),
                    "removed_ids": [f"M{value}" for value in sorted(selected)],
                    "unknown_ids": unknown, "dry_run": dry_run})


@app.post("/api/a2a/clear")
def api_a2a_clear():
    """Remove A2A messages before a timestamp, or all of them (see
    _a2a_remove_request); the responses to the removed ones go too."""
    return _a2a_remove_request(require_ids=False)


@app.post("/api/a2a/remove")
def api_a2a_remove():
    """Remove the A2A messages with the given ids, and the responses to them."""
    return _a2a_remove_request(require_ids=True)


@app.get("/api/a2a/messages")
def api_a2a_messages():
    """The A2A message log, oldest first. Without parameters every message is
    returned (the GUI thread). With `agent`, only that agent's inbox is
    returned — broadcasts and messages addressed to it, minus its own; `after`
    (a message id, `7` or `M7`) keeps only messages newer than it, so a
    listener poll fetches just what arrived since its last call; `type` keeps
    single message types."""
    agent: str = request.args.get("agent", "").strip()
    after_raw: str = request.args.get("after", "").strip()
    type_filter: str = request.args.get("type", "").strip()

    after: Optional[int] = _a2a_after_id(after_raw) if after_raw else None
    if after_raw and after is None:
        return jsonify({"error": f"after must be a message number like 7 or M7, got: {after_raw}"}), 400
    if type_filter and type_filter not in A2A_MESSAGE_TYPES:
        return jsonify({"error": f"type must be one of {', '.join(A2A_MESSAGE_TYPES)}"}), 400

    with _lock:
        messages: List[Dict[str, Any]] = list(_a2a_messages)

    if agent:
        agent_l: str = agent.lower()
        messages = [m for m in messages
                    if _a2a_is_inbox(m, agent)
                    and str(m.get("from", "")).lower() != agent_l]
    if after is not None:
        messages = [m for m in messages if m["id"] > after]
    if type_filter:
        messages = [m for m in messages if m.get("type") == type_filter]

    with _lock:
        responses: List[Tuple[Any, str]] = [(m.get("reply_to"), m["from"]) for m in _a2a_messages]
    public: List[Dict[str, Any]] = []
    for message in messages:
        entry: Dict[str, Any] = _a2a_public(message)
        entry["responded"] = sorted({sender for answered, sender in responses if answered == message["id"]})
        public.append(entry)

    return jsonify({"messages": public,
                    "message_types": list(A2A_MESSAGE_TYPES)})


# --- File claims --------------------------------------------------
# Who is editing which file, so agents sharing a checkout (or working in
# parallel worktrees) do not step on each other. A claim is advisory: several
# agents may hold the same file. It lapses FILE_CLAIM_SECONDS after it was last
# claimed. Paths are relative to the repository root.
FILE_CLAIM_SECONDS = 3600
# Key: (agent, path), both lower-case (Windows paths ignore case).
_file_claims: Dict[Tuple[str, str], Dict[str, Any]] = {}
# Set by main() to PROJECT_ROOT/tmp/review_server_<port>_files.json; None: memory only.
_file_claims_state_file: Optional[Path] = None


def _claim_path(raw: str) -> Optional[str]:
    """A repository-relative path with forward slashes (a folder ends with one),
    None when the value is empty, absolute or leaves the repository."""
    path: str = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts: List[str] = [part for part in path.split("/") if part not in ("", ".")]
    if not parts or path.startswith("/") or ":" in path or ".." in parts:
        return None

    return "/".join(parts) + ("/" if path.endswith("/") else "")


def _claims_overlap(first: str, second: str) -> bool:
    """True when two lower-case claim paths share a file."""
    return (first == second or (first.endswith("/") and second.startswith(first))
            or (second.endswith("/") and first.startswith(second)))


def _released_by(claimed: str, wanted: str) -> bool:
    """Releasing a folder releases the claims inside it; releasing one file
    leaves a folder claim alone. Both lower-case."""
    folder: str = wanted.rstrip("/") + "/"
    return claimed.rstrip("/") == wanted.rstrip("/") or claimed.startswith(folder)


def _live_file_claims() -> List[Dict[str, Any]]:
    """The claims that have not lapsed, by agent and path; lapsed ones are
    dropped. The caller holds _lock."""
    now: float = time.time()
    for key, claim in list(_file_claims.items()):
        if claim["expires"] <= now:
            del _file_claims[key]

    claims: List[Dict[str, Any]] = [dict(_file_claims[key]) for key in sorted(_file_claims)]
    for claim in claims:
        # Without an explicit issue, the ids named in the note count.
        claim["issues"] = claim.get("issues") or re.findall(r"\bR\d+\b", claim.get("note", ""))

    return claims


def _save_file_claims() -> None:
    """Persist the claims to tmp/; called with _lock held."""
    if _file_claims_state_file is None:
        return
    try:
        _file_claims_state_file.parent.mkdir(parents=True, exist_ok=True)
        _file_claims_state_file.write_text(json.dumps(list(_file_claims.values()), indent=1), encoding="utf-8")
    except OSError as error:
        logger.warning("File claims not saved to %s: %s", _file_claims_state_file, error)


def _restore_file_claims() -> None:
    """Read back the claims written by a previous server run."""
    if _file_claims_state_file is None or not _file_claims_state_file.is_file():
        return
    try:
        claims: List[Dict[str, Any]] = json.loads(_file_claims_state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("File claims not restored from %s: %s", _file_claims_state_file, error)
        return

    with _lock:
        for claim in claims:
            _file_claims[(claim["agent"], claim["path"].lower())] = claim


def _claim_request(payload: Dict[str, Any]) -> Tuple[str, List[str], Optional[str]]:
    """Agent, paths and the error message (or None) of a claim or release."""
    agent: str = str(payload.get("agent") or "").strip().lower()
    raw: Any = payload.get("paths") or []
    paths: List[str] = []
    error: Optional[str] = None
    if not agent:
        error = "agent is required"
    elif not isinstance(raw, list):
        error = "paths must be a list"
    else:
        for value in raw:
            path: Optional[str] = _claim_path(str(value))
            if path is None:
                error = f"not a repository-relative file path: {value}"
                break
            paths.append(path)

    return agent, paths, error


@app.post("/api/files/claim")
def api_files_claim():
    """Claim files, or renew the claim (`since` stays, the 60 minutes restart).
    The answer names the other agents holding one of the files."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    agent, paths, error = _claim_request(payload)
    if error is None and not paths:
        error = "paths is required"
    if error is not None:
        return jsonify({"error": error}), 400

    stamp: str = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    details: Dict[str, str] = {name: " ".join(str(payload.get(name) or "").split())
                               for name in ("branch", "directory", "note")}
    issues: List[str] = [str(issue).strip().upper() for issue in payload.get("issues") or []]
    shared: Dict[str, List[str]] = {}
    with _lock:
        _live_file_claims()
        for path in paths:
            key: Tuple[str, str] = (agent, path.lower())
            previous: Dict[str, Any] = _file_claims.get(key, {})
            _file_claims[key] = {
                "agent": agent,
                "path": path,
                "since": previous.get("since", stamp),
                "expires": time.time() + FILE_CLAIM_SECONDS,
                "branch": details["branch"],
                "directory": details["directory"],
                "note": details["note"] or previous.get("note", ""),
                "issues": issues or previous.get("issues", []),
            }
            others: List[str] = sorted(holder for holder, held in _file_claims
                                       if holder != agent and _claims_overlap(held, path.lower()))
            if others:
                shared[path] = others
        _save_file_claims()

    return jsonify({"claimed": paths, "shared": shared, "minutes": FILE_CLAIM_SECONDS // 60})


@app.post("/api/files/release")
def api_files_release():
    """Release the agent's claims on the given files or folders, or all. A file
    that is not claimed is ignored."""
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    agent, paths, error = _claim_request(payload)
    if error is None and not paths and not payload.get("all"):
        error = "paths or all is required"
    if error is not None:
        return jsonify({"error": error}), 400

    wanted: List[str] = [path.lower() for path in paths]
    released: List[str] = []
    with _lock:
        for claim in _live_file_claims():
            if claim["agent"] == agent and (
                    payload.get("all") or any(_released_by(claim["path"].lower(), path) for path in wanted)):
                del _file_claims[(agent, claim["path"].lower())]
                released.append(claim["path"])
        _save_file_claims()

    return jsonify({"released": released})


@app.get("/api/files")
def api_files():
    """The live file claims, optionally of one `agent`."""
    agent: str = request.args.get("agent", "").strip().lower()
    with _lock:
        claims: List[Dict[str, Any]] = _live_file_claims()
    if agent:
        claims = [claim for claim in claims if claim["agent"] == agent]

    return jsonify({"claims": claims})


GUI_TEMPLATE = """<!doctype html>
<html>
<head>
<title>Thalabus Review Server</title>
<meta charset="utf-8">
<style>
  body { font-family: sans-serif; margin: 0; }
  h1 { padding: 12px 16px 0; }
  .tabs { display: flex; border-bottom: 2px solid #ccc; background: #f0f0f0;
          padding: 0 16px; }
  .tab { padding: 10px 18px; cursor: pointer; border: 1px solid transparent;
         border-bottom: none; }
  .tab.active { background: white; border-color: #ccc #ccc white;
                font-weight: bold; }
  .panel { display: none; padding: 16px; }
  .panel.active { display: block; }
  table { border-collapse: collapse; }
  td, th { border: 1px solid #ccc; padding: 4px 8px; }
  code { background: #f5f5f5; }
  table.dim-table { border-collapse: collapse; border: none; }
  table.dim-table td { border: none; padding: 0 8px 0 0; }
  table.dim-table td:last-child { padding-right: 0; }
  .refresh-btn { font-size: 12px; padding: 2px 8px; margin-left: 8px; cursor: pointer; }
</style>
</head>
<body>
<h1>Thalabus Review Server</h1>
<div class="tabs">
  <div class="tab active" onclick="show('dashboard', this)">Dashboard</div>
{% for doc in docs %}
  <div class="tab" onclick="show('{{ doc.instance_id }}', this)">{{ doc.instance_id }}</div>
{% endfor %}
</div>
<div class="panel active" id="panel-dashboard">
  <div id="dashboard-content">Loading…</div>
</div>
{% for doc in docs %}
<div class="panel" id="panel-{{ doc.instance_id }}">
  <p><em>{{ doc.path }}</em> — <span class="doc-meta"
     data-instance="{{ doc.instance_id }}">{{ doc.items | length }} items,
     {{ doc.issues | length }} issues</span>
     <button class="refresh-btn" data-instance="{{ doc.instance_id }}">Refresh now</button></p>
  <div class="doc-content">{{ doc.render_html() | safe }}</div>
</div>
{% endfor %}
<script>
function showPanel(id) {
  const tabs = document.querySelectorAll('.tab');
  const panels = document.querySelectorAll('.panel');
  tabs.forEach(t => t.classList.remove('active'));
  panels.forEach(p => p.classList.remove('active'));
  const panel = document.getElementById('panel-' + id);
  if (panel) {
    panel.classList.add('active');
    const tabIndex = Array.prototype.indexOf.call(panels, panel);
    if (tabs[tabIndex]) {
      tabs[tabIndex].classList.add('active');
    }
  }
  if (id === 'dashboard') {
    loadDashboard();
  }
}

function show(id, tabEl) {
  showPanel(id);
}

function loadDashboard() {
  fetch('/api/dashboard')
    .then(r => r.json())
    .then(data => {
      const el = document.getElementById('dashboard-content');
      el.innerHTML = '';
      if (!data.sessions.length) {
        el.innerHTML = '<p>No tracked sessions. Use the CLI: '
          + '<code>review_cli.py track &lt;path&gt;</code></p>';
        return;
      }
      const heading = document.createElement('h2');
      heading.textContent = 'Dashboard — ' + data.sessions.length
        + ' active session' + (data.sessions.length > 1 ? 's' : '');
      el.appendChild(heading);

      const table = document.createElement('table');
      const headerRow = document.createElement('tr');
      for (const label of ['Session', 'Items', 'Analysed',
                           'Issues (open/total)',
                           'Agents (🟢 active, ⚪ idle)']) {
        const th = document.createElement('th');
        th.textContent = label;
        headerRow.appendChild(th);
      }
      table.appendChild(headerRow);

      for (const s of data.sessions) {
        const agents = Object.entries(s.agents).map(([name, info]) =>
          (info.active ? '🟢 ' : '⚪ ') + name + ' (' + info.items.length
          + ' item' + (info.items.length > 1 ? 's' : '') + ')').join(', ')
          || '—';

        const row = document.createElement('tr');

        const cellLink = document.createElement('td');
        const link = document.createElement('a');
        link.href = '#';
        link.textContent = s.instance_id;
        link.onclick = () => { showPanel(s.instance_id); return false; };
        cellLink.appendChild(link);
        row.appendChild(cellLink);

        for (const value of [s.items_total, s.items_analysed,
                             s.issues_open + ' / ' + s.issues_total, agents]) {
          const cell = document.createElement('td');
          cell.textContent = value;
          row.appendChild(cell);
        }
        table.appendChild(row);
      }
      el.appendChild(table);
    })
    .catch(err => {
      document.getElementById('dashboard-content').innerHTML =
        'Dashboard error: ' + err;
    });
}

loadDashboard();
function refreshInstance(instanceId) {
  fetch('/api/instance/' + encodeURIComponent(instanceId) + '/html')
    .then(r => r.json())
    .then(data => {
      if (data.error) {
        return;
      }
      const panel = document.getElementById('panel-' + instanceId);
      if (!panel) {
        return;
      }
      panel.querySelector('.doc-content').innerHTML = data.html;
      panel.querySelector('.doc-meta').textContent =
        data.items + ' items, ' + data.issues + ' issues';
    })
    .catch(() => {});
}
document.querySelectorAll('.refresh-btn').forEach(btn => {
  btn.addEventListener('click', () => refreshInstance(btn.dataset.instance));
});
setInterval(() => {
  const dashboardTab = document.querySelector('.tab');
  if (dashboardTab && dashboardTab.classList.contains('active')) {
    loadDashboard();
  }
  document.querySelectorAll('.panel.active .refresh-btn').forEach(btn => {
    refreshInstance(btn.dataset.instance);
  });
}, 10000);
</script>
</body>
</html>"""


@app.get("/")
def gui():
    """Single-page GUI (static/index.html): run dropdown, issue board/table,
    items and the rendered checklist. Data comes from the /api endpoints."""
    return send_from_directory(app.static_folder, "index.html")


@app.get("/run/<path:run_id>")
def gui_run(run_id: str):
    """Same single-page GUI; the run id in the path lets a browser refresh or
    a shared link reopen the selected run (the page reads it from the URL)."""
    return send_from_directory(app.static_folder, "index.html")


@app.get("/legacy")
def gui_legacy():
    """Previous tabbed GUI, kept as a fallback."""
    with _lock:
        docs: List[TrackedDocument] = list(_instances.values())
    return render_template_string(GUI_TEMPLATE, docs=docs)


def main() -> None:
    parser = argparse.ArgumentParser(description="Review coordination server")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default=os.environ.get("THALABUS_REVIEW_HOST", "127.0.0.1"),
                        help="bind address; 0.0.0.0 lets other machines connect (there is no login)")
    parser.add_argument("--idle-timeout", type=int, default=7200,
                        help="auto-terminate after this many idle seconds")
    args = parser.parse_args()

    global _idle_timeout_seconds, _state_file, _a2a_state_file, _file_claims_state_file
    _idle_timeout_seconds = args.idle_timeout

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _state_file = PROJECT_ROOT / "tmp" / f"review_server_{args.port}.json"
    _a2a_state_file = PROJECT_ROOT / "tmp" / f"review_server_{args.port}_a2a.json"
    _file_claims_state_file = PROJECT_ROOT / "tmp" / f"review_server_{args.port}_files.json"
    _restore_tracked()
    with _lock:
        _refresh_issue_counter()
    logger.info("Highest issue number of the tracked runs: R%d", _issue_counter)
    _restore_a2a()
    _restore_file_claims()
    watchdog = threading.Thread(target=_idle_watchdog, daemon=True)
    watchdog.start()
    logger.info("Review server starting on %s port %d (idle timeout %d s)",
                args.host, args.port, _idle_timeout_seconds)
    app.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()