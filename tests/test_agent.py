"""A/B proof: safe job is kept, breaking job is rewound, site healthy after.

Runs in a temp sandbox (site copied, ledger/snapshots redirected) so the
test never pollutes the real dashboard numbers or the demo site.
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent
import server
import threading


def main():
    sandbox = Path(tempfile.mkdtemp(prefix="rewind-test-"))
    shutil.copytree(agent.SITE, sandbox / "site")
    agent.ROOT = sandbox
    agent.SITE = sandbox / "site"
    agent.LEDGER = sandbox / "ledger.jsonl"
    agent.PENDING = sandbox / "pending.json"
    agent.SNAPSHOTS = sandbox / "snapshots"
    try:
        run()
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def run():
    ok, failures = agent.run_checks()
    assert ok, f"site should start healthy: {failures}"

    safe = agent.do_job("safe-edit", agent.job_safe_edit)
    assert safe["kept"] is True, safe

    broken = agent.do_job("break-site", agent.job_break_site)
    assert broken["kept"] is False, broken
    assert broken["restored"] is True, broken
    assert broken["healthy_after"] is True, broken
    assert agent.REQUIRED_MARKER in (agent.SITE / "index.html").read_text()

    # Issue intake: exact order line only, never a guess.
    assert agent.parse_issue_command("rewind: break-site", "") == "break-site"
    assert agent.parse_issue_command("please rewind: break-site", "") is None
    assert agent.parse_issue_command("rewind: rm-rf", "") is None
    assert agent.parse_issue_command("hello", "notes\nrewind: safe-edit\n") == "safe-edit"

    # Poll: an issue order runs through the connector path and is reported
    # back; a second poll does not re-run it (GitHub comment = dedup record,
    # which survives a Sprite restore that reverts the local ledger).
    comments = []
    real_get, real_comment = agent.github_get_json, agent.github_comment
    agent.github_comment = lambda repo, issue, body: comments.append(body) or True
    agent.github_get_json = lambda path: (
        [{"number": 7, "title": "rewind: break-site", "body": "",
          "author_association": "OWNER"},
         {"number": 8, "title": "just chatting", "body": ""},
         {"number": 9, "title": "rewind: safe-edit", "body": "",
          "pull_request": {}}]
        if "/issues?" in path else
        [{"body": b, "user": {"login": "owner"},
          "author_association": "OWNER"} for b in comments])
    try:
        first = agent.poll_issues("owner/repo")
        assert len(first) == 1 and first[0]["issue"] == 7, first
        assert first[0]["kept"] is False and first[0]["healthy_after"] is True, first
        assert comments and "Rewind job `break-site`" in comments[0], comments
        assert agent.poll_issues("owner/repo") == []
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment

    # Autonomous intake loop: ticks, survives a failing pass, stops clean.
    ticks = []
    def flaky(repo):
        ticks.append(repo)
        if len(ticks) == 1:
            raise RuntimeError("gateway down")
        stop.set()
        return []
    stop = threading.Event()
    server.poll_loop("owner/repo", 0.01, stop=stop, poll=flaky)
    assert ticks == ["owner/repo", "owner/repo"], ticks

    # Concurrency: dashboard + poll threads firing at once must serialize —
    # never two risky jobs inside checkpoint/mutate/restore at the same time.
    import time as _time
    active, peak, results = [0], [0], []
    def slow(job):
        def mutate():
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            _time.sleep(0.05)
            job()
            active[0] -= 1
        return mutate
    threads = [threading.Thread(
        target=lambda n=n, j=j: results.append(agent.do_job(n, slow(j))))
        for n, j in (("safe-edit", agent.job_safe_edit),
                     ("break-site", agent.job_break_site))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1, f"jobs overlapped: peak={peak[0]}"
    assert sorted(r["kept"] for r in results) == [False, True], results
    assert agent.run_checks()[0] is True

    # Fail closed: if the pre-job checkpoint cannot be taken (Sprite CLI
    # errors), the risky job must not run at all — no safety net, no job,
    # and the site stays byte-identical.
    before = (agent.SITE / "index.html").read_bytes()
    real_on_sprite, real_run = agent.on_sprite, agent.subprocess.run
    agent.on_sprite = lambda: True
    agent.subprocess.run = lambda *a, **k: type(
        "P", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
    try:
        aborted = agent.do_job("break-site", agent.job_break_site)
    finally:
        agent.on_sprite, agent.subprocess.run = real_on_sprite, real_run
    assert aborted["aborted"] is True and aborted["kept"] is False, aborted
    assert aborted["checkpoint"] is None and aborted["healthy_after"] is True
    assert (agent.SITE / "index.html").read_bytes() == before

    # Checkpoint id parsing: ids are sequential v0, v1, ... — chatter
    # around the id must never become the id. "Created v12 in 300ms"
    # used to yield cid "300ms" (last token), so the job ran on a
    # safety net that did not exist and the restore was doomed.
    assert agent.parse_checkpoint_id("v12\n") == "v12"
    assert agent.parse_checkpoint_id("Created v12 in 300ms\n") == "v12"
    assert agent.parse_checkpoint_id('{"id": "v3", "ok": true}') == "v3"
    assert agent.parse_checkpoint_id("Checkpoint created successfully.") is None
    # A dotted version banner is not a checkpoint id: v10.2.1 used to
    # outrank the real v3 and the job ran on a phantom safety net.
    assert agent.parse_checkpoint_id(
        "sprite-env v10.2.1\nCreated checkpoint v3\n") == "v3"
    assert agent.parse_checkpoint_id("history v1.2.3") is None
    assert agent.parse_checkpoint_id("Created v12.") == "v12"
    assert agent.parse_checkpoint_id("api-v9 checkpoint v3") == "v3"
    assert agent.parse_checkpoint_id("") is None
    assert agent.parse_checkpoint_id(None) is None
    # Success exit but no verifiable id = no checkpoint = job aborted,
    # site untouched. And restore refuses a garbage id without ever
    # calling sprite-env with it.
    calls = []
    agent.on_sprite = lambda: True
    agent.subprocess.run = lambda *a, **k: calls.append(a) or type(
        "P", (), {"returncode": 0,
                  "stdout": "Checkpoint created successfully.",
                  "stderr": ""})()
    try:
        aborted = agent.do_job("break-site", agent.job_break_site)
        assert agent.restore("successfully.") is False
        assert agent.restore("300ms") is False
    finally:
        agent.on_sprite, agent.subprocess.run = real_on_sprite, real_run
    assert aborted["aborted"] is True and aborted["checkpoint"] is None, aborted
    assert (agent.SITE / "index.html").read_bytes() == before
    # Create (+ gateway lookup for the abort verdict) shelled out;
    # the garbage-id restores never did.
    assert not any("restore" in str(c) for c in calls), calls

    # Crash mid-mutation: a job that wrecks the site and then raises must
    # still be rewound — a crash is a failed check, not an escape hatch.
    def crash_midway():
        agent.job_break_site()
        raise RuntimeError("deploy exploded halfway")
    crashed = agent.do_job("break-site", crash_midway)
    assert crashed["kept"] is False and crashed["restored"] is True, crashed
    assert crashed["healthy_after"] is True, crashed
    assert any("crashed" in f for f in crashed["failures"]), crashed
    assert agent.REQUIRED_MARKER in (agent.SITE / "index.html").read_text()

    # Dedup fail-closed: if the verdict comments cannot be read, the
    # order is unverified — it must not run on a guess, because the
    # verdict may exist and a re-run would repeat a finished job.
    before = (agent.SITE / "index.html").read_bytes()
    real_get, real_comment = agent.github_get_json, agent.github_comment
    agent.github_comment = lambda repo, issue, body: True
    agent.github_get_json = lambda path: (
        [{"number": 11, "title": "rewind: break-site", "body": "",
          "author_association": "OWNER"}]
        if "/issues?" in path else None)
    try:
        assert agent.poll_issues("owner/repo") == []
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment
    assert (agent.SITE / "index.html").read_bytes() == before

    # Owner-only orders: the repo is public, so a stranger can open an
    # issue saying `rewind: break-site`. It must not run, must not be
    # commented on (a reply repeats every poll), and identity data that
    # is missing fails closed. The owner's own login is trusted even
    # without an association field.
    assert agent.trusted_order({"author_association": "OWNER"}, "owner/repo")
    assert agent.trusted_order({"user": {"login": "Owner"}}, "owner/repo")
    assert not agent.trusted_order({"author_association": "NONE",
                                    "user": {"login": "stranger"}},
                                   "owner/repo")
    assert not agent.trusted_order({}, "owner/repo")
    before = (agent.SITE / "index.html").read_bytes()
    stranger_comments = []
    real_get, real_comment = agent.github_get_json, agent.github_comment
    agent.github_comment = lambda repo, issue, body: \
        stranger_comments.append(body) or True
    agent.github_get_json = lambda path: (
        [{"number": 12, "title": "rewind: break-site", "body": "",
          "author_association": "NONE", "user": {"login": "stranger"}},
         {"number": 14, "title": "rewind: break-site", "body": ""}]
        if "/issues?" in path else [])
    try:
        assert agent.poll_issues("owner/repo") == []
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment
    assert stranger_comments == [], stranger_comments
    assert (agent.SITE / "index.html").read_bytes() == before

    # Restore failure is reported, never silent and never fatal: if the
    # rewind itself explodes, the job result says so, the ordering issue
    # gets an escalation (not just the confident "rewinding now"), and
    # the dashboard does not count it as a rollback.
    healthy_bytes = (agent.SITE / "index.html").read_bytes()
    escalations = []
    real_restore, real_comment = agent.restore, agent.github_comment
    def exploding_restore(cid):
        raise RuntimeError("restore exploded")
    agent.restore = exploding_restore
    agent.github_comment = lambda repo, issue, body: escalations.append(body) or True
    try:
        failed = agent.do_job("break-site", agent.job_break_site,
                              repo="owner/repo", issue=13)
    finally:
        agent.restore, agent.github_comment = real_restore, real_comment
    assert failed["kept"] is False and failed["restored"] is False, failed
    assert failed["healthy_after"] is False, failed
    assert any("NOT a successful rewind" in b for b in escalations), escalations
    (agent.SITE / "index.html").write_bytes(healthy_bytes)  # manual repair
    assert agent.run_checks()[0] is True

    # Dedup reads every comment page: a verdict past the first 100
    # comments must still be seen, or a finished job re-runs after a
    # restore wipes the local ledger. A later page that cannot be read
    # is unverified (None), never "no verdict".
    filler = [{"body": "chatter"}] * 100
    verdict = [{"body": "⏪ Rewind job `break-site` failed checks",
                "user": {"login": "owner"}}]
    real_get = agent.github_get_json
    agent.github_get_json = lambda path: (
        filler if "&page=1" in path else verdict)
    try:
        assert agent.already_reported("owner/repo", 7) is True
    finally:
        agent.github_get_json = real_get
    agent.github_get_json = lambda path: filler if "&page=1" in path else None
    try:
        assert agent.already_reported("owner/repo", 7) is None
    finally:
        agent.github_get_json = real_get

    # Dedup poisoning: the repo is public, so a stranger can comment a
    # fake verdict on the owner's order issue. That must not block the
    # job — only a verdict from a trusted identity counts. A passing
    # quote of a verdict is not a verdict either.
    fake = "⏪ Rewind job `break-site` failed checks, rewinding now."
    assert not agent.is_verdict_comment(
        {"body": fake, "user": {"login": "stranger"},
         "author_association": "NONE"}, "owner/repo")
    assert not agent.is_verdict_comment({"body": fake}, "owner/repo")
    assert not agent.is_verdict_comment(
        {"body": f"quoting: {fake}", "user": {"login": "owner"}},
        "owner/repo")
    assert agent.is_verdict_comment(
        {"body": fake, "user": {"login": "Owner"}}, "owner/repo")
    assert agent.is_verdict_comment(
        {"body": fake, "author_association": "COLLABORATOR"}, "owner/repo")
    real_get = agent.github_get_json
    agent.github_get_json = lambda path: [
        {"body": fake, "user": {"login": "stranger"},
         "author_association": "NONE"}]
    try:
        assert agent.already_reported("owner/repo", 7) is False
    finally:
        agent.github_get_json = real_get

    # Proof comment fails, restore succeeds: no verdict on GitHub and
    # (on a Sprite) the ledger reverts with the disk, so naive dedup
    # would re-run the job every poll forever. The pre-checkpoint
    # pending marker survives: the next poll reports the attempt once
    # and does not re-run it — checkpoint count must not move.
    real_comment, real_get = agent.github_comment, agent.github_get_json
    agent.github_comment = lambda repo, issue, body: False
    try:
        unproven = agent.do_job("break-site", agent.job_break_site,
                                repo="owner/repo", issue=15)
    finally:
        agent.github_comment = real_comment
    assert unproven["restored"] is True and unproven["healthy_after"] is True
    assert agent.read_pending("owner/repo", 15)["issue"] == 15
    checkpoints_before = agent.stats()["checkpoints"]
    late_verdicts = []
    agent.github_comment = lambda repo, issue, body: \
        late_verdicts.append(body) or True
    agent.github_get_json = lambda path: (
        [{"number": 15, "title": "rewind: break-site", "body": "",
          "author_association": "OWNER"}]
        if "/issues?" in path else [])
    try:
        assert agent.poll_issues("owner/repo") == []
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment
    assert len(late_verdicts) == 1 and "will NOT be re-run" in late_verdicts[0]
    assert agent.read_pending("owner/repo", 15) is None
    assert agent.stats()["checkpoints"] == checkpoints_before
    assert agent.run_checks()[0] is True

    # Pending markers are per issue: a second order must not overwrite
    # the first order's marker. With a single slot, job A (verdict never
    # landed) lost its marker when job B was ordered, and A re-ran on
    # the next poll. Both markers coexist; clearing one keeps the
    # other; the surviving marker still blocks a re-run and is
    # reported exactly once, with no new checkpoint taken.
    agent.write_pending("safe-edit", "owner/repo", 16)
    agent.write_pending("break-site", "owner/repo", 17)
    assert agent.read_pending("owner/repo", 16)["job"] == "safe-edit"
    assert agent.read_pending("owner/repo", 17)["job"] == "break-site"
    agent.clear_pending("owner/repo", 16)
    assert agent.read_pending("owner/repo", 16) is None
    assert agent.read_pending("owner/repo", 17)["job"] == "break-site"
    checkpoints_before = agent.stats()["checkpoints"]
    late_verdicts = []
    real_comment, real_get = agent.github_comment, agent.github_get_json
    agent.github_comment = lambda repo, issue, body: \
        late_verdicts.append((issue, body)) or True
    agent.github_get_json = lambda path: (
        [{"number": 17, "title": "rewind: break-site", "body": "",
          "author_association": "OWNER"}]
        if "/issues?" in path else [])
    try:
        assert agent.poll_issues("owner/repo") == []
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment
    assert len(late_verdicts) == 1 and late_verdicts[0][0] == 17
    assert "will NOT be re-run" in late_verdicts[0][1]
    assert agent.read_pending("owner/repo", 17) is None
    assert agent.stats()["checkpoints"] == checkpoints_before
    assert agent.run_checks()[0] is True

    # Poison issue: one malformed entry in the issue list (no number,
    # wrong types, not even a dict) must not crash the poll and block
    # every later order on every tick. It is skipped; the valid owner
    # order behind it still runs exactly once.
    real_comment, real_get = agent.github_comment, agent.github_get_json
    agent.github_comment = lambda repo, issue, body: True
    agent.github_get_json = lambda path: (
        [{"title": "rewind: break-site", "body": "",
          "author_association": "OWNER"},
         "not-a-dict",
         {"number": "18", "title": 42, "body": None,
          "author_association": "OWNER"},
         {"number": 18, "title": "rewind: safe-edit", "body": "",
          "author_association": "OWNER"}]
        if "/issues?" in path else [])
    try:
        poisoned = agent.poll_issues("owner/repo")
    finally:
        agent.github_get_json, agent.github_comment = real_get, real_comment
    assert not agent.is_verdict_comment("junk", "owner/repo")
    assert not agent.trusted_order({"user": "owner"}, "owner/repo")
    assert len(poisoned) == 1 and poisoned[0]["issue"] == 18, poisoned
    assert poisoned[0]["kept"] is True, poisoned
    assert agent.run_checks()[0] is True

    # Poison ledger: valid-JSON lines that are not entries (torn write,
    # hand edit) must not crash stats()/the dashboard on every read.
    # They are skipped; the real counts do not move.
    with agent.LEDGER.open("a") as fh:
        fh.write('42\n{"no_event": true}\n["x"]\n{"event": 123}\nnot json\n')
        # An event with no usable timestamp is not an entry either: the
        # dashboard renders e["ts"] per row, so these would crash it —
        # and a fake checkpoint/job_kept must not inflate the counts.
        fh.write('{"event": "checkpoint"}\n{"event": "job_kept", "ts": 123}\n')
    assert all(isinstance(e["ts"], str) for e in agent.read_ledger())
    s = agent.stats()
    assert s["checkpoints"] == 9 and s["jobs_kept"] == 3 and s["rollbacks"] == 5, s
    assert s["restore_failures"] == 1, s
    assert s["healthy"] is True, s
    assert s["last_rewind_seconds"] is not None and s["last_rewind_seconds"] >= 0, s

    # Unreadable site/ledger fail closed, never crash: a directory where
    # index.html (or the ledger) should be is a failed check / empty
    # ledger, so the gate rewinds and the dashboard keeps serving
    # instead of dying on every read.
    index = agent.SITE / "index.html"
    backup = agent.SITE / "index.html.bak"
    index.rename(backup)
    index.mkdir()
    try:
        ok, failures = agent.run_checks()
        assert ok is False and any("not a regular file" in f for f in failures), failures
    finally:
        index.rmdir()
        backup.rename(index)
    assert agent.run_checks()[0] is True
    real_ledger = agent.LEDGER
    agent.LEDGER = agent.ROOT / "ledger-as-dir"
    agent.LEDGER.mkdir()
    try:
        assert agent.read_ledger() == []
        assert agent.stats()["checkpoints"] == 0
        # Unwritable ledger must not crash log() either: it is called on
        # every job/poll/error path, so one bad ledger file would kill
        # the agent instead of just losing a local line.
        assert agent.log("checkpoint", id="lost")["event"] == "checkpoint"
    finally:
        agent.LEDGER.rmdir()
        agent.LEDGER = real_ledger
    assert agent.stats()["checkpoints"] == 9

    # Restore must validate before it destroys: a snapshot whose site/
    # is a plain file, or a directory with no index.html, is not a
    # safety net. Deleting the live site first and discovering that
    # afterwards turns a failed rewind into a destroyed healthy site.
    healthy_bytes = (agent.SITE / "index.html").read_bytes()
    bad_file = agent.SNAPSHOTS / "local-bad-file"
    bad_file.mkdir(parents=True)
    (bad_file / "site").write_text("not a directory")
    assert agent.restore("local-bad-file") is False
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    bad_empty = agent.SNAPSHOTS / "local-bad-empty" / "site"
    bad_empty.mkdir(parents=True)
    assert agent.restore("local-bad-empty") is False
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert agent.run_checks()[0] is True

    # The job being rewound may delete site/ outright or replace it
    # with a plain file — exactly the damage a rewind exists to undo.
    # rmtree() on a missing path or a file used to fail the restore
    # and leave no site at all; both must now rewind to healthy.
    deleted = agent.do_job("delete-site",
                           lambda: shutil.rmtree(agent.SITE))
    assert deleted["kept"] is False and deleted["restored"] is True, deleted
    assert deleted["healthy_after"] is True, deleted
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes

    def swap_site_for_file():
        shutil.rmtree(agent.SITE)
        agent.SITE.write_text("not a directory")

    swapped = agent.do_job("swap-site", swap_site_for_file)
    assert swapped["kept"] is False and swapped["restored"] is True, swapped
    assert swapped["healthy_after"] is True, swapped
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert agent.run_checks()[0] is True

    # Poisoned ledger fields: restored="yes" must not inflate the
    # rollback count, a missing restored must not invent a failure,
    # and a string seconds must never reach the dashboard face (it
    # was rendered unescaped — a script tag in the ledger landed in
    # the page). The last real measured duration still shows.
    import json as _json
    before = agent.stats()
    with agent.LEDGER.open("a") as fh:
        fh.write(_json.dumps({"ts": "x", "event": "job_rewound",
                              "restored": "yes", "seconds": 1}) + "\n")
        fh.write(_json.dumps({"ts": "x", "event": "job_rewound",
                              "seconds": 2}) + "\n")
        fh.write(_json.dumps({"ts": "x", "event": "job_rewound",
                              "restored": True,
                              "seconds": "<script>alert(1)</script>"}) + "\n")
    after = agent.stats()
    assert after["rollbacks"] == before["rollbacks"] + 1, after
    assert after["restore_failures"] == before["restore_failures"], after
    assert after["last_rewind_seconds"] == before["last_rewind_seconds"], after
    assert isinstance(after["last_rewind_seconds"], (int, float)), after

    # Torn write: invalid UTF-8 in the ledger (crash mid-append) must
    # not crash stats()/the dashboard on every read forever —
    # UnicodeDecodeError is not an OSError. The damaged line is
    # skipped; intact entries and counts survive.
    before = agent.stats()
    with agent.LEDGER.open("ab") as fh:
        fh.write(b"\xff\xfe torn write\n")
    after = agent.stats()
    assert after["checkpoints"] == before["checkpoints"], after
    assert after["rollbacks"] == before["rollbacks"], after
    assert after["healthy"] is True, after
    # A job that replaces index.html with a FIFO must fail the gate,
    # not hang it: opening a FIFO for read blocks until a writer
    # appears, so the old gate hung forever under JOB_LOCK and the
    # rewind never happened. Same for a FIFO planted elsewhere in
    # site/ before a checkpoint (copytree would block opening it) —
    # that fails closed with no checkpoint, so no risky job runs.
    import os as _os
    healthy_bytes = (agent.SITE / "index.html").read_bytes()

    def fifo_site():
        idx = agent.SITE / "index.html"
        idx.unlink()
        _os.mkfifo(idx)

    fifoed = agent.do_job("fifo-site", fifo_site)
    assert fifoed["kept"] is False and fifoed["restored"] is True, fifoed
    assert fifoed["healthy_after"] is True, fifoed
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    pipe = agent.SITE / "pipe"
    _os.mkfifo(pipe)
    try:
        assert agent.checkpoint("fifo in site") is None
        aborted = agent.do_job("safe-edit", agent.job_safe_edit)
        assert aborted["aborted"] is True, aborted
    finally:
        pipe.unlink()
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert agent.run_checks()[0] is True

    # A symlink in site/ must not be dereferenced into a snapshot:
    # copytree follows links, so a link to a file outside the site
    # (a key, a huge tree) was copied in as site content. Checkpoint
    # fails closed instead; same gate on restore, so a snapshot
    # holding a symlink cannot smuggle outside content back in.
    outside = agent.ROOT / "outside-secret.txt"
    outside.write_text("SECRET-OUTSIDE-SITE")
    leak = agent.SITE / "leak.txt"
    leak.symlink_to(outside)
    try:
        assert agent.checkpoint("symlink in site") is None
        aborted = agent.do_job("safe-edit", agent.job_safe_edit)
        assert aborted["aborted"] is True, aborted
    finally:
        leak.unlink()
    bad_link = agent.SNAPSHOTS / "local-bad-link" / "site"
    bad_link.mkdir(parents=True)
    (bad_link / "index.html").write_bytes(healthy_bytes)
    (bad_link / "leak.txt").symlink_to(outside)
    assert agent.restore("local-bad-link") is False
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert not (agent.SITE / "leak.txt").exists()
    assert agent.run_checks()[0] is True

    # A checkpoint id is not a path: ".." passed the old name check
    # (Path("..").name == ".."), so SNAPSHOTS/".."/"site" resolved to
    # the live site — restore copied the broken site onto itself,
    # logged "restored" and returned True with the damage untouched.
    # Only ids checkpoint() minted ("local-...") may restore.
    agent.SNAPSHOTS.mkdir(exist_ok=True)
    assert agent.restore("..") is False
    assert agent.restore(".") is False
    assert agent.restore("../site") is False
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert agent.run_checks()[0] is True

    # The gate must not follow symlinks: run_checks() used stat(), so
    # a job swapping index.html for a link to a healthy file outside
    # the site passed every check and was KEPT — after which
    # checkpoint() rejected the tree and every later job aborted.
    # A symlinked index is a failed check and the job rewinds.
    outside_healthy = agent.ROOT / "outside-healthy.html"
    outside_healthy.write_bytes(healthy_bytes)

    def symlink_site():
        idx = agent.SITE / "index.html"
        idx.unlink()
        idx.symlink_to(outside_healthy)

    linked = agent.do_job("symlink-site", symlink_site)
    assert linked["kept"] is False and linked["restored"] is True, linked
    assert linked["healthy_after"] is True, linked
    assert not (agent.SITE / "index.html").is_symlink()
    assert (agent.SITE / "index.html").read_bytes() == healthy_bytes
    assert agent.run_checks()[0] is True

    # Pending markers are saved atomically: a crash mid-write used to
    # truncate pending.json in place, leaving torn JSON that read back
    # as "no markers" — every earlier order's anti-re-run record gone
    # at once. A failed save must leave the previous map intact.
    agent.write_pending("break-site", "o/r", 7001)
    assert agent.read_pending("o/r", 7001)["job"] == "break-site"
    real_replace = agent.os.replace
    agent.os.replace = lambda *a, **k: (_ for _ in ()).throw(
        OSError("simulated crash before rename"))
    try:
        agent.write_pending("safe-edit", "o/r", 7002)
    finally:
        agent.os.replace = real_replace
    assert agent.read_pending("o/r", 7001)["job"] == "break-site"
    assert agent.read_pending("o/r", 7002) is None
    assert not (agent.PENDING.with_name(
        agent.PENDING.name + ".tmp")).exists()
    agent.clear_pending("o/r", 7001)
    assert agent.read_pending("o/r", 7001) is None

    # State files are never followed or hung on: a symlinked
    # pending.json.tmp used to truncate its target on save and then
    # be renamed into place as pending.json itself; a symlinked
    # ledger appended into its target; a FIFO ledger blocked log()
    # forever under JOB_LOCK. All three must fail soft, leave the
    # outside file untouched, and keep the agent working.
    outside_state = agent.ROOT / "outside-state.txt"
    outside_state.write_text("IMPORTANT")
    agent.PENDING.with_name(agent.PENDING.name + ".tmp").symlink_to(
        outside_state)
    agent.write_pending("break-site", "o/r", 7003)
    assert outside_state.read_text() == "IMPORTANT"
    assert not agent.PENDING.is_symlink()
    assert agent.read_pending("o/r", 7003)["job"] == "break-site"
    agent.clear_pending("o/r", 7003)
    real_ledger = agent.LEDGER.read_bytes()
    agent.LEDGER.unlink()
    agent.LEDGER.symlink_to(outside_state)
    agent.log("checkpoint", id="must-not-land-outside")
    assert outside_state.read_text() == "IMPORTANT"
    assert agent.read_ledger() == []
    agent.LEDGER.unlink()
    _os.mkfifo(agent.LEDGER)
    agent.log("checkpoint", id="must-not-hang")  # returns, no writer
    assert agent.read_ledger() == []
    assert agent.stats()["healthy"] is True
    agent.LEDGER.unlink()
    agent.LEDGER.write_bytes(real_ledger)
    assert agent.stats()["checkpoints"] > 0
    # A FIFO pending.json reads as no markers and the next save
    # replaces the pipe with a real file instead of hanging.
    _os.mkfifo(agent.PENDING)
    assert agent.read_pending("o/r", 7004) is None
    agent.write_pending("safe-edit", "o/r", 7004)
    assert not agent.PENDING.is_symlink()
    assert agent.read_pending("o/r", 7004)["job"] == "safe-edit"
    agent.clear_pending("o/r", 7004)

    # The snapshots directory itself is never followed: a symlinked
    # snapshots/ made checkpoint() write the safety net into the link
    # target, and a symlinked snapshot id dir let restore() copy an
    # outside tree in as a checkpoint it never took. Both fail closed
    # and the live site is untouched.
    import shutil as _shutil
    outside_snap = agent.ROOT / "outside-snap"
    outside_snap.mkdir()
    real_snapshots = agent.ROOT / "snapshots-real"
    agent.SNAPSHOTS.rename(real_snapshots)
    agent.SNAPSHOTS.symlink_to(outside_snap, target_is_directory=True)
    assert agent.checkpoint("snapshots symlink") is None
    assert list(outside_snap.iterdir()) == []
    agent.SNAPSHOTS.unlink()
    real_snapshots.rename(agent.SNAPSHOTS)
    evil = agent.ROOT / "evil-snap"
    (evil / "site").mkdir(parents=True)
    (evil / "site" / "index.html").write_text(
        "<html><body>POISONED " + "y" * 300 + "</body></html>")
    (agent.SNAPSHOTS / "local-evil").symlink_to(
        evil, target_is_directory=True)
    assert agent.restore("local-evil") is False
    assert "POISONED" not in (agent.SITE / "index.html").read_text()
    assert agent.run_checks()[0] is True
    _shutil.rmtree(evil)

    # A hardlink is an alias with a regular file's face: lstat and
    # O_NOFOLLOW both pass it, so a hardlinked index.html passed the
    # gate, checkpointed fine, and then break-site's write truncated
    # the outside file sharing the inode — a restore cannot bring
    # that back. Same alias on the ledger/pending tmp would append
    # into / truncate an outside file. All must fail closed/soft and
    # leave the outside file byte-identical.
    victim = agent.ROOT / "victim.txt"
    victim.write_bytes((agent.SITE / "index.html").read_bytes())
    (agent.SITE / "index.html").unlink()
    _os.link(victim, agent.SITE / "index.html")
    assert agent.run_checks()[0] is False
    assert agent.checkpoint("hardlinked site") is None
    aborted_hl = agent.do_job("break-site", agent.job_break_site)
    assert aborted_hl["aborted"] is True, aborted_hl
    assert agent.REQUIRED_MARKER in victim.read_text()
    (agent.SITE / "index.html").unlink()
    (agent.SITE / "index.html").write_bytes(victim.read_bytes())
    assert agent.run_checks()[0] is True
    real_ledger = agent.LEDGER.read_bytes()
    agent.LEDGER.unlink()
    _os.link(victim, agent.LEDGER)
    agent.log("checkpoint", id="must-not-append-outside")
    assert agent.read_ledger() == []
    assert agent.REQUIRED_MARKER in victim.read_text()
    agent.LEDGER.unlink()
    agent.LEDGER.write_bytes(real_ledger)
    tmp = agent.PENDING.with_name(agent.PENDING.name + ".tmp")
    _os.link(victim, tmp)
    agent.write_pending("break-site", "o/r", 7005)
    assert agent.REQUIRED_MARKER in victim.read_text()
    assert agent.read_pending("o/r", 7005)["job"] == "break-site"
    agent.clear_pending("o/r", 7005)
    # Dashboard face: honest mode badge (local snapshots are never
    # dressed up as whole-disk Sprite checkpoints), human ledger
    # detail, and untrusted ledger values escaped, never raw HTML.
    page = server.render_dashboard({
        "checkpoints": 1, "jobs_kept": 1, "rollbacks": 1,
        "last_rewind_seconds": 0.5, "healthy": True, "on_sprite": False,
        "entries": [{"ts": "2026-12-28T00:00:00+00:00",
                     "event": "job_rewound", "name": "<script>x</script>",
                     "checkpoint": "local-1", "restored": True,
                     "failures": ["<b>broken</b>"], "secret_field": "nope"}]})
    assert "Local dev" in page and "local-dev" in page
    assert "Running on a Sprite" not in page
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page
    assert "<b>broken</b>" not in page and "nope" not in page
    assert "checkpoint=local-1" in page and "Deterministic gate" in page
    # A local demo job has no GitHub issue attached: the ledger face
    # says why in words, never repo=None/issue=None.
    local_page = server.render_dashboard({
        "checkpoints": 1, "jobs_kept": 0, "rollbacks": 1,
        "last_rewind_seconds": 0.0, "healthy": True, "on_sprite": False,
        "entries": [{"ts": "2026-12-28T00:00:00+00:00",
                     "event": "github_comment_skipped", "repo": None,
                     "issue": None, "reason": "no gateway/repo/issue"}]})
    assert "repo=None" not in local_page and "issue=None" not in local_page
    assert "reason=no gateway/repo/issue" in local_page
    sprite_page = server.render_dashboard({
        "checkpoints": 0, "jobs_kept": 0, "rollbacks": 0,
        "last_rewind_seconds": None, "healthy": True, "on_sprite": True,
        "entries": []})
    assert "Running on a Sprite" in sprite_page
    # Public demo buttons need a brake: first job runs, a spam loop
    # inside the window is refused, refused attempts do not extend
    # the window, and after it the demo opens again.
    _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"] = "30"
    server._last_demo_job = None
    assert server.demo_cooldown_retry(now=1000.0) is None
    assert 0 < server.demo_cooldown_retry(now=1001.0) <= 30
    assert server.demo_cooldown_retry(now=1029.0) is not None
    assert server.demo_cooldown_retry(now=1030.0) is None
    _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"] = "0"
    assert server.demo_cooldown_retry(now=1030.0) is None
    # nan/inf parse as floats but are not windows: nan disabled the
    # brake entirely, inf locked the demo forever. Both fall back
    # to the default 30s window.
    for bad in ("nan", "inf", "-inf"):
        _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"] = bad
        server._last_demo_job = None
        assert server.demo_cooldown_retry(now=2000.0) is None
        retry = server.demo_cooldown_retry(now=2001.0)
        assert retry is not None and 0 < retry <= 30, (bad, retry)
    del _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"]
    server._last_demo_job = None
    # Shared demo links arrive with tracking parameters attached:
    # routing on the raw request target 404'd `/?utm_source=x`,
    # `/site?ref=judge` and `/stats.json?x=1` — the exact links
    # judges click. The query comes off; the path still matches
    # exactly, so an unknown route stays a 404 with or without one.
    for raw, want in (("/", 200), ("/?utm_source=x", 200),
                      ("/site?ref=judge", 200),
                      ("/stats.json?x=1", 200),
                      ("/nope?x=1", 404), ("/job/break-site", 404)):
        handler = server.Handler.__new__(server.Handler)
        handler.path = raw
        sent = []
        handler._send = lambda body, ctype="text/html", code=200, \
            head_only=False: sent.append((code, head_only))
        handler.do_GET()
        assert sent == [(want, False)], (raw, sent)
    assert server.route_path("/job/break-site?ref=x") == "/job/break-site"
    # Health checks / link previews probe with HEAD: it used to get
    # 501 and read a live demo as dead. HEAD mirrors GET routing and
    # headers with no body, and never runs a job.
    for raw, want in (("/", 200), ("/site", 200), ("/stats.json", 200),
                      ("/nope", 404), ("/job/break-site", 404)):
        handler = server.Handler.__new__(server.Handler)
        handler.path = raw
        sent = []
        handler._send = lambda body, ctype="text/html", code=200, \
            head_only=False: sent.append((code, head_only))
        handler.do_HEAD()
        assert sent == [(want, True)], (raw, sent)
    # Threaded dashboard: a job POST must not block GET/HEAD, and
    # concurrent demo clicks must not both slip past the cooldown
    # brake — exactly one of N simultaneous attempts is allowed.
    import threading as _threading
    from http.server import ThreadingHTTPServer as _THS
    assert issubclass(_THS, object) and server.ThreadingHTTPServer is _THS
    _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"] = "30"
    server._last_demo_job = None
    _results = []
    _threads = [_threading.Thread(
        target=lambda: _results.append(
            server.demo_cooldown_retry(now=2000.0)))
        for _ in range(16)]
    for _t in _threads: _t.start()
    for _t in _threads: _t.join()
    assert _results.count(None) == 1, _results
    del _os.environ["REWIND_DEMO_COOLDOWN_SECONDS"]
    server._last_demo_job = None
    # A typo'd PORT / poll interval must not kill or spin the agent:
    # invalid PORT crashed before serving, and a 0/negative poll
    # interval busy-looped against the GitHub connector with no
    # wait at all. Both fall back to sane defaults; valid values
    # pass through untouched.
    for raw, want in (("8080", 8080), ("3000", 3000), ("abc", 8080),
                      ("0", 8080), ("-1", 8080), ("65536", 8080),
                      ("80.5", 8080)):
        _os.environ["PORT"] = raw
        assert server.env_port() == want, (raw, server.env_port())
    del _os.environ["PORT"]
    assert server.env_port() == 8080
    for raw, want in (("60", 60), ("5", 5), ("abc", 60),
                      ("0", 60), ("-30", 60)):
        _os.environ["REWIND_POLL_SECONDS"] = raw
        assert server.env_poll_seconds() == want, \
            (raw, server.env_poll_seconds())
    del _os.environ["REWIND_POLL_SECONDS"]
    assert server.env_poll_seconds() == 60
    # poll_loop itself also refuses a non-positive interval from
    # any caller: with a stop event set after the first pass, a
    # sanitized 60s wait is interrupted by the stop, not spun.
    _stop = _threading.Event()
    _calls = []
    _threading.Timer(0.2, _stop.set).start()
    server.poll_loop("owner/repo", 0, stop=_stop,
                     poll=lambda repo: _calls.append(repo))
    # Sanitized to a real wait: one pass, then the stop interrupts.
    # Unsanitized, 0.2s of busy-spin is thousands of GitHub calls.
    assert _calls == ["owner/repo"], len(_calls)
    # A gateway response must be read with a bound: an unbounded
    # resp.read() lets a broken/hostile gateway stream until the
    # Sprite OOMs, killing agent + dashboard on one poll. An
    # oversized page is unreadable (None = unverified, no job on a
    # guess); a normal page still parses.
    _real_gw = agent.github_gateway
    _real_urlopen = agent.urllib.request.urlopen
    _read_sizes = []

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            _read_sizes.append(n)
            return self._payload if n < 0 else self._payload[:n]

    try:
        agent.github_gateway = lambda: "https://gw.example"
        _huge = b'["' + b"x" * (agent.MAX_GITHUB_BYTES + 10) + b'"]'
        agent.urllib.request.urlopen = (
            lambda req, timeout=None: _FakeResp(_huge))
        assert agent.github_get_json("/repos/o/r/issues") is None
        assert _read_sizes == [agent.MAX_GITHUB_BYTES + 1], _read_sizes
        agent.urllib.request.urlopen = (
            lambda req, timeout=None: _FakeResp(b'[{"number": 1}]'))
        assert agent.github_get_json("/repos/o/r/issues") == \
            [{"number": 1}]
    finally:
        agent.github_gateway = _real_gw
        agent.urllib.request.urlopen = _real_urlopen
    # A half-open connection must not pin a dashboard thread
    # forever: with no socket timeout, clients that send half a
    # request and stop held their threads indefinitely (slow-loris
    # on a public demo URL). The handler timeout closes them;
    # a normal request still answers.
    import socket as _socket
    from http.server import ThreadingHTTPServer as _THS2
    assert server.Handler.timeout == 30
    _real_timeout = server.Handler.timeout
    server.Handler.timeout = 0.3
    _srv = _THS2(("127.0.0.1", 0), server.Handler)
    _port = _srv.server_address[1]
    _threading.Thread(target=_srv.serve_forever, daemon=True).start()
    try:
        _slow = _socket.create_connection(("127.0.0.1", _port),
                                          timeout=5)
        _slow.sendall(b"GET / HTTP/1.1\r\nHost: x")
        _slow.settimeout(5)
        # Server gives up on the silent socket and closes it.
        assert _slow.recv(100) == b""
        _slow.close()
        _ok = _socket.create_connection(("127.0.0.1", _port),
                                        timeout=5)
        _ok.sendall(b"GET /stats.json HTTP/1.0\r\n\r\n")
        _resp = b""
        while True:
            _chunk = _ok.recv(65536)
            if not _chunk:
                break
            _resp += _chunk
        _ok.close()
        assert b"200" in _resp.split(b"\r\n", 1)[0], _resp[:80]
    finally:
        _srv.shutdown()
        server.Handler.timeout = _real_timeout
    # One giant ledger line must not become a giant dashboard: a
    # planted/torn entry with a multi-MB error field was parsed,
    # kept in entries[-30:], and re-rendered into the dashboard
    # and /stats.json on every request (10 MB page, forever).
    # Oversized lines are skipped like torn ones; the normal
    # entries around them still count.
    import json as _json
    _real_ledger_bytes = agent.LEDGER.read_bytes()
    _before = agent.stats()
    _giant = _json.dumps({
        "ts": "2026-12-28T00:00:00+00:00", "event": "job_failed_checks",
        "error": "x" * 2_000_000})
    with agent.LEDGER.open("a") as _fh:
        _fh.write(_giant + "\n")
    try:
        _after = agent.stats()
        assert _after["checkpoints"] == _before["checkpoints"]
        assert _after["rollbacks"] == _before["rollbacks"]
        assert all(len(_json.dumps(e)) <= agent.MAX_LEDGER_LINE_CHARS
                   for e in _after["entries"])
        assert len(server.render_dashboard(_after)) < 200_000
        assert len(_json.dumps(_after)) < 200_000
    finally:
        agent.LEDGER.write_bytes(_real_ledger_bytes)
    # A huge ledger must not become a huge dashboard either: the
    # ledger only grows, and stats() used to read the whole file and
    # every entry into memory on every public request. Streaming
    # keeps counts exact over the whole file while only the last 30
    # entries are held — and an oversized line is drained to its
    # newline so the entry after it still counts.
    _before = agent.stats()
    with agent.LEDGER.open("a") as _fh:
        for _i in range(20000):
            _fh.write(_json.dumps({
                "ts": "2026-12-29T00:00:00+00:00",
                "event": "checkpoint", "id": f"v{_i}"}) + "\n")
        _fh.write("x" * 2_000_000 + "\n")
        _fh.write(_json.dumps({
            "ts": "2026-12-29T00:00:01+00:00",
            "event": "job_kept"}) + "\n")
    try:
        _after = agent.stats()
        assert _after["checkpoints"] == _before["checkpoints"] + 20000
        assert _after["jobs_kept"] == _before["jobs_kept"] + 1
        assert len(_after["entries"]) == 30
        assert _after["entries"][-1]["event"] == "job_kept"
        assert len(server.render_dashboard(_after)) < 200_000
        assert len(_json.dumps(_after)) < 200_000
    finally:
        agent.LEDGER.write_bytes(_real_ledger_bytes)
    print("PASS", {k: s[k] for k in ("checkpoints", "jobs_kept", "rollbacks",
                                     "last_rewind_seconds", "healthy")})


if __name__ == "__main__":
    main()
