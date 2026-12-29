/* Review GUI: single page, no framework. Data comes from the /api endpoints
   of review_server.py; every decision is written back through the same API
   (/api/issue/decide + /api/issue/status), so the checklist .md stays the
   source of truth. */
"use strict";

const COLUMNS = [
  {id: "undecided", label: "Undecided", color: "var(--col-undecided)", verb: "reopen", status: "open"},
  {id: "willfix", label: "Will fix", color: "var(--col-willfix)", verb: "accept", status: "fix planned"},
  {id: "wontfix", label: "Won't fix", boardLabel: "Won't fix / Deferred", also: ["deferred"], color: "var(--col-wontfix)", verb: "reject", status: "won't fix"},
  {id: "deferred", label: "Deferred", onBoard: false, color: "var(--col-deferred)", verb: "defer", status: "deferred"},
  {id: "fixed", label: "Fixed", color: "var(--col-fixed)", verb: null, status: "fixed"},
];
const SEVERITIES = ["high", "medium", "low"];
const DIM_LABELS = {
  corr: "Correctness",
  sec: "Security",
  acl: "ACL",
  arch: "Architecture",
  perf: "Performance",
  test: "Tests",
};
const DIM_NUMBERS = {corr: "3.1", sec: "3.2", acl: "3.3", arch: "3.4", perf: "3.5", test: "3.6"};
const POLL_MS = 5000;

/* The selected run lives in the URL path (/run/<id>) so it survives a refresh
   and can be shared; view and open issue ride along as query parameters. */
function runFromPath() {
  const match = window.location.pathname.match(/^\/run\/(.+)$/);
  return match ? decodeURIComponent(match[1]) : "";
}

const state = {
  runs: [],
  runTitles: {},
  runId: runFromPath() || localStorage.getItem("review.run") || "",
  data: null,
  dataKey: "",
  dashboard: null,
  view: localStorage.getItem("review.view") || "board",
  theme: localStorage.getItem("review.theme") || "dark",
  reviewer: localStorage.getItem("review.reviewer") || "",
  selectedId: "",
  sort: {key: "severity", dir: -1},
  filters: {search: "", severities: new Set(SEVERITIES), agent: "", item: ""},
  // "Working" filter shared by Board, Table and Items (header agent pills toggle it):
  // "" = all, "any agent", "nobody" or an agent name.
  worker: "",
  itemFilters: {number: "", kind: "", item: "", change: "", status: "", agent: "", issues: ""},
  tableFilters: {id: "", severity: "", status: "", kind: "", item: "", where: "", scenario: "", worker: "", agent: ""},
  dragging: false,
  docHtmlKey: "",
  a2aMessages: [],
  a2aKey: "",
  a2aTypes: [],
  a2aFilters: {type: "", from: "", search: ""},
  fileClaims: [],
  fileClaimsKey: "",
};

function updateUrl() {
  if (!state.runId) {
    return;
  }
  const params = new URLSearchParams();
  if (state.view !== "board") {
    params.set("view", state.view);
  }
  if (state.selectedId) {
    params.set("issue", state.selectedId);
  }
  if (state.filters.item) {
    params.set("item", state.filters.item);
  }
  if (state.worker) {
    params.set("worker", state.worker);
  }
  const query = params.toString();
  const url = "/run/" + encodeURIComponent(state.runId) + (query ? "?" + query : "");
  if (url !== window.location.pathname + window.location.search) {
    history.replaceState(null, "", url);
  }
}

function $(selector) {
  return document.querySelector(selector);
}

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") {
      node.className = value;
    } else if (key === "text") {
      node.textContent = value;
    } else if (key.startsWith("on")) {
      node.addEventListener(key.slice(2), value);
    } else if (key === "style") {
      node.setAttribute("style", value);
    } else if (value !== null && value !== undefined && value !== false) {
      node.setAttribute(key, value === true ? "" : value);
    }
  }
  for (const child of [].concat(children || [])) {
    if (child === null || child === undefined || child === false) {
      continue;
    }
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

function toast(message, isError) {
  const node = $("#toast");
  node.textContent = message;
  node.className = "show" + (isError ? " error" : "");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => {
    node.className = "";
  }, isError ? 5000 : 2200);
}

async function api(method, path, body) {
  const response = await fetch(path, {
    method: method,
    headers: {"Content-Type": "application/json"},
    body: body ? JSON.stringify(body) : undefined,
  });
  const json = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(json.error || (response.status + " " + response.statusText));
  }
  return json;
}

/* ---------- derived data ---------- */

function baseName(path) {
  return String(path || "").split(/[\\/]/).pop();
}

/* Provenance of an issue: the checklist item it was recorded on, and whether
   that item is a feature chain (b2/a2) or a file (b1/a1). */
function runStrategies() {
  const list = (state.data && state.data.strategies) || [];
  return {
    file: list.some((x) => x === "a1" || x === "b1"),
    feature: list.some((x) => x === "a2" || x === "b2"),
    letter: list.some((x) => x.startsWith("a")) && !list.some((x) => x.startsWith("b")) ? "a" : "b",
  };
}

function itemKind(item) {
  const strategies = runStrategies();
  let kind = "file";
  if (strategies.file && !strategies.feature) {
    kind = "file";
  } else if (strategies.feature && !strategies.file) {
    kind = "feature";
  } else if (item) {
    // Combined run: file items carry a change kind (M/A/D/R), features a description.
    kind = /^[MADRC]\d*$/i.test(String(item.change || "").trim()) ? "file" : "feature";
  }
  return kind;
}

function strategyTag(kind) {
  return runStrategies().letter + (kind === "feature" ? "2" : "1");
}

function itemOf(issue) {
  return (state.data.items || []).find((it) => String(it.number) === String(issue.item)) || null;
}

function provenance(issue) {
  const item = itemOf(issue);
  const kind = itemKind(item);
  return {
    kind: kind,
    tag: strategyTag(kind),
    number: issue.item,
    name: item ? item.item : "item " + issue.item,
    item: item,
  };
}

function columnOf(issue) {
  const status = String(issue.status || "open").toLowerCase();
  const decision = String(issue.decision || "").toLowerCase();
  let column = "undecided";
  // A fixed issue is closed: it belongs in Fixed whatever decision was
  // recorded earlier; agents may write the status as 'fixed (verified)' etc.
  if (/^(fixed|done|resolved|verified|closed)\b/.test(status)) {
    column = "fixed";
  } else if (status === "deferred" || (status === "won't fix" && decision.startsWith("defer"))) {
    column = "deferred";
  } else if (status === "won't fix" || status === "wont fix") {
    column = "wontfix";
  } else if (status === "in progress" || status === "fix planned") {
    column = "willfix";
  }
  return column;
}

function columnById(id) {
  return COLUMNS.find((c) => c.id === id);
}

function severityRank(severity) {
  return {high: 3, medium: 2, low: 1}[String(severity).toLowerCase()] || 0;
}

function sevColor(severity) {
  return {high: "var(--sev-high)", medium: "var(--sev-medium)", low: "var(--sev-low)"}[severity] || "var(--col-undecided)";
}

/* Agent filters offer "any agent": everything with a non-empty agent. */
const ANY_AGENT = "any agent";

function hasAgent(name) {
  return Boolean(name) && name !== "—";
}

/* Does the set of agents working on something match the shared Working filter? */
function workerFilterMatches(names) {
  let result = true;
  if (state.worker === ANY_AGENT) {
    result = names.length > 0;
  } else if (state.worker === "nobody") {
    result = names.length === 0;
  } else if (state.worker) {
    result = names.includes(state.worker);
  }

  return result;
}

