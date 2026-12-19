"""Local web UI for aicr: paste code, get a structured review in the browser.

The server binds to localhost by default, keeps no state, and reuses the same
review pipeline as the CLI. Standard library only, like the rest of the tool.
"""

from __future__ import annotations

import base64
import hmac
import html
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .impact import analyze_diff
from .modes import run_comparison
from .reviewer import DEFAULT_MODEL, ReviewError, ReviewResult, _get_config, review_code
from .toolbox import build_compare_payload, build_impact_payload

MAX_BODY_BYTES = 512 * 1024
MAX_CODE_CHARS = 120_000
MAX_DIFF_CHARS = 400_000
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_PUBLIC_RATE_PER_MINUTE = 20
DEFAULT_PUBLIC_DAILY_LIMIT = 100
HISTORY_LIMIT = 50
_HISTORY_LOCK = threading.Lock()


def _hostname(host_header: str) -> str:
    """Return the bare hostname from a Host header or URL, lowercased."""
    value = host_header.strip()
    if "://" in value:
        value = urlsplit(value).netloc or urlsplit(value).path
    if value.startswith("["):  # [::1]:8765
        return value[1 : value.find("]")].lower()
    return value.rsplit(":", 1)[0].lower() if ":" in value else value.lower()


def request_is_local(host_header: str | None, origin: str | None, bind_host: str) -> bool:
    """Reject cross-site requests and DNS-rebinding attempts.

    The page is only served to a client that can read it, so a token check in
    the handler does the heavy lifting; this keeps the Host/Origin surface
    honest before any work happens.
    """
    if not host_header:
        return False
    host = _hostname(host_header)
    if bind_host in LOOPBACK_HOSTS and host not in LOOPBACK_HOSTS:
        return False
    if origin:
        origin_host = _hostname(origin)
        if not origin_host or origin_host != host:
            return False
    return True


class RateLimiter:
    """Small in-process limiter for public web deployments.

    `per_minute` applies to every review request, including impact analysis.
    `daily_limit` counts only model calls (review and compare), which are the
    requests that spend API tokens. Limits of 0 mean unlimited.
    """

    def __init__(self, *, per_minute: int = 0, daily_limit: int = 0) -> None:
        self.per_minute = max(0, per_minute)
        self.daily_limit = max(0, daily_limit)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._day = datetime.now(timezone.utc).date().isoformat()
        self._daily_count = 0

    def allow(self, client: str, *, billable: bool = True) -> tuple[bool, str]:
        now = time.monotonic()
        day = datetime.now(timezone.utc).date().isoformat()
        with self._lock:
            if day != self._day:
                self._day = day
                self._daily_count = 0
            if self.daily_limit and billable and self._daily_count >= self.daily_limit:
                return False, "Daily review limit reached. Try again tomorrow."
            if self.per_minute:
                hits = self._hits.setdefault(client, deque())
                cutoff = now - 60
                while hits and hits[0] < cutoff:
                    hits.popleft()
                if len(hits) >= self.per_minute:
                    return False, "Too many requests. Try again shortly."
                hits.append(now)
            if billable:
                self._daily_count += 1
            return True, ""


def append_history(path: str | None, entry: dict[str, Any]) -> None:
    """Append one privacy-safe review record to a JSONL history file."""
    if not path:
        return
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _HISTORY_LOCK:
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line)


