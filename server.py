#!/usr/bin/env python3
"""Rewind dashboard — stdlib only, serves on the Sprite's public URL."""
import html
import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent

# The demo buttons are public on purpose — judges should be able to
# break the site themselves. Public also means spammable: without a
# brake, a loop of POSTs churns checkpoints and floods the ledger.
# One demo job per cooldown window; GitHub orders are owner-gated
# and unaffected. REWIND_DEMO_COOLDOWN_SECONDS=0 disables (local
# recording). In-memory on purpose: a Sprite restore reverts the
# disk anyway, and the brake only has to stop a request loop.
_last_demo_job = None
_cooldown_lock = threading.Lock()


def demo_cooldown_retry(now=None):
    """Seconds until the next demo job may run, or None if allowed
    (recording this run). A refused attempt does not extend the
    window, so hammering cannot lock the demo forever."""
    global _last_demo_job
    try:
        window = float(os.environ.get("REWIND_DEMO_COOLDOWN_SECONDS", "30"))
    except ValueError:
        window = 30.0
    # float() also parses nan/inf: nan comparisons are all False, so
    # the brake silently never engages; inf engages once and locks
    # the demo forever. Neither is a window anyone meant to set.
    if not math.isfinite(window):
        window = 30.0
    if window <= 0:
        return None
    now = time.monotonic() if now is None else now
    # Check-and-record must be atomic: the dashboard is threaded, so
    # two judges clicking at once must not both slip past the brake
    # and churn two checkpoints in one window.
    with _cooldown_lock:
        if _last_demo_job is not None and now - _last_demo_job < window:
            return window - (now - _last_demo_job)
        _last_demo_job = now
        return None

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rewind — the agent that rewinds itself</title>
<style>
body{{font-family:ui-monospace,Menlo,monospace;background:#0b1020;color:#e8ecf8;
margin:0;padding:2rem;max-width:900px;margin-inline:auto}}
h1{{font-size:2.2rem}} .nums{{display:flex;gap:1rem;flex-wrap:wrap}}
.num{{background:#161d38;border:1px solid #2b3766;border-radius:12px;padding:1rem 1.4rem}}
.num b{{font-size:2rem;display:block}} button{{font:inherit;font-size:1.1rem;
padding:.8rem 1.4rem;border-radius:10px;border:0;cursor:pointer;margin-right:.6rem}}
.break{{background:#e5484d;color:#fff}} .safe{{background:#30a46c;color:#fff}}
table{{width:100%;border-collapse:collapse;margin-top:1rem;font-size:.85rem}}
td,th{{border-bottom:1px solid #2b3766;padding:.35rem;text-align:left}}
.ok{{color:#46d68c}} .bad{{color:#ff7a7e}}
.mode{{display:inline-block;border:1px solid #2b3766;border-radius:999px;
padding:.3rem .9rem;background:#161d38}}
.steps{{display:flex;gap:1rem;flex-wrap:wrap;list-style:none;padding:0}}
.steps li{{flex:1 1 180px;background:#111830;border:1px solid #2b3766;
border-radius:12px;padding:.8rem 1rem}}
</style></head><body>
<h1>⏪ Rewind</h1>
<p>My agent takes risky jobs on its own Sprite. It checkpoints itself first;
if the result fails deterministic checks, it rewinds the whole machine.
Judgment is code, not vibes.</p>
<p class="mode">{mode}</p>
<ol class="steps">
<li><b>1. Checkpoint</b> — snapshot the whole disk before the job</li>
<li><b>2. Risky job</b> — ordered by a GitHub issue, or the buttons below</li>
<li><b>3. Deterministic gate</b> — plain code checks, never an LLM opinion</li>
<li><b>4. Keep or rewind</b> — proof goes back on the issue either way</li>
</ol>
<div class="nums">
<div class="num"><b>{checkpoints}</b>checkpoints</div>
<div class="num"><b>{jobs_kept}</b>jobs kept</div>
<div class="num"><b>{rollbacks}</b>rollbacks</div>
<div class="num"><b>{last_rewind}</b>last rewind (seconds, break → healthy)</div>
<div class="num"><b class="{health_class}">{health}</b>site health</div>
</div>
<p>
<form method="post" action="/job/break-site" style="display:inline">
<button class="break">💥 Break my site (agent must rewind)</button></form>
<form method="post" action="/job/safe-edit" style="display:inline">
<button class="safe">✅ Safe edit (no rollback)</button></form>
</p>
<p><a href="/site" style="color:#8ab4ff">See the site the agent maintains →</a></p>
<h2>Checkpoint ledger</h2>
<table><tr><th>time (UTC)</th><th>event</th><th>detail</th></tr>{rows}</table>
</body></html>"""


def _detail(entry):
    """Human ledger detail from known fields only. Ledger values are
    untrusted (torn/hand-edited lines), so render_dashboard escapes
    everything this returns; unknown fields never reach the page."""
    parts = []
    for key in ("name", "job", "checkpoint", "id", "repo", "issue",
                "restored", "healthy_after", "seconds", "error", "reason"):
        # None means "not attached" (e.g. a local demo job with no
        # GitHub issue) — the reason says that in words; repo=None
        # on the dashboard face reads like a broken integration.
        if key in entry and entry[key] is not None:
            parts.append(f"{key}={entry[key]}")
    failures = entry.get("failures") or entry.get("failures_after")
    if isinstance(failures, list) and failures:
        parts.append("failures: " + "; ".join(str(f) for f in failures))
    return " · ".join(parts)


def render_dashboard(s):
    rows = "".join(
        f"<tr><td>{html.escape(e['ts'])}</td>"
        f"<td>{html.escape(e['event'])}</td>"
        f"<td>{html.escape(_detail(e))}</td></tr>"
        for e in reversed(s["entries"]))
    # Honest mode badge: off-Sprite checkpoints are local snapshots,
    # and the page must never claim whole-disk Sprite checkpoints
    # it did not take.
    mode = ("🛰 Running on a Sprite — whole-disk checkpoints"
            if s["on_sprite"] else
            "🧪 Local dev — checkpoints are local snapshots (local-dev); "
            "on a Sprite they are whole-disk checkpoints")
    return PAGE.format(
        mode=html.escape(mode),
        checkpoints=s["checkpoints"], jobs_kept=s["jobs_kept"],
        rollbacks=s["rollbacks"],
        last_rewind=("—" if s["last_rewind_seconds"] is None
                     else html.escape(str(s["last_rewind_seconds"]))),
        health="ALIVE" if s["healthy"] else "BROKEN",
        health_class="ok" if s["healthy"] else "bad", rows=rows)


def route_path(raw):
    """The path a request routes on, query stripped. Demo links get
    shared with tracking parameters attached (`/?utm_source=x`,
    `/site?ref=judge`) — matching the raw request target turned
    every such link into a 404, including the one judges click.
    Only the query/fragment come off; the path itself is matched
    exactly, never decoded or normalized into a different route."""
    return (raw or "/").split("?", 1)[0].split("#", 1)[0] or "/"


class Handler(BaseHTTPRequestHandler):
    # A public demo URL gets half-open connections: a client that
    # sends half a request and then nothing pinned its handler
    # thread forever (no socket timeout by default), so a handful
    # of slow-loris sockets could exhaust the dashboard while the
    # agent itself was fine. 30s of socket silence ends the
    # connection; a long demo job is unaffected, because the
    # timeout bounds a blocking read/write, not the idle gap
    # while the job runs before the response is sent.
    timeout = 30

    def _send(self, body, ctype="text/html; charset=utf-8", code=200,
              head_only=False):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_HEAD(self):
        # Health checks and link previews probe with HEAD; without
        # this they got 501 and read a live demo as dead. Same
        # routing and headers as GET, no body — and HEAD never
        # runs a job, so it cannot churn checkpoints.
        self.do_GET(head_only=True)

    def do_GET(self, head_only=False):
        path = route_path(self.path)
        if path == "/site":
            index = agent.SITE / "index.html"
            try:
                # Never open a non-regular file: a FIFO here would
                # block the handler (and, single-threaded, the whole
                # dashboard) until a writer appears. lstat, not stat:
                # a symlinked index/site must not serve outside files
                # as if they were the maintained site.
                if not agent.stat.S_ISDIR(os.lstat(agent.SITE).st_mode):
                    raise OSError("site is not a real directory")
                st = os.lstat(index)
                body = (index.read_bytes()
                        if agent.stat.S_ISREG(st.st_mode)
                        and st.st_nlink == 1
                        and st.st_size <= agent.MAX_INDEX_BYTES else None)
            except OSError:
                body = None
            self._send(body if body is not None else b"gone",
                       code=200 if body is not None else 500,
                       head_only=head_only)
        elif path == "/stats.json":
            self._send(json.dumps(agent.stats()), "application/json",
                       head_only=head_only)
        elif path in ("/", "/index.html"):
            self._send(render_dashboard(agent.stats()),
                       head_only=head_only)
        else:
            self._send("not found", code=404, head_only=head_only)

    def do_POST(self):
        path = route_path(self.path)
        if path.startswith("/job/"):
            name = path.split("/", 2)[2]
            if name in agent.JOBS:
                retry = demo_cooldown_retry()
                if retry is not None:
                    body = (f"Demo cooldown: one job at a time, "
                            f"try again in {retry:.0f}s.").encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Retry-After", str(int(retry) + 1))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                result = agent.do_job(name, agent.JOBS[name],
                                      repo=os.environ.get("REWIND_REPO"),
                                      issue=os.environ.get("REWIND_ISSUE"))
                self.send_response(303)
                self.send_header("Location", "/")
                self.end_headers()
                return
        self._send("not found", code=404)

    def log_message(self, *args):
        pass


def env_port():
    """PORT from the environment, or 8080. A typo'd/out-of-range
    PORT used to crash the process before it served anything — a
    dead demo over a config typo. The Sprite assigns a valid port;
    anything else falls back instead of dying."""
    try:
        port = int(os.environ.get("PORT", "8080"))
    except ValueError:
        return 8080
    return port if 1 <= port <= 65535 else 8080


def env_poll_seconds():
    """Poll interval from the environment, or 60. Invalid or
    non-positive values fall back: 0/negative made the loop spin
    with no wait at all, hammering the GitHub connector."""
    try:
        interval = int(os.environ.get("REWIND_POLL_SECONDS", "60"))
    except ValueError:
        return 60
    return interval if interval >= 1 else 60


def poll_loop(repo, interval, stop=None, poll=None):
    """Autonomous intake: keep polling GitHub issues for `rewind: <job>`
    orders while the dashboard serves. A failed pass never kills the
    agent — it logs and waits for the next tick. Dedup lives on GitHub
    (verdict comments), so a Sprite restore cannot cause a re-run."""
    # A non-positive/non-finite interval is not a wait: Event.wait
    # returns immediately and the loop busy-spins against GitHub.
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = 60.0
    if not math.isfinite(interval) or interval <= 0:
        interval = 60.0
    poll = poll or agent.poll_issues
    while stop is None or not stop.is_set():
        try:
            poll(repo)
        except Exception as exc:  # intake must not take the dashboard down
            agent.log("poll_loop_error", repo=repo, error=str(exc))
        if stop is not None:
            stop.wait(interval)
        else:
            time.sleep(interval)


if __name__ == "__main__":
    port = env_port()
    repo = os.environ.get("REWIND_REPO")
    if repo:
        interval = env_poll_seconds()
        threading.Thread(target=poll_loop, args=(repo, interval),
                         daemon=True).start()
        print(f"Polling {repo} every {interval}s for rewind orders")
    print(f"Rewind dashboard on :{port} (on_sprite={agent.on_sprite()})")
    # Threaded: a demo job POST runs checkpoint -> job -> restore for
    # seconds; on a single-threaded server the dashboard and HEAD
    # health probes queue behind it and a live demo reads as dead.
    # Jobs themselves stay serialized by agent.JOB_LOCK, and the
    # cooldown brake is lock-guarded above.
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