/* Agents currently working (plus the selected one, so the filter never
   silently resets when that agent stops). */
function workerNames() {
  const names = new Set(Object.values((state.data && state.data.working) || {}).map((w) => w.agent));
  if (state.worker && state.worker !== ANY_AGENT && state.worker !== "nobody") {
    names.add(state.worker);
  }

  return [...names].sort();
}

/* Fill a Working select (filter bar, Table column, Items column). */
function syncWorkerSelect(select, firstLabel) {
  select.replaceChildren(
    el("option", {value: "", text: firstLabel}),
    el("option", {value: ANY_AGENT, text: "Any agent"}),
    el("option", {value: "nobody", text: "Nobody"}),
    ...workerNames().map((n) => el("option", {value: n, text: n})));
  select.value = state.worker;
}

function filteredIssues() {
  const f = state.filters;
  const needle = f.search.trim().toLowerCase();
  return (state.data.issues || []).filter((issue) => {
    if (!f.severities.has(String(issue.severity).toLowerCase())) {
      return false;
    }
    if (f.agent === ANY_AGENT) {
      if (!hasAgent(issue.agent)) {
        return false;
      }
    } else if (f.agent && issue.agent !== f.agent) {
      return false;
    }
    if (f.item && String(issue.item) !== f.item) {
      return false;
    }
    if (state.worker) {
      const claim = workerOf(issue);
      if (!workerFilterMatches(claim ? [claim.agent] : [])) {
        return false;
      }
    }
    if (needle) {
      const prov = provenance(issue);
      const haystack = [
        issue.id, issue.title, issue.scenario, issue.why, issue.fix, issue.recommendation,
        (issue.where || []).join(" "), prov.name, prov.kind, prov.tag, issue.agent,
      ].join(" ").toLowerCase();
      if (!haystack.includes(needle)) {
        return false;
      }
    }
    return true;
  });
}

/* Who works on an issue right now: only agents that announced it with
   `work` and are still active; the reporter says nothing about that. */
function workerOf(issue) {
  const working = (state.data && state.data.working) || {};
  return working[issue.id] || null;
}

function sortedIssues(issues) {
  const key = state.sort.key;
  const dir = state.sort.dir;
  const value = (issue) => {
    if (key === "severity") {
      return severityRank(issue.severity);
    }
    if (key === "id") {
      return parseInt(String(issue.id).replace(/\D/g, ""), 10) || 0;
    }
    if (key === "item") {
      return parseInt(issue.item, 10) || 0;
    }
    if (key === "status") {
      return COLUMNS.findIndex((c) => c.id === columnOf(issue));
    }
    if (key === "kind") {
      return provenance(issue).kind;
    }
    if (key === "worker") {
      return (workerOf(issue) || {agent: ""}).agent;
    }
    return String(issue[key] || "").toLowerCase();
  };
  return issues.slice().sort((a, b) => {
    const va = value(a);
    const vb = value(b);
    let result = va < vb ? -1 : va > vb ? 1 : 0;
    if (result === 0) {
      result = (parseInt(String(a.id).replace(/\D/g, ""), 10) || 0) - (parseInt(String(b.id).replace(/\D/g, ""), 10) || 0);
    }
    return result * dir;
  });
}

/* ---------- decisions ---------- */

async function ensureReviewer() {
  if (!state.reviewer) {
    const name = window.prompt("Your name (recorded with each decision):", "");
    if (name && name.trim()) {
      state.reviewer = name.trim();
      localStorage.setItem("review.reviewer", state.reviewer);
      renderReviewer();
    }
  }
  return state.reviewer;
}

/* Record the decision for one issue and align its status; no reload. */
async function applyMove(issue, columnId, comment, reviewer) {
  const column = columnById(columnId);
  if (column.verb) {
    const text = column.verb + (comment ? " — " + comment.replace(/\s+/g, " ").trim() : "");
    const updated = await api("POST", "/api/issue/decide", {
      instance_id: state.runId,
      issue_id: issue.id,
      decision: text,
      decided_by: reviewer,
    });
    if (String(updated.status).toLowerCase() !== column.status) {
      await api("POST", "/api/issue/status", {
        instance_id: state.runId,
        issue_id: issue.id,
        status: column.status,
      });
    }
  } else {
    await api("POST", "/api/issue/status", {
      instance_id: state.runId,
      issue_id: issue.id,
      status: column.status,
    });
  }
}

/* Review documents of an issue, read-only: they are attached with review_cli.py docs-add/docs-set. */
function documentsBlock(issue) {
  const documents = issue.documents || [];
  return documents.length
    ? el("ul", {class: "doc-list"}, documents.map((path) => el("li", {}, [el("code", {text: path})])))
    : el("p", {class: "muted", text: "No documents attached yet."});
}

/* Add a person's comment to the issue's thread; returns true when saved. */
async function addComment(issueId, text) {
  let saved = false;
  const comment = String(text || "").trim();
  if (comment) {
    try {
      const reviewer = await ensureReviewer();
      if (!reviewer) {
        toast("A name is needed to add a comment", true);
      } else {
        await api("POST", "/api/issue/comment", {
          instance_id: state.runId,
          issue_id: issueId,
          comment: comment,
          author: reviewer,
        });
        saved = true;
      }
    } catch (err) {
      toast(String(err.message || err), true);
    }
  }
  return saved;
}

/* Footer action: save the typed text as a comment and, optionally, apply a decision. */
async function submitFooter(issue, columnId) {
  const box = $("#drawer").querySelector(".comment-box");
  const text = box ? box.value : "";
  let proceed = true;
  if (text.trim()) {
    proceed = await addComment(issue.id, text);
    if (proceed) {
      box.value = "";
      toast("Comment added to " + issue.id);
    }
  }
  if (proceed && columnId) {
    await moveIssue(issue.id, columnId, "");
  }
  if (proceed) {
    await loadData(true);
  }
}

async function moveIssue(issueId, columnId, comment) {
  const column = columnById(columnId);
  const issue = state.data.issues.find((i) => i.id === issueId);
  if (!issue || columnOf(issue) === columnId && !comment) {
    return;
  }
  try {
    let reviewer = "";
    if (column.verb) {
      reviewer = await ensureReviewer();
      if (!reviewer) {
        toast("A name is needed to record the decision", true);
        return;
      }
    }
    await applyMove(issue, columnId, comment, reviewer);
    toast(issueId + " → " + column.label);
    await loadData(true);
  } catch (err) {
    toast(String(err.message || err), true);
  }
}

/* Bulk "Will fix" for the undecided issues that pass the current filters. */
function bulkTargets(predicate) {
  return filteredIssues().filter((i) => columnOf(i) === "undecided" && predicate(i));
}

function isRecommended(issue) {
  return /^fix\b/i.test(String(issue.recommendation || "").trim());
}

async function bulkWillFix(label, predicate) {
  const targets = bulkTargets(predicate);
  if (!targets.length) {
    toast("No undecided " + label + " issues");
    return;
  }
  const reviewer = await ensureReviewer();
  if (!reviewer) {
    toast("A name is needed to record the decision", true);
    return;
  }
  if (!window.confirm("Mark " + targets.length + " undecided " + label + " issue(s) as Will fix?\n"
    + targets.map((i) => i.id).join(", "))) {
    return;
  }
  const failed = [];
  for (const issue of targets) {
    try {
      await applyMove(issue, "willfix", "bulk: " + label, reviewer);
    } catch (err) {
      failed.push(issue.id + ": " + (err.message || err));
    }
  }
  await loadData(true);
  if (failed.length) {
    toast(failed.length + " failed — " + failed[0], true);
  } else {
    toast(targets.length + " issues → Will fix");
  }
}