def read_history(path: str | None, *, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
    """Return the newest history records, oldest first."""
    if not path:
        return []
    target = Path(path).expanduser()
    if not target.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with _HISTORY_LOCK:
        raw = target.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in raw[-limit:]:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aicr - code review</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' fill='%23fcfcfa'/%3E%3Ctext x='3' y='12' font-family='monospace' font-size='12' fill='%23191b1f'%3Ea%3C/text%3E%3C/svg%3E">
<style>
  :root {
    --paper: #fcfcfa;
    --surface: #ffffff;
    --ink: #191b1f;
    --ink-soft: #44474d;
    --muted: #767a80;
    --rule: #e2e3df;
    --rule-dark: #c9cbc5;
    --wash: #f4f4f1;
    --blue: #24507e;
    --high: #9d2b30;
    --medium: #7d5a12;
    --low: #2c5b7d;
    --mono: ui-monospace, SFMono-Regular, "Cascadia Mono", Consolas, monospace;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    background: var(--paper);
    color: var(--ink);
    font: 14px/1.55 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    display: flex;
    flex-direction: column;
  }
  header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 16px;
    padding: 0 20px;
    height: 46px;
    border-bottom: 1px solid var(--rule);
    background: var(--surface);
  }
  .wordmark {
    font-family: var(--mono);
    font-size: 14px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }
  .wordmark span { color: var(--muted); font-weight: 400; }
  .server { font-family: var(--mono); font-size: 11.5px; color: var(--muted); }
  .header-right { display: flex; align-items: center; gap: 14px; }
  .header-right button { font-size: 11.5px; }
  .history-item { border-top: 1px solid var(--rule); padding: 8px 0; }
  .history-item:first-child { border-top: 0; }
  .history-item .meta { font-family: var(--mono); font-size: 11px; color: var(--muted); }
  .notice {
    padding: 7px 20px;
    border-bottom: 1px solid var(--rule);
    background: #fdf8e9;
    color: #5c4a14;
    font-size: 12.5px;
  }
  main {
    flex: 1;
    display: grid;
    grid-template-columns: minmax(340px, 1fr) minmax(360px, 1.05fr);
    min-height: 0;
  }
  .pane { display: flex; flex-direction: column; min-height: 0; }
  .editor { border-right: 1px solid var(--rule); }
  .editor.dragging textarea { outline: 2px dashed var(--blue); outline-offset: -10px; }
  .bar {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 10px 20px;
    border-bottom: 1px solid var(--rule);
  }
  .bar.bottom { border-bottom: 0; border-top: 1px solid var(--rule); }
  .bar label { color: var(--muted); font-size: 12px; }
  .tabs { display: flex; gap: 2px; margin-right: 2px; }
  .tabs button {
    background: none;
    border: 0;
    border-bottom: 2px solid transparent;
    border-radius: 0;
    padding: 5px 8px 4px;
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11.5px;
  }
  .tabs button:hover { color: var(--ink); }
  .tabs button[aria-selected="true"] { color: var(--ink); border-bottom-color: var(--ink); }
  input[type="text"] {
    flex: 1;
    min-width: 0;
    height: 28px;
    padding: 0 8px;
    border: 1px solid var(--rule);
    border-radius: 3px;
    background: var(--surface);
    color: var(--ink);
    font-family: var(--mono);
    font-size: 12px;
  }
  input[type="text"]:focus, textarea:focus { outline: 2px solid #cfdcea; outline-offset: -1px; }
  textarea {
    flex: 1;
    resize: none;
    min-height: 280px;
    padding: 14px 20px;
    border: 0;
    background: var(--surface);
    color: var(--ink);
    font-family: var(--mono);
    font-size: 12.5px;
    line-height: 1.65;
    tab-size: 4;
  }
  textarea::placeholder { color: #9ba0a5; }
  button {
    font: inherit;
    font-size: 12.5px;
    border-radius: 3px;
    cursor: pointer;
    padding: 5px 12px;
  }
  button.plain {
    background: none;
    border: 0;
    color: var(--blue);
    padding: 4px 2px;
    text-decoration: underline;
    text-underline-offset: 3px;
    text-decoration-color: #c3d2e2;
  }
  button.plain:hover { text-decoration-color: var(--blue); }
  button.solid {
    background: var(--ink);
    border: 1px solid var(--ink);
    color: #fff;
    padding: 6px 14px;
  }
  button.solid:hover { background: #2c2f35; }
  button:disabled { opacity: .55; cursor: default; }
  .hint { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-left: auto; }
  .hint.busy { color: var(--blue); }
  .count { font-family: var(--mono); font-size: 11px; color: var(--muted); }

  .report { padding: 22px 24px 40px; overflow: auto; }
  .idle { color: var(--muted); }
  .idle p { margin: 0 0 6px; }
  .verdict {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 14px;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--rule-dark);
  }
  .verdict strong {
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 600;
    letter-spacing: .09em;
    text-transform: uppercase;
  }
  .verdict time { font-family: var(--mono); font-size: 11px; color: var(--muted); }
  .good { color: #1f6b3a; }
  .bad { color: var(--high); }
  .warn { color: var(--medium); }
  .summary { margin: 16px 0 0; max-width: 68ch; color: var(--ink-soft); }
  .totals {
    margin-top: 14px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
  }
  .totals b { font-weight: 600; }
  .totals .high { color: var(--high); }
  .totals .medium { color: var(--medium); }
  .totals .low { color: var(--low); }
  .report-tools {
    display: flex;
    align-items: baseline;
    gap: 16px;
    margin-top: 14px;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--rule);
  }
  .filters { display: flex; gap: 2px; }
  .filters button {
    background: none;
    border: 0;
    border-radius: 0;
    padding: 2px 6px;
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11px;
  }
  .filters button:hover { color: var(--ink); }
  .filters button[aria-pressed="true"] { color: var(--ink); box-shadow: inset 0 -2px 0 var(--ink); }
  .report-tools .copy { margin-left: auto; }
  .loc { cursor: pointer; }
  .loc[data-copied]::after { content: " copied"; color: #1f6b3a; font-size: 10.5px; letter-spacing: 0; }
  .finding { padding: 16px 0 14px 12px; border-bottom: 1px solid var(--rule); border-left: 2px solid var(--rule-dark); }
  .finding.high { border-left-color: var(--high); }
  .finding.medium { border-left-color: var(--medium); }
  .finding.low { border-left-color: var(--low); }
  .finding:last-child { border-bottom: 0; }
  .finding .top { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
  .finding .loc { font-family: var(--mono); font-size: 12px; }
  .finding .sev { font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase; }
  .finding .cat { font-size: 11.5px; color: var(--muted); }
  .finding .issue { margin: 6px 0 0; }
  .finding pre {
    margin: 10px 0 0;
    padding: 8px 10px;
    background: var(--wash);
    border: 1px solid var(--rule);
    border-radius: 3px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: #4a4658;
    white-space: pre-wrap;
    overflow-x: auto;
  }
  .finding .fix { margin: 8px 0 0; font-size: 13px; color: #2f4a37; }
  .finding .fix b { color: var(--ink); font-weight: 600; }
  .error {
    padding: 10px 12px;
    border: 1px solid #d9b6b6;
    border-left: 2px solid var(--high);
    background: #fbf3f3;
    color: #7a2226;
    font-size: 12.5px;
    white-space: pre-wrap;
  }
  footer {
    padding: 8px 20px;
    border-top: 1px solid var(--rule);
    background: var(--surface);
    font-size: 11.5px;
    color: var(--muted);
  }
  input.root { flex: 0 1 200px; }
  .impact-group { margin-top: 20px; }
  .impact-group h3 {
    margin: 0 0 6px;
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 600;
    letter-spacing: .08em;
    text-transform: uppercase;
    color: var(--muted);
  }
  .impact-group ul { list-style: none; margin: 0; padding: 0; }
  .impact-group li {
    padding: 7px 0 7px 12px;
    border-left: 2px solid var(--rule-dark);
    border-bottom: 1px solid var(--rule);
    font-family: var(--mono);
    font-size: 12px;
  }
  .impact-group li:last-child { border-bottom: 0; }
  .impact-group li .where { color: var(--muted); }
  .impact-group li pre {
    margin: 7px 0 0;
    padding: 8px 10px;
    background: var(--wash);
    border: 1px solid var(--rule);
    border-radius: 3px;
    font-family: var(--mono);
    font-size: 11.5px;
    color: #4a4658;
    white-space: pre-wrap;
    overflow-x: auto;
  }
  table.cmp {
    width: 100%;
    margin-top: 16px;
    border-collapse: collapse;
    font-family: var(--mono);
    font-size: 12px;
  }
  table.cmp th, table.cmp td {
    padding: 7px 8px;
    text-align: right;
    border-bottom: 1px solid var(--rule);
  }
  table.cmp th:first-child, table.cmp td:first-child { text-align: left; }
  table.cmp th {
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: .06em;
    text-transform: uppercase;
    color: var(--muted);
    border-bottom-color: var(--rule-dark);
  }
  table.cmp tr.best td { color: #1f6b3a; }
  .hidden { display: none !important; }
  @media (max-width: 880px) {
    main { grid-template-columns: 1fr; }
    .editor { border-right: 0; border-bottom: 1px solid var(--rule); }
    .report { min-height: 300px; }
  }
</style>
</head>
<body>
<header>
  <div class="wordmark">aicr <span>/ code review</span></div>
  <div class="header-right">
    <div class="server">__MODEL__ · v__VERSION__ · localhost</div>
    <button id="history" class="plain" type="button">history</button>
  </div>
</header>
__NOTICE__
<main>
  <section class="pane editor">
    <div class="bar">
      <div class="tabs" role="tablist" aria-label="What you are pasting">
        <button id="tab-code" type="button" role="tab" aria-selected="true" data-mode="code">file</button>
        <button id="tab-diff" type="button" role="tab" aria-selected="false" data-mode="diff">diff</button>
      </div>
      <input id="filename" type="text" value="example.py" spellcheck="false" autocomplete="off" aria-label="File name">
      <input id="root" class="root hidden" type="text" placeholder="project root (optional)" spellcheck="false" autocomplete="off" aria-label="Project root for impact analysis">
      <button id="open" class="plain" type="button">open</button>
      <button id="example" class="plain" type="button">example</button>
      <input id="file" type="file" class="hidden" aria-hidden="true" tabindex="-1">
    </div>
    <textarea id="code" spellcheck="false" placeholder="Paste code here, drop a file, or use open."></textarea>
    <div class="bar bottom">
      <button id="clear" class="plain" type="button">clear</button>
      <span id="counter" class="count">0 chars</span>
      <button id="run-impact" class="plain hidden" type="button">impact</button>
      <button id="run-compare" class="plain hidden" type="button">compare 3 modes</button>
      <span id="meta" class="hint">ctrl + enter</span>
      <button id="run" class="solid" type="button">Review</button>
    </div>
  </section>
  <section class="pane report">
    <div id="empty" class="idle">
      <p>Nothing reviewed yet.</p>
      <p>Paste a file, drop one on the left, or switch to diff to review a patch.</p>
    </div>
    <div id="error" class="error hidden"></div>
    <div id="report" class="hidden">
      <div class="verdict">
        <strong id="verdict">-</strong>
        <time id="elapsed"></time>
      </div>
      <p id="summary" class="summary"></p>
      <p id="totals" class="totals"></p>
      <div id="tools" class="report-tools hidden">
        <div id="filters" class="filters" role="group" aria-label="Filter findings by severity"></div>
        <button id="copy" class="plain copy" type="button">copy as markdown</button>
      </div>
      <div id="findings"></div>
    </div>
    <div id="impact" class="hidden">
      <div class="verdict">
        <strong>impact analysis</strong>
        <time id="impact-meta"></time>
      </div>
      <p id="impact-summary" class="summary"></p>
      <p id="impact-tokens" class="totals"></p>
      <div id="impact-changed" class="impact-group"></div>
      <div id="impact-callers" class="impact-group"></div>
    </div>
    <div id="compare" class="hidden">
      <div class="verdict">
        <strong>three-way comparison</strong>
        <time id="compare-meta"></time>
      </div>
      <p id="compare-summary" class="summary"></p>
      <table id="compare-table" class="cmp"></table>
      <p class="totals">caller bug = a finding located in a caller file, which is never part of the diff.</p>
    </div>
    <div id="history-view" class="hidden"></div>
  </section>
</main>
<footer>Runs on your machine. The API key stays in the server process.</footer>
<script>
  const $ = (id) => document.getElementById(id);
  const TOKEN = "__TOKEN__";
  const LIMIT = __LIMIT__;
  const DRAFT_KEY = "aicr.draft.v1";

  const text = $("code");
  const name = $("filename");
  const run = $("run");
  const meta = $("meta");
  const pane = document.querySelector(".editor");
  const tabs = Array.from(document.querySelectorAll(".tabs button"));

  const EXAMPLES = {
    code: [
      "def calculate_average(numbers):",
      "    total = 0",
      "    for n in numbers:",
      "        total += n",
      "    return total / len(numbers)",
      "",
      "def read_config(path):",
      "    f = open(path, 'r')",
      "    data = f.read()",
      "    return data",
      ""
    ].join("\n"),
    diff: [
      "diff --git a/src/calculator.py b/src/calculator.py",
      "index 3b2c1d4..8f1e0a2 100644",
      "--- a/src/calculator.py",
      "+++ b/src/calculator.py",
      "@@ -1,5 +1,7 @@",
      " def divide(a, b):",
      "-    return a / b",
      "+    if b == 0:",
      "+        raise ValueError(\"cannot divide by zero\")",
      "+    return a / b",
      ""
    ].join("\n")
  };

  let mode = "code";
  const buffers = { code: "", diff: "" };
  let saveTimer = 0;
  let ticker = 0;
  let startedAt = 0;
  let lastReport = null;
  let filter = "all";

  function updateCount() {
    $("counter").textContent = buffers[mode].length.toLocaleString() + " chars";
  }

  function currentName() {
    return name.value.trim() || (mode === "diff" ? "changes.diff" : "untitled.py");
  }

  function save() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      try {
        localStorage.setItem(DRAFT_KEY, JSON.stringify({
          mode: mode,
          filename: name.value,
          code: buffers.code,
          diff: buffers.diff
        }));
      } catch (err) { /* private browsing, quota */ }
    }, 250);
  }

  function setMode(next, keepText) {
    if (keepText) buffers[mode] = text.value;
    mode = next === "diff" ? "diff" : "code";
    text.value = buffers[mode];
    text.placeholder = mode === "diff"
      ? "Paste a unified diff (git diff output), or drop a .patch file."
      : "Paste code here, drop a file, or use open.";
    tabs.forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.mode === mode)));
    ["root", "run-impact", "run-compare"].forEach((id) => $(id).classList.toggle("hidden", mode !== "diff"));
    updateCount();
    save();
  }

  function restore() {
    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      if (!raw) return;
      const draft = JSON.parse(raw);
      if (!draft || typeof draft !== "object") return;
      buffers.code = typeof draft.code === "string" ? draft.code : "";
      buffers.diff = typeof draft.diff === "string" ? draft.diff : "";
      if (typeof draft.filename === "string" && draft.filename) name.value = draft.filename;
      setMode(draft.mode, false);
    } catch (err) { /* ignore a corrupt draft */ }
  }

  function hidePanels() {
    ["empty", "report", "impact", "compare", "history-view", "error"].forEach((id) => $(id).classList.add("hidden"));
  }

  function showError(message) {
    hidePanels();
    $("error").classList.remove("hidden");
    $("error").textContent = message;
  }

  async function copyText(value) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch (err) {
      // http on a LAN address is not a secure context, so fall back.
      const scratch = document.createElement("textarea");
      scratch.value = value;
      scratch.setAttribute("readonly", "");
      scratch.style.position = "fixed";
      scratch.style.opacity = "0";
      document.body.appendChild(scratch);
      scratch.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (copyErr) { ok = false; }
      scratch.remove();
      return ok;
    }
  }

  function asMarkdown(report) {
    const lines = [];
    const counts = report.totals;
    lines.push("## Review: " + String(report.verdict || "comment").replace(/_/g, " "));
    lines.push("");
    const bits = [];
    ["high", "medium", "low"].forEach((severity) => {
      if (counts[severity]) bits.push(counts[severity] + " " + severity);
    });
    lines.push(counts.total + (counts.total === 1 ? " finding" : " findings") + (bits.length ? " (" + bits.join(", ") + ")" : ""));
    lines.push("");
    if (report.summary) {
      lines.push(report.summary);
      lines.push("");
    }
    report.findings.forEach((finding, index) => {
      lines.push("### " + (index + 1) + ". [" + finding.severity.toUpperCase() + "] " + finding.category + " — " + finding.location);
      lines.push("");
      lines.push(finding.issue);
      if (finding.evidence) {
        lines.push("");
        lines.push("```");
        lines.push(finding.evidence);
        lines.push("```");
      }
      if (finding.suggestion) {
        lines.push("");
        lines.push("**Fix:** " + finding.suggestion);
      }
      if (finding.corrected_code) {
        lines.push("");
        lines.push("```python");
        lines.push(finding.corrected_code);
        lines.push("```");
      }
      lines.push("");
    });
    return lines.join("\n").trimEnd() + "\n";
  }

  function paintFilters() {
    const filters = $("filters");
    filters.replaceChildren();
    if (!lastReport || !lastReport.findings.length) return;
    const options = [{ key: "all", label: "all", count: lastReport.totals.total }];
    ["high", "medium", "low"].forEach((severity) => {
      if (lastReport.totals[severity]) {
        options.push({ key: severity, label: severity, count: lastReport.totals[severity] });
      }
    });
    options.forEach((option) => {
      const button = el("button", null, option.label + " " + option.count);
      button.type = "button";
      button.setAttribute("aria-pressed", String(filter === option.key));
      button.addEventListener("click", () => {
        filter = option.key;
        paintFilters();
        paintFindings();
      });
      filters.appendChild(button);
    });
  }

  function paintFindings() {
    const list = $("findings");
    list.replaceChildren();
    if (!lastReport) return;
    const all = lastReport.findings;
    if (!all.length) {
      list.appendChild(el("p", "idle", "No issues found."));
      return;
    }
    const shown = filter === "all" ? all : all.filter((finding) => finding.severity === filter);
    shown.forEach((finding) => {
      const card = el("article", "finding " + finding.severity);
      const top = el("div", "top");
      const loc = el("span", "loc", finding.location);
      loc.title = "Click to copy the location";
      loc.addEventListener("click", () => {
        copyText(finding.location).then((ok) => {
          if (!ok) return;
          loc.dataset.copied = "1";
          setTimeout(() => { delete loc.dataset.copied; }, 1200);
        });
      });
      top.appendChild(loc);
      top.appendChild(el("span", "sev " + finding.severity, finding.severity));
      top.appendChild(el("span", "cat", finding.category));
      card.appendChild(top);
      card.appendChild(el("p", "issue", finding.issue));
      if (finding.evidence) {
        const pre = el("pre");
        pre.textContent = finding.evidence;
        card.appendChild(pre);
      }
      if (finding.suggestion) {
        const p = el("p", "fix");
        p.appendChild(el("b", null, "Fix: "));
        p.appendChild(document.createTextNode(finding.suggestion));
        card.appendChild(p);
      }
      if (finding.corrected_code) {
        const p = el("p", "fix");
        p.appendChild(el("b", null, "Corrected code:"));
        card.appendChild(p);
        const pre = el("pre");
        pre.textContent = finding.corrected_code;
        card.appendChild(pre);
      }
      list.appendChild(card);
    });
  }

  function paintElapsed() {
    meta.textContent = "reviewing " + ((performance.now() - startedAt) / 1000).toFixed(1) + "s";
  }

  function setBusy(on) {
    [run, $("open"), $("example"), $("clear"), $("run-impact"), $("run-compare")].forEach((button) => { button.disabled = on; });
    tabs.forEach((tab) => { tab.disabled = on; });
    run.textContent = on ? "Reviewing" : "Review";
    if (on) {
      startedAt = performance.now();
      meta.classList.add("busy");
      paintElapsed();
      ticker = setInterval(paintElapsed, 100);
    } else {
      clearInterval(ticker);
      ticker = 0;
      meta.classList.remove("busy");
      meta.textContent = "ctrl + enter";
    }
  }

  function looksLikeDiff(filename, body) {
    if (/\.(diff|patch)$/i.test(filename)) return true;
    return /^diff --git /m.test(body) || (/^--- /m.test(body) && /^\+\+\+ /m.test(body));
  }

  function loadFile(file) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const body = String(reader.result || "");
      if (body.length > LIMIT) {
        showError("That file is " + body.length.toLocaleString() + " characters. The limit is " + LIMIT.toLocaleString() + ".");
        return;
      }
      buffers.code = "";
      buffers.diff = "";
      name.value = file.name;
      setMode(looksLikeDiff(file.name, body) ? "diff" : "code", false);
      buffers[mode] = body;
      text.value = body;
      $("error").classList.add("hidden");
      updateCount();
      save();
      text.focus();
    };
    reader.readAsText(file);
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function render(data) {
    $("empty").classList.add("hidden");
    $("error").classList.add("hidden");
    $("impact").classList.add("hidden");
    $("compare").classList.add("hidden");
    $("history-view").classList.add("hidden");
    $("report").classList.remove("hidden");

    const verdict = $("verdict");
    verdict.textContent = String(data.verdict || "comment").replace(/_/g, " ");
    verdict.className = data.verdict === "approve" ? "good" : data.verdict === "request_changes" ? "bad" : "warn";

    const total = data.totals.total || 0;
    const usage = data.usage && data.usage.prompt_tokens
      ? " · " + (data.usage.estimated ? "~" : "") + data.usage.prompt_tokens.toLocaleString() + " prompt tokens"
      : "";
    $("elapsed").textContent = total + (total === 1 ? " finding" : " findings") + " · " + data.elapsed_ms + " ms" + usage;
    $("summary").textContent = data.summary || "";

    const totals = $("totals");
    totals.replaceChildren();
    [["high", "high"], ["medium", "medium"], ["low", "low"]].forEach(([key, label], index) => {
      if (index) totals.appendChild(document.createTextNode(" · "));
      const span = el("span", key);
      span.appendChild(el("b", null, String(data.totals[key] || 0)));
      span.appendChild(document.createTextNode(" " + label));
      totals.appendChild(span);
    });

    lastReport = data;
    filter = "all";
    $("tools").classList.toggle("hidden", !data.findings.length);
    paintFilters();
    paintFindings();
  }

  function impactRequest() {
    buffers[mode] = text.value;
    if (mode !== "diff") {
      showError("Impact analysis runs on a diff. Switch to the diff tab first.");
      return false;
    }
    if (!buffers.diff.trim()) {
      showError("Paste a diff to analyze.");
      return false;
    }
    return true;
  }

  function renderImpact(data) {
    hidePanels();
    $("impact").classList.remove("hidden");
    const count = data.callers.length;
    $("impact-meta").textContent = data.changed.length + " changed · " + count + (count === 1 ? " caller" : " callers");
    $("impact-summary").textContent = "Project root: " + data.root;
    $("impact-tokens").textContent = [
      "patch ~" + data.diff_tokens.toLocaleString(),
      "smart context ~" + data.context_tokens.toLocaleString(),
      "smart prompt ~" + data.smart_prompt_tokens.toLocaleString(),
      "full prompt ~" + data.full_prompt_tokens.toLocaleString()
    ].join("  ·  ");

    const changed = $("impact-changed");
    changed.replaceChildren();
    changed.appendChild(el("h3", null, "changed functions (" + data.changed.length + ")"));
    const changedList = el("ul");
    if (!data.changed.length) changedList.appendChild(el("li", null, "No changed Python functions found in this diff."));
    data.changed.forEach((fn) => {
      const li = el("li");
      li.appendChild(document.createTextNode(fn.name));
      li.appendChild(el("span", "where", "  " + fn.path + ":" + fn.start + "-" + fn.end));
      changedList.appendChild(li);
    });
    changed.appendChild(changedList);

    const callers = $("impact-callers");
    callers.replaceChildren();
    callers.appendChild(el("h3", null, "impacted callers (" + data.callers.length + ")"));
    const callerList = el("ul");
    if (!data.callers.length) callerList.appendChild(el("li", null, "No callers of the changed functions were found."));
    data.callers.forEach((caller) => {
      const li = el("li");
      li.appendChild(document.createTextNode(caller.path + ":" + caller.line + "  "));
      li.appendChild(el("span", "where", caller.function + " → " + caller.target));
      if (caller.source) {
        const pre = el("pre");
        pre.textContent = caller.source;
        li.appendChild(pre);
      }
      callerList.appendChild(li);
    });
    callers.appendChild(callerList);
  }

  function renderCompare(data) {
    hidePanels();
    $("compare").classList.remove("hidden");
    $("compare-meta").textContent = data.model || "";
    $("compare-summary").textContent =
      data.changed + " changed function(s) · " + data.callers +
      " caller(s) · the same patch reviewed with three context strategies.";

    const table = $("compare-table");
    table.replaceChildren();
    const head = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["mode", "findings", "high", "caller bug", "prompt tokens", "seconds"].forEach((label) => {
      const th = document.createElement("th");
      th.textContent = label;
      headRow.appendChild(th);
    });
    head.appendChild(headRow);
    table.appendChild(head);

    const body = document.createElement("tbody");
    data.modes.forEach((row) => {
      const tr = document.createElement("tr");
      if (row.caller_bug) tr.className = "best";
      [
        row.mode,
        String(row.findings),
        String(row.high),
        row.caller_bug ? "yes" : "no",
        (row.estimated ? "~" : "") + row.prompt_tokens.toLocaleString(),
        row.seconds.toFixed(2)
      ].forEach((value) => {
        const td = document.createElement("td");
        td.textContent = value;
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    table.appendChild(body);
  }

  function renderHistory(data) {
    hidePanels();
    const view = $("history-view");
    view.replaceChildren();
    view.appendChild(el("p", "totals", data.enabled ? "recent reviews" : "history is not enabled on this server"));
    const entries = data.entries || [];
    if (!entries.length) {
      view.appendChild(el("p", "summary", data.enabled
        ? "No reviews recorded yet."
        : "Set AICR_HISTORY_FILE when starting the server to enable it."));
      view.classList.remove("hidden");
      return;
    }
    entries.slice().reverse().forEach((item) => {
      const row = el("div", "history-item");
      const meta = [
        String(item.mode || "review"),
        String(item.verdict || "review"),
        String(item.filename || "untitled"),
        String(item.ts || "")
      ].join(" · ");
      row.appendChild(el("div", "meta", meta));
      row.appendChild(el("p", "summary", item.summary || "(no summary)"));
      view.appendChild(row);
    });
    view.classList.remove("hidden");
  }

  async function loadHistory() {
    try {
      const res = await fetch("/api/history", { headers: { "X-AICR-Token": TOKEN } });
      const data = await res.json().catch(() => ({ ok: false, error: "Server returned HTTP " + res.status + "." }));
      if (!data.ok) throw new Error(data.error || ("HTTP " + res.status));
      renderHistory(data);
    } catch (err) {
      showError(err.message);
    }
  }

  async function postJson(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-AICR-Token": TOKEN },
      body: JSON.stringify(body)
    });
    const data = await res.json().catch(() => ({ ok: false, error: "Server returned HTTP " + res.status + "." }));
    if (!data.ok) throw new Error(data.error || ("HTTP " + res.status));
    return data;
  }

  async function submitImpact() {
    if (!impactRequest()) return;
    const body = { diff: buffers.diff, root: $("root").value.trim(), filename: currentName() };
    setBusy(true);
    try {
      renderImpact(await postJson("/api/impact", body));
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function submitCompare() {
    if (!impactRequest()) return;
    const body = { diff: buffers.diff, root: $("root").value.trim(), filename: currentName(), modes: "diff,full,smart" };
    setBusy(true);
    try {
      renderCompare(await postJson("/api/compare", body));
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function submit() {
    buffers[mode] = text.value;
    if (!buffers[mode].trim()) {
      showError(mode === "diff" ? "Paste a diff to review." : "Paste some code to review.");
      return;
    }
    const body = { filename: currentName() };
    body[mode] = buffers[mode];
    setBusy(true);
    try {
      const res = await fetch("/api/review", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-AICR-Token": TOKEN },
        body: JSON.stringify(body)
      });
      const data = await res.json().catch(() => ({ ok: false, error: "Server returned HTTP " + res.status + "." }));
      if (!data.ok) throw new Error(data.error || ("HTTP " + res.status));
      render(data);
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  text.addEventListener("input", () => {
    buffers[mode] = text.value;
    updateCount();
    save();
  });
  name.addEventListener("input", save);

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      if (tab.dataset.mode !== mode) setMode(tab.dataset.mode, true);
      text.focus();
    });
  });

  $("example").addEventListener("click", () => {
    buffers[mode] = EXAMPLES[mode];
    text.value = buffers[mode];
    name.value = mode === "diff" ? "review.diff" : "example.py";
    updateCount();
    save();
    text.focus();
  });

  $("clear").addEventListener("click", () => {
    buffers[mode] = "";
    text.value = "";
    name.value = "";
    lastReport = null;
    filter = "all";
    try { localStorage.removeItem(DRAFT_KEY); } catch (err) { /* ignore */ }
    $("error").classList.add("hidden");
    $("report").classList.add("hidden");
    $("impact").classList.add("hidden");
    $("compare").classList.add("hidden");
    $("history-view").classList.add("hidden");
    $("empty").classList.remove("hidden");
    updateCount();
    text.focus();
  });

  $("open").addEventListener("click", () => $("file").click());  $("file").addEventListener("change", (event) => {
    loadFile(event.target.files[0]);
    event.target.value = "";
  });

  $("copy").addEventListener("click", () => {
    if (!lastReport) return;
    const button = $("copy");
    copyText(asMarkdown(lastReport)).then((ok) => {
      button.textContent = ok ? "copied" : "copy failed";
      setTimeout(() => { button.textContent = "copy as markdown"; }, 1400);
    });
  });

  run.addEventListener("click", submit);
  $("run-impact").addEventListener("click", submitImpact);
  $("run-compare").addEventListener("click", submitCompare);
  $("history").addEventListener("click", loadHistory);
  text.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      submit();
    }
  });

  let dragDepth = 0;
  ["dragenter", "dragover"].forEach((type) => {
    pane.addEventListener(type, (event) => {
      event.preventDefault();
      if (type === "dragenter") dragDepth += 1;
      pane.classList.add("dragging");
    });
  });
  pane.addEventListener("dragleave", (event) => {
    event.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) pane.classList.remove("dragging");
  });
  pane.addEventListener("drop", (event) => {
    event.preventDefault();
    event.stopPropagation();
    dragDepth = 0;
    pane.classList.remove("dragging");
    loadFile(event.dataTransfer.files[0]);
  });
  window.addEventListener("dragover", (event) => event.preventDefault());
  window.addEventListener("drop", (event) => event.preventDefault());

  restore();
  updateCount();
