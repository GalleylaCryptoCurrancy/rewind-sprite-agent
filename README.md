# ⏪ Rewind

A personal agent that takes risky jobs on its own [Sprite](https://fly.io/sprites) —
deploys, refactors, migrations — checkpoints itself first, and if the result
fails its deterministic checks, rewinds the whole machine to the checkpoint.
Every job and rollback is reported on the GitHub issue that ordered it, with
the checkpoint ledger as proof.

Built for **Fly.io Hack-mas 2026** (Dec 26 2026 – Jan 1 2027).

![Rewind dashboard after a break-site job was rewound and a safe edit kept](demo-dashboard.png)

## Why

Coding agents break things. The usual answer is "be careful". Sprites offer a
better one: a checkpoint is a copy-on-write snapshot of the whole disk, taken
in ~300ms, and an agent inside the Sprite can create and restore its own
checkpoints (`sprite-env checkpoints create/restore`). So Rewind doesn't ask
permission to be brave — it snapshots, does the risky thing, checks the result
with plain deterministic code (never an LLM's opinion), and rewinds if the
checks fail.

## How it works

1. **Checkpoint** — `sprite-env checkpoints create` before every job. The
   returned id must parse as a real sequential `v<N>` id (a dotted
   version banner like `v10.2.1` is not an id and never outranks the
   real one); success chatter with no verifiable id counts as no
   checkpoint, and the job does not run.
2. **Risky job** — e.g. rewrite the site the agent maintains.
3. **Deterministic gate** — required markers present, structure intact, no
   banned content, sane size. A job that crashes mid-mutation counts as a
   failed check and is rewound too. Code decides, not vibes.
4. **Keep or rewind** — pass: the job stays, checkpoint remains as a safety
   net. Fail: proof is posted to the GitHub issue first (a restore reverts
   the disk, ledger included — so the durable record lives outside), then
   `sprite-env checkpoints restore` brings the machine back.
5. **GitHub connector** — orders come in as issues and verdicts go back as
   comments, both through the Sprites connector gateway
   (`sprite-env connectors find github` → `gateway_base_url`). The GitHub
   token never enters the Sprite. An order is an exact line in the issue,
   `rewind: break-site` or `rewind: safe-edit` — anything else is ignored,
   the agent never guesses. And only the owner may order: the repo is
   public, so an order counts only from the repo owner's login or a
   trusted `author_association` (OWNER/MEMBER/COLLABORATOR); a stranger's
   `rewind: break-site` issue is ignored, silently, every poll. The verdict comment doubles as the dedup
   record: a restore reverts the local ledger, but it cannot revert
   GitHub, so a rewound job is never re-run because the disk forgot it.
   If the comments cannot be read, dedup is unverified and the order
   waits for the next poll instead of running on a guess. Dedup reads
   every comment page, not just the first hundred — a verdict buried
   past page one still counts, and any unreadable page fails closed. A
   verdict only counts from a trusted identity, so a stranger cannot
   block the owner's order by commenting a fake verdict. If the
   verdict comment itself cannot be posted, a pending marker written
   *before* the checkpoint survives the restore with the disk, so
   the next poll reports the attempt as unverified instead of
   re-running the job forever because the ledger forgot it. Markers
   are per issue, so ordering a second job never erases the first
   job's marker. One malformed entry in the issue list cannot poison
   the poll either: it is skipped, and the valid order behind it
   still runs. And if a
   restore itself fails, that is escalated on the same issue — the
   record never claims a rewind that did not happen, and the dashboard
   counts only restores that actually landed. The agent's own state
   files get the same treatment as the site: ledger and pending
   markers are only ever real regular files — a symlinked state file
   is never followed out of the agent's directory, and a FIFO in
   their place fails soft instead of hanging the job, the rewind
   and the dashboard on one planted pipe. The snapshots directory
   itself is held to the same rule: a symlinked `snapshots/` or
   snapshot id fails closed, so a checkpoint is never written
   outside the agent and a restore never copies an outside tree in
   as a checkpoint it did not take. Hardlinks get no pass either:
   a hardlinked index, ledger or marker temp is an alias wearing a
   regular file's face, and writing it would truncate the outside
   file sharing the inode — something no restore can undo — so the
   gate, the checkpoint and the state files all refuse `nlink != 1`.

The ledger is read by streaming, never whole: it only grows, and the
public dashboard reads it on every request, so counts stay exact over
the entire file while only the last 30 entries are ever held in
memory — a long Hack-mas (or a planted giant ledger) cannot OOM the
demo, and an oversized line is drained to its newline so the entries
after it still count.

The dashboard shows live numbers — checkpoints taken, jobs kept, rollbacks,
last rewind time, site health — the four-step loop, and the ledger in plain
words. An honest mode badge says where it is running: on a Sprite the
checkpoints are whole-disk; in local dev they are local snapshots, labelled
`local-dev`, never dressed up as the real thing. Two buttons demo the whole
idea: *Safe edit* (kept) and *Break my site* (the agent wrecks its own page,
checks fail, it rewinds, the page is back). The buttons are public on
purpose, so they carry a brake: one demo job per 30 seconds
(`REWIND_DEMO_COOLDOWN_SECONDS`, 0 disables locally) — a spam loop gets
HTTP 429 instead of churning checkpoints and flooding the ledger, and
refused attempts never extend the window. Routing ignores the query
string, so a shared demo link with tracking parameters
(`/?utm_source=x`) still lands on the dashboard instead of a 404.

## Run it

Stdlib-only Python 3, no dependencies:

```sh
python3 server.py            # dashboard on :8080
python3 agent.py job break-site
REWIND_REPO=owner/repo python3 agent.py poll  # run issue orders once
REWIND_REPO=owner/repo python3 server.py      # dashboard + autonomous poll loop (60s)
python3 tests/test_agent.py  # A/B proof: safe kept, breaking rewound
```

Off-Sprite, checkpoints fall back to local directory snapshots and are
labelled `local-dev` in the ledger — the real thing uses Sprite checkpoints.
Set `REWIND_REPO=owner/repo` and `REWIND_ISSUE=N` to report on a GitHub issue
through the connector.

On the Sprite, register the dashboard as a service (`sprite-env services`),
not a hand-started process: a restore restarts the environment and only
services come back from their on-disk definitions — a manually started
dashboard would rewind itself out of existence on the first rollback.