function bulkToolbar() {
  const groups = [
    ["high", "high", (i) => String(i.severity).toLowerCase() === "high"],
    ["medium", "medium", (i) => String(i.severity).toLowerCase() === "medium"],
    ["low", "low", (i) => String(i.severity).toLowerCase() === "low"],
    ["recommended", "recommended (fix)", isRecommended],
  ];
  const buttons = groups.map(([key, label, predicate]) => {
    const count = bulkTargets(predicate).length;
    return el("button", {
      class: "bulk-btn " + key,
      disabled: count === 0,
      title: "Mark all undecided " + label + " issues (current filters) as Will fix",
      onclick: () => bulkWillFix(label, predicate),
    }, [label.split(" ")[0] + " ", el("span", {class: "count", text: String(count)})]);
  });
  return el("div", {class: "bulk"}, [el("span", {class: "muted", text: "Will fix all:"}), ...buttons]);
}

/* ---------- rendering: top bar and filters ---------- */

/* Run ids are <date>-<runNr> (2026.12.18-1): newest date first, then highest run number. */
function sortRunsNewestFirst(ids) {
  const parts = (id) => {
    const m = /^(.*)-(\d+)$/.exec(String(id));
    return m ? {date: m[1], nr: parseInt(m[2], 10)} : {date: String(id), nr: 0};
  };
  return [...ids].sort((a, b) => {
    const pa = parts(a);
    const pb = parts(b);
    let order = pb.date.localeCompare(pa.date);
    if (order === 0) {
      order = pb.nr - pa.nr;
    }
    return order;
  });
}

function renderRunSelect() {
  const select = $("#run-select");
  const key = state.runs.join("|") + "#" + state.runId;
  if (select.dataset.key === key) {
    return;
  }
  select.dataset.key = key;
  select.replaceChildren(...state.runs.map((id) => el("option", {value: id, text: id})));
  if (!state.runs.length) {
    select.append(el("option", {value: "", text: "no tracked run"}));
  }
  select.value = state.runId;
  renderRunTitle();
}

/* Meaningful title of the selected run (its checklist filename without the
   leading date / run-id part), shown right of the run dropdown. */
function renderRunTitle() {
  const node = $("#run-title");
  if (!node) {
    return;
  }
  const id = state.runId;
  const title = state.runTitles[id] || "";
  node.textContent = title;
  node.title = title ? title + "  (" + id + ")" : id;
}

function renderReviewer() {
  $("#reviewer-btn").textContent = "👤 " + (state.reviewer || "set name");
}

function renderTheme() {
  const root = document.documentElement;
  if (state.theme === "auto") {
    root.removeAttribute("data-theme");
  } else {
    root.setAttribute("data-theme", state.theme);
  }
  $("#theme-btn").textContent = {dark: "🌙 Dark", light: "☀️ Light", auto: "🖥 Auto"}[state.theme];
}

function renderHeader() {
  const data = state.data;
  const items = data.items || [];
  const issues = data.issues || [];
  const analysed = items.filter((i) => ["analysed", "fixing", "done"].includes(i.status)).length;
  const total = items.length || 1;
  $("#progress-fill").style.width = Math.round((analysed / total) * 100) + "%";
  $("#progress-text").textContent = analysed + " / " + items.length + " items";

  const open = issues.filter((i) => columnOf(i) === "undecided");
  const sevChips = SEVERITIES.map((sev) => {
    const count = open.filter((i) => String(i.severity).toLowerCase() === sev).length;
    return el("span", {class: "chip", title: "Undecided " + sev + " issues"}, [
      el("span", {class: "dot", style: "background:" + sevColor(sev)}),
      count + " " + sev,
    ]);
  });
  $("#sev-counts").replaceChildren(el("span", {class: "muted", text: "undecided:"}), ...sevChips);

  // Agents working right now, with their issues; nothing when nobody works.
  const byAgent = {};
  for (const [issueId, claim] of Object.entries(data.working || {})) {
    (byAgent[claim.agent] = byAgent[claim.agent] || []).push(issueId);
  }
  const chips = Object.entries(byAgent).sort().map(([agent, ids]) =>
    el("button", {
      class: "chip worker" + (state.worker === agent ? " selected" : ""),
      title: agent + " is working on " + ids.join(", ") + " (click to filter the views by this agent; click again to clear)",
      onclick: () => {
        state.worker = state.worker === agent ? "" : agent;
        renderAll();
      },
    }, [el("span", {class: "pulse"}), agent + " · " + ids.join(", ")]));
  $("#workers").replaceChildren(...chips);
}

function renderFilters() {
  const issues = state.data.issues || [];
  const sevBox = $("#f-sev");
  sevBox.replaceChildren(...SEVERITIES.map((sev) =>
    el("button", {
      class: "chip" + (state.filters.severities.has(sev) ? "" : " off"),
      onclick: () => {
        if (state.filters.severities.has(sev)) {
          state.filters.severities.delete(sev);
        } else {
          state.filters.severities.add(sev);
        }
        renderAll();
      },
    }, [el("span", {class: "dot", style: "background:" + sevColor(sev)}), sev])));

  const agentSelect = $("#f-agent");
  const agents = [...new Set(issues.map((i) => i.agent))].sort();
  agentSelect.replaceChildren(
    el("option", {value: "", text: "All reporters"}),
    el("option", {value: ANY_AGENT, text: "Any agent"}),
    ...agents.map((a) => el("option", {value: a, text: a})));
  agentSelect.value = state.filters.agent;
  syncWorkerSelect($("#f-worker"), "Working: all");

  const itemSelect = $("#f-item");
  const withIssues = new Set(issues.map((i) => String(i.item)));
  const items = (state.data.items || []).filter((it) => withIssues.has(String(it.number)));
  const groups = {feature: [], file: []};
  for (const it of items) {
    groups[itemKind(it)].push(it);
  }
  const optgroup = (label, list) => list.length
    ? el("optgroup", {label: label}, list.map((it) =>
      el("option", {value: String(it.number), text: "#" + it.number + " " + baseName(it.item)})))
    : null;
  itemSelect.replaceChildren(
    el("option", {value: "", text: "All features and files"}),
    optgroup("Features (b2)", groups.feature),
    optgroup("Files (b1)", groups.file));
  itemSelect.value = state.filters.item;
}

/* ---------- rendering: review-dimension bar ---------- */

/* Six segments, one per review-core dimension 3.1-3.6 of the item the issue
   was found on: grey pending, green analysed, red finding. */
function dimBar(item, labelled) {
  const dims = (item && item.dims) || {};
  const segments = Object.keys(DIM_LABELS).map((code) => {
    const result = dims[code] || "pending";
    const text = DIM_NUMBERS[code] + " " + DIM_LABELS[code] + ": " + result;
    return el("i", {class: "seg " + result, title: text}, labelled ? [DIM_NUMBERS[code]] : []);
  });
  return el("span", {class: "dimbar" + (labelled ? " labelled" : "")}, segments);
}

/* ---------- rendering: provenance ---------- */

function provChip(issue, long) {
  const prov = provenance(issue);
  const icon = prov.kind === "feature" ? "◆" : "▤";
  const label = long
    ? prov.tag + " " + prov.kind + " · #" + prov.number + " " + baseName(prov.name)
    : prov.tag + " · " + baseName(prov.name);
  return el("span", {
    class: "prov " + prov.kind,
    title: (prov.kind === "feature" ? "Feature item (" : "File item (") + prov.tag + ") #" + prov.number + ": " + prov.name,
  }, [icon + " " + label]);
}

