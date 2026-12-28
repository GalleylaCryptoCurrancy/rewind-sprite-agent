#!/usr/bin/env python3
"""Rewind — a personal agent that takes risky jobs on its own Sprite,
checkpoints itself first, and rewinds when deterministic checks fail.

Built for Fly.io Hack-mas 2026 (Dec 26 2026 - Jan 1 2027).
Runs on a Sprite; uses the GitHub Sprites connector (the token never
enters the Sprite — calls go through the connector gateway).

Design rules (learned from last year's winners):
- Judgment is deterministic code, never an LLM. A job either passes its
  checks or the agent rewinds. No vibes.
- The ledger is the proof: every checkpoint, job, check and rollback is
  recorded with timestamps and shown on the dashboard.
- A real Sprite restore restarts the environment and reverts the disk,
  including this ledger. So the durable rollback record is posted to the
  GitHub issue *before* restoring, and reconciled on boot.
"""
import json
import os
from collections import deque
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
LEDGER = ROOT / "ledger.jsonl"
PENDING = ROOT / "pending.json"
SNAPSHOTS = ROOT / "snapshots"
REQUIRED_MARKER = "REWIND-OK"
MAX_INDEX_BYTES = 1_000_000
# One GitHub list page (100 comments of max-size bodies) fits well
# under this; anything bigger is not a page we can trust ourselves
# to hold. See github_get_json.
MAX_GITHUB_BYTES = 16 * 1024 * 1024
BANNED = ("TODO-BROKEN", "lorem ipsum dolor sit amet, consectetur")
# A legit ledger line is a few hundred bytes (longest: a failures
# list). Anything past this is torn/planted, not proof — see
# read_ledger.
MAX_LEDGER_LINE_CHARS = 65536


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_regular_text(path, max_bytes=None):
    """Read a state file only if it is a real regular file. Opening a
    FIFO blocks until a writer appears and a symlink silently reads
    (or, on the write side, corrupts) whatever it points at — the
    ledger and pending markers are state the agent must never hang
    on or follow out of its own directory. O_NOFOLLOW refuses links,
    O_NONBLOCK refuses to wait on a FIFO, fstat confirms regular.
    Returns None when missing/unreadable/not regular."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            # A hardlink is an alias with a regular file's face: type
            # checks and O_NOFOLLOW both pass it, yet reading/writing
            # it touches an inode that also lives outside the agent.
            return None
        if max_bytes is not None and st.st_size > max_bytes:
            # A state file far past any size its writer produces is
            # planted/torn, not state: reading it whole on every
            # poll would let one file OOM the agent.
            return None
        with os.fdopen(fd, errors="replace") as fh:
            fd = None
            return fh.read()
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def log(event, **fields):
    entry = {"ts": now(), "event": event, **fields}
    try:
        # Same gate as _read_regular_text, write side: appending to a
        # symlinked ledger corrupts the target, and opening a FIFO
        # ledger blocks forever under JOB_LOCK — the job, the rewind
        # and the dashboard all hang on one planted pipe.
        fd = os.open(LEDGER, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError("ledger is not a regular file")
            with os.fdopen(fd, "a") as fh:
                fd = None
                fh.write(json.dumps(entry) + "\n")
        finally:
            if fd is not None:
                os.close(fd)
    except OSError:
        # Unwritable ledger (directory in its place, disk full): losing
        # a local line must not kill the job, the poll loop, or the
        # dashboard — log() is called on every path, including the
        # error paths. The durable verdict record is the GitHub comment;
        # stats() honestly shows only what could be read back.
        pass
    return entry


def _iter_ledger_entries():
    """Stream ledger entries one bounded line at a time.

    The ledger only ever grows (every job/poll appends), and the
    public dashboard reads it on every request — reading the whole
    file into memory (and every entry into a list) meant a long
    Hack-mas, or one planted multi-hundred-MB ledger, OOMs the demo
    on every hit. Streaming with a per-line cap keeps memory flat
    however large the file gets; an oversized line is drained in
    chunks to its newline so the entries after it still count.
    errors="replace": a torn write can leave invalid UTF-8, and
    UnicodeDecodeError is not an OSError — one bad byte must not
    crash the dashboard forever; the damaged line just fails JSON
    parsing and is skipped. Missing/unreadable/symlinked/FIFO/
    hardlinked ledger yields nothing: serve what can be proven."""
    try:
        fd = os.open(LEDGER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return
        with os.fdopen(fd, errors="replace") as fh:
            fd = None
            while True:
                line = fh.readline(MAX_LEDGER_LINE_CHARS + 2)
                if not line:
                    break
                if len(line) > MAX_LEDGER_LINE_CHARS and not line.endswith("\n"):
                    # Oversized line: drain to its newline in bounded
                    # chunks instead of holding it whole, then resync
                    # on the next entry.
                    while True:
                        chunk = fh.readline(65536)
                        if not chunk or chunk.endswith("\n"):
                            break
                    continue
                line = line.strip()
                if not line or len(line) > MAX_LEDGER_LINE_CHARS:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Valid JSON is not necessarily a ledger entry: a torn
                # write or hand-edited line (`42`, `{"no_event": true}`)
                # must not crash stats()/the dashboard. Only dicts with
                # a string event AND a string timestamp are entries.
                if isinstance(entry, dict) \
                        and isinstance(entry.get("event"), str) \
                        and isinstance(entry.get("ts"), str):
                    yield entry
    except OSError:
        return
    finally:
        if fd is not None:
            os.close(fd)


def read_ledger():
    return list(_iter_ledger_entries())


# ---------------------------------------------------------------- checkpoints
def _reject_unsafe_tree(root):
    """Only regular files and real directories may enter or leave a
    snapshot. lstat, never stat: a symlink's target type is not the
    entry's type, and copytree dereferences links — a symlink planted
    in site/ pointing outside (a key file, a huge tree, a loop) would
    be copied into the snapshot as if it belonged to the site, and a
    symlinked snapshot would smuggle outside content back in on
    restore. A FIFO/socket/device would block copytree forever.
    Raises OSError on anything unsafe; callers fail closed."""
    if not stat.S_ISDIR(os.lstat(root).st_mode):
        raise OSError(f"not a real directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            st = os.lstat(os.path.join(dirpath, name))
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise OSError(f"non-regular file in tree: {name}")
            if stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
                # Hardlinked file: lstat sees a plain regular file, but
                # the inode is shared with a path outside the tree.
                # copytree would snapshot its content fine — then the
                # job's write to the live file truncates the outside
                # original too, and no restore can bring that back.
                raise OSError(f"hardlinked file in tree: {name}")


def _snapshots_dir(create=False):
    """The snapshots directory itself must be a real directory. The
    tree gate checks what is *inside* a snapshot, but a symlinked
    snapshots/ (or a symlinked snapshot id dir) redirects the whole
    safety net outside the agent: checkpoint() wrote the snapshot
    into the link target, and restore() happily copied an outside
    tree in as if it were a checkpoint it had taken. lstat, never
    stat; anything else raises and callers fail closed."""
    try:
        mode = os.lstat(SNAPSHOTS).st_mode
    except FileNotFoundError:
        if not create:
            raise
        SNAPSHOTS.mkdir()
        mode = os.lstat(SNAPSHOTS).st_mode
    if not stat.S_ISDIR(mode):
        raise OSError(f"snapshots is not a real directory: {SNAPSHOTS}")
    return SNAPSHOTS


def on_sprite():
    return shutil.which("sprite-env") is not None


def parse_checkpoint_id(stdout):
    """Checkpoint ids are sequential v0, v1, v2, ... (Fly docs). The
    create command's exact chatter is not ours to guess: taking the
    last whitespace token turned "Created v12 in 300ms" into the id
    "300ms" and "Checkpoint created successfully." into
    "successfully." — a safety net that exists only in the ledger,
    with the risky job run anyway and the restore doomed. Only a
    real v<N> token counts (the highest: ids are sequential, so the
    one just created is the newest mentioned); no such token means
    no verified checkpoint, and the job must not run. A dotted
    version is not an id: this CLI family speaks v1.2.3 (the
    --history filter), and a banner like "sprite-env v10.2.1" ahead
    of "Created checkpoint v3" used to parse as checkpoint v10 —
    a safety net that was never taken, outranking the real v3.
    So v<N> must stand alone: not glued to a word, hyphen or dot
    before it, and not followed by ".<digit>" (a sentence-ending
    period after the id is still fine)."""
    versions = [int(n) for n in re.findall(
        r"(?<![A-Za-z0-9_.-])v(\d+)(?![A-Za-z0-9_-])(?!\.\d)",
        stdout or "")]
    return f"v{max(versions)}" if versions else None


def checkpoint(comment):
    """Snapshot before a risky job. Real Sprite checkpoint when available,
    local directory snapshot for development off-Sprite (labelled as such).

    Returns the checkpoint id, or None when no safety net was actually
    taken. Fail closed: a risky job must never run on a checkpoint that
    only exists in the ledger."""
    if on_sprite():
        try:
            proc = subprocess.run(
                ["sprite-env", "checkpoints", "create"],
                capture_output=True, text=True, timeout=60,
            )
        except Exception as exc:
            log("checkpoint_failed", mode="sprite", comment=comment,
                error=str(exc))
            return None
        cid = parse_checkpoint_id(proc.stdout)
        if proc.returncode != 0 or not cid:
            log("checkpoint_failed", mode="sprite", comment=comment,
                rc=proc.returncode,
                stdout=(proc.stdout or "").strip()[-300:],
                stderr=(proc.stderr or "").strip()[-300:])
            return None
        log("checkpoint", id=cid, mode="sprite", comment=comment,
            rc=proc.returncode)
        return cid
    try:
        _reject_unsafe_tree(SITE)
        _snapshots_dir(create=True)
        cid = "local-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        dest = SNAPSHOTS / cid
        if dest.exists() or dest.is_symlink():
            cid += f"-{int(time.time() * 1000) % 100000}"
            dest = SNAPSHOTS / cid
        # Create the id dir ourselves, exclusively: copytree into a
        # pre-planted dest would write through whatever is there.
        dest.mkdir()
        shutil.copytree(SITE, dest / "site")
    except Exception as exc:
        log("checkpoint_failed", mode="local-dev", comment=comment,
            error=str(exc))
        return None
    log("checkpoint", id=cid, mode="local-dev", comment=comment)
    return cid


def restore(cid):
    """Rewind. On a Sprite this is async and restarts the environment;
    the caller must post external proof (GitHub) before calling this.
    Never raises: a failed restore is a result the caller must report,
    not an exception that kills the agent with a broken site."""
    if on_sprite() and not cid.startswith("local-"):
        if not re.fullmatch(r"v\d+|auto-[A-Za-z0-9_-]+", cid or ""):
            # Never hand sprite-env an id checkpoint() did not verify:
            # a garbage id fails there anyway, but only after the
            # ledger claimed a rewind was requested to it.
            log("restore_failed", id=cid, mode="sprite",
                reason="bad checkpoint id")
            return False
        log("restore_requested", id=cid, mode="sprite")
        try:
            proc = subprocess.run(
                ["sprite-env", "checkpoints", "restore", cid],
                capture_output=True, text=True, timeout=60,
            )
        except Exception as exc:
            log("restore_failed", id=cid, mode="sprite", error=str(exc))
            return False
        if proc.returncode != 0:
            log("restore_failed", id=cid, mode="sprite",
                rc=proc.returncode,
                stderr=(proc.stderr or "").strip()[-300:])
            return False
        return True
    # Validate before destroying anything: a snapshot whose site/ is a
    # plain file or has no index.html is not a safety net, and deleting
    # the live site first would turn a failed rewind into a destroyed
    # healthy site. Stage the copy beside the snapshots and swap only
    # once the replacement is complete on disk.
    if not cid or Path(cid).name != cid or not cid.startswith("local-"):
        # Path("..").name is ".." — a name check alone lets ".." through,
        # and SNAPSHOTS/".."/"site" is the live site itself: restore
        # would copy the broken site onto itself, log "restored", and
        # return True with the damage untouched. A local restore only
        # ever accepts ids checkpoint() minted ("local-...").
        log("restore_failed", id=cid, reason="bad checkpoint id")
        return False
    try:
        _snapshots_dir()
        # The id dir too: SNAPSHOTS/local-x as a symlink to an outside
        # tree passed the tree gate (its site/ is a real dir — over
        # there) and restore copied poisoned content in, logging
        # "restored". Only a real dir checkpoint() minted counts.
        if not stat.S_ISDIR(os.lstat(SNAPSHOTS / cid).st_mode):
            raise OSError("snapshot id is not a real directory")
    except OSError as exc:
        log("restore_failed", id=cid, reason=str(exc))
        return False
    src = SNAPSHOTS / cid / "site"
    if not src.is_dir() or not (src / "index.html").is_file():
        log("restore_failed", id=cid, reason="snapshot missing/incomplete")
        return False
    try:
        # Same gate as checkpoint, other direction: a snapshot holding
        # a symlink/FIFO must not smuggle outside content (or a hang)
        # into the live site. Validate before anything is moved.
        _reject_unsafe_tree(src)
    except OSError as exc:
        log("restore_failed", id=cid, reason=str(exc))
        return False
    staging = SNAPSHOTS / f".restore-{cid}-{int(time.time() * 1000)}"
    trash = SNAPSHOTS / f".replaced-{cid}-{int(time.time() * 1000)}"
    try:
        shutil.copytree(src, staging)
        # The job being rewound may have deleted site/ outright or
        # replaced it with a plain file — exactly the damage a rewind
        # exists to undo. rmtree() on a missing path or a file raises,
        # which used to fail the restore and leave no site at all.
        # Move whatever is there aside (never delete it first), swap
        # the staged copy in, and only then drop the replaced tree;
        # if the swap fails, the old tree goes back where it was.
        if SITE.is_symlink() or SITE.exists():
            SITE.rename(trash)
        try:
            staging.rename(SITE)
        except Exception:
            if trash.exists() or trash.is_symlink():
                trash.rename(SITE)
            raise
        if trash.is_dir() and not trash.is_symlink():
            shutil.rmtree(trash, ignore_errors=True)
        elif trash.exists() or trash.is_symlink():
            trash.unlink(missing_ok=True)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        log("restore_failed", id=cid, mode="local-dev", error=str(exc))
        return False
    log("restored", id=cid, mode="local-dev")
    return True


# --------------------------------------------------------------------- checks
def run_checks():
    """Deterministic gate. Returns (ok, list_of_failures)."""
    failures = []
    index = SITE / "index.html"
    try:
        # lstat, never stat: stat() follows symlinks, so an index.html
        # (or site/ itself) swapped for a link to a healthy file
        # outside the site passed every check and the job was kept —
        # after which checkpoint() rightly rejected the tree forever
        # and no later job could ever run or rewind. The gate and the
        # checkpoint must agree on what a site is: real dir, real file.
        if not stat.S_ISDIR(os.lstat(SITE).st_mode):
            return False, ["site is not a real directory"]
        st = os.lstat(index)
    except OSError:
        return False, ["site/index.html missing"]
    if stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
        # Hardlinked index: passes every type check, yet writing it
        # (the demo jobs do) truncates the outside file sharing the
        # inode. The gate and checkpoint agree: not our file alone,
        # not a healthy site.
        return False, ["site/index.html is hardlinked outside the site"]
    if not stat.S_ISREG(st.st_mode):
        # A FIFO/device in place of index.html: opening it for read
        # blocks until a writer appears — the gate would hang forever
        # under JOB_LOCK and the rewind would never happen. Not a
        # regular file is a failed check, decided without opening it.
        return False, ["site/index.html is not a regular file"]
    if st.st_size > MAX_INDEX_BYTES:
        return False, [f"site/index.html implausibly large ({st.st_size} bytes)"]
    try:
        html = index.read_text(errors="replace")
    except OSError as exc:
        # Unreadable index (a directory in its place, permissions) is a
        # failed check, not an exception: the gate must fail closed and
        # trigger the rewind, never crash the agent/dashboard.
        return False, [f"site/index.html unreadable: {exc}"]
    if REQUIRED_MARKER not in html:
        failures.append(f"required marker {REQUIRED_MARKER} gone")
    if "<html" not in html.lower() or "</html>" not in html.lower():
        failures.append("html structure broken")
    for bad in BANNED:
        if bad in html:
            failures.append(f"banned content present: {bad!r}")
    if len(html) < 200:
        failures.append(f"page suspiciously small ({len(html)} bytes)")
    return (not failures), failures


# ------------------------------------------------------------- GitHub connector
def github_gateway():
    """Discover the GitHub connector gateway from inside the Sprite.
    Returns base URL or None. The credential stays in Fly's gateway."""
    env = os.environ.get("REWIND_GITHUB_GATEWAY")
    if env:
        return env.rstrip("/")
    if not on_sprite():
        return None
    try:
        proc = subprocess.run(
            ["sprite-env", "connectors", "find", "github"],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(proc.stdout)
        if data.get("match") == "connected":
            return data["connector"]["gateway_base_url"].rstrip("/")
    except Exception as exc:  # discovery is best-effort; jobs still run
        log("connector_discovery_failed", error=str(exc))
    return None


def github_comment(repo, issue, body):
    base = github_gateway()
    if not base or not repo or not issue:
        log("github_comment_skipped", repo=repo, issue=issue,
            reason="no gateway/repo/issue")
        return False
    req = urllib.request.Request(
        f"{base}/repos/{repo}/issues/{issue}/comments",
        data=json.dumps({"body": body}).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/vnd.github+json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ok = 200 <= resp.status < 300
    except Exception as exc:
        log("github_comment_failed", repo=repo, issue=issue, error=str(exc))
        return False
    log("github_comment", repo=repo, issue=issue, ok=ok)
    return ok


def _pending_map():
    """All pending markers, keyed `repo#issue`. One slot was not
    enough: a second order overwrote the first order's marker, and if
    the first verdict never landed, that job could re-run forever.
    The legacy single-marker format is still read."""
    # Markers are ~100 bytes per issue; 1 MB is ~10k issues. Past
    # that it is not a marker map anyone wrote.
    text = _read_regular_text(PENDING, max_bytes=1_000_000)
    if text is None:
        return {}
    try:
        data = json.loads(text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    if "job" in data and "repo" in data and "issue" in data:
        return {f"{data['repo']}#{data['issue']}": data}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def _save_pending_map(markers):
    if not markers:
        PENDING.unlink(missing_ok=True)
        return
    # Atomic replace, never truncate-in-place: write_text() empties the
    # file first, so a crash mid-write left torn JSON, _pending_map()
    # read it as "no markers", and every earlier order's anti-re-run
    # record vanished at once. Write beside the target, fsync, then
    # rename over it — a crash leaves either the old map or the new
    # one, never half of either.
    tmp = PENDING.with_name(PENDING.name + ".tmp")
    try:
        # A planted symlink/FIFO at the tmp name must not be followed:
        # open("w") through a link truncates its target, and the
        # rename then installs the link itself as pending.json, so
        # every later marker read/write lands outside the agent.
        # Drop anything non-regular, then create without following.
        try:
            tmp_st = os.lstat(tmp)
            if not stat.S_ISREG(tmp_st.st_mode) or tmp_st.st_nlink != 1:
                # Hardlinked tmp: O_TRUNC would empty the outside
                # file sharing the inode before the rename.
                tmp.unlink()
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError("pending tmp is not a regular file")
            with os.fdopen(fd, "w") as fh:
                fd = None
                fh.write(json.dumps(markers))
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd is not None:
                os.close(fd)
        os.replace(tmp, PENDING)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_pending(name, repo, issue):
    """Intent record written BEFORE the checkpoint, so the checkpoint
    itself carries it. If the verdict comment cannot be posted and a
    Sprite restore then reverts the ledger, this marker is what comes
    back with the disk: proof the job was already attempted, so the
    next poll reports it instead of re-running it forever. Markers are
    per issue: ordering a second job never erases the first marker."""
    if not repo or not issue:
        return
    try:
        markers = _pending_map()
        markers[f"{repo}#{issue}"] = {
            "job": name, "repo": repo, "issue": issue, "ts": now()}
        _save_pending_map(markers)
    except Exception as exc:
        log("pending_write_failed", repo=repo, issue=issue, error=str(exc))


def read_pending(repo, issue):
    if not repo or not issue:
        return None
    return _pending_map().get(f"{repo}#{issue}")


def clear_pending(repo, issue):
    if not repo or not issue:
        return
    markers = _pending_map()
    if markers.pop(f"{repo}#{issue}", None) is None:
        return
    try:
        _save_pending_map(markers)
    except Exception:
        pass


# ----------------------------------------------------------------------- jobs
# One risky job at a time, ever: the dashboard buttons and the autonomous
# issue poll run in different threads, and two jobs racing would checkpoint
# each other's half-broken site and restore over each other.
JOB_LOCK = threading.Lock()


def do_job(name, mutate, repo=None, issue=None):
    with JOB_LOCK:
        return _do_job(name, mutate, repo=repo, issue=issue)


def _do_job(name, mutate, repo=None, issue=None):
    """The whole agent in one function: checkpoint -> risky work ->
    deterministic checks -> keep it, or rewind and prove it."""
    started = time.time()
    write_pending(name, repo, issue)
    cid = checkpoint(f"before job: {name}")
    if cid is None:
        # No safety net, no risky job. The site is untouched; say so on
        # the issue that ordered it instead of silently doing nothing.
        log("job_aborted_no_checkpoint", name=name)
        github_comment(repo, issue,
                       f"⛔ Rewind job `{name}` was NOT run: the pre-job "
                       f"checkpoint failed, so there was no safety net to "
                       f"rewind to. Nothing was changed.")
        # Nothing ran and no restore is coming: if that verdict did not
        # land, the order may safely be retried on the next poll.
        clear_pending(repo, issue)
        ok_after, failures_after = run_checks()
        return {"job": name, "kept": False, "aborted": True,
                "checkpoint": None, "restored": False,
                "healthy_after": ok_after, "failures_after": failures_after,
                "seconds": round(time.time() - started, 2)}
    log("job_started", name=name, checkpoint=cid)
    try:
        mutate()
    except Exception as exc:
        # A job that crashes mid-mutation is the most dangerous kind: the
        # site may be half-written. A crash is a failed check, never an
        # escape hatch past the rewind.
        log("job_crashed", name=name, checkpoint=cid, error=str(exc))
        ok, failures = False, [f"job crashed mid-mutation: {exc}"]
    else:
        ok, failures = run_checks()
    elapsed = round(time.time() - started, 2)
    if ok:
        log("job_kept", name=name, checkpoint=cid, seconds=elapsed)
        if github_comment(repo, issue,
                          f"✅ Rewind job `{name}` passed its checks and was kept. "
                          f"Checkpoint `{cid}` remains as the safety net."):
            clear_pending(repo, issue)
        return {"job": name, "kept": True, "checkpoint": cid, "seconds": elapsed}
    log("job_failed_checks", name=name, checkpoint=cid, failures=failures)
    # External proof BEFORE restore: a Sprite restore reverts this disk.
    # If the proof cannot be posted, the pre-checkpoint pending marker
    # is the surviving record — the next poll must report the attempt,
    # never re-run the job because the disk forgot it.
    proof_ok = github_comment(
        repo, issue,
        f"⏪ Rewind job `{name}` failed deterministic checks "
        f"({'; '.join(failures)}). Rewinding to checkpoint `{cid}` now.")
    if repo and issue and not proof_ok:
        log("proof_comment_failed", name=name, checkpoint=cid,
            repo=repo, issue=issue)
    try:
        restored = restore(cid)
    except Exception as exc:  # restore() should not raise; belt and braces
        log("restore_failed", id=cid, error=str(exc))
        restored = False
    if restored and on_sprite() and not cid.startswith("local-"):
        # Sprite restore is async and restarts the environment: checking
        # health now would read the still-broken pre-restart disk and
        # report a false failure. Health is verified after the restart
        # (dashboard / `agent.py check`), not guessed here.
        log("job_rewind_pending_restart", name=name, checkpoint=cid,
            seconds=round(time.time() - started, 2))
        return {"job": name, "kept": False, "checkpoint": cid,
                "failures": failures, "restored": True,
                "healthy_after": None, "pending_restart": True}
    ok_after, failures_after = run_checks()
    log("job_rewound", name=name, checkpoint=cid, restored=restored,
        healthy_after=ok_after, failures_after=failures_after,
        seconds=round(time.time() - started, 2))
    if not restored or not ok_after:
        # The proof comment said "rewinding now" — if that did not bring
        # the site back, the issue must hear that too, loudly. Silence
        # here would leave a broken site and a confident-looking record.
        if github_comment(repo, issue,
                          f"⚠️ Rewind job `{name}`: restore of checkpoint "
                          f"`{cid}` {'failed' if not restored else 'completed'} "
                          f"but the site is still unhealthy "
                          f"({'; '.join(failures_after) or 'checks failing'}). "
                          f"Manual intervention needed — this was NOT a "
                          f"successful rewind."):
            proof_ok = True
    if proof_ok:
        # Verdict is durably on GitHub; the marker has done its job.
        # (On a real Sprite the restore already reverted the disk to
        # the marker state — the next poll clears it via the verdict.)
        clear_pending(repo, issue)
    return {"job": name, "kept": False, "checkpoint": cid,
            "failures": failures, "restored": restored,
            "healthy_after": ok_after}


def job_safe_edit():
    index = SITE / "index.html"
    html = index.read_text()
    stamp = f"<!-- safe edit {now()} -->"
    index.write_text(html.replace("</body>", stamp + "\n</body>"))


def job_break_site():
    """The demo hook: the agent wrecks its own site on purpose."""
    (SITE / "index.html").write_text("<html><body>TODO-BROKEN</body></html>")


JOBS = {"safe-edit": job_safe_edit, "break-site": job_break_site}


# ------------------------------------------------------------- issue intake
def parse_issue_command(title, body):
    """A job order is an exact line `rewind: <job>` in the issue title or
    body. Anything else is not an order — the agent never guesses."""
    for text in (title, body):
        if not isinstance(text, str):
            continue
        for line in text.splitlines():
            line = line.strip().lower()
            if line.startswith("rewind:"):
                name = line.split(":", 1)[1].strip()
                return name if name in JOBS else None
    return None


def github_get_json(path):
    base = github_gateway()
    if not base:
        return None
    req = urllib.request.Request(
        f"{base}{path}",
        headers={"Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            # Bounded read: resp.read() with no limit lets a broken
            # or hostile gateway stream until the Sprite OOMs —
            # the agent, its poll loop, and the dashboard all die
            # on one response. One byte past the cap proves the
            # body is oversized without holding all of it; an
            # oversized page is unreadable, so it returns None
            # (unverified) and no job runs on a guess, exactly
            # like a failed page in github_get_paged.
            raw = resp.read(MAX_GITHUB_BYTES + 1)
            if len(raw) > MAX_GITHUB_BYTES:
                log("github_get_oversized", path=path,
                    limit=MAX_GITHUB_BYTES)
                return None
            return json.loads(raw.decode())
    except Exception as exc:
        log("github_get_failed", path=path, error=str(exc))
        return None


def github_get_paged(path, per_page, max_pages=20):
    """Every page of a GitHub list endpoint, or None if any page cannot
    be read. Reading only the first page is a silent truncation: a
    verdict comment past comment 100 would be invisible, and the dedup
    check would happily re-run a finished job. A page that fails, or a
    list longer than the cap, is unverified — never 'probably empty'."""
    sep = "&" if "?" in path else "?"
    out = []
    for page in range(1, max_pages + 1):
        data = github_get_json(
            f"{path}{sep}per_page={per_page}&page={page}")
        if not isinstance(data, list):
            return None
        out.extend(data)
        if len(data) < per_page:
            return out
    log("github_paged_truncated", path=path, pages=max_pages)
    return None


TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")
VERDICT_PREFIXES = ("⛔ Rewind job `", "✅ Rewind job `",
                    "⏪ Rewind job `", "⚠️ Rewind job `")


def is_verdict_comment(comment, repo):
    """A dedup record is a verdict this agent posted, not any comment
    that mentions one. The repo is public: a stranger could comment
    'Rewind job `break-site` ...' on the owner's order issue and block
    the job forever, or quote a verdict in passing. So a verdict counts
    only when it starts with a verdict prefix AND comes from a trusted
    identity — the connector posts as the repo owner, so the owner's
    login or a trusted author_association. Missing identity is not a
    verdict."""
    if not isinstance(comment, dict):
        return False
    body = comment.get("body")
    if not isinstance(body, str) or not body.startswith(VERDICT_PREFIXES):
        return False
    if comment.get("author_association") in TRUSTED_ASSOCIATIONS:
        return True
    user = comment.get("user")
    login = (user.get("login") if isinstance(user, dict) else "") or ""
    login = login.lower() if isinstance(login, str) else ""
    owner = (repo or "").split("/", 1)[0].lower()
    return bool(login) and login == owner


def already_reported(repo, issue):
    """True if a Rewind verdict comment already exists on the issue,
    False if the comments were read and none exists, None if the
    comments could not be read at all. This is the durable dedup
    record: a Sprite restore reverts the local ledger, but it cannot
    revert GitHub, so a rewound job is never re-run just because the
    disk forgot it happened. Unreadable means unverified — the caller
    must not run the job on a guess."""
    comments = github_get_paged(
        f"/repos/{repo}/issues/{issue}/comments", per_page=100)
    if comments is None:
        return None
    return any(is_verdict_comment(c, repo) for c in comments)


def trusted_order(issue, repo):
    """A personal agent takes orders from its owner, not from the whole
    internet: the repo is public, so anyone can open an issue carrying
    `rewind: break-site`. Only the repo owner (by login) or a trusted
    author_association may order a job. Missing identity data fails
    closed — an unverifiable order is not an order."""
    if not isinstance(issue, dict):
        return False
    if issue.get("author_association") in TRUSTED_ASSOCIATIONS:
        return True
    user = issue.get("user")
    login = (user.get("login") if isinstance(user, dict) else "") or ""
    login = login.lower() if isinstance(login, str) else ""
    owner = (repo or "").split("/", 1)[0].lower()
    return bool(login) and login == owner


def poll_issues(repo):
    """One intake pass: open issues carrying a `rewind: <job>` order from
    a trusted author are run (checkpoint -> job -> checks -> keep/rewind)
    and reported back on the same issue through the connector. Returns
    per-issue results."""
    issues = github_get_paged(f"/repos/{repo}/issues?state=open", per_page=50)
    if issues is None:
        log("poll_failed", repo=repo)
        return []
    results = []
    for issue in issues:
        # One malformed entry must not poison the whole poll: a crash
        # here would block every later order on every tick. Skip what
        # cannot be identified; never guess an issue number.
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        name = parse_issue_command(issue.get("title"), issue.get("body"))
        if not name:
            continue
        number = issue.get("number")
        if not isinstance(number, int) or isinstance(number, bool) \
                or number <= 0:
            log("issue_skipped_malformed", repo=repo, job=name,
                number=repr(number))
            continue
        if not trusted_order(issue, repo):
            # Stranger's order: never run it, and never comment either —
            # a reply would repeat every poll and invite more. The local
            # ledger entry is the only trace.
            log("issue_skipped_unauthorized", repo=repo, issue=number,
                job=name,
                author=(issue["user"].get("login")
                        if isinstance(issue.get("user"), dict) else None),
                association=issue.get("author_association"))
            continue
        reported = already_reported(repo, number)
        if reported:
            clear_pending(repo, number)
            log("issue_skipped_done", repo=repo, issue=number, job=name)
            continue
        pending = read_pending(repo, number)
        if reported is False and pending:
            # Attempted before, but no verdict ever landed (the proof
            # comment failed, and a restore may have reverted the
            # ledger). The pre-checkpoint marker survived — report the
            # attempt honestly instead of re-running the job forever.
            log("issue_attempted_unreported", repo=repo, issue=number,
                job=pending.get("job"))
            if github_comment(
                    repo, number,
                    f"⚠️ Rewind job `{pending.get('job')}` was attempted "
                    f"at {pending.get('ts')}, but its verdict comment "
                    f"could not be posted and a restore may have "
                    f"reverted the local ledger, so the outcome is "
                    f"unverified. Site health now: "
                    f"{'healthy' if run_checks()[0] else 'UNHEALTHY'}. "
                    f"The job will NOT be re-run automatically; open a "
                    f"new issue to order it again."):
                clear_pending(repo, number)
            continue
        if reported is None:
            # Dedup unverified (gateway down / comments unreadable):
            # running anyway could re-run a job whose verdict comment
            # exists but could not be seen. Wait for the next poll.
            log("issue_skipped_unverified", repo=repo, issue=number, job=name)
            continue
        log("issue_order", repo=repo, issue=number, job=name)
        results.append({"issue": number,
                        **do_job(name, JOBS[name], repo=repo, issue=number)})
    return results


def stats():
    # Aggregate while streaming: counts stay exact over the whole
    # ledger, but only the last 30 entries are ever held — the
    # dashboard must not load a Hack-mas worth of ledger (or a
    # planted giant one) into memory on every public request.
    # Ledger fields are not trusted just because the line parsed: a
    # torn/hand-edited entry with restored="yes" must not inflate the
    # rollback count, one with no restored field must not invent a
    # failure, and seconds is rendered on the dashboard face — a
    # string there would be injected into the page as-is. Only the
    # exact booleans and a plausible measured duration count.
    checkpoints = jobs_kept = rollbacks = restore_failures = 0
    last_seconds = None
    recent = deque(maxlen=30)
    for e in _iter_ledger_entries():
        recent.append(e)
        event = e["event"]
        if event == "checkpoint":
            checkpoints += 1
        elif event == "job_kept":
            jobs_kept += 1
        elif event == "job_rewound":
            if e.get("restored") is True:
                rollbacks += 1
                secs = e.get("seconds")
                if isinstance(secs, (int, float)) \
                        and not isinstance(secs, bool) \
                        and 0 <= secs < 86400:
                    last_seconds = secs
            elif e.get("restored") is False:
                restore_failures += 1
    return {
        "checkpoints": checkpoints,
        "jobs_kept": jobs_kept,
        # Only a restore that actually happened counts as a rollback on
        # the dashboard face; failures are shown as failures.
        "rollbacks": rollbacks,
        "restore_failures": restore_failures,
        # Proof on the dashboard face: how long the last break -> rewind ->
        # healthy cycle actually took, measured, not claimed.
        "last_rewind_seconds": last_seconds,
        "healthy": run_checks()[0],
        "on_sprite": on_sprite(),
        "entries": list(recent),
    }


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "job" and len(sys.argv) > 2 and sys.argv[2] in JOBS:
        print(json.dumps(do_job(sys.argv[2], JOBS[sys.argv[2]],
                                repo=os.environ.get("REWIND_REPO"),
                                issue=os.environ.get("REWIND_ISSUE")), indent=2))
    elif cmd == "poll":
        repo = os.environ.get("REWIND_REPO")
        if not repo:
            print(json.dumps({"error": "set REWIND_REPO=owner/repo"}))
            sys.exit(2)
        print(json.dumps(poll_issues(repo), indent=2))
    elif cmd == "check":
        ok, failures = run_checks()
        print(json.dumps({"healthy": ok, "failures": failures}))
        sys.exit(0 if ok else 1)
    else:
        s = stats()
        s.pop("entries")
        print(json.dumps(s, indent=2))
