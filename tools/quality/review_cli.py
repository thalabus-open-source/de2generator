"""CLI for the Thalabus review coordination server.

Wraps the REST APIs of review_server.py so review agents (and the user in a
terminal) can interact without hand-crafting HTTP calls. The CLI automatically
starts the Flask server in the background if it is not yet reachable; the
server auto-terminates 2 hours after its last REST API call.

Agent names are first-class: every state-changing call carries the calling
agent's name (--agent); the server stores it per item and writes it into the
checklist's Agent column.

Usage:
    python review_cli.py health
    python review_cli.py track <path-to-md> [--instance-id ID]
    python review_cli.py untrack <instance-id>
    python review_cli.py list
    python review_cli.py show <instance-id>
    python review_cli.py claim <instance-id> <item-number> --agent NAME
    python review_cli.py add-issue <instance-id> --item N --severity high \
        --where "file.py:42" --scenario "..." --why "..." --fix "..." \
        --agent NAME
    python review_cli.py update-issue <instance-id> --issue-id R1 [--field value ...]
    python review_cli.py docs-add|docs-set|docs-remove <instance-id> (--item N ... | --issue R1 ...) [PATH ...] [--files-from FILE]
        (give the paths before the options or after --, since --item and --issue take lists)
    python review_cli.py docs-list <instance-id> [--item N ... | --issue R1 ...]
    python review_cli.py set-status <instance-id> (--issue-id R1 | --item N) \
        --status analysed --agent NAME
    python review_cli.py move <from-id> <to-id> --items 39 40 --moved-by NAME \
        [--create-file PATH --label "what the new run reviews" [--scope "..."]] [--dry-run]
    python review_cli.py renumber-unique "<wildcard>" [--renumbered-by NAME] [--dry-run]
    python review_cli.py items <instance-id> [--status S] [--with-open]
    python review_cli.py stats <instance-id>
    python review_cli.py find <regex> [--run ID ...] [--item N] [--status S] [--severity S]
    python review_cli.py closure <instance-id>
    python review_cli.py add-issues <instance-id> --file issues.json --agent NAME [--dry-run]
    python review_cli.py add-item <instance-id> --number N --title "..." [--change "..."] --added-by NAME
    python review_cli.py refresh-summary <instance-id>
    python review_cli.py rename <instance-id> <new-id> --renamed-by NAME
    python review_cli.py set-verdict <instance-id> "<text>" --set-by NAME
    python review_cli.py archive <instance-id> [--to DIR]
    python review_cli.py a2a-post --from NAME (--to NAME [...] | --broadcast) \
        [--type info|status|request|response] --title "..." [--description "..."] [--reply-to M7] \
        [--branch B --directory D]
    python review_cli.py a2a-listen --agent NAME [--after M7 | --backlog] [--type T] \
        [--interval SECONDS] [--duration SECONDS | --once]
    python review_cli.py a2a-clear --cleared-by NAME [--before 2026-12-26[T14:00]] [--keep-responses] [--dry-run]
    python review_cli.py a2a-remove M7 [M8 ...] --cleared-by NAME [--keep-responses] [--dry-run]
    python review_cli.py a2a-ack M7 [M8 ...] --agent NAME
    python review_cli.py files-claim (PATH ... | --files-from FILE) --agent NAME [--issue R1 ...] [--note "..."]
    python review_cli.py files-release --agent NAME (PATH ... | --files-from FILE | --committed [COMMIT] | --all)
    python review_cli.py files-list [--agent NAME | --unclaimed]
    python review_cli.py hooks-install

The last two commands are the inter-agent communication protocol (A2A): a2a-post
sends one message (an absent --to without --broadcast is an error); a2a-listen
prints the agent's inbox — broadcasts and messages addressed to it, minus its
own. --once checks the mail (whole inbox, then exit); a watch without --once
starts AFTER the current inbox and prints only new arrivals as they come,
polling every --interval seconds until --duration elapsed or Ctrl+C.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# The review server to talk to. Another machine's address makes the CLI a remote client: it never
# starts a server there. --host overrides the variable; the git hooks only have the variable.
SERVER_VARIABLE = "THALABUS_REVIEW_SERVER"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
SERVER_HOST = os.environ.get(SERVER_VARIABLE, "").strip() or "127.0.0.1"
SERVER_PORT = 8765
SERVER_SCRIPT = Path(__file__).resolve().parent / "review_server.py"
STARTUP_WAIT_SECONDS = 15.0
SERVER_LOG = Path(tempfile.gettempdir()) / "thalabus_review_server.log"

# An issue is closed for good in these states; an item is finished once analysed (or beyond).
CLOSED_ISSUE_STATUSES = ("fixed", "won't fix", "wont fix", "deferred")
FINISHED_ITEM_STATUSES = ("analysed", "done")
ISSUE_FIELDS_REQUIRED = ("item", "severity", "where", "scenario", "why", "fix")
A2A_MESSAGE_TYPES = ("info", "status", "request", "response")
# The agent a git commit belongs to, read by the git hooks.
AGENT_VARIABLE = "THALABUS_AGENT"
HOOK_NAMES = ("pre-commit", "post-commit")
HOOK_START = "# thalabus-claims-start"
HOOK_END = "# thalabus-claims-end"


def _api(method: str, path: str, payload: Optional[Dict[str, Any]] = None,
         timeout: float = 10) -> Dict[str, Any]:
    """Call the review server REST API and return the parsed JSON response."""
    url: str = f"http://{SERVER_HOST}:{SERVER_PORT}{path}"
    data: Optional[bytes] = json.dumps(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body: str = response.read().decode("utf-8")
        return json.loads(body) if body else {}


def _start_server() -> None:
    """Start the server detached from this process. It must not inherit the output
    of the CLI: whoever reads that output would wait until the server ends."""
    detach: Dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        detach = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}

    with SERVER_LOG.open("a", encoding="utf-8") as log_file:
        subprocess.Popen(
            [sys.executable, str(SERVER_SCRIPT), "--port", str(SERVER_PORT)],
            cwd=str(SERVER_SCRIPT.parent),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            **detach,
        )


def _ensure_server() -> bool:
    """Return True if the server is reachable, starting it if necessary and local."""
    reachable: bool = False
    try:
        _api("GET", "/api/health")
        reachable = True
    except (urllib.error.URLError, OSError):
        reachable = False

    if not reachable and SERVER_HOST not in LOCAL_HOSTS:
        print(f"ERROR: review server {SERVER_HOST}:{SERVER_PORT} is not reachable; "
              "it has to be started on that machine with --host 0.0.0.0.", file=sys.stderr)
    elif not reachable:
        print(f"Review server not reachable; starting {SERVER_SCRIPT} (log: {SERVER_LOG}) ...")
        _start_server()
        deadline: float = time.time() + STARTUP_WAIT_SECONDS
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                _api("GET", "/api/health")
                reachable = True
                break
            except (urllib.error.URLError, OSError):
                continue
        if not reachable:
            print("ERROR: server did not become reachable in time.", file=sys.stderr)

    return reachable


def _fail(message: str) -> None:
    """Print an error message and exit with status 1."""
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def _print_json(data: Dict[str, Any]) -> None:
    """Pretty-print a JSON response."""
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _for_each_issue(issue_ids: List[str], payload: Dict[str, Any],
                    path: str) -> None:
    """POST the payload once per issue id (one id: the plain server answer;
    several: a per-issue result list). A failing issue does not stop the
    others; the exit status is 1 if any failed."""
    results: List[Dict[str, Any]] = []
    failed: bool = False
    for issue_id in issue_ids:
        call: Dict[str, Any] = dict(payload)
        call["issue_id"] = issue_id
        try:
            results.append({"issue_id": issue_id, "ok": True,
                            "result": _api("POST", path, call)})
        except urllib.error.HTTPError as err:
            body: str = err.read().decode("utf-8", errors="replace").strip()
            results.append({"issue_id": issue_id, "ok": False,
                            "error": f"HTTP {err.code}: {body}"})
            failed = True
    if len(issue_ids) == 1 and not failed:
        _print_json(results[0]["result"])
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    if failed:
        sys.exit(1)


def _is_open(issue: Dict[str, Any]) -> bool:
    """True when the issue is not closed (fixed, won't fix, deferred)."""
    return str(issue.get("status", "")).strip().lower() not in CLOSED_ISSUE_STATUSES


def _item_lines(detail: Dict[str, Any], status: Optional[str] = None,
                with_open: bool = False) -> List[str]:
    """One line per item: number, status, agent, findings, open issues, title.
    status keeps the items of that status; with_open keeps those with open issues."""
    lines: List[str] = []
    for item in detail.get("items", []):
        issues: List[Dict[str, Any]] = [i for i in detail.get("issues", [])
                                        if str(i.get("item")) == str(item["number"])]
        open_count: int = sum(1 for i in issues if _is_open(i))
        if status is not None and item["status"] != status:
            continue
        if with_open and not open_count:
            continue
        lines.append(f"{item['number']:>4} | {item['status']:<16} | {item.get('agent', '—'):<10} | "
                     f"{len(issues):>3} findings, {open_count:>3} open | {item['item']}")
    return lines


def _count_by(entries: List[Dict[str, Any]], key: str) -> Dict[str, int]:
    """How many entries have each value of key, most frequent first."""
    counts: Dict[str, int] = {}
    for entry in entries:
        value: str = str(entry.get(key, "")).strip().lower() or "(none)"
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _stats_lines(detail: Dict[str, Any]) -> List[str]:
    """The figures of a run: items by status, issues by status, open issues by severity."""
    items: List[Dict[str, Any]] = detail.get("items", [])
    issues: List[Dict[str, Any]] = detail.get("issues", [])
    open_issues: List[Dict[str, Any]] = [i for i in issues if _is_open(i)]
    return [
        f"run {detail.get('instance_id')}: {len(items)} items, {len(issues)} issues, {len(open_issues)} open",
        f"items by status: {_count_by(items, 'status')}",
        f"issues by status: {_count_by(issues, 'status')}",
        f"issues by severity: {_count_by(issues, 'severity')}",
        f"open issues by severity: {_count_by(open_issues, 'severity')}",
    ]


def _issue_text(issue: Dict[str, Any]) -> str:
    """All the text of an issue (and its comments) as one string, for searching."""
    parts: List[str] = [str(issue.get(key) or "") for key in ("title", "scenario", "why", "fix", "recommendation")]
    parts += [str(w) for w in (issue.get("where") or [])]
    parts += [str(c.get("text", "")) for c in (issue.get("comments") or [])]
    return " ".join(" ".join(parts).split())


def _find_lines(details: Dict[str, Dict[str, Any]], pattern: str, item: Optional[str] = None,
                status: Optional[str] = None, severity: Optional[str] = None) -> List[str]:
    """Issues of the runs whose text matches the regular expression (case ignored),
    one line each: run, id, item, status, severity and the text around the match."""
    matcher: "re.Pattern[str]" = re.compile(pattern, re.IGNORECASE)
    lines: List[str] = []
    for run_id, detail in details.items():
        for issue in detail.get("issues", []):
            text: str = _issue_text(issue)
            match: Optional["re.Match[str]"] = matcher.search(text)
            if match is None:
                continue
            if item is not None and str(issue.get("item")) != str(item):
                continue
            if status is not None and str(issue.get("status", "")).lower() != status.lower():
                continue
            if severity is not None and str(issue.get("severity", "")).lower() != severity.lower():
                continue
            start: int = max(0, match.start() - 50)
            lines.append(f"{run_id}:{issue['id']} | item {issue.get('item')} | {issue.get('status')} | "
                         f"{issue.get('severity')} | ...{text[start:match.end() + 70]}...")
    return lines


def _closure_gaps(detail: Dict[str, Any]) -> Dict[str, List[str]]:
    """What keeps a run from being closed: items that are not analysed or done,
    and issues that are not fixed, won't fix or deferred."""
    return {
        "items": [f"{i['number']} ({i['status']})" for i in detail.get("items", [])
                  if i["status"] not in FINISHED_ITEM_STATUSES],
        "issues": [f"{i['id']} ({i.get('status')})" for i in detail.get("issues", []) if _is_open(i)],
    }


def _issue_payloads(instance_id: str, entries: Any, agent: str) -> List[Dict[str, Any]]:
    """The add-issue payloads of a list of issue definitions, checked first so that
    a mistake in the last entry stops the whole batch before anything is added."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("the file must hold a non-empty JSON list of issues")
    payloads: List[Dict[str, Any]] = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"entry {index} is not an object")
        missing: List[str] = [key for key in ISSUE_FIELDS_REQUIRED if not entry.get(key)]
        if missing:
            raise ValueError(f"entry {index} lacks: {', '.join(missing)}")
        if entry["severity"] not in ("low", "medium", "high"):
            raise ValueError(f"entry {index}: severity must be low, medium or high")
        where: Any = entry["where"] if isinstance(entry["where"], list) else [entry["where"]]
        payloads.append({"instance_id": entry.get("run") or instance_id, "item": str(entry["item"]),
                         "title": entry.get("title") or "",
                         "severity": entry["severity"], "where": where, "scenario": entry["scenario"],
                         "why": entry["why"], "fix": entry["fix"],
                         "recommendation": entry.get("recommendation") or "fix", "agent": agent})
    return payloads


def cmd_health(args: argparse.Namespace) -> None:
    if _ensure_server():
        _print_json(_api("GET", "/api/health"))


def cmd_track(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    path: Path = Path(args.path)
    payload: Dict[str, Any] = {"path": str(path.resolve())}
    if args.instance_id:
        payload["instance_id"] = args.instance_id
    _print_json(_api("POST", "/api/instance/track", payload))


def cmd_untrack(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    _print_json(_api("POST", "/api/instance/untrack",
                     {"instance_id": args.instance_id}))


def cmd_list(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    _print_json(_api("GET", "/api/health"))


def cmd_show(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    # The GUI renders every tracked instance; point the user at it and show
    # the raw instance state through the health endpoint.
    state: Dict[str, Any] = _api("GET", "/api/health")
    tracked: List[str] = state.get("tracked_instances", [])
    if args.instance_id in tracked:
        print(f"Instance '{args.instance_id}' is tracked. "
              f"Open http://{SERVER_HOST}:{SERVER_PORT}/ to watch it.")
    else:
        print(f"Instance '{args.instance_id}' is NOT tracked. "
              f"Tracked: {', '.join(tracked) if tracked else '(none)'}")


def cmd_claim(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {
        "instance_id": args.instance_id,
        "item": args.item,
        "agent": args.agent,
    }
    _print_json(_api("POST", "/api/item/claim", payload))


def cmd_work(args: argparse.Namespace) -> None:
    """Announce the issues this agent is working on now (also a heartbeat)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {
        "instance_id": args.instance_id,
        "issue_ids": args.issue_ids,
        "agent": args.agent,
    }
    _print_json(_api("POST", "/api/issue/work", payload))


def cmd_release(args: argparse.Namespace) -> None:
    """Stop working on issues (the given ones, or all with --all)."""
    if not _ensure_server():
        return
    if not args.issue_ids and not args.all:
        _fail("release requires issue ids or --all")
    payload: Dict[str, Any] = {
        "instance_id": args.instance_id,
        "issue_ids": args.issue_ids,
        "all": args.all,
        "agent": args.agent,
    }
    _print_json(_api("POST", "/api/issue/release", payload))


def _git(*arguments: str) -> str:
    """The output of a git command in the current folder; exits when it fails."""
    done: subprocess.CompletedProcess = subprocess.run(
        ["git", *arguments], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode != 0:
        _fail(f"git {' '.join(arguments)}: {done.stderr.strip()}")

    return done.stdout.rstrip("\n")


def _listed_paths(args: argparse.Namespace) -> List[str]:
    """The paths of the command line and of --files-from (one per line, - is
    standard input), with wildcards expanded (PowerShell does not do that)."""
    values: List[str] = list(args.paths)
    if args.files_from:
        text: str = (sys.stdin.read() if args.files_from == "-"
                     else Path(args.files_from).read_text(encoding="utf-8-sig"))
        values += [line.strip() for line in text.splitlines() if line.strip()]
    result: List[str] = []
    for value in values:
        if any(mark in value for mark in "*?[") and not Path(value).exists():
            matches: List[str] = sorted(glob.glob(value, recursive=True))
            if not matches:
                _fail(f"no file matches {value}")
            result += matches
        else:
            result.append(value)

    return result


def _repo_paths(paths: List[str]) -> List[str]:
    """The paths (relative to the current folder, or absolute) as paths
    relative to the root of this worktree; a folder ends with a slash."""
    root: Path = Path(_git("rev-parse", "--show-toplevel")).resolve()
    result: List[str] = []
    for value in paths:
        path: Path = Path(value).resolve()
        if path == root or not path.is_relative_to(root):
            _fail(f"not a file or folder inside this repository: {value}")
        folder: bool = path.is_dir() or value.endswith(("/", "\\"))
        result.append(path.relative_to(root).as_posix() + ("/" if folder else ""))

    return result


def _committed_paths(commit: str) -> List[str]:
    """The files a commit changed (a merge: against its first parent)."""
    output: str = _git("show", "--first-parent", "--diff-merges=first-parent", "--no-renames",
                       "--name-only", "--format=", "-z", commit, "--")
    return [path.strip("\n") for path in output.split("\0") if path.strip("\n")]


def _covers(claimed: str, path: str) -> bool:
    """True when a claim (file, or folder ending in a slash) includes the file."""
    claimed_l: str = claimed.lower()
    return path.lower() == claimed_l or (claimed_l.endswith("/") and path.lower().startswith(claimed_l))


def _release_committed(agent: str, commit: str) -> List[str]:
    """Release the agent's claims on the files of a commit. A folder claim goes
    once nothing uncommitted is left in the folder."""
    committed: List[str] = _committed_paths(commit)
    root: str = _git("rev-parse", "--show-toplevel")
    wanted: List[str] = list(committed)
    for claim in _api("GET", f"/api/files?agent={urllib.parse.quote(agent)}")["claims"]:
        folder: str = claim["path"]
        if (folder.endswith("/") and any(_covers(folder, path) for path in committed)
                and not _git("-C", root, "status", "--porcelain", "--", folder)):
            wanted.append(folder)
    released: List[str] = []
    if wanted:
        released = _api("POST", "/api/files/release", {"agent": agent, "paths": wanted})["released"]

    return released


def _unclaimed_changes() -> List[str]:
    """The modified and new files of this worktree that nobody working in it
    has claimed."""
    root: str = _git("rev-parse", "--show-toplevel")
    claimed: List[str] = [claim["path"] for claim in _api("GET", "/api/files")["claims"]
                          if claim["directory"].lower() == root.lower()]
    output: str = _git("-C", root, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
    changed: List[str] = [entry[3:] for entry in output.split("\0") if entry]

    return [path for path in changed if not any(_covers(claim, path) for claim in claimed)]


def cmd_files_claim(args: argparse.Namespace) -> None:
    """Claim files or folders before editing them; warns about other holders."""
    if not _ensure_server():
        return
    paths: List[str] = _repo_paths(_listed_paths(args))
    if not paths:
        _fail("files-claim: give PATH... or --files-from")
    payload: Dict[str, Any] = {
        "agent": args.agent,
        "paths": paths,
        "branch": _git("branch", "--show-current"),
        "directory": _git("rev-parse", "--show-toplevel"),
        "note": args.note or "",
        "issues": args.issue or [],
    }
    answer: Dict[str, Any] = _api("POST", "/api/files/claim", payload)
    print(f"claimed {len(answer['claimed'])} path(s) for {answer['minutes']} minutes")
    for path, others in answer["shared"].items():
        print(f"WARNING: {path} is also claimed by {', '.join(others)}")
    try:
        for hook in _install_hooks():
            print(f"installed missing git hook {hook}")
    except (OSError, UnicodeError) as error:
        print(f"WARNING: git hooks not installed: {error}")


def cmd_files_release(args: argparse.Namespace) -> None:
    """Release the named files, those of a commit, or all."""
    if not _ensure_server():
        return
    named: bool = bool(args.paths) or args.files_from is not None
    if sum([named, args.all, args.committed is not None]) != 1:
        _fail("files-release: give exactly one of PATH.../--files-from, --committed or --all")
    released: List[str] = []
    if args.committed is not None:
        released = _release_committed(args.agent, args.committed)
    else:
        paths: List[str] = _repo_paths(_listed_paths(args))
        if paths or args.all:
            released = _api("POST", "/api/files/release",
                            {"agent": args.agent, "paths": paths, "all": args.all})["released"]
    print(f"released {len(released)} claim(s)")
    for path in released:
        print(f"  {path}")


def cmd_files_list(args: argparse.Namespace) -> None:
    """Print the live claims, one block per agent, or the unclaimed changes."""
    if not _ensure_server():
        return
    if args.unclaimed:
        unclaimed: List[str] = _unclaimed_changes()
        print(f"{len(unclaimed)} changed file(s) without a claim")
        for path in unclaimed:
            print(f"  {path}")
        return
    query: str = f"?agent={urllib.parse.quote(args.agent)}" if args.agent else ""
    claims: List[Dict[str, Any]] = _api("GET", f"/api/files{query}")["claims"]
    if not claims:
        print("no file claims")
    holder: str = ""
    for claim in claims:
        if claim["agent"] != holder:
            holder = claim["agent"]
            print(f"{holder} (branch {claim['branch'] or '?'} at {claim['directory'] or '?'})")
        note: str = f"  - {claim['note']}" if claim["note"] else ""
        issues: str = f"  [{', '.join(claim['issues'])}]" if claim["issues"] else ""
        print(f"  {claim['path']}{issues}  since {claim['since']}{note}")


def _hook_block(name: str) -> str:
    """The lines a git hook needs; they never fail the commit."""
    script: str = '"$(git rev-parse --show-toplevel)/tools/quality/review_cli.py"'
    return f"{HOOK_START}\n[ -f {script} ] && python {script} files-hook {name} || true\n{HOOK_END}\n"


def _install_hooks() -> List[Path]:
    """Add the claim hooks to the repository's git hooks (all worktrees) where
    they are missing or outdated, right after the shebang: other hook code there
    may exit early. A hook that is not a shell script is left alone. Returns the
    files written."""
    folder: Path = Path(_git("rev-parse", "--git-path", "hooks")).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for name in HOOK_NAMES:
        hook: Path = folder / name
        block: str = _hook_block(name)
        text: str = hook.read_text(encoding="utf-8") if hook.is_file() else "#!/bin/sh\n"
        shebang, _, body = text.partition("\n")
        if block in text:
            continue
        if not re.match(r"#!.*\b(sh|bash)\b", shebang):
            print(f"WARNING: {hook} is not a shell script; file claim hook not installed")
            continue
        body = re.sub(rf"{HOOK_START}\n.*?{HOOK_END}\n", "", body, flags=re.DOTALL)
        hook.write_text(f"{shebang}\n{block}{body}", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        written.append(hook)

    return written


def cmd_hooks_install(args: argparse.Namespace) -> None:
    """Install the git hooks for file claims (files-claim does it too)."""
    written: List[Path] = _install_hooks()
    for hook in written:
        print(f"installed {hook}")
    if not written:
        print("nothing to install")


def _hook_report(name: str) -> None:
    """pre-commit: warn about staged files others claimed. post-commit: release
    the committing agent's claims."""
    agent: str = os.environ.get(AGENT_VARIABLE, "").strip().lower()
    claims: List[Dict[str, Any]] = _api("GET", "/api/files", timeout=2)["claims"]
    if name == "pre-commit":
        staged: List[str] = [path for path in _git("diff", "--cached", "--name-only", "--no-renames", "-z").split("\0") if path]
        for claim in claims:
            for path in staged:
                if claim["agent"] != agent and _covers(claim["path"], path):
                    print(f"WARNING: {path} is claimed by {claim['agent']} (branch {claim['branch']})")
    elif agent:
        for path in _release_committed(agent, "HEAD"):
            print(f"released claim: {path}")
    elif claims:
        print(f"File claims not released: set {AGENT_VARIABLE} or run files-release --committed.")


def cmd_files_hook(args: argparse.Namespace) -> None:
    """Called by the git hooks. It does not start the server and never fails."""
    try:
        _hook_report(args.hook)
    except (OSError, ValueError, KeyError, SystemExit) as error:
        print(f"file claims not checked: {error}", file=sys.stderr)


def cmd_reset_agents(args: argparse.Namespace) -> None:
    """Delete all agent attribution of one run (Agent column, Reported by,
    working claims)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id}
    _print_json(_api("POST", "/api/agents/reset", payload))


def cmd_add_issue(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {
        "instance_id": args.instance_id,
        "item": args.item,
        "severity": args.severity,
        "where": args.where,
        "title": args.title or "",
        "scenario": args.scenario,
        "why": args.why,
        "fix": args.fix,
        "recommendation": args.recommendation or "fix",
        "agent": args.agent,
    }
    _print_json(_api("POST", "/api/issue/add", payload))


def _doc_targets(args: argparse.Namespace) -> List[Dict[str, str]]:
    """The items (--item N) and issues (--issue R1) a documents command applies to."""
    targets: List[Dict[str, str]] = [{"target": "item", "id": str(n)} for n in args.item]
    targets += [{"target": "issue", "id": issue_id} for issue_id in args.issue]
    return targets


def _docs_list(args: argparse.Namespace, targets: List[Dict[str, str]]) -> None:
    """Print the documents of the given items and issues; with none given,
    every item and issue that has documents."""
    detail: Dict[str, Any] = _detail(args.instance_id)
    rows: List[Tuple[str, List[str]]] = []
    for item in detail["items"]:
        if not targets and item.get("documents") or {"target": "item", "id": item["number"]} in targets:
            rows.append((f"item {item['number']}", item.get("documents") or []))
    for issue in detail["issues"]:
        if not targets and issue.get("documents") or {"target": "issue", "id": issue["id"]} in targets:
            rows.append((f"issue {issue['id']} (item {issue['item']})", issue.get("documents") or []))
    if not rows:
        print("no documents")
    for label, documents in rows:
        print(label + ":")
        for document in documents or ["  (none)"]:
            print(f"  {document}")


def _docs_write(args: argparse.Namespace, mode: str) -> None:
    """Set, add or remove documents on the given items and issues."""
    targets: List[Dict[str, str]] = _doc_targets(args)
    documents: List[str] = _listed_paths(args)
    if not targets:
        _fail(f"{args.command}: give --item N and/or --issue R1")
    if not documents and mode != "set":
        _fail(f"{args.command}: give the documents as PATH... or --files-from FILE")
    for target in targets:
        payload: Dict[str, Any] = {
            "instance_id": args.instance_id,
            "target": target["target"],
            "id": target["id"],
            "documents": documents,
            "mode": mode,
        }
        _print_json(_api("POST", "/api/docs/set", payload))


def cmd_docs_add(args: argparse.Namespace) -> None:
    """Add documents to items or issues."""
    _docs_write(args, "add")


def cmd_docs_set(args: argparse.Namespace) -> None:
    """Replace the documents of items or issues; no paths clears them."""
    _docs_write(args, "set")


def cmd_docs_remove(args: argparse.Namespace) -> None:
    """Remove documents from items or issues."""
    _docs_write(args, "remove")


def cmd_docs_list(args: argparse.Namespace) -> None:
    """Show the documents of items or issues."""
    _docs_list(args, _doc_targets(args))


def cmd_update_issue(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id}
    for field in ("severity", "where", "title", "scenario", "why", "fix", "status",
                  "recommendation"):
        value = getattr(args, field, None)
        if value:
            payload[field] = value
    _for_each_issue(args.issue_id, payload, "/api/issue/update")


def cmd_decide_issue(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "decision": args.decision,
                               "decided_by": args.decided_by}
    _for_each_issue(args.issue_id, payload, "/api/issue/decide")


def cmd_comment_issue(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "comment": args.text,
                               "author": args.author}
    _for_each_issue(args.issue_id, payload, "/api/issue/comment")


def cmd_comment_edit(args: argparse.Namespace) -> None:
    """Correct the text of one existing comment (the append-only thread's
    single exception, for artifacts like a mangled paste). Position, author
    and time of the comment are kept."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "comment": args.text,
                               "index": args.index,
                               "edited_by": args.edited_by}
    _for_each_issue(args.issue_id, payload, "/api/issue/comment/edit")


def cmd_comment_delete(args: argparse.Namespace) -> None:
    """Remove one comment from an issue (only on a person's request)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "index": args.index,
                               "deleted_by": args.deleted_by}
    _for_each_issue(args.issue_id, payload, "/api/issue/comment/delete")


def cmd_delete_issue(args: argparse.Namespace) -> None:
    """Delete closed issues for good (a person's cleanup of the board)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "deleted_by": args.deleted_by}
    _for_each_issue(args.issue_id, payload, "/api/issue/delete")


def _renumber_lines(report: Dict[str, Any]) -> List[str]:
    """The report of renumber-unique as plain lines: the clean or conflict verdict,
    each duplicate id with its runs, the changes, and what blocks them."""
    dry_run: bool = bool(report.get("dry_run"))
    lines: List[str] = []
    runs: str = ", ".join(report.get("runs") or []) or "none"
    lines.append(f"runs matching {report.get('pattern', '')}: {runs}")
    duplicates: Dict[str, List[str]] = report.get("duplicates") or {}
    if not duplicates:
        lines.append("clean: every issue id is unique across these runs")
    for issue_id, homes in duplicates.items():
        lines.append(f"duplicate {issue_id}: in {', '.join(homes)}")
    verb: str = "would change" if dry_run else "changed"
    for run_id, changes in (report.get("changes") or {}).items():
        pairs: str = ", ".join(f"{old} -> {new}" for old, new in changes.items())
        lines.append(f"{verb} in {run_id}: {pairs}")
    for run_id, held in (report.get("claimed") or {}).items():
        lines.append(f"claimed in {run_id}: {', '.join(held)}")
    for run_id in report.get("repeated_in_run") or []:
        lines.append(f"an id occurs twice in {run_id}")
    if dry_run:
        lines.append("dry run: nothing changed")
    if report.get("written"):
        lines.append(f"renumbered: {', '.join(report['written'])}")
    if report.get("error"):
        lines.append(f"error: {report['error']}")
    return lines


def cmd_renumber_unique(args: argparse.Namespace) -> None:
    """Make the issue ids unique across the runs matching a wildcard; with
    --dry-run only check and report the duplicates and the planned changes."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"pattern": args.pattern,
                               "renumbered_by": args.renumbered_by or "",
                               "dry_run": args.dry_run}
    report: Dict[str, Any] = _api("POST", "/api/issues/renumber", payload, timeout=120)
    for line in _renumber_lines(report):
        print(line)


def cmd_move_issues(args: argparse.Namespace) -> None:
    """Move single issues (ids kept, comments and decisions included) from the runs
    that hold them into an existing item of --to-run; --dry-run only reports."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"issue_ids": args.issue_ids,
                               "target_id": args.to_run,
                               "target_item": args.to_item,
                               "moved_by": args.moved_by or "",
                               "dry_run": args.dry_run}
    _print_json(_api("POST", "/api/issues/move", payload, timeout=120))


def cmd_move(args: argparse.Namespace) -> None:
    """Move items with all their issues from one run to another (no renumbering)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.from_id,
                               "target_id": args.to_id,
                               "items": args.items,
                               "moved_by": args.moved_by,
                               "dry_run": args.dry_run}
    if args.create_file:
        payload["create_file"] = str(Path(args.create_file).resolve())
        payload["label"] = args.label or ""
        payload["scope"] = args.scope or ""
    _print_json(_api("POST", "/api/items/move", payload, timeout=120))


def _detail(instance_id: str) -> Dict[str, Any]:
    """The full state of a tracked run (items, issues, working claims)."""
    return _api("GET", f"/api/instance/{instance_id}")


def cmd_items(args: argparse.Namespace) -> None:
    """List the items of a run: number, status, agent, findings, open issues, title."""
    if not _ensure_server():
        return
    for line in _item_lines(_detail(args.instance_id), args.status, args.with_open):
        print(line)


def cmd_stats(args: argparse.Namespace) -> None:
    """Print the figures of a run: items and issues by status, open issues by severity."""
    if not _ensure_server():
        return
    for line in _stats_lines(_detail(args.instance_id)):
        print(line)


def cmd_find(args: argparse.Namespace) -> None:
    """Search the text of the issues (and comments) of one or more runs, for example
    to see whether a finding is already recorded before adding it."""
    if not _ensure_server():
        return
    run_ids: List[str] = args.run or _api("GET", "/api/health").get("tracked_instances", [])
    details: Dict[str, Dict[str, Any]] = {run_id: _detail(run_id) for run_id in run_ids}
    lines: List[str] = _find_lines(details, args.pattern, args.item, args.status, args.severity)
    for line in lines:
        print(line)
    print(f"{len(lines)} issue(s) in {len(run_ids)} run(s)", file=sys.stderr)
    if not lines:
        sys.exit(1)


def cmd_closure(args: argparse.Namespace) -> None:
    """Say whether a run is closed (every item analysed or done, every issue fixed,
    won't fix or deferred); exit status 1 and the gaps when it is not."""
    if not _ensure_server():
        return
    gaps: Dict[str, List[str]] = _closure_gaps(_detail(args.instance_id))
    if gaps["items"] or gaps["issues"]:
        print(f"{args.instance_id} is NOT closed")
        print(f"items not finished: {', '.join(gaps['items']) or '-'}")
        print(f"issues not closed: {', '.join(gaps['issues']) or '-'}")
        sys.exit(1)
    print(f"{args.instance_id} is closed")


def cmd_add_issues(args: argparse.Namespace) -> None:
    """Add many issues from a JSON file (a list of objects with item, severity, where,
    scenario, why, fix and optional title, recommendation and run). The file is checked
    completely first; --dry-run stops there."""
    if not _ensure_server():
        return
    try:
        entries: Any = json.loads(Path(args.file).read_text(encoding="utf-8"))
        payloads: List[Dict[str, Any]] = _issue_payloads(args.instance_id, entries, args.agent)
    except (OSError, ValueError) as error:
        _fail(f"{args.file}: {error}")
        return
    if args.dry_run:
        print(f"{len(payloads)} issue(s) in the file are valid; nothing added")
        return
    failed: bool = False
    for payload in payloads:
        try:
            answer: Dict[str, Any] = _api("POST", "/api/issue/add", payload)
            print(f"{payload['instance_id']} item {payload['item']} -> {answer.get('id')}")
        except urllib.error.HTTPError as err:
            failed = True
            print(f"{payload['instance_id']} item {payload['item']} -> HTTP {err.code}: "
                  f"{err.read().decode('utf-8', errors='replace').strip()}")
    if failed:
        sys.exit(1)


def cmd_add_item(args: argparse.Namespace) -> None:
    """Add a pending item to a run (for example a reminder to review something later)."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"instance_id": args.instance_id, "number": args.number,
                               "title": args.title, "change": args.change or "",
                               "added_by": args.added_by}
    _print_json(_api("POST", "/api/item/add", payload))


def cmd_refresh_summary(args: argparse.Namespace) -> None:
    """Recompute the Management Summary figures of a run from its items and issues."""
    if not _ensure_server():
        return
    _print_json(_api("POST", "/api/instance/refresh", {"instance_id": args.instance_id}))


def cmd_set_verdict(args: argparse.Namespace) -> None:
    """Write the verdict line of a run's Management Summary (the decision of a person)."""
    if not _ensure_server():
        return
    _print_json(_api("POST", "/api/instance/verdict",
                     {"instance_id": args.instance_id, "verdict": args.verdict,
                      "set_by": args.set_by}))


def cmd_rename(args: argparse.Namespace) -> None:
    """Give a run another id (Checklist ID row, tracking key and GUI address)."""
    if not _ensure_server():
        return
    _print_json(_api("POST", "/api/instance/rename",
                     {"instance_id": args.instance_id, "new_id": args.new_id,
                      "renamed_by": args.renamed_by}))


def _archive_target(source: Path, archive_dir: Optional[str]) -> Path:
    """Where a closed run goes: the folder given, else Runs.archive next to its Runs folder."""
    folder: Path = Path(archive_dir) if archive_dir else source.parent.parent / "Runs.archive"
    return folder / source.name


def cmd_archive(args: argparse.Namespace) -> None:
    """Move a CLOSED run to the archive folder with git mv and stop tracking it. A run that
    is not closed is refused. Whether a run is old enough to be archived is the owner's
    decision (see the skill), not checked here."""
    if SERVER_HOST not in LOCAL_HOSTS:
        _fail("archive moves files with git: run it on the machine of the review server")
    if not _ensure_server():
        return
    detail: Dict[str, Any] = _detail(args.instance_id)
    gaps: Dict[str, List[str]] = _closure_gaps(detail)
    if gaps["items"] or gaps["issues"]:
        _fail(f"{args.instance_id} is not closed; items: {', '.join(gaps['items']) or '-'}; "
              f"issues: {', '.join(gaps['issues']) or '-'}")
        return
    source: Path = Path(detail["path"])
    target: Path = _archive_target(source, args.to)
    if target.exists():
        _fail(f"{target} exists already")
        return
    _api("POST", "/api/instance/untrack", {"instance_id": args.instance_id})
    target.parent.mkdir(parents=True, exist_ok=True)
    moved: subprocess.CompletedProcess = subprocess.run(
        ["git", "-C", str(source.parent), "mv", str(source), str(target)],
        capture_output=True, text=True, encoding="utf-8")
    if moved.returncode != 0:
        _api("POST", "/api/instance/track", {"path": str(source), "instance_id": args.instance_id})
        _fail(f"git mv failed, the run is tracked again: {(moved.stderr or moved.stdout).strip()}")
        return
    print(f"{args.instance_id} archived: {target} (no longer tracked; the move is staged, not committed)")


def cmd_set_status(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    if not args.issue_id and args.item is None:
        _fail("set-status requires --issue-id or --item")
    payload: Dict[str, Any] = {"instance_id": args.instance_id,
                               "status": args.status}
    if args.issue_id and args.item is None and not args.dims:
        # Issue statuses: one call per issue id (agent, item and dims only
        # apply to the item form below).
        _for_each_issue(args.issue_id, payload, "/api/issue/status")
        return
    if args.issue_id:
        payload["issue_id"] = args.issue_id[0]
    if args.item is not None:
        payload["item"] = args.item
    if args.agent:
        payload["agent"] = args.agent
    else:
        payload["agent"] = ""  # clears the Agent column to '—'
    if args.dims:
        if args.result is None:
            _fail("set-status --dims requires --result checked|finding|unchecked")
        payload["dims"] = args.dims
        payload["result"] = args.result
    _print_json(_api("POST", "/api/issue/status", payload))


def cmd_set_dims(args: argparse.Namespace) -> None:
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {
        "instance_id": args.instance_id,
        "item": args.item,
        "dims": args.dims,
        "result": args.result,
    }
    _print_json(_api("POST", "/api/item/dims", payload))


def _a2a_payload(args: argparse.Namespace) -> Dict[str, Any]:
    """The POST payload of one A2A message; --to is required unless
    --broadcast was given (an absent recipient list would silently be a
    broadcast, so the CLI makes the broadcast an explicit choice)."""
    if args.reply_to and args.type == "info":
        args.type = "response"
    if args.broadcast:
        if args.to:
            _fail("a2a-post: --broadcast and --to exclude each other")
            return {}
        recipients: List[str] = []
    elif args.reply_to and not args.to:
        # A response goes to the sender of the message it answers.
        wanted: str = args.reply_to.lstrip("#Mm")
        recipients = [m["from"] for m in _api("GET", "/api/a2a/messages")["messages"] if str(m["id"]) == wanted]
        if not recipients:
            _fail(f"a2a-post: there is no message {args.reply_to}")
    elif args.to:
        recipients = [name.strip() for name in args.to if name.strip()]
        if not recipients:
            _fail("a2a-post: --to names at least one agent, or use --broadcast")
            return {}
    else:
        _fail("a2a-post: --to NAME ... or --broadcast is required")
        return {}

    if args.type not in A2A_MESSAGE_TYPES:
        _fail(f"a2a-post: type must be one of {', '.join(A2A_MESSAGE_TYPES)}")
        return {}
    if not args.title.strip():
        _fail("a2a-post: --title is required")
        return {}

    return {
        "from": args.from_agent,
        "to": recipients,
        "type": args.type,
        "title": args.title.strip(),
        "description": args.description or "",
        "branch": args.branch or "",
        "directory": args.directory or "",
        "reply_to": args.reply_to or "",
    }


def _a2a_lines(messages: List[Dict[str, Any]]) -> List[str]:
    """One indented block per message: the header line (id, type, from, to,
    time), then the title and the description, then branch and directory of
    the sending agent's worktree."""
    lines: List[str] = []
    for message in messages:
        recipients: str = ",".join(message.get("to") or []) or "broadcast"
        lines.append(f"M{message['id']} {message.get('type', 'info')} "
                     f"{message.get('from', '?')} -> {recipients} "
                     f"({message.get('at', '?')})")
        if message.get("reply_to"):
            lines[-1] += f" re M{message['reply_to']}"
        lines.append(f"  {message.get('title', '')}")
        description: str = str(message.get("description") or "").strip()
        if description:
            lines.append(f"  {description}")
        if message.get("branch") or message.get("directory"):
            where: str = " ".join(part for part in [
                f"branch {message.get('branch')}" if message.get("branch") else "",
                f"at {message.get('directory')}" if message.get("directory") else ""] if part)
            lines.append(f"  [{where}]")
    return lines


def cmd_a2a_post(args: argparse.Namespace) -> None:
    """Send one inter-agent message; the server assigns its id."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = _a2a_payload(args)

    message: Dict[str, Any] = _api("POST", "/api/a2a/post", payload)
    to: str = ",".join(message.get("to") or []) or "broadcast"
    print(f"sent M{message['id']} ({message.get('type')}) "
          f"{message.get('from')} -> {to}: {message.get('title')}")


def _a2a_answered(message: Dict[str, Any], agent: str) -> bool:
    """True when the agent acknowledged or answered the message."""
    agent_l: str = agent.lower()
    return agent_l in (message.get("acks") or []) or agent_l in (message.get("responded") or [])


def _a2a_new_acks(agent: str, seen: Set[Tuple[int, str]]) -> List[str]:
    """Lines for the acknowledgements of the agent's own messages that are not
    in `seen` yet (which they then are)."""
    lines: List[str] = []
    for message in _api("GET", "/api/a2a/messages")["messages"]:
        if message["from"] == agent.lower():
            for name in message.get("acks") or []:
                if (message["id"], name) not in seen:
                    seen.add((message["id"], name))
                    lines.append(f"M{message['id']} acked by {name}: {message['title']}")

    return lines


def cmd_a2a_ack(args: argparse.Namespace) -> None:
    """Acknowledge received messages (recorded on them, no new message)."""
    if not _ensure_server():
        return
    answer: Dict[str, Any] = _api("POST", "/api/a2a/ack", {"agent": args.agent, "ids": args.ids})
    print(f"acked {', '.join(f'M{number}' for number in answer['acked'])}")


def _print_removal(answer: Dict[str, Any]) -> None:
    """Report what a removal took (or would take, with --dry-run)."""
    verb: str = "would remove" if answer.get("dry_run") else "removed"
    ids: str = ", ".join(answer.get("removed_ids") or []) or "none"
    print(f"{verb} {answer['removed']} A2A message(s) ({ids}), kept {answer['kept']}")
    if answer.get("unknown_ids"):
        print(f"unknown id(s), nothing done for them: {', '.join(answer['unknown_ids'])}")


def cmd_a2a_clear(args: argparse.Namespace) -> None:
    """Delete inter-agent messages: all, or those sent before --before. The
    responses to the removed messages go too, unless --keep-responses."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"cleared_by": args.cleared_by,
                               "keep_responses": args.keep_responses,
                               "dry_run": args.dry_run}
    if args.before is not None:
        payload["before"] = args.before
    _print_removal(_api("POST", "/api/a2a/clear", payload))


def cmd_a2a_remove(args: argparse.Namespace) -> None:
    """Delete the inter-agent messages with the given ids, and the responses to
    them, unless --keep-responses."""
    if not _ensure_server():
        return
    payload: Dict[str, Any] = {"cleared_by": args.cleared_by, "ids": args.ids,
                               "keep_responses": args.keep_responses,
                               "dry_run": args.dry_run}
    _print_removal(_api("POST", "/api/a2a/remove", payload))


def _emit(line: str) -> None:
    """Print one line and flush it at once. A watch whose output goes to a file,
    a pipe or a background task must not keep messages in a buffer, or they
    arrive late and nobody acknowledges them in time."""
    print(line, flush=True)


def _a2a_poll(args: argparse.Namespace, after: Optional[str], seen_acks: Set[Tuple[int, str]]) -> Optional[str]:
    """One poll of the inbox: print what is new and return the id to resume after."""
    query: str = f"/api/a2a/messages?agent={urllib.parse.quote(args.agent)}"
    if after:
        query += f"&after={urllib.parse.quote(after)}"
    if args.type:
        query += f"&type={urllib.parse.quote(args.type)}"
    answer: Dict[str, Any] = _api("GET", query)
    messages: List[Dict[str, Any]] = answer.get("messages") or []
    for message in messages:
        for line in _a2a_lines([message]):
            _emit(line)
        if not _a2a_answered(message, args.agent):
            _emit("  >> ACK or RESPOND")
    for line in _a2a_new_acks(args.agent, seen_acks):
        _emit(line)
    next_after: Optional[str] = after
    if messages:
        next_after = str(messages[-1]["id"])
    return next_after


def cmd_a2a_listen(args: argparse.Namespace) -> None:
    """Print this agent's inbox, then keep watching for new messages. A
    --once pass prints the whole inbox (checking the mail) and exits. A watch
    starts AFTER the messages already in the inbox and prints only what
    arrives while it runs (--after or --backlog change the start point).
    The watch runs until it is stopped: it has no time limit unless
    --duration is given. It survives a server restart: while the server is
    unreachable it reports that and retries every --interval seconds. Each
    poll carries the agent name, so the watch also acts as its heartbeat.
    Every line is flushed at once (run it with python -u in the background)."""
    sys.stdout.reconfigure(line_buffering=True)
    if not _ensure_server():
        return
    seen_acks: Set[Tuple[int, str]] = set()
    if not args.once:
        _a2a_new_acks(args.agent, seen_acks)
    if args.once or args.backlog or args.after:
        after: Optional[str] = args.after
    else:
        # A watch reports only what arrives while it runs: start after the
        # messages that are already in the inbox.
        inbox: List[Dict[str, Any]] = _api("GET", f"/api/a2a/messages?agent={urllib.parse.quote(args.agent)}").get("messages") or []
        existing: List[int] = [message["id"] for message in inbox if isinstance(message.get("id"), int)]
        after = str(max(existing)) if existing else None
    deadline: Optional[float] = (time.monotonic() + args.duration
                                 if args.duration is not None else None)
    while True:
        try:
            after = _a2a_poll(args, after, seen_acks)
        except urllib.error.HTTPError as err:
            _fail(f"HTTP {err.code}: {err.read().decode('utf-8', errors='replace').strip()}")
            return
        except (urllib.error.URLError, OSError) as err:
            if args.once:
                _fail(f"review server unreachable: {err}")
                return
            _emit(f"!! review server unreachable ({err}); retrying in {max(args.interval, 1):g} s")
        if args.once:
            return
        if deadline is not None and time.monotonic() >= deadline:
            return
        time.sleep(max(args.interval, 1))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review_cli",
        description="CLI for the Thalabus review coordination server")
    parser.add_argument("--host", default=SERVER_HOST,
                        help=f"address of the review server, given before the command (default: {SERVER_VARIABLE} or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=SERVER_PORT,
                        help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health", help="check (or start) the server")

    p_track = sub.add_parser("track", help="track a review instance (.md file)")
    p_track.add_argument("path", help="path to the checklist .md instance")
    p_track.add_argument("--instance-id", default=None)

    p_untrack = sub.add_parser("untrack", help="stop tracking an instance")
    p_untrack.add_argument("instance_id")

    sub.add_parser("list", help="list tracked instances")

    p_show = sub.add_parser("show", help="show tracking state of an instance")
    p_show.add_argument("instance_id")

    p_claim = sub.add_parser("claim", help="claim an item for this agent")
    p_claim.add_argument("instance_id")
    p_claim.add_argument("item", help="item number in the summary table")
    p_claim.add_argument("--agent", required=True, help="agent name")

    p_work = sub.add_parser(
        "work",
        help="announce the issues you are working on right now; repeat as a "
             "heartbeat (a claim lapses 60 min after your last call)")
    p_work.add_argument("instance_id")
    p_work.add_argument("issue_ids", nargs="+", help="issue ids, e.g. R3 R5")
    p_work.add_argument("--agent", required=True, help="agent name")

    p_release = sub.add_parser(
        "release", help="stop working on issues (done, blocked or switching)")
    p_release.add_argument("instance_id")
    p_release.add_argument("issue_ids", nargs="*", help="issue ids to release")
    p_release.add_argument("--all", action="store_true",
                           help="release every issue this agent works on")
    p_release.add_argument("--agent", required=True, help="agent name")

    p_reset = sub.add_parser(
        "reset-agents",
        help="delete all agent attribution of ONE run: Agent column of items, "
             "'Reported by' of issues, working claims (other runs untouched)")
    p_reset.add_argument("instance_id", help="the run (checklist id)")

    p_add = sub.add_parser("add-issue", help="add an item issue (finding)")
    p_add.add_argument("instance_id")
    p_add.add_argument("--item", required=True, help="item number")
    p_add.add_argument("--severity", required=True,
                       choices=["low", "medium", "high"])
    p_add.add_argument("--where", required=True, nargs="+",
                       help="file:line location(s); one or more")
    p_add.add_argument("--title", help="short title shown on the board")
    p_add.add_argument("--scenario", required=True, help="failure scenario")
    p_add.add_argument("--why", required=True, help="why it matters")
    p_add.add_argument("--fix", required=True, help="concrete fix suggestion")
    p_add.add_argument("--recommendation", default="fix",
                       help="fix / don't fix / free text (default: fix)")
    p_add.add_argument("--agent", required=True, help="agent name")

    for docs_name, docs_help in (
        ("docs-add", "add review documents to items or issues"),
        ("docs-set", "replace the review documents of items or issues"),
        ("docs-remove", "remove review documents from items or issues"),
        ("docs-list", "show the review documents of items or issues"),
    ):
        p_docs = sub.add_parser(docs_name, help=docs_help)
        p_docs.add_argument("instance_id")
        p_docs.add_argument("--item", nargs="+", default=[], metavar="N",
                            help="item numbers, e.g. --item 64 65")
        p_docs.add_argument("--issue", nargs="+", default=[], metavar="R",
                            help="issue ids, e.g. --issue R146 R147")
        p_docs.add_argument("paths", nargs="*",
                            help="documents, repo-relative or absolute, e.g. Documentation/Documents/active/rag/X.md")
        p_docs.add_argument("--files-from", help="file with one document per line (- for standard input)")
    p_upd = sub.add_parser("update-issue", help="update an existing issue")
    p_upd.add_argument("instance_id")
    p_upd.add_argument("--issue-id", required=True, nargs="+",
                       help="one or more issue ids; the given fields apply to all")
    p_upd.add_argument("--severity", choices=["low", "medium", "high"])
    p_upd.add_argument("--where", nargs="+",
                       help="one or more `file:line` locations (replaces the current value)")
    p_upd.add_argument("--title", help="short title shown on the board")
    p_upd.add_argument("--scenario")
    p_upd.add_argument("--why")
    p_upd.add_argument("--fix")
    p_upd.add_argument("--recommendation",
                       help="fix / don't fix / free text")
    p_upd.add_argument("--status")

    p_decide = sub.add_parser(
        "decide-issue",
        help="record a human user decision on an issue (e.g. 'reject'); "
             "the decision is logged with the decider and a UTC timestamp and "
             "closes rejecting/deferring decisions as won't fix")
    p_decide.add_argument("instance_id")
    p_decide.add_argument("--issue-id", required=True, nargs="+",
                          help="one or more issue ids")
    p_decide.add_argument("--decision", required=True,
                          help="free text, e.g. 'reject', 'accept', 'defer'")
    p_decide.add_argument("--decided-by", required=True,
                          help="the user recording the decision")

    p_comment = sub.add_parser(
        "comment-issue",
        help="add a person's comment to one or more issues (e.g. 'fix it, "
             "but with X'); comments are an append-only thread and never "
             "change the issue status")
    p_comment.add_argument("instance_id")
    p_comment.add_argument("--issue-id", required=True, nargs="+",
                           help="one or more issue ids")
    p_comment.add_argument("--text", required=True,
                           help="the comment text")
    p_comment.add_argument("--author", required=True,
                           help="who writes the comment")

    p_comment_edit = sub.add_parser(
        "comment-edit",
        help="correct the text of one existing comment (mangled paste, for "
             "example); the comment keeps its position, author and time")
    p_comment_edit.add_argument("instance_id")
    p_comment_edit.add_argument("--issue-id", required=True, nargs="+",
                                help="one or more issue ids")
    p_comment_edit.add_argument("--index", required=True, type=int,
                                help="1-based position of the comment on the issue")
    p_comment_edit.add_argument("--text", required=True,
                                help="the corrected comment text")
    p_comment_edit.add_argument("--edited-by", required=True,
                                help="who corrects the comment")

    p_comment_delete = sub.add_parser(
        "comment-delete",
        help="remove one comment from an issue; only on a person's request")
    p_comment_delete.add_argument("instance_id")
    p_comment_delete.add_argument("--issue-id", required=True, nargs="+",
                                  help="one or more issue ids")
    p_comment_delete.add_argument("--index", required=True, type=int,
                                  help="1-based position of the comment on the issue")
    p_comment_delete.add_argument("--deleted-by", required=True,
                                  help="the person who asked for the deletion")

    p_delete = sub.add_parser(
        "delete-issue",
        help="delete one or more CLOSED issues (fixed, won't fix, deferred) for good, "
             "with their detail entries; only on a person's request")
    p_delete.add_argument("instance_id")
    p_delete.add_argument("--issue-id", required=True, nargs="+",
                          help="one or more issue ids")
    p_delete.add_argument("--deleted-by", required=True,
                          help="the person who asked for the deletion")

    p_status = sub.add_parser("set-status", help="set issue or item status")
    p_status.add_argument("instance_id")
    p_status.add_argument("--issue-id", nargs="+",
                          help="set the status of one or more issues, e.g. "
                               "--issue-id R1 R2 R3")
    p_status.add_argument("--item", help="set the status of this item number")
    p_status.add_argument("--status", required=True,
                          help="e.g. analysed, fixing, done, open, fixed")
    p_status.add_argument("--agent", default=None)
    p_status.add_argument("--dims", nargs="+",
                          help="dimension codes to mark in the same call "
                               "(corr sec acl arch perf test)")
    p_status.add_argument("--result", choices=["pending", "analysed", "finding"],
                          help="result for --dims (required with --dims)")

    p_move = sub.add_parser(
        "move",
        help="move items and all their issues (comments and decisions included) "
             "from one run to another; item numbers and R-ids are kept, so the "
             "move is refused when the target already has one of them")
    p_move.add_argument("from_id", help="the run the items leave")
    p_move.add_argument("to_id", help="the run the items go to (a new one with --create-file)")
    p_move.add_argument("--items", required=True, nargs="+",
                        help="item numbers to move, e.g. 39 40 42")
    p_move.add_argument("--moved-by", required=True,
                        help="the person who asked for the move (logged in both runs)")
    p_move.add_argument("--create-file",
                        help="create the target run as this new checklist .md and track it")
    p_move.add_argument("--label",
                        help="with --create-file: what the new run reviews, e.g. 'documents'")
    p_move.add_argument("--scope",
                        help="with --create-file: one-line scope for the Metadata table")
    p_move.add_argument("--dry-run", action="store_true",
                        help="check and report what would move; change nothing")

    p_move_issues = sub.add_parser(
        "move-issues",
        help="move single issues, ids and comments kept, into an existing item of another run; "
             "the issues take the target item number")
    p_move_issues.add_argument("issue_ids", nargs="+", help="issue ids to move, e.g. R151 R345")
    p_move_issues.add_argument("--to-run", required=True, help="the tracked run the issues go to")
    p_move_issues.add_argument("--to-item", required=True, help="the item number in the target run")
    p_move_issues.add_argument("--moved-by", help="the person who asked (required to write)")
    p_move_issues.add_argument("--dry-run", action="store_true",
                               help="check and report what would move; change nothing")

    p_renumber = sub.add_parser(
        "renumber-unique",
        help="make every issue id unique across a group of runs (a wildcard over run ids): "
             "a duplicate XNNN gets the next free NNN, any other id gets .MM appended")
    p_renumber.add_argument("pattern", help="run ids as a wildcard, e.g. '2026.12.21 whole-product*'")
    p_renumber.add_argument("--renumbered-by",
                            help="the person who asked (logged in each changed run; required to write)")
    p_renumber.add_argument("--dry-run", action="store_true",
                            help="check and report the duplicates, conflicts and planned changes; "
                                 "change nothing")

    p_dims = sub.add_parser("set-dims", help="set review-core dimension states "
                                             "of an item (Status column)")
    p_dims.add_argument("instance_id")
    p_dims.add_argument("--item", required=True, help="item number")
    p_dims.add_argument("--dims", required=True, nargs="+",
                        help="dimension codes: corr sec acl arch perf test")
    p_dims.add_argument("--result", required=True,
                        choices=["pending", "analysed", "finding"],
                        help="pending, analysed or finding (a finding was recorded)")

    p_items = sub.add_parser("items", help="list the items of a run with status, agent, findings and open issues")
    p_items.add_argument("instance_id")
    p_items.add_argument("--status", help="only the items with this status, e.g. pending")
    p_items.add_argument("--with-open", action="store_true", help="only the items that have open issues")

    p_stats = sub.add_parser("stats", help="figures of a run: items and issues by status, open issues by severity")
    p_stats.add_argument("instance_id")

    p_find = sub.add_parser(
        "find",
        help="search the text of the issues and comments (regular expression, case ignored); "
             "run it before adding a finding to see whether it is recorded already; exit 1 if none")
    p_find.add_argument("pattern")
    p_find.add_argument("--run", nargs="+", help="runs to search (default: all tracked)")
    p_find.add_argument("--item", help="only issues of this item number")
    p_find.add_argument("--status", help="only issues with this status")
    p_find.add_argument("--severity", help="only issues with this severity")

    p_closure = sub.add_parser("closure", help="is the run closed? every item analysed or done, every issue "
                                               "fixed, won't fix or deferred; exit 1 and the gaps if not")
    p_closure.add_argument("instance_id")

    p_many = sub.add_parser(
        "add-issues",
        help="add many issues from a JSON file: a list of objects with item, severity, where "
             "(text or list), scenario, why, fix, optional title, recommendation and run; checked first")
    p_many.add_argument("instance_id", help="the run, unless an entry names its own 'run'")
    p_many.add_argument("--file", required=True, help="the JSON file")
    p_many.add_argument("--agent", required=True, help="agent name")
    p_many.add_argument("--dry-run", action="store_true", help="check the file, add nothing")

    p_item = sub.add_parser("add-item", help="add a pending item to a run, for example a reminder")
    p_item.add_argument("instance_id")
    p_item.add_argument("--number", required=True, help="a free item number")
    p_item.add_argument("--title", required=True, help="what the item reviews")
    p_item.add_argument("--change", help="the Change column, for example the files")
    p_item.add_argument("--added-by", required=True, help="the person who asked for the item")

    p_refresh = sub.add_parser("refresh-summary", help="recompute the Management Summary figures of a run")
    p_refresh.add_argument("instance_id")

    p_rename = sub.add_parser("rename", help="give a run another id (Checklist ID row, tracking, GUI address)")
    p_rename.add_argument("instance_id")
    p_rename.add_argument("new_id")
    p_rename.add_argument("--renamed-by", required=True, help="the person who asked for the rename")

    p_verdict = sub.add_parser("set-verdict", help="write the verdict line of a run's Management Summary")
    p_verdict.add_argument("instance_id")
    p_verdict.add_argument("verdict", help="the verdict text, e.g. 'Ready to Merge - residual risks: ...'")
    p_verdict.add_argument("--set-by", required=True, help="the person who decided the verdict")

    p_archive = sub.add_parser(
        "archive",
        help="move a CLOSED run to Runs.archive with git mv and stop tracking it (staged, not committed)")
    p_archive.add_argument("instance_id")
    p_archive.add_argument("--to", help="archive folder (default: Runs.archive next to the Runs folder)")

    p_post = sub.add_parser(
        "a2a-post",
        help="send an inter-agent message (A2A): to agents, or --broadcast; "
             "the server assigns the id")
    p_post.add_argument("--from", dest="from_agent", required=True, help="the sending agent name")
    p_post.add_argument("--to", nargs="+", default=[], help="recipient agent names")
    p_post.add_argument("--broadcast", action="store_true", help="send to everyone (no recipients)")
    p_post.add_argument("--type", default="info",
                        help=f"message type: {', '.join(A2A_MESSAGE_TYPES)} (default: info)")
    p_post.add_argument("--title", required=True, help="one short self-contained sentence")
    p_post.add_argument("--description", help="optional longer context")
    p_post.add_argument("--branch", help="git branch the sender works on")
    p_post.add_argument("--directory", help="worktree directory the sender works in")
    p_post.add_argument("--reply-to", help="the message this responds to (e.g. M7); type response, "
                                           "recipient: its sender")

    p_ack = sub.add_parser("a2a-ack", help="acknowledge received messages (no reply needed beyond that)")
    p_ack.add_argument("ids", nargs="+", help="message ids, e.g. M7 M8")
    p_ack.add_argument("--agent", required=True, help="your agent name")

    p_fclaim = sub.add_parser(
        "files-claim",
        help="claim the files you are about to edit (again: renews the 60 minutes)")
    p_fclaim.add_argument("paths", nargs="*",
                          help="files, folders or wildcards, relative to the current folder or absolute")
    p_fclaim.add_argument("--files-from", help="more paths from this file, one per line (- for stdin)")
    p_fclaim.add_argument("--agent", required=True, help="agent name")
    p_fclaim.add_argument("--note", help="what you do with these files")
    p_fclaim.add_argument("--issue", nargs="+", help="issue ids you work on in these files, e.g. R146")

    p_frelease = sub.add_parser("files-release", help="release file claims (after a commit: --committed)")
    p_frelease.add_argument("paths", nargs="*", help="files, folders or wildcards to release")
    p_frelease.add_argument("--files-from", help="more paths from this file, one per line (- for stdin)")
    p_frelease.add_argument("--committed", nargs="?", const="HEAD",
                            help="release the files changed by this commit (default: HEAD)")
    p_frelease.add_argument("--all", action="store_true", help="release all your claims")
    p_frelease.add_argument("--agent", required=True, help="agent name")

    p_flist = sub.add_parser("files-list", help="who has claimed which files")
    p_flist.add_argument("--agent", help="only this agent")
    p_flist.add_argument("--unclaimed", action="store_true",
                         help="changed files of this worktree that nobody claimed")

    sub.add_parser("hooks-install", help="install the pre-commit and post-commit git hooks for file claims")
    p_hook = sub.add_parser("files-hook", help="used by the git hooks")
    p_hook.add_argument("hook", choices=HOOK_NAMES)

    p_clear = sub.add_parser(
        "a2a-clear",
        help="delete inter-agent messages (the thread is global, not per run): all, "
             "or those before --before; only on a person's request")
    p_clear.add_argument("--before",
                         help="delete only messages sent before this ISO date or date-time "
                              "(local time without an offset), e.g. 2026-12-26 or 2026-12-26T14:00")
    p_clear.add_argument("--cleared-by", required=True, help="the person who asked")
    p_clear.add_argument("--keep-responses", action="store_true",
                         help="keep the responses to removed messages (default: remove them too)")
    p_clear.add_argument("--dry-run", action="store_true", help="only report what would be removed")

    p_remove = sub.add_parser(
        "a2a-remove",
        help="delete inter-agent messages by id (e.g. M7 M8), and the responses to them; "
             "only on a person's request")
    p_remove.add_argument("ids", nargs="+", help="message numbers, e.g. M7 M8 or 7 8")
    p_remove.add_argument("--cleared-by", required=True, help="the person who asked")
    p_remove.add_argument("--keep-responses", action="store_true",
                          help="keep the responses to removed messages (default: remove them too)")
    p_remove.add_argument("--dry-run", action="store_true", help="only report what would be removed")

    p_listen = sub.add_parser(
        "a2a-listen",
        help="watch an agent's inbox (broadcasts + addressed messages): print "
             "them, then keep polling for new ones (acts as a heartbeat)")
    p_listen.add_argument("--agent", required=True, help="the listening agent name")
    p_listen.add_argument("--after", help="print only messages after this id (e.g. M7)")
    p_listen.add_argument("--backlog", action="store_true",
                          help="a watch also prints the inbox as it stands now "
                               "(default: a watch only prints new arrivals)")
    p_listen.add_argument("--type", help=f"only this message type ({', '.join(A2A_MESSAGE_TYPES)})")
    p_listen.add_argument("--interval", type=float, default=10.0,
                          help="seconds between polls (default: 10)")
    p_listen.add_argument("--duration", type=float,
                          help="stop after this many seconds (default: until interrupted)")
    p_listen.add_argument("--once", action="store_true",
                          help="one pass: print the whole inbox and exit (no polling)")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    global SERVER_HOST, SERVER_PORT
    SERVER_HOST = args.host
    if args.port != SERVER_PORT:
        SERVER_PORT = args.port

    dispatch = {
        "health": cmd_health,
        "track": cmd_track,
        "untrack": cmd_untrack,
        "list": cmd_list,
        "show": cmd_show,
        "claim": cmd_claim,
        "work": cmd_work,
        "release": cmd_release,
        "reset-agents": cmd_reset_agents,
        "add-issue": cmd_add_issue,
        "update-issue": cmd_update_issue,
        "docs-add": cmd_docs_add,
        "docs-set": cmd_docs_set,
        "docs-remove": cmd_docs_remove,
        "docs-list": cmd_docs_list,
        "decide-issue": cmd_decide_issue,
        "comment-issue": cmd_comment_issue,
        "comment-edit": cmd_comment_edit,
        "comment-delete": cmd_comment_delete,
        "delete-issue": cmd_delete_issue,
        "move": cmd_move,
        "renumber-unique": cmd_renumber_unique,
        "move-issues": cmd_move_issues,
        "items": cmd_items,
        "stats": cmd_stats,
        "find": cmd_find,
        "closure": cmd_closure,
        "add-issues": cmd_add_issues,
        "add-item": cmd_add_item,
        "refresh-summary": cmd_refresh_summary,
        "rename": cmd_rename,
        "set-verdict": cmd_set_verdict,
        "archive": cmd_archive,
        "set-status": cmd_set_status,
        "set-dims": cmd_set_dims,
        "a2a-post": cmd_a2a_post,
        "a2a-listen": cmd_a2a_listen,
        "a2a-clear": cmd_a2a_clear,
        "a2a-remove": cmd_a2a_remove,
        "files-claim": cmd_files_claim,
        "files-release": cmd_files_release,
        "files-list": cmd_files_list,
        "files-hook": cmd_files_hook,
        "hooks-install": cmd_hooks_install,
        "a2a-ack": cmd_a2a_ack,
    }
    handler = dispatch[args.command]
    try:
        handler(args)
    except urllib.error.HTTPError as err:
        body: str = err.read().decode("utf-8", errors="replace")
        _fail(f"HTTP {err.code}: {body.strip()}")


if __name__ == "__main__":
    main()