/* ---------- rendering: board ---------- */

function renderCard(issue) {
  const card = el("div", {
    class: "card" + (issue.id === state.selectedId ? " selected" : ""),
    draggable: "true",
    "data-id": issue.id,
    style: "--sev-color:" + sevColor(String(issue.severity).toLowerCase()),
    onclick: () => openDrawer(issue.id),
    ondragstart: (event) => {
      state.dragging = true;
      event.dataTransfer.setData("text/plain", issue.id);
      event.dataTransfer.effectAllowed = "move";
      card.classList.add("dragging");
    },
    ondragend: () => {
      state.dragging = false;
      card.classList.remove("dragging");
      document.querySelectorAll(".column.drop-target").forEach((c) => c.classList.remove("drop-target"));
    },
  }, [
    el("div", {class: "row1"}, [
      el("span", {class: "rid", text: issue.id}),
      el("span", {class: "pill " + String(issue.severity).toLowerCase(), text: issue.severity}),
      columnOf(issue) === "deferred" ? el("span", {class: "tag-deferred", text: "deferred"}) : null,
    ]),
    issue.title ? el("div", {class: "title", text: issue.title}) : null,
    el("div", {class: "scenario", text: issue.scenario}),
    dimBar(itemOf(issue), false),
    el("div", {class: "meta"}, [
      provChip(issue, false),
      el("span", {class: "file", text: baseName((issue.where || [])[0] || "")}),
      workerOf(issue) ? el("span", {class: "working", title: "Working on this now", text: "⚙ " + workerOf(issue).agent}) : null,
    ]),
  ]);
  return card;
}

function renderBoard() {
  const view = $("#view-board");
  const issues = sortedIssues(filteredIssues());
  const board = el("div", {class: "board"});
  for (const column of COLUMNS.filter((c) => c.onBoard !== false)) {
    // a merged column also holds the issues of the columns listed in `also`
    const ids = [column.id].concat(column.also || []);
    const list = issues.filter((i) => ids.includes(columnOf(i)));
    const cards = el("div", {class: "cards"}, list.length ? list.map(renderCard) : [el("div", {class: "empty", text: "—"})]);
    const node = el("div", {
      class: "column",
      style: "--col-color:" + column.color,
      ondragover: (event) => {
        event.preventDefault();
        node.classList.add("drop-target");
      },
      ondragleave: () => node.classList.remove("drop-target"),
      ondrop: (event) => {
        event.preventDefault();
        node.classList.remove("drop-target");
        moveIssue(event.dataTransfer.getData("text/plain"), column.id, "");
      },
    }, [
      el("h4", {}, [column.boardLabel || column.label, el("span", {class: "count", text: String(list.length)})]),
      cards,
    ]);
    board.append(node);
  }
  const scrollPositions = [...view.querySelectorAll(".cards")].map((c) => c.scrollTop);
  view.replaceChildren(bulkToolbar(), board);
  view.querySelectorAll(".cards").forEach((c, i) => {
    c.scrollTop = scrollPositions[i] || 0;
  });
}

/* ---------- rendering: table ---------- */

const tableUi = {table: null, head: null, body: null, count: null, inputs: {}};

const TABLE_COLUMNS = [
  ["id", "ID"], ["severity", "Severity"], ["status", "Decision"], ["kind", "Source"],
  ["item", "Item"], ["where", "Where"], ["scenario", "Scenario"], ["worker", "Working"],
  ["agent", "Reported by"],
];

function tableFilterInput(key, node) {
  const apply = () => {
    if (key === "worker") {
      state.worker = node.value;
      renderAll();
    } else {
      state.tableFilters[key] = node.value;
      renderTableRows();
    }
  };
  node.addEventListener("input", apply);
  node.addEventListener("change", apply);
  tableUi.inputs[key] = node;

  return node;
}

/* Header with sort + column filters is built once (typing in a filter box
   survives the 5 s refresh); only the rows are redrawn. */
function ensureTable() {
  if (tableUi.table) {
    return;
  }
  const text = (key) => {
    const node = el("input", {type: "text", size: "1"});
    node.placeholder = "filter…";
    return tableFilterInput(key, node);
  };
  const select = (key) => tableFilterInput(key, el("select", {}));
  const controls = {
    id: text("id"),
    severity: select("severity"),
    status: select("status"),
    kind: select("kind"),
    item: text("item"),
    where: text("where"),
    scenario: text("scenario"),
    worker: select("worker"),
    agent: select("agent"),
  };
  tableUi.head = TABLE_COLUMNS.map(([key, label]) => el("th", {
    onclick: () => {
      state.sort = {key: key, dir: state.sort.key === key ? -state.sort.dir : 1};
      renderTableRows();
    },
  }, [label]));
  tableUi.labels = TABLE_COLUMNS.map(([, label]) => label);
  tableUi.count = el("div", {class: "muted items-count"});
  tableUi.body = el("tbody", {});
  tableUi.table = el("table", {class: "data"}, [
    el("thead", {}, [
      el("tr", {}, tableUi.head),
      el("tr", {class: "colfilters"}, TABLE_COLUMNS.map(([key]) => el("th", {}, [controls[key]]))),
    ]),
    tableUi.body,
  ]);
  itemSelectOptions(tableUi.inputs.severity, SEVERITIES, "all");
  itemSelectOptions(tableUi.inputs.status, COLUMNS.map((c) => c.label), "all");
  itemSelectOptions(tableUi.inputs.kind, ["feature", "file"], "all");
  $("#view-table").replaceChildren(tableUi.count, tableUi.table);
}

function clearTableFilters() {
  state.tableFilters = {id: "", severity: "", status: "", kind: "", item: "", where: "", scenario: "", worker: "", agent: ""};
  Object.values(tableUi.inputs).forEach((node) => {
    node.value = "";
  });
}

function renderTable() {
  ensureTable();
  syncWorkerSelect(tableUi.inputs.worker, "all");
  const names = [...new Set((state.data.issues || []).map((i) => i.agent).filter(hasAgent))].sort();
  const reporters = [ANY_AGENT, ...names];
  itemSelectOptions(tableUi.inputs.agent, reporters, "all");
  if (!reporters.includes(state.tableFilters.agent)) {
    state.tableFilters.agent = "";
  }
  renderTableRows();
}

/* Table column filters, on top of the shared filters of filteredIssues().
   Used by the Table rows and by the drawer's next / prev. */
function matchesTableFilters(issue) {
  const f = state.tableFilters;
  const has = (value, needle) => String(value || "").toLowerCase().includes(String(needle).trim().toLowerCase());
  const prov = provenance(issue);
  const result = (f.id.trim() === "" || has(issue.id, f.id))
    && (f.severity === "" || String(issue.severity).toLowerCase() === f.severity)
    && (f.status === "" || columnById(columnOf(issue)).label === f.status)
    && (f.kind === "" || prov.kind === f.kind)
    && (f.item === "" || has("#" + prov.number + " " + baseName(prov.name), f.item))
    && (f.where === "" || has((issue.where || []).join(" "), f.where))
    && (f.scenario === "" || has(issue.scenario, f.scenario))
    && (f.agent === "" || (f.agent === ANY_AGENT ? hasAgent(issue.agent) : issue.agent === f.agent));

  return result;
}