</script>
</body>
</html>
"""

NOTICE = (
    '<div class="notice">No API key configured. Set AICR_API_KEY in your environment or in a '
    ".env file where you start the server.</div>"
)


def render_page(model: str, *, has_api_key: bool = True, token: str = "") -> str:
    """Return the single-page UI with server details filled in."""
    return (
        PAGE.replace("__MODEL__", html.escape(model))
        .replace("__VERSION__", html.escape(__version__))
        .replace("__TOKEN__", html.escape(token))
        .replace("__LIMIT__", str(MAX_CODE_CHARS))
        .replace("__NOTICE__", "" if has_api_key else NOTICE)
    )


def build_report(result: ReviewResult, elapsed_ms: int) -> dict[str, Any]:
    """Convert a review result into the JSON shape the browser renders."""
    findings = sorted(result.findings, key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.category))
    totals = {"high": 0, "medium": 0, "low": 0, "total": len(findings)}
    for finding in findings:
        if finding.severity in totals:
            totals[finding.severity] += 1
    return {
        "ok": True,
        "verdict": result.verdict,
        "summary": result.summary,
        "findings": [
            {
                "severity": f.severity,
                "category": f.category,
                "location": f.location,
                "issue": f.issue,
                "evidence": f.evidence,
                "suggestion": f.suggestion,
            }
            for f in findings
        ],
        "totals": totals,
        "elapsed_ms": elapsed_ms,
        "usage": result.usage,
    }


def validate_payload(data: Any) -> dict[str, str]:
    """Validate a /api/review request body and return normalized fields."""
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    code = data.get("code", "")
    diff = data.get("diff", "")
    if not isinstance(code, str) or not isinstance(diff, str):
        raise ValueError("`code` and `diff` must be strings.")
    if not code.strip() and not diff.strip():
        raise ValueError("Paste some code (or a diff) to review.")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(f"Code is too large ({len(code)} chars). The limit is {MAX_CODE_CHARS}.")
    filename = str(data.get("filename") or "untitled.py").strip() or "untitled.py"
    return {"filename": filename, "code": code, "diff": diff}


def _resolve_root(data: dict[str, Any], default_root: str) -> str:
    raw = data.get("root")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        candidate = default_root
    elif not isinstance(raw, str):
        raise ValueError("`root` must be a string.")
    else:
        candidate = raw
    try:
        resolved = Path(candidate).expanduser().resolve()
    except OSError as exc:
        raise ValueError(f"Could not resolve project root: {exc}") from exc
    if not resolved.is_dir():
        raise ValueError(f"Project root not found: {candidate}")
    return str(resolved)


def validate_impact_payload(data: Any, default_root: str) -> dict[str, Any]:
    """Validate an /api/impact request body."""
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    diff = data.get("diff", "")
    if not isinstance(diff, str):
        raise ValueError("`diff` must be a string.")
    if not diff.strip():
        raise ValueError("Paste a diff to analyze.")
    if len(diff) > MAX_DIFF_CHARS:
        raise ValueError(f"Diff is too large ({len(diff)} chars). The limit is {MAX_DIFF_CHARS}.")
    return {"diff": diff, "root": _resolve_root(data, default_root)}


def validate_compare_payload(data: Any, default_root: str) -> dict[str, Any]:
    """Validate an /api/compare request body."""
    fields = validate_impact_payload(data, default_root)
    filename = str(data.get("filename") or "changes.diff").strip() or "changes.diff"
    raw_modes = data.get("modes", "diff,full,smart")
    if isinstance(raw_modes, str):
        modes = [mode.strip().lower() for mode in raw_modes.split(",") if mode.strip()]
    elif isinstance(raw_modes, list):
        modes = [str(mode).strip().lower() for mode in raw_modes if str(mode).strip()]
    else:
        raise ValueError("`modes` must be a comma-separated string or a list.")
    unknown = [mode for mode in modes if mode not in ("diff", "full", "smart")]
    if unknown:
        raise ValueError(f"Unknown mode(s): {', '.join(unknown)}. Choose diff, full, or smart.")
    if not modes:
        raise ValueError("Pick at least one review mode.")
    fields.update(filename=filename, modes=modes)
    return fields


def _make_handler(options: dict[str, Any]):
    page = render_page(
        options["model_name"],
        has_api_key=options["has_api_key"],
        token=options["token"],
    )
    token = options["token"]
    bind_host = options["bind_host"]
    web_password = options.get("web_password")
    rate_limiter: RateLimiter = options["rate_limiter"]
    history_file = options.get("history_file")

    class Handler(BaseHTTPRequestHandler):
        server_version = f"aicr/{__version__}"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # keep the console readable
            sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8")

        def _reject(self, status: HTTPStatus, message: str) -> None:
            # Rejections can happen before the request body is read; closing the
            # connection keeps the unread bytes from desyncing the next request.
            self.close_connection = True
            self._send_json(status, {"ok": False, "error": message})

        def handle(self) -> None:  # noqa: D401 - BaseHTTPRequestHandler API
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                # The browser closed the tab or refreshed mid-request.
                pass

        def _origin_ok(self) -> bool:
            return request_is_local(self.headers.get("Host"), self.headers.get("Origin"), bind_host)

        def _client_ip(self) -> str:
            # Render and other PaaS proxies send the original client here.
            forwarded = self.headers.get("X-Forwarded-For") or ""
            if forwarded:
                return forwarded.split(",", 1)[0].strip() or "unknown"
            return self.client_address[0] if self.client_address else "unknown"

        def _rate_limit_ok(self, *, billable: bool) -> bool:
            allowed, message = rate_limiter.allow(self._client_ip(), billable=billable)
            if allowed:
                return True
            self.close_connection = True
            body = json.dumps({"ok": False, "error": message}).encode("utf-8")
            self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Retry-After", "60")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return False

        def _password_ok(self) -> bool:
            if not web_password:
                return True
            header = self.headers.get("Authorization") or ""
            if not header.startswith("Basic "):
                return False
            try:
                raw = base64.b64decode(header[6:].strip()).decode("utf-8")
            except Exception:
                return False
            # Browser sends "username:password"; accept any username.
            _, _, supplied = raw.partition(":")
            return hmac.compare_digest(supplied.encode("utf-8"), str(web_password).encode("utf-8"))

        def _require_password(self) -> bool:
            if self._password_ok():
                return True
            self.close_connection = True
            body = b'{"ok": false, "error": "Authentication required."}'
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("WWW-Authenticate", 'Basic realm="aicr"')
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return False

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path == "/api/health":
                # Unauthenticated for platform health checks; returns no secrets.
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
                return
            if not self._password_ok() and web_password:
                self._require_password()
                return
            if not self._origin_ok():
                self._reject(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
                return
            if self.path == "/api/history":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "enabled": bool(history_file),
                        "entries": read_history(history_file),
                    },
                )
                return
            if self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, page.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._reject(HTTPStatus.NOT_FOUND, "Not found.")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if not self._password_ok() and web_password:
                self._require_password()
                return
            if self.path not in ("/api/review", "/api/impact", "/api/compare"):
                self._reject(HTTPStatus.NOT_FOUND, "Not found.")
                return
            if not self._origin_ok():
                self._reject(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
                return
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                # Blocks the cross-site "simple request" trick that skips preflight.
                self._reject(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Expected application/json.")
                return
            supplied = self.headers.get("X-AICR-Token") or ""
            if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                self._reject(HTTPStatus.FORBIDDEN, "Missing or invalid session token.")
                return
            if not self._rate_limit_ok(billable=self.path != "/api/impact"):
                return

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self._reject(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large.")
                return

            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reject(HTTPStatus.BAD_REQUEST, "Body must be valid UTF-8 JSON.")
                return

            try:
                if self.path == "/api/review":
                    fields = validate_payload(payload)
                elif self.path == "/api/impact":
                    fields = validate_impact_payload(payload, options["root"])
                else:
                    fields = validate_compare_payload(payload, options["root"])
            except ValueError as exc:
                self._reject(HTTPStatus.BAD_REQUEST, str(exc))
                return

            started = time.monotonic()

            if self.path == "/api/impact":
                try:
                    impact = analyze_diff(fields["diff"], root=fields["root"])
                except (OSError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - defensive
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Could not analyze the diff: {exc}"})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    build_impact_payload(impact, diff=fields["diff"], root=fields["root"]),
                )
                return

            if self.path == "/api/compare":
                try:
                    impact = analyze_diff(fields["diff"], root=fields["root"])
                    rows = run_comparison(
                        diff=fields["diff"],
                        root=fields["root"],
                        modes=fields["modes"],
                        filename=fields["filename"],
                        api_key=options["api_key"],
                        base_url=options["base_url"],
                        model=options["model"],
                        timeout=options["timeout"],
                        impact=impact,
                    )
                except ReviewError as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - defensive
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Comparison failed: {exc}"})
                    return
                response = build_compare_payload(impact, rows, model=options["model_name"])
                append_history(
                    history_file,
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "mode": "compare",
                        "filename": fields["filename"],
                        "verdict": "comparison",
                        "summary": f"Compared {len(rows)} modes across {len(impact.changed)} changed functions.",
                        "totals": {"models": len(rows)},
                    },
                )
                self._send_json(HTTPStatus.OK, response)
                return

            try:
                result = review_code(
                    filename=fields["filename"],
                    code=fields["code"],
                    diff=fields["diff"] or None,
                    api_key=options["api_key"],
                    base_url=options["base_url"],
                    model=options["model"],
                    timeout=options["timeout"],
                )
            except ReviewError as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"Unexpected error: {exc}"})
                return

            elapsed_ms = int((time.monotonic() - started) * 1000)
            report = build_report(result, elapsed_ms)
            append_history(
                history_file,
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "mode": "diff" if fields["diff"] else "code",
                    "filename": fields["filename"],
                    "verdict": result.verdict,
                    "summary": result.summary,
                    "totals": report["totals"],
                    "elapsed_ms": elapsed_ms,
                },
            )
            self._send_json(HTTPStatus.OK, report)

    return Handler


def serve(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: int = 60,
    open_browser: bool = False,
    web_password: str | None = None,
) -> None:
    """Run the local web UI until interrupted."""
    try:
        _, _, model_name = _get_config(api_key, base_url, model)
        has_api_key = True
    except ReviewError:
        model_name = model or os.environ.get("AICR_MODEL") or DEFAULT_MODEL
        has_api_key = False

    web_password = web_password or os.environ.get("AICR_WEB_PASSWORD") or None
    public = host not in LOOPBACK_HOSTS
    rate_per_minute = _env_int(
        "AICR_WEB_RATE_PER_MINUTE",
        DEFAULT_PUBLIC_RATE_PER_MINUTE if public else 0,
    )
    daily_limit = _env_int(
        "AICR_WEB_DAILY_LIMIT",
        DEFAULT_PUBLIC_DAILY_LIMIT if public else 0,
    )
    history_file = os.environ.get("AICR_HISTORY_FILE") or None

    options = {
        "model": model,
        "model_name": model_name,
        "base_url": base_url,
        "api_key": api_key,
        "timeout": timeout,
        "has_api_key": has_api_key,
        "bind_host": host,
        "root": str(Path.cwd().resolve()),
        "token": secrets.token_urlsafe(32),
        "web_password": web_password,
        "rate_limiter": RateLimiter(per_minute=rate_per_minute, daily_limit=daily_limit),
        "history_file": history_file,
    }

    try:
        httpd = ThreadingHTTPServer((host, port), _make_handler(options))
    except OSError as exc:
        raise ReviewError(f"Could not start the web UI on {host}:{port}: {exc}") from exc

    actual_port = httpd.server_address[1]
    display_host = "localhost" if host in LOOPBACK_HOSTS else host
    url = f"http://{display_host}:{actual_port}/"

    print(f"aicr web UI: {url}")
    print("Press Ctrl+C to stop.")
    if web_password:
        print("Web password is enabled (AICR_WEB_PASSWORD).")
    if rate_per_minute or daily_limit:
        print(f"Rate limits: {rate_per_minute or 'off'}/min per client, {daily_limit or 'off'} model calls/day.")
    if history_file:
        print(f"Review history: {history_file}")
    if host not in LOOPBACK_HOSTS:
        if web_password:
            print(
                f"Warning: bound to {host}. Password is set, but also keep this behind HTTPS and use a low-limit API key.",
                file=sys.stderr,
            )
        else:
            print(
                f"Warning: bound to {host} with no web password. Anyone who can reach this port can use your API key. "
                "Set AICR_WEB_PASSWORD or prefer 127.0.0.1.",
                file=sys.stderr,
            )
    if not has_api_key:
        print("Warning: no API key found. Set AICR_API_KEY or add it to .env.", file=sys.stderr)

    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
