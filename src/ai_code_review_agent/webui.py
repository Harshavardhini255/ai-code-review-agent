"""Local web UI for aicr: paste code, get a structured review in the browser.

The server binds to localhost by default, keeps no state, and reuses the same
review pipeline as the CLI. Standard library only, like the rest of the tool.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .reviewer import DEFAULT_MODEL, ReviewError, ReviewResult, _get_config, review_code

MAX_BODY_BYTES = 512 * 1024
MAX_CODE_CHARS = 120_000
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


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

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aicr - code review</title>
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
  .bar {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 10px 20px;
    border-bottom: 1px solid var(--rule);
  }
  .bar.bottom { border-bottom: 0; border-top: 1px solid var(--rule); }
  .bar label { color: var(--muted); font-size: 12px; }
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
  <div class="server">__MODEL__ · v__VERSION__ · localhost</div>
</header>
__NOTICE__
<main>
  <section class="pane editor">
    <div class="bar">
      <label for="filename">file</label>
      <input id="filename" type="text" value="example.py" spellcheck="false" autocomplete="off">
      <button id="example" class="plain" type="button">example</button>
    </div>
    <textarea id="code" spellcheck="false" placeholder="Paste code here."></textarea>
    <div class="bar bottom">
      <span id="counter" class="count">0 chars</span>
      <span class="hint">ctrl + enter</span>
      <button id="run" class="solid" type="button">Review</button>
    </div>
  </section>
  <section class="pane report">
    <div id="empty" class="idle">
      <p>Nothing reviewed yet.</p>
      <p>Paste a file on the left and press Review.</p>
    </div>
    <div id="error" class="error hidden"></div>
    <div id="report" class="hidden">
      <div class="verdict">
        <strong id="verdict">-</strong>
        <time id="elapsed"></time>
      </div>
      <p id="summary" class="summary"></p>
      <p id="totals" class="totals"></p>
      <div id="findings"></div>
    </div>
  </section>
</main>
<footer>Runs on your machine. The API key stays in the server process.</footer>
<script>
  const $ = (id) => document.getElementById(id);
  const TOKEN = "__TOKEN__";
  const code = $("code");
  const run = $("run");

  const EXAMPLE = [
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
  ].join("\n");

  function updateCount() {
    $("counter").textContent = code.value.length.toLocaleString() + " chars";
  }
  code.addEventListener("input", updateCount);

  $("example").addEventListener("click", () => {
    code.value = EXAMPLE;
    $("filename").value = "example.py";
    updateCount();
    code.focus();
  });

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function render(data) {
    $("empty").classList.add("hidden");
    $("error").classList.add("hidden");
    $("report").classList.remove("hidden");

    const verdict = $("verdict");
    verdict.textContent = String(data.verdict || "comment").replace(/_/g, " ");
    verdict.className = data.verdict === "approve" ? "good" : data.verdict === "request_changes" ? "bad" : "warn";

    const total = data.totals.total || 0;
    $("elapsed").textContent = total + (total === 1 ? " finding" : " findings") + " · " + data.elapsed_ms + " ms";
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

    const list = $("findings");
    list.replaceChildren();
    if (!data.findings.length) {
      list.appendChild(el("p", "idle", "No issues found."));
      return;
    }
    data.findings.forEach((f) => {
      const card = el("article", "finding " + f.severity);
      const top = el("div", "top");
      top.appendChild(el("span", "loc", f.location));
      top.appendChild(el("span", "sev " + f.severity, f.severity));
      top.appendChild(el("span", "cat", f.category));
      card.appendChild(top);
      card.appendChild(el("p", "issue", f.issue));
      if (f.evidence) {
        const pre = el("pre");
        pre.textContent = f.evidence;
        card.appendChild(pre);
      }
      if (f.suggestion) {
        const p = el("p", "fix");
        p.appendChild(el("b", null, "Fix: "));
        p.appendChild(document.createTextNode(f.suggestion));
        card.appendChild(p);
      }
      list.appendChild(card);
    });
  }

  async function submit() {
    const body = { filename: $("filename").value || "untitled.py", code: code.value };
    run.disabled = true;
    run.textContent = "Reviewing";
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
      $("error").classList.remove("hidden");
      $("error").textContent = err.message;
      $("empty").classList.add("hidden");
    } finally {
      run.disabled = false;
      run.textContent = "Review";
    }
  }

  run.addEventListener("click", submit);
  code.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") submit();
  });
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


def _make_handler(options: dict[str, Any]):
    page = render_page(
        options["model_name"],
        has_api_key=options["has_api_key"],
        token=options["token"],
    )
    token = options["token"]
    bind_host = options["bind_host"]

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

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if not self._origin_ok():
                self._reject(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
                return
            if self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, page.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__})
            else:
                self._reject(HTTPStatus.NOT_FOUND, "Not found.")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path != "/api/review":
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
                fields = validate_payload(payload)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reject(HTTPStatus.BAD_REQUEST, "Body must be valid UTF-8 JSON.")
                return
            except ValueError as exc:
                self._reject(HTTPStatus.BAD_REQUEST, str(exc))
                return

            started = time.monotonic()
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
            self._send_json(HTTPStatus.OK, build_report(result, elapsed_ms))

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
) -> None:
    """Run the local web UI until interrupted."""
    try:
        _, _, model_name = _get_config(api_key, base_url, model)
        has_api_key = True
    except ReviewError:
        model_name = model or os.environ.get("AICR_MODEL") or DEFAULT_MODEL
        has_api_key = False

    options = {
        "model": model,
        "model_name": model_name,
        "base_url": base_url,
        "api_key": api_key,
        "timeout": timeout,
        "has_api_key": has_api_key,
        "bind_host": host,
        "token": secrets.token_urlsafe(32),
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
    if host not in LOOPBACK_HOSTS:
        print(
            f"Warning: bound to {host}, so anyone who can reach this port can use your API key. "
            "Prefer 127.0.0.1.",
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