function renderTableRows() {
  const f = state.tableFilters;
  const base = filteredIssues();
  const issues = sortedIssues(base.filter(matchesTableFilters));
  TABLE_COLUMNS.forEach(([key, label], i) => {
    tableUi.head[i].textContent = label + (state.sort.key === key ? (state.sort.dir > 0 ? " ▲" : " ▼") : "");
  });
  const rows = issues.map((issue) => {
    const column = columnById(columnOf(issue));
    const prov = provenance(issue);
    const worker = workerOf(issue);
    return el("tr", {
      class: issue.id === state.selectedId ? "selected" : "",
      onclick: () => openDrawer(issue.id),
    }, [
      el("td", {class: "mono", text: issue.id}),
      el("td", {}, [el("span", {class: "pill " + String(issue.severity).toLowerCase(), text: issue.severity})]),
      el("td", {}, [el("span", {class: "status-tag", style: "--col-color:" + column.color, text: column.label})]),
      el("td", {}, [el("span", {
        class: "prov " + prov.kind,
        title: provChip(issue, true).title,
        text: (prov.kind === "feature" ? "◆ " : "▤ ") + prov.tag,
      })]),
      el("td", {text: "#" + prov.number + " " + baseName(prov.name)}),
      el("td", {class: "mono", text: (issue.where || []).map(baseName).join(", ")}),
      el("td", {text: String(issue.title || issue.scenario).slice(0, 140)}),
      el("td", {}, worker ? [el("span", {class: "working", text: "⚙ " + worker.agent})] : []),
      el("td", {class: "muted", text: issue.agent}),
    ]);
  });
  tableUi.body.replaceChildren(...rows);
  const active = Object.values(f).some((v) => v !== "") || state.worker !== "";
  tableUi.count.replaceChildren(
    issues.length + " / " + base.length + " issues ",
    ...(active ? [el("button", {
      class: "ghost items-clear",
      text: "Clear column filters",
      onclick: () => {
        clearTableFilters();
        state.worker = "";
        renderAll();
      },
    })] : []));
}

/* ---------- rendering: items ---------- */

/* Item status for the Items view, derived from the item's issues:
   done = no issues, or every issue fixed / won't fix;
   open = some issue still undecided, will-fix or deferred;
   pending = not reviewed yet (and nothing reported).
   The lifecycle states are pending / analysis ongoing / analysed / fixing /
   done / blocked: everything but analysed / fixing / done is unreviewed, so
   a claimed item without findings shows as pending, never as done. */
function itemStatus(item, mine) {
  const unreviewed = !/^(analysed|fixing|done)\b/i.test(String(item.status || ""));
  let result = "done";
  if (mine.length === 0) {
    result = unreviewed ? "pending" : "done";
  } else if (mine.some((i) => !["fixed", "wontfix"].includes(columnOf(i)))) {
    result = "open";
  }

  return result;
}

/* Agents working on an item right now: the one that claimed the item while
   its analysis/fix is ongoing, plus whoever works on any of its issues. */
function itemWorkers(item, mine) {
  const names = new Set();
  const claimant = String(item.agent || "");
  if (claimant && claimant !== "—" && /^(analysis ongoing|fixing)/i.test(String(item.status || ""))) {
    names.add(claimant);
  }
  for (const issue of mine) {
    const worker = workerOf(issue);
    if (worker) {
      names.add(worker.agent);
    }
  }

  return [...names].sort();
}

const itemsUi = {table: null, body: null, count: null, inputs: {}};

function itemFilterInput(key, node) {
  const apply = () => {
    if (key === "agent") {
      state.worker = node.value;
      renderAll();
    } else {
      state.itemFilters[key] = node.value;
      renderItemRows();
    }
  };
  node.addEventListener("input", apply);
  node.addEventListener("change", apply);
  itemsUi.inputs[key] = node;

  return node;
}

function itemSelectOptions(select, options, keepFirst) {
  const current = select.value;
  select.replaceChildren(
    el("option", {value: "", text: keepFirst}),
    ...options.map((o) => el("option", {value: o, text: o})));
  select.value = options.includes(current) ? current : "";
}

/* The table skeleton (header + column filters) is built once, so typing in a
   filter box is not interrupted by the 5 s refresh; only the rows are redrawn. */
function ensureItemsTable() {
  if (itemsUi.table) {
    return;
  }
  const text = (key, ph) => {
    const node = el("input", {type: "text", size: "1"});
    node.placeholder = ph;
    return itemFilterInput(key, node);
  };
  const select = (key) => itemFilterInput(key, el("select", {}));
  const labels = ["#", "Kind", "Item", "Change", "Status", "Dimensions", "Working", "Issues"];
  const filters = [
    null,
    null,
    text("item", "filter…"),
    text("change", "filter…"),
    select("status"),
    null,
    select("agent"),
    text("issues", "R-id…"),
  ];
  itemsUi.count = el("div", {class: "muted items-count"});
  itemsUi.body = el("tbody", {});
  itemsUi.table = el("table", {class: "data"}, [
    el("thead", {}, [
      el("tr", {}, labels.map((h) => el("th", {text: h}))),
      el("tr", {class: "colfilters"}, filters.map((f) => el("th", {}, f ? [f] : []))),
    ]),
    itemsUi.body,
  ]);
  itemSelectOptions(itemsUi.inputs.status, ["ongoing", "done"], "all");
  $("#view-items").replaceChildren(itemsUi.count, itemsUi.table);
}

function renderItems() {
  ensureItemsTable();
  syncWorkerSelect(itemsUi.inputs.agent, "all");
  renderItemRows();
}

function clearItemFilters() {
  state.itemFilters = {number: "", kind: "", item: "", change: "", status: "", agent: "", issues: ""};
  Object.entries(itemsUi.inputs).forEach(([key, node]) => {
    node.value = "";
  });
}

function renderItemRows() {
  const items = state.data.items || [];
  const issues = state.data.issues || [];
  const f = state.itemFilters;
  const has = (value, needle) => String(value || "").toLowerCase().includes(String(needle).trim().toLowerCase());
  const rows = [];
  for (const item of items) {
    const mine = issues.filter((i) => String(i.item) === String(item.number));
    const kind = itemKind(item);
    const status = itemStatus(item, mine);
    const issueIds = mine.map((i) => i.id).join(", ");
    const workers = itemWorkers(item, mine);
    const keep = (f.number.trim() === "" || String(item.number).startsWith(f.number.trim()))
      && (f.item === "" || has(item.item, f.item))
      && (f.change === "" || has(item.change, f.change))
      && (f.status === "" || (f.status === "done" ? status === "done" : status !== "done"))
      && workerFilterMatches(workers)
      && (f.issues === "" || has(issueIds, f.issues));
    if (keep) {
      rows.push(el("tr", {
        onclick: () => {
          // The filter bar is hidden in this view, so filters set earlier on the
          // board would silently thin out the list: start from the item alone.
          state.filters = {
            search: "",
            severities: new Set(SEVERITIES),
            agent: "",
            item: String(item.number),
          };
          $("#f-search").value = "";
          state.worker = "";
          setView("table");
        },
      }, [
        el("td", {class: "mono", text: item.number}),
        el("td", {}, [el("span", {class: "prov " + kind, text: (kind === "feature" ? "◆ " : "▤ ") + strategyTag(kind)})]),
        el("td", {text: baseName(item.item)}),
        el("td", {text: String(item.change || "").slice(0, 80)}),
        el("td", {}, [el("span", {class: "istatus " + status, text: status})]),
        el("td", {}, [el("span", {class: "dims", title: Object.entries(item.dims || {}).map(([k, v]) => (DIM_LABELS[k] || k) + ": " + v).join("\n")},
          Object.keys(DIM_LABELS).map((k) => el("i", {class: (item.dims || {})[k] || "pending"})))]),
        el("td", {}, workers.length ? [el("span", {class: "working", text: "⚙ " + workers.join(", ")})] : []),
        el("td", {}, mine.flatMap((issue, index) => {
          const worker = workerOf(issue);
          const id = el("span", {
            class: worker ? "working" : "",
            title: worker ? worker.agent + " is working on this" : null,
            text: issue.id,
          });
          return index === 0 ? [id] : [", ", id];
        })),
      ]));
    }
  }
  itemsUi.body.replaceChildren(...rows);
  const active = Object.values(f).some((v) => v !== "") || state.worker !== "";
  const clear = active
    ? el("button", {
      class: "ghost items-clear",
      onclick: () => {
        clearItemFilters();
        state.worker = "";
        renderAll();
      },
      text: "Clear column filters",
    })
    : null;
  itemsUi.count.replaceChildren(rows.length + " / " + items.length + " items ", ...(clear ? [clear] : []));
}

/* ---------- rendering: document ---------- */

async function renderDocument() {
  const view = $("#view-document");
  try {
    const data = await api("GET", "/api/instance/" + encodeURIComponent(state.runId) + "/html");
    if (state.docHtmlKey !== data.html) {
      state.docHtmlKey = data.html;
      const holder = el("div", {class: "doc-content"});
      holder.innerHTML = data.html;
      view.replaceChildren(holder);
    }
  } catch (err) {
    view.replaceChildren(el("div", {class: "empty", text: String(err.message || err)}));
  }
}

/* ---------- rendering: A2A (agent-to-agent messages) ---------- */

const A2A_TYPE_INFO = {
  info: {label: "info", title: "Information"},
  status: {label: "status", title: "Status update"},
  request: {label: "request", title: "Request"},
  response: {label: "response", title: "Response"},
  ack: {label: "ack", title: "Acknowledgement"},
};

const A2A_COLUMNS = [
  {key: "id", label: "ID", width: "3.5rem"},
  {key: "type", label: "Type"},
  {key: "from", label: "From"},
  {key: "to", label: "To"},
  {key: "acks", label: "Ack"},
  {key: "at", label: "When"},
  {key: "title", label: "Title"},
  {key: "description", label: "Description"},
  {key: "branch", label: "Branch"},
  {key: "directory", label: "Directory"},
];

function a2aMatchFilters(message) {
  const f = state.a2aFilters;
  if (f.type && message.type !== f.type) {
    return false;
  }
  if (f.from && String(message["from"]).toLowerCase() !== f.from.toLowerCase()) {
    return false;
  }
  if (f.search) {
    const needle = f.search.toLowerCase();
    const haystack = [message.title, message.description, message.branch, message.directory,
                      message["from"], (message.to || []).join(",")].join(" ").toLowerCase();
    if (!haystack.includes(needle)) {
      return false;
    }
  }
  return true;
}

function renderA2a() {
  const view = $("#view-a2a");
  const all = state.a2aMessages || [];
  const messages = all.filter(a2aMatchFilters);
  const typeSelect = el("select", {
    "aria-label": "A2A type",
    onchange: (event) => {
      state.a2aFilters.type = event.target.value;
      renderA2a();
    },
  }, [el("option", {value: "", text: "All types"})].concat(
    (state.a2aTypes || []).map((type) => el("option", {
      value: type,
      text: type,
      selected: state.a2aFilters.type === type ? true : null,
    }))));
  const search = el("input", {
    type: "search",
    value: state.a2aFilters.search,
    placeholder: "Search messages (title, text, branch, directory…)",
    oninput: (event) => {
      state.a2aFilters.search = event.target.value;
      renderA2a();
    },
  });
  const fromSelect = el("select", {
    "aria-label": "A2A sender",
    onchange: (event) => {
      state.a2aFilters.from = event.target.value;
      renderA2a();
    },
  }, [el("option", {value: "", text: "All senders"})].concat(
    [...new Set(all.map((m) => m["from"]).filter(Boolean))].sort().map((name) => el("option", {
      value: name,
      text: name,
      selected: state.a2aFilters.from === name ? true : null,
    }))));
  const toolbar = el("div", {class: "a2a-toolbar"}, [
    typeSelect,
    search,
    fromSelect,
    el("span", {class: "muted", text: messages.length + " / " + all.length + " messages"}),
  ]);
  const head = el("thead", {}, [el("tr", {}, A2A_COLUMNS.map((col) => el("th", {text: col.label})))]);
  const body = el("tbody", {}, messages.slice().reverse().map((message) => el("tr", {}, [
    el("td", {text: "M" + message.id}),
    el("td", {}, [el("span", {class: "pill a2a-" + message.type, title: (A2A_TYPE_INFO[message.type] || {}).title || message.type, text: message.type})]),
    el("td", {text: message["from"] || "?"}),
    el("td", {text: (message.to || []).join(", ") || "broadcast"}),
    el("td", {text: (message.acks || []).join(", ")}),
    el("td", {class: "muted", text: a2aTimestamp(message.at)}),
    el("td", {text: (message.reply_to ? "re M" + message.reply_to + ": " : "") + (message.title || "")}),
    el("td", {text: message.description || ""}),
    el("td", {text: message.branch || ""}),
    el("td", {text: message.directory || ""}),
  ])));
  const table = messages.length
    ? el("table", {class: "data a2a-table"}, [head, body])
    : el("div", {class: "empty", text: all.length ? "No messages match the filters." : "No A2A messages yet. Post one with review_cli.py a2a-post."});
  view.replaceChildren(toolbar, table);
}

function a2aTimestamp(iso) {
  if (!iso) {
    return "";
  }
  const date = new Date(iso);
  if (isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString(undefined, {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
}

/* ---------- rendering: file claims ---------- */

/* Same rule as the server: a folder claim (trailing slash) covers its files. */
function claimsOverlap(first, second) {
  return first === second || (first.endsWith("/") && second.startsWith(first))
    || (second.endsWith("/") && first.startsWith(second));
}

function renderFiles() {
  const agents = new Map();
  for (const claim of state.fileClaims) {
    if (!agents.has(claim.agent)) {
      agents.set(claim.agent, []);
    }
    agents.get(claim.agent).push(claim);
  }
  // One line per file, so each issue stands beside its file; the agent cell
  // spans its lines.
  const rows = [...agents].flatMap(([agent, claims]) => claims.map((claim, index) => {
    const others = [...new Set(state.fileClaims
      .filter((other) => other.agent !== agent && claimsOverlap(other.path.toLowerCase(), claim.path.toLowerCase()))
      .map((other) => other.agent))];
    return el("tr", {class: index ? null : "first"}, [
      index ? null : el("td", {text: agent, rowspan: claims.length}),
      el("td", {class: "muted", text: claim.branch || ""}),
      el("td", {}, (claim.issues || []).flatMap((id, position) => [
        position ? ", " : null,
        el("a", {
          href: "#",
          text: id,
          title: "Show the issue details",
          onclick: (event) => {
            event.preventDefault();
            openClaimedIssue(id);
          },
        }),
      ])),
      el("td", {class: others.length ? "claim shared" : "claim"}, [
        el("code", {text: claim.path}),
        others.length ? el("strong", {text: " also " + others.join(", ")}) : null,
      ]),
      el("td", {class: "muted", text: a2aTimestamp(claim.since)}),
      el("td", {text: claim.note || ""}),
      el("td", {class: "muted", text: claim.directory || ""}),
    ]);
  }));
  const head = el("thead", {}, [el("tr", {}, ["Agent", "Branch", "Issue", "Claimed file", "Since", "Note", "Directory"].map((label) => el("th", {text: label})))]);
  $("#view-files").replaceChildren(rows.length
    ? el("table", {class: "data files-table"}, [head, el("tbody", {}, rows)])
    : el("div", {class: "empty", text: "No file claims. Agents claim with review_cli.py files-claim."}));
}

/* A claim names no run: look for the issue in the shown run first, then in the
   others, and show the run that has it before opening the details. */
async function openClaimedIssue(issueId) {
  const has = (data) => Boolean(data) && (data.issues || []).some((i) => i.id === issueId);
  let found = has(state.data);
  try {
    for (const runId of found ? [] : state.runs) {
      if (has(await api("GET", "/api/instance/" + encodeURIComponent(runId)))) {
        await selectRun(runId);
        found = true;
        break;
      }
    }
  } catch (err) {
    toast(err.message, true);
    return;
  }
  if (found) {
    openDrawer(issueId);
  } else {
    toast("No tracked run has the issue " + issueId, true);
  }
}

/* Like the A2A thread, claims are global and fetched on every poll. */
async function loadFiles() {
  const answer = await api("GET", "/api/files");
  const claims = answer.claims || [];
  const key = JSON.stringify(claims.map((c) => [c.agent, c.path, c.since, c.note, c.issues, c.branch, c.directory]));
  if (key !== state.fileClaimsKey) {
    state.fileClaimsKey = key;
    state.fileClaims = claims;
    if (state.view === "files") {
      renderFiles();
    }
  }
}

/* ---------- drawer ---------- */

/* Issue ids the current view shows: the Table view also applies its column filters. */
function visibleOrder() {
  const shared = filteredIssues();
  const shown = state.view === "table" ? shared.filter(matchesTableFilters) : shared;

  return sortedIssues(shown).map((i) => i.id);
}

function openDrawer(issueId) {
  state.selectedId = issueId;
  updateUrl();
  renderDrawer(true);
  renderIssueViews();
}

function closeDrawer() {
  state.selectedId = "";
  updateUrl();
  $("#drawer").classList.remove("open");
  $("#drawer").setAttribute("aria-hidden", "true");
  renderIssueViews();
}

/* Walk the full sorted list from the open issue to the next visible one, so
   next / prev still works when a decision has just filtered the open issue out. */
function stepDrawer(delta) {
  const visible = new Set(visibleOrder());
  const all = sortedIssues([...(state.data.issues || [])]).map((i) => i.id);
  const index = all.indexOf(state.selectedId);
  if (index < 0) {
    return;
  }
  for (let step = 1; step < all.length; step++) {
    const id = all[(index + delta * step + all.length * step) % all.length];
    if (visible.has(id)) {
      openDrawer(id);
      break;
    }
  }
}

function section(title, content) {
  return content ? [el("h5", {text: title}), content] : [];
}

function renderDrawer(reset) {
  const drawer = $("#drawer");
  const issue = (state.data.issues || []).find((i) => i.id === state.selectedId);
  if (!issue) {
    drawer.classList.remove("open");
    return;
  }
  const previousComment = reset ? "" : (drawer.querySelector(".comment-box") || {value: ""}).value;
  const column = columnById(columnOf(issue));
  const prov = provenance(issue);
  const item = prov.item;

  const locations = (issue.where || []).map((loc) =>
    el("span", {
      class: "loc mono",
      title: "Click to copy",
      onclick: () => {
        navigator.clipboard.writeText(loc);
        toast("Copied " + loc);
      },
    }, [loc]));

  const provBlock = el("div", {}, [
    el("div", {}, [provChip(issue, true)]),
    el("div", {class: "muted", style: "margin-top:0.3rem"}, [
      prov.kind === "feature"
        ? "Found while reviewing feature chain #" + prov.number + " (" + prov.tag + "). Files named under Where are the links of the chain involved."
        : "Found while reviewing file #" + prov.number + " (" + prov.tag + ")" + (item && item.change ? ", change " + item.change : "") + ".",
    ]),
    item && prov.kind === "feature" && item.change
      ? el("details", {style: "margin-top:0.4rem"}, [
        el("summary", {class: "muted", text: "Feature description and chain files"}),
        el("p", {class: "muted", text: String(item.change).replace(/<br\s*\/?>/gi, "\n")}),
      ])
      : null,
  ]);

  const actions = el("div", {class: "actions"}, COLUMNS.filter((c) => c.verb).map((c) =>
    el("button", {
      class: c.id + (c.id === column.id ? " current" : ""),
      onclick: () => submitFooter(issue, c.id),
    }, [c.label])));
  if (column.id !== "fixed") {
    actions.append(el("button", {
      class: "fixed",
      title: "Verified fixed",
      onclick: () => moveIssue(issue.id, "fixed", ""),
    }, ["Mark fixed"]));
  }

  const body = el("div", {class: "drawer-body"}, [
    issue.title ? el("h4", {class: "issue-title", text: issue.title}) : null,
    el("div", {class: "chips"}, [
      el("span", {class: "pill " + String(issue.severity).toLowerCase(), text: issue.severity}),
      el("span", {class: "status-tag", style: "--col-color:" + column.color, text: column.label}),
      el("span", {class: "muted", text: "status: " + issue.status + " · reported by " + issue.agent}),
      workerOf(issue) ? el("span", {class: "working", text: "⚙ " + workerOf(issue).agent + " is working on this"}) : null,
    ]),
    ...section("Provenance", provBlock),
    ...section("Review dimensions of this item", dimBar(item, true)),
    ...section("Where", locations.length ? el("div", {}, locations) : null),
    ...section("Scenario", el("p", {text: issue.scenario})),
    ...section("Why it matters", el("p", {text: issue.why})),
    ...section("Fix", el("p", {text: issue.fix})),
    ...section("Recommendation", issue.recommendation ? el("p", {text: issue.recommendation}) : null),
    ...section("Decision", issue.decision
      ? el("div", {class: "decision-log", style: "--col-color:" + column.color, text: issue.decision})
      : el("p", {class: "muted", text: "No user decision recorded yet."})),
    ...section("Review documents", documentsBlock(issue)),
    ...section("Comments (" + (issue.comments || []).length + ")", (issue.comments || []).length
      ? el("div", {class: "comments"}, (issue.comments || []).map((c) =>
        el("div", {class: "comment"}, [
          el("div", {class: "comment-meta muted", text: (c.author || "unknown") + (c.at ? " · " + c.at : "")}),
          el("div", {class: "comment-text", text: c.text}),
        ])))
      : el("p", {class: "muted", text: "No comments yet. Use the box below to tell the fixer how you want it done."})),
  ]);

  const foot = el("div", {class: "drawer-foot"}, [
    el("textarea", {
      class: "comment-box",
      placeholder: "Comment, e.g. \"fix it, but in this way…\" (Ctrl+Enter to add). Decision buttons save it too.",
      rows: "2",
    }),
    el("div", {class: "comment-actions"}, [
      el("button", {class: "secondary", onclick: () => submitFooter(issue, "")}, ["Add comment"]),
    ]),
    actions,
    el("div", {class: "hint"}, [
      el("kbd", {text: "j"}), " / ", el("kbd", {text: "k"}), " next / prev  ·  ",
      el("kbd", {text: "w"}), " will fix  ", el("kbd", {text: "x"}), " won't fix  ",
      el("kbd", {text: "d"}), " defer  ", el("kbd", {text: "o"}), " reopen  ·  ",
      el("kbd", {text: "Esc"}), " close",
    ]),
  ]);
  const commentBox = foot.querySelector(".comment-box");
  commentBox.value = previousComment;
  commentBox.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      submitFooter(issue, "");
    }
  });

  const head = el("div", {class: "drawer-head"}, [
    el("h3", {text: issue.id + " — " + baseName(prov.name)}),
    el("button", {class: "ghost", title: "Previous (k)", onclick: () => stepDrawer(-1)}, ["◀"]),
    el("button", {class: "ghost", title: "Next (j)", onclick: () => stepDrawer(1)}, ["▶"]),
    el("button", {class: "ghost", title: "Close (Esc)", onclick: closeDrawer}, ["✕"]),
  ]);

  const scroll = reset ? 0 : (drawer.querySelector(".drawer-body") || {scrollTop: 0}).scrollTop;
  drawer.replaceChildren(head, body, foot);
  body.scrollTop = scroll;
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
}

/* ---------- orchestration ---------- */

function filtersActive() {
  const f = state.filters;
  const result = f.search !== ""
    || f.agent !== ""
    || f.item !== ""
    || state.worker !== ""
    || f.severities.size !== SEVERITIES.length;

  return result;
}

function clearFilters() {
  state.filters = {
    search: "",
    severities: new Set(SEVERITIES),
    agent: "",
    item: "",
  };
  $("#f-search").value = "";
  state.worker = "";
  clearTableFilters();
  clearItemFilters();
  updateUrl();
  renderAll();
}

function renderIssueViews() {
  if (!state.data) {
    return;
  }
  $("#f-clear").disabled = !filtersActive();
  const filteredCount = filteredIssues().length;
  $("#f-count").textContent = filteredCount + " / " + (state.data.issues || []).length + " issues";
  if (state.view === "board") {
    renderBoard();
  } else if (state.view === "table") {
    renderTable();
  } else if (state.view === "items") {
    renderItems();
  }
}

function renderAll() {
  // The A2A tab shows the global agent thread and renders even without a
  // tracked run; the run views below need the run data.
  if (state.view === "a2a") {
    renderA2a();
  }
  if (state.view === "files") {
    renderFiles();
  }
  if (!state.data) {
    return;
  }
  updateUrl();
  renderHeader();
  renderFilters();
  renderIssueViews();
  if (state.selectedId) {
    renderDrawer(false);
  }
  if (state.view === "document") {
    renderDocument();
  }
}

function setView(view) {
  state.view = view;
  localStorage.setItem("review.view", view);
  updateUrl();
  document.querySelectorAll("#views button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + view));
  $("#filters").style.display = view === "document" || view === "items" || view === "a2a" || view === "files" ? "none" : "";
  renderAll();
}

async function loadRuns() {
  const health = await api("GET", "/api/health");
  state.runs = sortRunsNewestFirst(health.tracked_instances || []);
  state.runTitles = health.titles || {};
  if (!state.runs.includes(state.runId)) {
    state.runId = state.runs[0] || "";
  }
  renderRunSelect();
  updateUrl();
}

/* The A2A tab shows the whole inter-agent thread, not one run's messages, so
   it is fetched on every poll next to the run data (the poll keeps the server
   alive and refreshes the messages every 5 s). */
async function loadA2a() {
  const answer = await api("GET", "/api/a2a/messages");
  const key = JSON.stringify(answer.messages || []);
  if (key !== state.a2aKey) {
    state.a2aKey = key;
    state.a2aMessages = answer.messages || [];
    state.a2aTypes = answer.message_types || [];
    if (state.view === "a2a") {
      renderA2a();
    }
  }
}

async function selectRun(runId) {
  state.runId = runId;
  localStorage.setItem("review.run", state.runId);
  state.selectedId = "";
  state.docHtmlKey = "";
  $("#run-select").value = runId;
  renderRunTitle();
  state.filters.item = "";
  closeDrawer();
  await loadData(true);
}

async function loadData(force) {
  if (!state.runId) {
    $("#view-board").replaceChildren(el("div", {class: "empty"}, ["No tracked run. Start one with ", el("code", {text: "review_cli.py track <path>"})]));
    state.data = null;
    return;
  }
  const [data, dashboard] = await Promise.all([
    api("GET", "/api/instance/" + encodeURIComponent(state.runId)),
    api("GET", "/api/dashboard"),
  ]);
  state.dashboard = (dashboard.sessions || []).find((s) => s.instance_id === state.runId) || null;
  const key = JSON.stringify([data.items, data.issues, state.dashboard]);
  if (force || key !== state.dataKey) {
    state.dataKey = key;
    state.data = data;
    if (!state.dragging && !(document.activeElement && document.activeElement.tagName === "TEXTAREA" && !force)) {
      renderAll();
    }
  }
}

async function poll() {
  try {
    await loadRuns();
    await loadA2a();
    await loadFiles();
    await loadData(false);
  } catch (err) {
    console.warn("refresh failed", err);
  }
}

function bindEvents() {
  $("#run-select").addEventListener("change", (event) => {
    selectRun(event.target.value);
  });
  document.querySelectorAll("#views button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
  $("#f-search").addEventListener("input", (event) => {
    state.filters.search = event.target.value;
    renderIssueViews();
  });
  $("#f-worker").addEventListener("change", (event) => {
    state.worker = event.target.value;
    renderAll();
  });
  $("#f-agent").addEventListener("change", (event) => {
    state.filters.agent = event.target.value;
    renderIssueViews();
  });
  $("#f-item").addEventListener("change", (event) => {
    state.filters.item = event.target.value;
    renderIssueViews();
  });
  $("#f-clear").addEventListener("click", clearFilters);
  $("#theme-btn").addEventListener("click", () => {
    const order = ["dark", "light", "auto"];
    state.theme = order[(order.indexOf(state.theme) + 1) % order.length];
    localStorage.setItem("review.theme", state.theme);
    renderTheme();
  });
  $("#reviewer-btn").addEventListener("click", () => {
    const name = window.prompt("Your name (recorded with each decision):", state.reviewer);
    if (name !== null) {
      state.reviewer = name.trim();
      localStorage.setItem("review.reviewer", state.reviewer);
      renderReviewer();
    }
  });
  document.addEventListener("keydown", (event) => {
    const typing = ["TEXTAREA", "INPUT", "SELECT"].includes((event.target || {}).tagName);
    if (event.key === "Escape") {
      if (typing) {
        event.target.blur();
      } else {
        closeDrawer();
      }
    } else if (!typing && state.selectedId && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const map = {w: "willfix", x: "wontfix", d: "deferred", o: "undecided"};
      if (event.key === "j") {
        stepDrawer(1);
      } else if (event.key === "k") {
        stepDrawer(-1);
      } else if (map[event.key]) {
        moveIssue(state.selectedId, map[event.key], "");
      }
    }
  });
}

async function init() {
  // Read the deep link first: rendering rewrites the URL as state changes.
  const params = new URLSearchParams(window.location.search);
  const linkedView = params.get("view");
  const linkedIssue = params.get("issue");
  state.filters.item = params.get("item") || "";
  state.worker = params.get("worker") || "";
  bindEvents();
  renderTheme();
  renderReviewer();
  setView(linkedView || (runFromPath() ? "board" : state.view));
  await poll();
  if (linkedIssue && state.data) {
    openDrawer(linkedIssue);
  }
  setInterval(poll, POLL_MS);
}

init();
