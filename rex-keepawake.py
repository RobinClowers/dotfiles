#!/usr/bin/python3
"""rex-keepawake.py - keep the Mac awake via Amphetamine while Rex sessions are busy.

A harness reports its progress to Rex over the Program Status protocol
(OSC 7501): pi reports `working` while a turn runs and `done` when it ends,
and Rex pushes every report as a `program_status_changed` event. This daemon
keeps one long-lived `rex events` stream open and treats a block as active
while any of its status records says `working`. On startup, after every
reconnect and every RESYNC_SECONDS it also sweeps the status of every block in
every session, so a missed event can never leave a block stuck. While any block
is working (or was working within the last IDLE_AFTER_S seconds), it holds a
rolling ROLL_MIN-minute Amphetamine session, renewing it as needed. Once
everything is quiet it ends its own session and lets the Mac sleep.

It only ever ends or replaces a session it started itself (tracked in the
state file as owned/owned_until), so a manual or Trigger Amphetamine session
is never touched.

Only status metadata is read: block ids, states and the app/msg task names a
harness chooses to report. Terminal content never leaves Rex, and msg values
are stripped of control characters and truncated before being kept or logged.

Subcommands:
  run            the loop (default)
  status         sweep the current statuses and print them with the state
  install        write and load the ~/Library/LaunchAgents agent
  uninstall      unload the agent and remove its plist
  self-test      exercise the pure decision functions

Flags (accepted with or without an explicit `run`):
  --dry-run      no state file, no log file, no Amphetamine changes; prints the
                commands it would run instead
  --once         start the stream, seed once, decide and exit

Must run on the system Python (/usr/bin/python3, 3.9): no match statements,
no `X | Y` unions.
"""

import argparse
import json
import math
import os
import plistlib
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# --- Config -----------------------------------------------------------------

TICK_SECONDS = 5
# IDLE_AFTER_S is also the grace window after the last `working` report.
IDLE_AFTER_S = 120
RESYNC_SECONDS = 300       # re-sweep every session's statuses this often
ROLL_MIN = 10
RENEW_WITHIN_S = 60
OWNED_SLACK_S = 120
# A new event stream must stay up this long before it is trusted and seeded
# (a dead server makes `rex events` exit at once).
STREAM_PROBE_S = 2
STREAM_EXIT_TIMEOUT = 3
STREAM_BACKOFF_S = 10
STREAM_BACKOFF_CAP_S = 60
# Amphetamine is queried at once on startup and on a desired_on edge, then on
# one tick in this many (~15 s) only while a session is wanted or owned.
AMPH_EVERY_TICKS = 3
# A change in last_working_ts alone is written at most this often.
STATE_WRITE_MIN_S = 30
MSG_MAX = 80               # cap on a status app/msg value
WARN_LIMIT = 5             # malformed-line warnings logged per stream, then 1/100
AUTO_LAUNCH = True

REX_TIMEOUT = 30
OSA_TIMEOUT = 10
PGREP_TIMEOUT = 5
OPEN_TIMEOUT = 5
LAUNCHCTL_TIMEOUT = 15
HEARTBEAT_S = 3600
LOG_TRIM_ABOVE = 384 * 1024
LOG_TRIM_TO = 256 * 1024

LABEL = "com.robin.rex-keepawake"
STATE_PATH = Path.home() / ".local" / "state" / "rex-keepawake" / "state.json"
LOG_PATH = Path.home() / "Library" / "Logs" / "rex-keepawake.log"
LAUNCHD_OUT_PATH = Path.home() / "Library" / "Logs" / "rex-keepawake.stdout.log"
LAUNCHD_ERR_PATH = Path.home() / "Library" / "Logs" / "rex-keepawake.stderr.log"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")

REX_APP_PATH = (Path.home() / "Library" / "Application Support" /
                 "com.superlogical.rex" / "RexServer" / "Versions" / "Current" /
                 "Rex Server.app" / "Contents" / "MacOS" / "rex")

# --- Embedded Lua sweep script ---------------------------------------------
# One `rex do` per session (block-level program_status is only callable with
# the connection attached to that session). Emits one row per status record;
# a block whose call fails is listed in `failed` and omitted, never guessed.
# Empty tables often come back as {} rather than [], so Python accepts both.
# Method kwargs must nest in args={}.

LUA_SWEEP = r'''
local sid = rex.args.session_id
local v = rex.call("session.view", {session_id = sid})
local out = {}
local seen, failed = {}, {}
local errors = 0
local function mark(t, id) for _, x in ipairs(t) do if x == id then return end end
  table.insert(t, id) end
for _, w in ipairs(v.windows or {}) do
  for _, l in ipairs(w.layers or {}) do
    for _, b in ipairs(l.blocks or {}) do
      mark(seen, b.block_id)
      local ok, r = pcall(rex.call, "block.method",
        {session_id = sid, block_id = b.block_id, method = "program_status", args = {}})
      if ok and r and r.records then
        for _, rec in ipairs(r.records) do
          table.insert(out, {block_id = b.block_id, id = rec.id or "",
                             state = rec.state or "", app = rec.app or "",
                             msg = rec.msg or ""})
        end
      else
        errors = errors + 1
        mark(failed, b.block_id)
      end
    end
  end
end
return {records = out, seen = seen, failed = failed, errors = errors}
'''

# --- Amphetamine AppleScript -----------------------------------------------
# `session time remaining`: 0 = indefinite, -1 = Trigger, -2 = app/date-based
# ("Until"), -3 = no active session, positive = finite timed session.

AMPH_QUERY = """tell application "Amphetamine"
set a to session is active
set r to session time remaining
set t to session is Trigger
return {a, r, t}
end tell"""
AMPH_END = 'tell application "Amphetamine" to end session'
OPEN_CMD = ["open", "-ga", "Amphetamine"]

_LOG_TO_FILE = False


# --- Logging (never terminal content) --------------------------------------

def say(msg):
    print(msg, flush=True)


def log(msg):
    """Append to the app log, or to stdout under --dry-run / other subcommands."""
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    if not _LOG_TO_FILE:
        say(line)
        return
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        trim_log(LOG_PATH)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        print("rex-keepawake: cannot write %s: %s" % (LOG_PATH, exc),
              file=sys.stderr, flush=True)


def trim_log(path, above=LOG_TRIM_ABOVE, keep=LOG_TRIM_TO):
    """Once the log exceeds `above` bytes, cut it back to ~`keep` bytes on a
    line boundary. The gap between the two is hysteresis: the log then grows by
    (above - keep) before it is trimmed again."""
    try:
        size = path.stat().st_size
        if size <= above:
            return False
        data = path.read_bytes()
    except OSError:
        return False
    start = max(0, len(data) - keep)
    nl = data.find(b"\n", start)
    if nl >= 0:
        start = nl + 1
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data[start:])
    os.replace(tmp, path)
    return True


# --- State ------------------------------------------------------------------

# Schema 2. The working set is deliberately NOT here: it lives in memory only
# and is re-seeded from Rex, so a restart while Rex is down can never resurrect
# stale blocks. last_working_ts and the ownership fields are wall-clock
# (time.time()) everywhere.

def default_state():
    return {"version": 2, "last_working_ts": None, "last_activity_source": None,
            "owned": False, "owned_until": None}


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _text(value):
    return value if isinstance(value, str) else ""


def _clean(text, limit=MSG_MAX):
    """Normalize a status field on ingest (memory, log, state file): every
    ASCII control character is removed (TAB, CR and LF act as word separators,
    the rest - ESC, DEL, BEL... - are simply dropped), so an OSC payload can
    neither forge a log line nor inject an escape sequence; the C1 controls
    (U+0080 to U+009F, e.g. CSI) go too. Runs of whitespace collapse to single
    spaces and the result is capped."""
    text = _text(text)
    text = "".join(ch for ch in text
                  if ch in "\t\r\n" or 32 <= ord(ch) <= 0x7e or ord(ch) >= 0xa0)
    return " ".join(text.split())[:limit]


def sanitize_state(obj):
    """Fail-safe view of a parsed state file: anything missing or malformed
    drops to its default. A file that is not schema version 2 (corrupt, or
    written by v1, whose ownership was tracked under other rules) starts fresh
    with owned=false, and owned=true without a finite owned_until is never
    trusted (owned=false)."""
    state = default_state()
    if not isinstance(obj, dict) or obj.get("version") != 2:
        return state
    if _is_number(obj.get("last_working_ts")):
        state["last_working_ts"] = float(obj["last_working_ts"])
    src = obj.get("last_activity_source")
    if isinstance(src, dict):
        state["last_activity_source"] = {
            "block_id": _clean(src.get("block_id")),
            "app": _clean(src.get("app")),
            "msg": _clean(src.get("msg"))}
    owned_until = obj.get("owned_until")
    if obj.get("owned") is True and _is_number(owned_until):
        state["owned"] = True
        state["owned_until"] = float(owned_until)
    return state


def load_state(path=None):
    path = STATE_PATH if path is None else path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sanitize_state(json.load(fh))
    except (OSError, ValueError):
        return default_state()


def save_state(state, path=None):
    """Atomic: write a sibling temp file, then rename over the old one."""
    path = STATE_PATH if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


# --- Pure: Program Status detection -----------------------------------------
# Rex's Program Status protocol (OSC 7501). A harness reports named status
# records on a block; `state` is `working`, `done`, `idle`, `blocked`, `error`
# or `clear`. Only `working` keeps the Mac awake: `blocked` is a harness
# waiting on the user, and an absent or removed record is simply not active.

STATUS_CHANGED = "program_status_changed"
STATUS_REMOVED = "program_status_removed"
STATUS_NAMES = (STATUS_CHANGED, STATUS_REMOVED)


def _block_working(records):
    return any(rec.get("state") == "working" for rec in records.values())


def any_working(working):
    return any(working.values())


def count_working(working):
    return sum(1 for records in working.values() if records)


def parse_stream_line(line):
    """Classify one line of `rex events --json`. Pure; never raises.

    Returns ("event", status_event) for a Program Status event on a block,
    ("warn", text) for a status line that cannot be parsed, and (None, None)
    for everything else - other events (title_changed, bell, client_*,
    session_*...) and lines that are not status events at all.
    """
    if "program_status" not in line:
        return None, None
    try:
        msg = json.loads(line)
    except ValueError:
        return "warn", "malformed event line: %s" % _clean(line)
    if not isinstance(msg, dict) or msg.get("type") != "session_event":
        return None, None
    session = msg.get("payload")
    event = session.get("event") if isinstance(session, dict) else None
    body = event.get("payload") if isinstance(event, dict) else None
    if not isinstance(event, dict) or event.get("type") != "block_event" \
            or not isinstance(body, dict) or body.get("name") not in STATUS_NAMES:
        return None, None
    return "event", {"block_id": body.get("block_id"), "name": body.get("name"),
                     "payload": body.get("payload"),
                     "session_id": session.get("session_id")}


def apply_status_event(working, event, now):
    """Apply one Program Status event to `working` (in place).

    `program_status_changed` replaces one record: state `working` upserts it
    under its id ("" is a valid id); any other state removes it.
    `program_status_removed` removes the records listed in `payload.records`
    by their string ids, or the whole block when that list is missing, empty
    or has no usable ids. A block left without records is dropped.

    Returns {block_id, id, state, app, msg, changed, block_working} for a
    well-formed event, or None for a malformed or unrelated one (a no-op that
    never raises). `changed` is False when the event repeats what is held.
    """
    if not isinstance(event, dict):
        return None
    block_id, name, payload = (event.get("block_id"), event.get("name"),
                               event.get("payload"))
    if not isinstance(block_id, str) or not block_id \
            or name not in STATUS_NAMES or not isinstance(payload, dict):
        return None
    if name == STATUS_REMOVED:
        return _remove_records(working, block_id, payload)
    record = payload.get("record")
    if not isinstance(record, dict):
        return None
    rec_id = payload.get("id")  # the record's id: "" is a valid live id
    rec_id = rec_id if isinstance(rec_id, str) else ""
    state = _clean(record.get("state"))
    info = {"block_id": block_id, "id": rec_id, "state": state,
            "app": _clean(record.get("app")), "msg": _clean(record.get("msg"))}
    records = working.setdefault(block_id, {})
    held = records.get(rec_id)
    if state == "working":
        info["changed"] = not (held and held["app"] == info["app"]
                               and held["msg"] == info["msg"])
        if info["changed"]:
            records[rec_id] = {"state": "working", "app": info["app"],
                               "msg": info["msg"],
                               "since": held["since"] if held else now}
    else:
        info["changed"] = records.pop(rec_id, None) is not None
        if not records:
            working.pop(block_id, None)
    info["block_working"] = _block_working(working.get(block_id, {}))
    return info


def _remove_records(working, block_id, payload):
    """The removed half of apply_status_event: ids are matched with
    isinstance(str), never truthiness, because "" is pi's live record id."""
    listed = payload.get("records")
    if isinstance(listed, list) and listed and all(
            isinstance(rec, dict) and isinstance(rec.get("id"), str)
            for rec in listed):
        ids = [rec["id"] for rec in listed]
    else:
        ids = None  # the record list as a whole is gone
    records = working.get(block_id)
    changed = False
    if ids is None:
        changed = working.pop(block_id, None) is not None
    elif records:
        for rec_id in ids:
            changed = records.pop(rec_id, None) is not None or changed
        if not records:
            working.pop(block_id, None)
    info = {"block_id": block_id, "id": "", "state": "removed", "app": "",
            "msg": "", "changed": changed}
    if isinstance(listed, list):
        for rec in listed:
            if isinstance(rec, dict):
                info["id"] = rec.get("id") if isinstance(rec.get("id"), str) else ""
                info["app"] = _clean(rec.get("app"))
                info["msg"] = _clean(rec.get("msg"))
                break
    info["block_working"] = _block_working(working.get(block_id, {}))
    return info


def _sweep_valid(result):
    """A session's sweep reply is usable when it is the Lua table with
    `records`, `seen` and `failed` each a list or an empty table (encoded as
    {} by Lua JSON encoders). Anything else is a failed session: nothing in it
    is trusted and nothing of it is pruned."""
    if not isinstance(result, dict):
        return False
    for key in ("records", "seen", "failed"):
        value = result.get(key)
        if not isinstance(value, (list, dict)):
            return False
        if isinstance(value, dict) and value:
            return False
    return True


def apply_sweep(working, sweeps, now, ls_ok=True):
    """Fold one sweep of every session into `working` (in place).

    sweeps: [(label, result)], each result a LUA_SWEEP reply or None (that
    session's sweep failed). Blocks that a session queried cleanly (listed in
    its `seen`, not in its `failed`) are replaced by their `working` records:
    stale records go, and a block with no working record is dropped. Nothing
    else is touched: not when `rex ls` failed (ls_ok False), nor the blocks of
    a failed or malformed session, nor those in a `failed` list. Blocks that
    vanished from every session are pruned only when the whole sweep is clean.

    Returns {clean, sessions, failed, replaced, removed}: `clean` is True only
    when `rex ls` worked and every session replied with a numeric errors == 0,
    nothing failed, and list-shaped (or empty) tables.
    """
    info = {"clean": bool(ls_ok), "sessions": 0, "failed": 0,
            "replaced": 0, "removed": []}
    if not ls_ok or sweeps is None:
        # `rex ls` failed, the stop flag cut the sweep short, or no session
        # list arrived: nothing is known, so nothing is replaced or pruned.
        info["clean"] = False
        return info
    info["sessions"] = len(sweeps)
    clean_seen, rows, clean = set(), {}, True
    for label, result in sweeps:
        if not _sweep_valid(result):
            clean = False
            info["failed"] += 1
            continue
        failed = result["failed"]
        if any(not isinstance(b, str) or not b for b in failed):
            clean = False  # an unreadable failed entry: trust no pruning this time
        failed = [b for b in failed if isinstance(b, str) and b]
        if not _is_number(result.get("errors")) or result["errors"] != 0 \
                or failed:
            clean = False
        seen = result["seen"]
        if any(not isinstance(b, str) or not b for b in seen):
            clean = False  # likewise an unreadable block id
        clean_seen.update(b for b in seen if isinstance(b, str) and b)
        clean_seen.difference_update(failed)
        for row in result["records"]:
            if isinstance(row, dict) and isinstance(row.get("block_id"), str) \
                    and row["block_id"]:
                rows.setdefault(row["block_id"], []).append(row)
            else:
                clean = False  # an unreadable row: trust no pruning this time
    for block_id in clean_seen:
        fresh = {}
        for row in rows.get(block_id, []):
            if row.get("state") != "working":
                continue
            rec_id = row.get("id") if isinstance(row.get("id"), str) else ""
            held = working.get(block_id, {}).get(rec_id)
            fresh[rec_id] = {"state": "working", "app": _clean(row.get("app")),
                             "msg": _clean(row.get("msg")),
                             "since": held["since"] if held else now}
        held = working.get(block_id)
        if fresh:
            if held != fresh:
                working[block_id] = fresh
                info["replaced"] += 1
        elif held is not None:
            del working[block_id]
            info["removed"].append(block_id)
    if clean:
        for block_id in [b for b in working if b not in clean_seen]:
            del working[block_id]
            info["removed"].append(block_id)
    info["clean"] = clean
    return info


def compute_desired_on(working, last_working_ts, now, idle_after=IDLE_AFTER_S):
    """The Mac should stay awake while any block reports `working`, or within
    `idle_after` seconds of the last such report. any(working.values()) rather
    than bool(working): an accidentally empty inner table is not activity."""
    if any_working(working):
        return True
    return _is_number(last_working_ts) and now - last_working_ts <= idle_after


def backoff_delay(failures):
    """Seconds to wait before stream attempt number `failures` (1-based) after
    that many failed attempts: 10 s, doubling, capped at 60 s. Pure."""
    delay = STREAM_BACKOFF_S
    for _ in range(min(max(failures - 1, 0), 16)):
        delay = min(delay * 2, STREAM_BACKOFF_CAP_S)
    return min(delay, STREAM_BACKOFF_CAP_S)


def drop_working(state, working, now):
    """The stream is gone (EOF, teardown, stale): the server is down, so
    nothing can be working. Refresh the grace window first when something was
    working (a transient disconnect then keeps the full IDLE_AFTER_S), then
    clear the set. Returns the number of blocks dropped."""
    if any_working(working):
        state["last_working_ts"] = now
    dropped = len(working)
    working.clear()
    return dropped


# --- Pure: Amphetamine ownership state machine -----------------------------

def parse_amph_reply(text):
    """Parse osascript's `{active, remaining, is_trigger}` reply into a running
    status, or None for anything inconsistent (treated as a query failure)."""
    body = (text or "").strip()
    if body.startswith("{") and body.endswith("}"):
        body = body[1:-1]
    parts = [p.strip() for p in body.split(",")]
    if len(parts) != 3:
        return None
    active, remaining, is_trigger = parts
    if active not in ("true", "false") or is_trigger not in ("true", "false"):
        return None
    try:
        remaining = float(remaining)
    except ValueError:
        return None
    if not math.isfinite(remaining):
        return None
    is_trigger = is_trigger == "true"
    if active == "false" and (is_trigger or remaining >= 0):
        return None  # e.g. not active but carrying a session's values
    return {"running": True, "active": active == "true",
            "remaining": remaining, "is_trigger": is_trigger}


def amph_decide(status, owned, owned_until, desired_on, now, allow_launch=True):
    """Decide one cycle's Amphetamine action. Total over every input; pure.

    status: None (query failed) | {running: False} | a parse_amph_reply dict.
    Returns {action, owned, owned_until, note} with action in
    None | "launch" | "start" | "renew" | "end". `owned`/`owned_until` are the
    state to carry forward *before* any post-action commit.
    """
    decision = {"action": None, "owned": bool(owned), "owned_until": owned_until,
                "note": ""}
    if status is None:
        decision["note"] = "query failed -> no action, ownership unchanged"
        return decision
    limit = ROLL_MIN * 60 + OWNED_SLACK_S
    if not status.get("running"):
        decision["owned"] = False
        decision["owned_until"] = None
        if desired_on and AUTO_LAUNCH and allow_launch:
            decision["action"] = "launch"
            decision["note"] = "not running, activity present -> launch Amphetamine"
        else:
            decision["note"] = "not running -> no action"
        return decision
    remaining = status["remaining"]
    is_trigger = status["is_trigger"]
    if not status["active"]:
        decision["owned"] = False
        decision["owned_until"] = None
        if desired_on:
            decision["action"] = "start"
            decision["note"] = "not active, activity present -> start session"
        else:
            decision["note"] = "not active -> no action"
        return decision
    if not owned:
        decision["owned"] = False
        decision["owned_until"] = None
        decision["note"] = "active (remaining=%ds), not owned -> no action" % remaining
        return decision
    overshoot = (owned_until is not None
                 and now + remaining > owned_until + OWNED_SLACK_S)
    if is_trigger or remaining <= 0 or remaining > limit or overshoot:
        # The user replaced ours (even with a short manual session) or a
        # Trigger fired: it is no longer ours to end or renew.
        decision["owned"] = False
        decision["owned_until"] = None
        decision["note"] = ("active, owned, but session is not ours "
                            "(trigger=%s remaining=%ds owned_until=%s) -> disown, no action"
                            % (is_trigger, remaining, owned_until))
    elif desired_on and remaining < RENEW_WITHIN_S:
        decision["action"] = "renew"
        decision["note"] = "active, owned, remaining=%ds, activity present -> renew" % remaining
    elif desired_on:
        decision["note"] = "active, owned, remaining=%ds, activity present -> keep" % remaining
    else:
        decision["action"] = "end"
        decision["note"] = "active, owned, remaining=%ds, no activity -> end session" % remaining
    return decision


def commit_after_start(succeeded, status, now):
    """State to commit after a start/renew's osascript. Returns None when the
    osascript failed or timed out (keep the prior ownership unchanged).
    Only a failed query (status None) is assumed to have worked: a confirmed
    not-running or unexpected status disowns, so a session the user starts
    later is never taken for ours."""
    if not succeeded:
        return None
    limit = ROLL_MIN * 60 + OWNED_SLACK_S
    if (status is not None and status.get("running") and status["active"]
            and not status["is_trigger"] and 0 < status["remaining"] <= limit):
        remaining = status["remaining"]
        return {"owned": True, "owned_until": now + remaining,
                "note": "queried session time remaining: %ds" % remaining}
    if status is None:
        return {"owned": True, "owned_until": now + ROLL_MIN * 60,
                "note": "warning: status query failed after start; assuming %d s"
                        % (ROLL_MIN * 60)}
    return {"owned": False, "owned_until": None,
            "note": "warning: unexpected status after start; not owning the session "
                    "(running=%s active=%s is_trigger=%s remaining=%s)"
                    % (status.get("running"), status.get("active"),
                       status.get("is_trigger"), status.get("remaining"))}


def commit_after_end(succeeded, owned, owned_until):
    """None keeps the prior ownership so the next cycle retries the end."""
    if not succeeded:
        return None
    return {"owned": False, "owned_until": None}


def build_plist(script_path, home=None):
    """The LaunchAgent definition. Pinned to /usr/bin/python3, never
    sys.executable: Homebrew Python may not survive upgrades."""
    home = Path.home() if home is None else Path(home)
    logs = home / "Library" / "Logs"
    return {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/python3", script_path, "run"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(logs / LAUNCHD_OUT_PATH.name),
        "StandardErrorPath": str(logs / LAUNCHD_ERR_PATH.name),
    }


# --- Subprocess wrappers (list argv + explicit timeout, never a shell) -----

def _run(argv, timeout):
    """Returns the CompletedProcess, or None if the command could not run or
    timed out. Callers log; a hung child can never wedge the loop."""
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                               timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def _short(text):
    return " ".join((text or "").strip().split())[:200]


def rex_binary():
    if os.access(str(REX_APP_PATH), os.X_OK):
        return str(REX_APP_PATH)
    return shutil.which("rex")


def rex_ls():
    """[(session_id, label)] for every Rex session, or None if Rex is down."""
    argv = [rex_binary(), "ls", "--json", "--autostart=false"]
    proc = _run(argv, REX_TIMEOUT) if argv[0] else None
    if proc is None or proc.returncode != 0:
        log("rex ls failed (exit=%s) %s"
            % (getattr(proc, "returncode", "n/a"),
               _short(getattr(proc, "stderr", "")) or "timed out"))
        return None
    try:
        sessions = json.loads(proc.stdout)["sessions"]
        return [(s["session_id"], _text(s.get("label")) or s["session_id"])
                for s in sessions]
    except (ValueError, KeyError, TypeError):
        log("rex ls returned an unreadable session list")
        return None


def rex_sweep(session_id):
    """The Lua sweep result for one session, or None if it failed. `rex do`
    can report errors on stdout with exit 0, so only valid JSON counts."""
    argv = [rex_binary(), "do", "-s", session_id, "--autostart=false",
            "--args", json.dumps({"session_id": session_id}), "--json",
            "-e", LUA_SWEEP]
    proc = _run(argv, REX_TIMEOUT) if argv[0] else None
    if proc is None or proc.returncode != 0:
        log("session %s: sweep failed (exit=%s) %s"
            % (session_id, getattr(proc, "returncode", "n/a"),
               _short(getattr(proc, "stderr", "")) or "timed out"))
        return None
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        log("session %s: sweep returned no readable status table %s"
            % (session_id, _short(proc.stdout)))
        return None
    return result


def amph_status():
    """Read-only status query. `pgrep -x Amphetamine` gates the osascript,
    because every `tell application` would otherwise launch the app.
    None = query failure. {running: False} = not running."""
    pgrep = _run(["pgrep", "-x", "Amphetamine"], PGREP_TIMEOUT)
    if pgrep is None or pgrep.returncode not in (0, 1):
        log("pgrep Amphetamine failed (exit=%s)" % getattr(pgrep, "returncode", "n/a"))
        return None
    if pgrep.returncode == 1:
        return {"running": False}
    proc = _run(["osascript", "-e", AMPH_QUERY], OSA_TIMEOUT)
    if proc is None or proc.returncode != 0:
        log("Amphetamine status query failed (exit=%s) %s"
            % (getattr(proc, "returncode", "n/a"), _short(getattr(proc, "stderr", "")) or "timed out"))
        return None
    status = parse_amph_reply(proc.stdout)
    if status is None:
        log("Amphetamine status reply was inconsistent: %r" % _short(proc.stdout))
    return status


def amph_status_retry(times=3, span=3.0, require_running=False,
                       query=None, sleep=None):
    """Re-query a few times over ~`span` seconds (used right after a launch or
    a session start, while the app is still settling). With `require_running`,
    a not-running reply is not accepted as final: `open -ga Amphetamine`
    returns before the process exists, so the first pgrep can lose the race.
    `query` and `sleep` are injectable for self-test."""
    query = amph_status if query is None else query
    sleep = time.sleep if sleep is None else sleep
    status = None
    for attempt in range(times):
        if attempt:
            sleep(span / (times - 1))
        status = query()
        if require_running:
            if status is not None and status.get("running"):
                break
        elif status is not None:
            break
    return status


def amph_script(action):
    if action == "end":
        return AMPH_END
    return ('tell application "Amphetamine" to start new session with options '
            '{duration:%d, interval:minutes, displaySleepAllowed:true}' % ROLL_MIN)


def amph_run(action):
    proc = _run(["osascript", "-e", amph_script(action)], OSA_TIMEOUT)
    if proc is None or proc.returncode != 0:
        log("action %s: osascript failed (exit=%s) %s"
            % (action, getattr(proc, "returncode", "n/a"),
               _short(getattr(proc, "stderr", "")) or "timed out"))
        return False
    return True


def amph_launch():
    proc = _run(OPEN_CMD, OPEN_TIMEOUT)
    if proc is None or proc.returncode != 0:
        log("open -ga Amphetamine failed (exit=%s)" % getattr(proc, "returncode", "n/a"))
        return False
    return True


# --- The cycle --------------------------------------------------------------

def apply_amphetamine(state, status, desired_on, now, dry_run):
    """Impure half of the state machine: take the pure decision, then run the
    action (or just print it under --dry-run) and commit the resulting state."""
    owned, owned_until = state["owned"], state["owned_until"]
    allow_launch = True
    decision = None
    for _ in range(2):
        decision = amph_decide(status, owned, owned_until, desired_on, now,
                                allow_launch)
        owned, owned_until = decision["owned"], decision["owned_until"]
        if decision["action"] != "launch":
            break
        log("amphetamine: %s" % decision["note"])
        if dry_run:
            say("DRY-RUN would run: %s"
                % " ".join(shlex.quote(part) for part in OPEN_CMD))
            allow_launch = False
            continue  # re-evaluate on the same status, without launching
        amph_launch()
        # Wait for the app to actually come up before re-evaluating.
        status = amph_status_retry(require_running=True)
        allow_launch = False  # at most one launch attempt per cycle
    action = decision["action"]
    log("amphetamine: %s" % decision["note"])
    if action is None:
        pass
    elif dry_run:
        say("DRY-RUN would run: osascript -e %s" % shlex.quote(amph_script(action)))
    elif action in ("start", "renew"):
        if amph_run(action):
            commit = commit_after_start(True, amph_status_retry(), time.time())
            log("action %s: %s" % (action, commit["note"]))
            owned, owned_until = commit["owned"], commit["owned_until"]
        else:
            log("action %s: osascript failed, ownership unchanged" % action)
    else:
        commit = commit_after_end(amph_run("end"), owned, owned_until)
        if commit is not None:
            owned, owned_until = commit["owned"], commit["owned_until"]
            log("action end: session ended, owned=false")
        else:
            log("action end: osascript failed, ownership kept so the next cycle retries")
    state["owned"], state["owned_until"] = owned, owned_until


# --- Event stream ------------------------------------------------------------
# One long-lived `rex events --json --autostart=false --all` child per
# incarnation, with its own queue. A daemon reader thread parses lines,
# keeps only Program Status events and enqueues typed messages; it never logs
# (log/trim_log are unlocked and use a fixed tmp path), never reaps the child
# and always ends with ("eof", detail). Only the main thread drains the queue,
# logs and reaps. The whole Stream is discarded on teardown, so a reader that
# is still winding down can only enqueue into a queue nobody reads any more.

class Stream:
    def __init__(self, proc):
        self.proc = proc
        self.queue = queue.Queue()
        self.thread = None
        self.dead = False


def _read_stream(stream):
    """Reader thread body for one Stream incarnation."""
    bad = 0
    detail = "stdout closed"
    try:
        for line in stream.proc.stdout:
            kind, value = parse_stream_line(line)
            if kind == "warn":
                bad += 1
                if bad <= WARN_LIMIT or bad % 100 == 0:
                    stream.queue.put(
                        ("warn", "%s (%d malformed line(s) so far)" % (value, bad)))
            elif kind:
                stream.queue.put((kind, value))
    except Exception as exc:  # a read error ends the stream; never raised here
        detail = "read error: %s" % _clean(str(exc))
    finally:
        stream.dead = True
        try:
            stream.proc.stdout.close()  # not left to the GC
        except Exception:
            pass
        stream.queue.put(("eof", detail))


def start_stream():
    """Start one `rex events` child and its reader thread, or None (logged)
    when there is no rex binary or it cannot be spawned."""
    binary = rex_binary()
    if not binary:
        log("stream: no rex binary; retrying later")
        return None
    try:
        proc = subprocess.Popen(
            [binary, "events", "--json", "--autostart=false", "--all"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except OSError as exc:
        log("stream: cannot start rex events: %s" % exc)
        return None
    stream = Stream(proc)
    stream.thread = threading.Thread(target=_read_stream, args=(stream,),
                                     daemon=True, name="rex-events-reader")
    stream.thread.start()
    return stream


def close_stream(stream):
    """Main thread only: stop the child and reap it (terminate, wait, then
    kill and wait if needed), then let the Stream and its queue go."""
    if stream is None:
        return
    proc = stream.proc
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=STREAM_EXIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=STREAM_EXIT_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if stream.thread is not None:
        stream.thread.join(timeout=STREAM_EXIT_TIMEOUT)


def stream_up(stream, stop, timeout=STREAM_PROBE_S, sleep=None, clock=None):
    """Wait up to `timeout` for a just-started stream to prove it stays up (a
    dead server makes `rex events` exit at once). Returns False once it dies.
    Sleeps in short slices and returns at once when the stop flag is set.
    `sleep` and `clock` are injectable for self-test."""
    sleep = time.sleep if sleep is None else sleep
    clock = time.time if clock is None else clock
    deadline = clock() + timeout
    while not stream.dead and not stop[0]:
        left = deadline - clock()
        if left <= 0:
            break
        sleep(min(0.1, left))
    return not stream.dead


def drain_stream(stream, state, working, now):
    """Apply every status event queued on this stream (main thread; reader
    warnings are logged here too). Returns (working_seen, eof, touched):
    whether a `working` report was applied - the grace window is refreshed at
    once, so a turn that reports working and done within one tick still earns
    all of it - the stream's ("eof", detail) if it ended, and the ids of the
    blocks that got a well-formed event."""
    working_seen, eof, touched = False, None, set()
    if stream is None:
        return working_seen, eof, touched
    while True:
        try:
            kind, value = stream.queue.get_nowait()
        except queue.Empty:
            return working_seen, eof, touched
        if kind == "eof":
            eof = value
        elif kind == "warn":
            log("stream: %s" % value)
        elif kind == "event":
            info = apply_status_event(working, value, now)
            if info is None:
                continue
            touched.add(info["block_id"])
            if info["state"] == "working":
                working_seen = True
                state["last_working_ts"] = now  # grace starts now, not at tick end
                note_source(state, info["block_id"], info["app"], info["msg"])
            if info["changed"]:
                log("status: block=%s state=%s app=%s msg=%s -> working_blocks=%d"
                    % (info["block_id"], info["state"], info["app"],
                       info["msg"], len(working)))
    return working_seen, eof, touched


def note_source(state, block_id, app, msg):
    """Record which block last reported working. Returns True when it changed
    (a change to the persisted fields)."""
    source = {"block_id": block_id, "app": app, "msg": msg}
    if state["last_activity_source"] == source:
        return False
    state["last_activity_source"] = source
    return True


def note_working(state, working, now):
    """Something is working at `now`: keep the grace window current, so a turn
    longer than the window, a startup seed or a cleared set always gets the
    full window once it ends. Fills in the source only while it is still unset:
    a source already recorded by a working event is never overwritten by the
    tick."""
    state["last_working_ts"] = now
    if state["last_activity_source"] is not None:
        return False
    for block_id in sorted(working):
        for rec in working[block_id].values():
            return note_source(state, block_id, rec["app"], rec["msg"])
    return False


def stream_lost(state, rt, detail):
    """The stream ended: reap the child and discard the Stream with its queue,
    then clear the working set at once (with the server gone nothing can be
    working), keeping the grace window when something was working. The retry
    is scheduled, never slept for."""
    log("stream: ended (%s)" % detail)
    close_stream(rt["stream"])
    rt["stream"], rt["resync_at"] = None, None
    dropped = drop_working(state, rt["working"], time.time())
    rt["failures"] += 1
    rt["next_stream_start"] = time.time() + backoff_delay(rt["failures"])
    log("stream: cleared %d working block(s); reconnect in %ds"
        % (dropped, backoff_delay(rt["failures"])))


def sweep_sessions(stop=None):
    """[(label, result)] for every session (result None when its sweep failed),
    or None when `rex ls` failed or the sweep was cut short by the stop flag."""
    if stop is not None and stop[0]:
        return None  # shutting down: no `rex ls` child is spawned
    sessions = rex_ls()
    if sessions is None:
        return None
    sweeps = []
    for session_id, label in sessions:
        if stop is not None and stop[0]:
            return None
        sweeps.append((label, rex_sweep(session_id)))
    return sweeps


def run_sweep(state, rt, stop, why):
    """One seeding or resync sweep: `rex ls`, one `rex do` per session, then
    apply_sweep; the events queued during the sweep are replayed on top, since
    every status event is an absolute update. A stream that ends during the
    sweep is torn down after the snapshot, so `working` ends up empty, never
    stale. Returns the sweep info and the blocks that got an event meanwhile."""
    working = rt["working"]
    sweeps = sweep_sessions(stop)
    info = apply_sweep(working, sweeps, time.time(), sweeps is not None)
    log("%s: sessions=%d failed=%d clean=%s working_blocks=%d replaced=%d removed=%s"
        % (why, info["sessions"], info["failed"], info["clean"],
           count_working(working), info["replaced"],
           ",".join(info["removed"]) or "none"))
    for label, result in sweeps or []:
        if not _sweep_valid(result):
            log("session %s: sweep failed; its blocks kept" % label)
        elif result["failed"]:
            log("session %s: %d block(s) failed the status query; their records kept"
                % (label, len(result["failed"])))
    if any_working(working):
        note_working(state, working, time.time())
    _, eof, touched = drain_stream(rt["stream"], state, working, time.time())
    if eof is not None:
        stream_lost(state, rt, eof)
    return info, touched


def connect(state, rt, stop):
    """(Re)connect in the only race-free order: start the stream -> prove it
    stays up -> apply the events queued so far -> sweep every session -> apply
    the snapshot -> replay the events queued during the sweep. Returns True
    with a seeded stream up, False when the attempt failed (a retry is
    scheduled with backoff and nothing was seeded)."""
    stream = rt["stream"] = start_stream()  # registered at once: never orphaned
    if stream is None or not stream_up(stream, stop):
        close_stream(stream)
        rt["stream"] = None
        rt["failures"] += 1
        rt["next_stream_start"] = time.time() + backoff_delay(rt["failures"])
        log("stream: not up (attempt %d); retry in %ds"
            % (rt["failures"], backoff_delay(rt["failures"])))
        return False
    if stop[0]:
        # SIGTERM during the probe: tear the healthy child down again rather
        # than log it up and go on to seed during shutdown.
        close_stream(stream)
        rt["stream"] = None
        return False
    log("stream: up")
    rt["stream"], rt["failures"] = stream, 0
    rt["resync_at"] = time.time() + RESYNC_SECONDS
    _, eof, _ = drain_stream(stream, state, rt["working"], time.time())
    if eof is not None:
        stream_lost(state, rt, eof)
        return False
    if stop[0]:
        return True
    run_sweep(state, rt, stop, "seed")
    return rt["stream"] is not None


def resync(state, rt, stop):
    """Periodic re-sync, in the same order, plus a drift check: a block the
    sweep says is gone although no event said so means the stream silently
    stopped delivering, so it is restarted to heal."""
    working = rt["working"]
    # The pre-sweep drain only hands over the stream's fate: what it touched
    # is ignored here, since only an event queued during the sweep proves the
    # stream is still delivering.
    _, eof, _ = drain_stream(rt["stream"], state, working, time.time())
    if eof is not None:
        stream_lost(state, rt, eof)  # ends the sweep before it starts
        return []
    before = set(working)
    _, seen = run_sweep(state, rt, stop, "resync")
    if rt["stream"] is None:  # the sweep saw eof and tore it down
        return []
    rt["resync_at"] = time.time() + RESYNC_SECONDS
    drift = [b for b in before if b not in working and b not in seen]
    if drift:
        log("resync: %d block(s) vanished without any event; restarting a stale stream"
            % len(drift))
        stream_lost(state, rt, "stale stream")
    return drift


def sleep_slices(total, stop, slice_s=0.5):
    """Sleep out `total` seconds in short slices, returning as soon as the stop
    flag is set, so SIGTERM never waits a whole tick."""
    deadline = time.time() + total
    while not stop[0]:
        left = deadline - time.time()
        if left <= 0:
            return
        time.sleep(min(slice_s, left))


# --- Runtime state and the loop ----------------------------------------------
# `rt` is loop-only state (never persisted). The working set is nested:
# working[block_id][record_id] = {state, app, msg, since}; a block counts as
# working while ANY of its records says `working`.

def new_runtime():
    return {"working": {}, "stream": None, "next_stream_start": 0.0,
            "failures": 0, "resync_at": None}


def persisted(state):
    """The state fields whose change is written to disk at once."""
    return (state["owned"], state["owned_until"], state["last_activity_source"])


def run_loop(state, rt, stop, dry_run, once):
    """The tick (TICK_SECONDS): stream management -> drain events -> grace
    bookkeeping -> desired_on -> Amphetamine. apply_amphetamine runs at once
    on the first tick and on every desired_on edge, otherwise on one tick in
    AMPH_EVERY_TICKS while a session is wanted or owned, and never when neither
    (apply_amphetamine itself is untouched; its no-op paths make this safe)."""
    working = rt["working"]
    tick, last_desired, last_heartbeat = 0, None, None
    saved, saved_ts, last_save = None, None, 0.0
    try:
        while not stop[0]:
            now = time.time()
            tick += 1
            if rt["stream"] is None:
                if now >= rt["next_stream_start"]:
                    connect(state, rt, stop)
            elif rt["resync_at"] is not None and now >= rt["resync_at"]:
                resync(state, rt, stop)
            if rt["stream"] is not None:
                _, eof, _ = drain_stream(rt["stream"], state, working, time.time())
                if eof is not None:
                    stream_lost(state, rt, eof)
            if stop[0]:
                break
            if any_working(working):
                note_working(state, working, time.time())
            now = time.time()
            desired_on = compute_desired_on(working, state["last_working_ts"], now)
            if desired_on != last_desired:
                log("activity: desired_on=%s (working_blocks=%d last_working=%s)"
                    % (desired_on, count_working(working),
                       _fmt_ts(state["last_working_ts"])))
            if tick == 1 or desired_on != last_desired \
                    or (tick % AMPH_EVERY_TICKS == 0 and (desired_on or state["owned"])):
                apply_amphetamine(state, amph_status(), desired_on, now, dry_run)
            last_desired = desired_on
            if not once and (last_heartbeat is None
                             or now - last_heartbeat >= HEARTBEAT_S):
                log("heartbeat: tick=%d working_blocks=%d owned=%s last_working=%s"
                    % (tick, count_working(working),
                       state["owned"], _fmt_ts(state["last_working_ts"])))
                last_heartbeat = now
            if not dry_run:
                view = persisted(state)
                if view != saved or (state["last_working_ts"] != saved_ts
                                     and time.time() - last_save >= STATE_WRITE_MIN_S):
                    save_state(state)
                    saved, saved_ts, last_save = view, state["last_working_ts"], time.time()
            if once:
                log("once: working_blocks=%d desired_on=%s"
                    % (count_working(working), desired_on))
                break
            sleep_slices(TICK_SECONDS, stop)
    finally:
        close_stream(rt["stream"])
        rt["stream"] = None


def _set_sigterm(stop):
    """Arm the SIGTERM handler (launchd's kickstart -k / bootout send it) to
    raise a plain flag; the loop exits through its cleanup. stop=None restores
    the default handler. A threading.Event is deliberately not used: set()
    takes a non-reentrant lock and can deadlock if the signal lands while the
    main thread holds it."""
    if stop is None:
        handler = signal.SIG_DFL
    else:
        def handler(signum, frame):
            stop[0] = True  # a plain flag: no lock, safe inside a signal handler
    try:
        signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):  # not the main thread, or unsupported
        return False
    return True


def _fmt_ts(ts):
    if ts is None:
        return "None"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + " (%.0f)" % ts


def _fmt_source(source):
    if not source:
        return "None"
    return "block=%s app=%s msg=%s" % (source.get("block_id"),
                                       source.get("app"), source.get("msg"))


# --- Subcommands ------------------------------------------------------------

def cmd_run(args):
    global _LOG_TO_FILE
    _LOG_TO_FILE = not args.dry_run
    state = load_state()
    rt = new_runtime()
    log("rex-keepawake starting: dry_run=%s once=%s owned=%s owned_until=%s "
        "last_working=%s"
        % (args.dry_run, args.once, state["owned"],
           _fmt_ts(state["owned_until"]), _fmt_ts(state["last_working_ts"])))
    stop = [False]
    _set_sigterm(stop)
    try:
        run_loop(state, rt, stop, args.dry_run, args.once)
    except KeyboardInterrupt:
        log("stopping (interrupted)")
    finally:
        _set_sigterm(None)
        close_stream(rt["stream"])  # SIGTERM path: the child is reaped here
        if not args.dry_run:
            save_state(state)
    log("rex-keepawake stopping%s" % (" (SIGTERM)" if stop[0] else ""))
    return 0


def cmd_status(args):
    """Read-only: nothing is written and Amphetamine is only queried."""
    state = load_state()
    now = time.time()
    sweeps = sweep_sessions()
    working = {}
    info = apply_sweep(working, sweeps, now, sweeps is not None)
    say("state file: %s (%s)" % (STATE_PATH, "present" if STATE_PATH.exists() else "missing"))
    say("owned: %s   owned_until: %s" % (state["owned"], _fmt_ts(state["owned_until"])))
    say("last_working: %s   last_activity_source: %s"
        % (_fmt_ts(state["last_working_ts"]),
           _fmt_source(state["last_activity_source"])))
    if sweeps is None:
        say("this sweep: rex ls failed")
    else:
        say("this sweep: sessions=%d failed=%d clean=%s working_blocks=%d"
            % (info["sessions"], info["failed"], info["clean"],
               count_working(working)))
    for label, result in sweeps or []:
        if not _sweep_valid(result):
            say("  session %s: sweep failed" % label)
    for block_id in sorted(working):
        for rec_id, rec in sorted(working[block_id].items()):
            say("  working: block=%s id=%r app=%s msg=%s since=%s"
                % (block_id, rec_id, rec["app"], rec["msg"], _fmt_ts(rec["since"])))
    if sweeps is not None and not any_working(working):
        say("note: no block reports working right now (only hooked harnesses report)")
    if any_working(working):
        state["last_working_ts"] = now
    desired_on = compute_desired_on(working, state["last_working_ts"], now)
    say("desired_on: %s" % desired_on)
    status = amph_status()
    decision = amph_decide(status, state["owned"], state["owned_until"], desired_on,
                            now, True)
    say("amphetamine: %s" % decision["note"])
    if status is not None and status.get("running"):
        say("  active=%s remaining=%ss trigger=%s"
            % (status["active"], status["remaining"], status["is_trigger"]))
    return 0


def launchctl(*args):
    return _run(["launchctl"] + list(args), LAUNCHCTL_TIMEOUT)


def cmd_install(args):
    domain = "gui/%d" % os.getuid()
    plist = build_plist(os.path.realpath(__file__))
    if args.dry_run:
        say("DRY-RUN would write %s: %s" % (PLIST_PATH, json.dumps(plist)))
        say("DRY-RUN would run: launchctl bootout %s/%s" % (domain, LABEL))
        say("DRY-RUN would run: launchctl bootstrap %s %s" % (domain, PLIST_PATH))
        return 0
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST_PATH, "wb") as fh:
        plistlib.dump(plist, fh, fmt=plistlib.FMT_XML)
    # An already-loaded agent is booted out first so this is idempotent; a
    # "not loaded" failure is the expected case on a fresh machine.
    launchctl("bootout", "%s/%s" % (domain, LABEL))
    proc = launchctl("bootstrap", domain, str(PLIST_PATH))
    if proc is None or proc.returncode != 0:
        say("launchctl bootstrap failed (exit=%s) %s"
            % (getattr(proc, "returncode", "n/a"), _short(getattr(proc, "stderr", ""))))
        return 1
    say("installed %s and loaded it in %s" % (PLIST_PATH, domain))
    return 0


def cmd_uninstall(args):
    domain = "gui/%d" % os.getuid()
    if args.dry_run:
        say("DRY-RUN would run: launchctl bootout %s/%s" % (domain, LABEL))
        say("DRY-RUN would remove %s" % PLIST_PATH)
        return 0
    launchctl("bootout", "%s/%s" % (domain, LABEL))  # not loaded is fine
    try:
        os.remove(PLIST_PATH)
    except FileNotFoundError:
        pass
    say("unloaded %s and removed %s" % (LABEL, PLIST_PATH))
    return 0


# --- Self-test --------------------------------------------------------------
def self_test():
    """Drive the pure functions through every state-machine transition,
    post-action commit rule, Program Status event and sweep edge case and
    stream lifecycle rule. Exits non-zero on failure."""
    import contextlib
    import tempfile
    import types

    global AUTO_LAUNCH, log
    passed = failed = 0

    def check(name, condition):
        nonlocal passed, failed
        if condition:
            passed += 1
        else:
            failed += 1
            say("FAIL: %s" % name)

    NOW = 1000000.0
    LIMIT = ROLL_MIN * 60 + OWNED_SLACK_S

    def running(active, remaining, trigger=False):
        return {"running": True, "active": active,
                "remaining": float(remaining), "is_trigger": trigger}

    ACTIVE = running(True, 300)
    INACTIVE = running(False, -3)
    NOT_RUNNING = {"running": False}

    def decide(status, owned=False, until=None, desired=False, allow=True):
        return amph_decide(status, owned, until, desired, NOW, allow)

    def no_action(result):
        return result["action"] is None

    # -- Amphetamine status reply parsing
    reply = parse_amph_reply("true, 24161, false")
    check("parse: live reply shape", reply is not None and reply["active"]
        and reply["remaining"] == 24161 and not reply["is_trigger"])
    reply = parse_amph_reply("{false, -3, false}")
    check("parse: not active", reply is not None and not reply["active"])
    reply = parse_amph_reply("{true, -1, true}")
    check("parse: trigger", reply is not None and reply["is_trigger"])
    check("parse: not active with remaining >= 0 is a query failure",
          parse_amph_reply("false, 300, false") is None)
    check("parse: not active with is_trigger is a query failure",
          parse_amph_reply("false, -3, true") is None)
    check("parse: non-numeric remaining", parse_amph_reply("true, abc, false") is None)
    check("parse: non-finite remaining", parse_amph_reply("true, nan, false") is None)
    for junk in ("", "true", "true, 1, false, 1", "error"):
        check("parse: junk %r" % junk, parse_amph_reply(junk) is None)

    # -- State machine, Section 4
    res = decide(None, owned=True, until=NOW + 500, desired=True)
    check("query failure -> no action, owned unchanged",
          no_action(res) and res["owned"] and res["owned_until"] == NOW + 500)
    res = decide(None, desired=True)
    check("query failure -> owned stays false", no_action(res) and not res["owned"])

    res = decide(NOT_RUNNING, owned=True, until=NOW + 500, desired=True)
    check("not running -> owned=false, launch",
          res["action"] == "launch" and not res["owned"] and res["owned_until"] is None)
    res = decide(NOT_RUNNING, owned=True, until=NOW + 500, desired=False)
    check("not running, no activity -> no launch", no_action(res) and not res["owned"])
    res = decide(NOT_RUNNING, owned=True, until=NOW + 500, desired=True, allow=False)
    check("not running, allow_launch=false -> no launch (no relaunch loop)",
          no_action(res) and not res["owned"])
    saved = AUTO_LAUNCH
    try:
        AUTO_LAUNCH = False
        check("not running, AUTO_LAUNCH off -> no launch",
              no_action(decide(NOT_RUNNING, desired=True)))
    finally:
        AUTO_LAUNCH = saved

    res = decide(INACTIVE, owned=True, until=NOW + 500, desired=True)
    check("not active -> start, owned=false",
          res["action"] == "start" and not res["owned"] and res["owned_until"] is None)
    res = decide(INACTIVE, owned=True, until=NOW + 500, desired=False)
    check("not active, no activity -> no action, owned cleared",
          no_action(res) and not res["owned"])

    res = decide(running(True, 30), desired=True)
    check("active, not owned -> no action (short manual session not renewed)",
          no_action(res) and not res["owned"] and res["owned_until"] is None)
    check("active, not owned, indefinite -> no action",
          no_action(decide(running(True, 0), desired=True)))
    check("active, not owned, trigger -> no action",
          no_action(decide(running(True, -1, True), desired=True)))
    check("active, not owned, long session -> no action",
          no_action(decide(running(True, 50000), desired=True)))

    def disowned(status, desired):
        res = decide(status, owned=True, until=NOW + 400, desired=desired)
        return no_action(res) and not res["owned"] and res["owned_until"] is None

    check("owned+trigger -> disown (desired_on)", disowned(running(True, -1, True), True))
    check("owned+trigger -> disown (desired_off)", disowned(running(True, -1, True), False))
    check("owned+remaining 0 (indefinite) -> disown", disowned(running(True, 0), False))
    check("owned+remaining -2 (until) -> disown", disowned(running(True, -2), True))
    check("owned+remaining > roll+slack -> disown", disowned(running(True, LIMIT + 1), False))
    res = decide(running(True, LIMIT), owned=True, until=NOW + LIMIT, desired=True)
    check("owned, remaining == roll+slack with matching owned_until is still ours -> keep",
          res["owned"] and no_action(res) and res["owned_until"] == NOW + LIMIT)
    # owned_until far in the future isolates the limit rule from the overshoot rule
    check("remaining > roll+slack -> disown even with no owned_until overshoot",
          decide(running(True, LIMIT + 1), owned=True, until=NOW + 10 ** 7,
                desired=False)["owned"] is False
          and no_action(decide(running(True, LIMIT + 1), owned=True, until=NOW + 10 ** 7, desired=True)))
    check("remaining == roll+slack -> still ours when no owned_until overshoot",
          decide(running(True, LIMIT), owned=True, until=NOW + 10 ** 7, desired=True)["owned"])

    overshoot = running(True, 600)
    res = decide(overshoot, owned=True, until=NOW + 100, desired=False)
    check("owned_until overshoot -> disown, blocking end",
          no_action(res) and not res["owned"] and res["owned_until"] is None)
    res = decide(overshoot, owned=True, until=NOW + 100, desired=True)
    check("owned_until overshoot -> disown, blocking renew", no_action(res) and not res["owned"])
    res = decide(running(True, 30), owned=True, until=NOW - 100, desired=True)
    check("owned_until overshoot with short remaining -> disown, blocking renew",
          no_action(res) and not res["owned"])
    res = decide(running(True, 300), owned=True, until=NOW + 300, desired=True)
    check("owned_until at limit is not an overshoot", res["owned"] and no_action(res))

    res = decide(running(True, 59), owned=True, until=NOW + 150, desired=True)
    check("renew when 0 < remaining < renew_within",
          res["action"] == "renew" and res["owned"] and res["owned_until"] == NOW + 150)
    res = decide(running(True, 1), owned=True, until=NOW + 70, desired=True)
    check("renew just before expiry", res["action"] == "renew" and res["owned"])
    res = decide(running(True, 59), owned=True, until=NOW + 150, desired=False)
    check("short remaining without activity -> end, not renew", res["action"] == "end")
    res = decide(running(True, 59.5), owned=True, until=NOW + 150, desired=True)
    check("fractional remaining below renew_within -> renew", res["action"] == "renew")
    res = decide(running(True, 60.0), owned=True, until=NOW + 360, desired=True)
    check("fractional remaining == renew_within -> keep", res["owned"] and no_action(res))
    res = decide(running(True, 60), owned=True, until=NOW + 360, desired=True)
    check("remaining == renew_within -> keep, no action",
          res["owned"] and no_action(res) and res["owned_until"] == NOW + 360)
    res = decide(running(True, 300), owned=True, until=NOW + 500, desired=True)
    check("remaining > renew_within -> keep, ownership unchanged",
          res["owned"] and no_action(res) and res["owned_until"] == NOW + 500)

    res = decide(running(True, 300), owned=True, until=NOW + 500, desired=False)
    check("end when desired_off", res["action"] == "end" and res["owned"])
    res = decide(running(True, 30), owned=True, until=NOW + 90, desired=False)
    check("end when desired_off with 0 < remaining < renew_within",
          res["action"] == "end")
    res = decide(running(True, 1), owned=True, until=NOW + 61, desired=False)
    check("end with 1 s remaining", res["action"] == "end")
    for status, desired in ((ACTIVE, True), (running(True, 30), True), (running(True, 30), False)):
        res = decide(status, desired=desired)
        check("never any action when active and owned=false (%s/%s)" % (status["remaining"], desired),
              no_action(res))

    # -- Post-action commit rules
    check("start: osascript failure keeps prior ownership",
          commit_after_start(False, ACTIVE, NOW) is None)
    commit = commit_after_start(True, running(True, 600), NOW)
    check("start: confirmed remaining -> owned until now+remaining",
          commit["owned"] and commit["owned_until"] == NOW + 600)
    check("start: remaining == roll+slack is still accepted",
          commit_after_start(True, running(True, LIMIT), NOW)["owned"])
    commit = commit_after_start(True, None, NOW)
    check("start: query failure -> owned for a full roll",
          commit["owned"] and commit["owned_until"] == NOW + ROLL_MIN * 60)
    commit = commit_after_start(True, NOT_RUNNING, NOW)
    check("start: app not running after start -> disown, not assumed",
          not commit["owned"] and commit["owned_until"] is None)
    for label, status in (("indefinite", running(True, 0)), ("trigger", running(True, -1, True)),
                        ("too long", running(True, LIMIT + 1)), ("inactive", INACTIVE)):
        commit = commit_after_start(True, status, NOW)
        check("start: unexpected %s session -> disown" % label,
              not commit["owned"] and commit["owned_until"] is None)
        check("start: %s disown warning names the queried status" % label,
              "running=%s active=%s is_trigger=%s remaining=%s"
              % (status["running"], status["active"], status["is_trigger"],
               status["remaining"]) in commit["note"])
    check("start: not-running disown warning names the queried status",
          "running=False" in commit_after_start(True, NOT_RUNNING, NOW)["note"])
    check("end: osascript failure keeps prior ownership",
          commit_after_end(False, True, NOW + 500) is None)
    commit = commit_after_end(True, True, NOW + 500)
    check("end: success -> owned=false", not commit["owned"] and commit["owned_until"] is None)

    # -- Post-launch status retry: the app may not be up on the first try
    def retried(replies, **kwargs):
        calls, sleeps = [], []
        status = amph_status_retry(
            query=lambda: (calls.append(1) or replies[min(len(calls) - 1, len(replies) - 1)]),
            sleep=sleeps.append, **kwargs)
        return status, len(calls), sleeps

    status, calls, sleeps = retried([{"running": False}, {"running": False}, ACTIVE],
                              require_running=True)
    check("post-launch retry: not running twice, then up -> running status",
          status == ACTIVE and calls == 3 and sleeps == [1.5, 1.5])
    status, calls, sleeps = retried([None, None, INACTIVE], require_running=True)
    check("post-launch retry: two failed queries, then up -> not-active status",
          status == INACTIVE and calls == 3)
    status, calls, sleeps = retried([{"running": False}, None, ACTIVE], require_running=True)
    check("post-launch retry: mixed not-running/failed replies keep retrying",
          status == ACTIVE and calls == 3)
    status, calls, sleeps = retried([{"running": False}, ACTIVE])
    check("default retry still stops at the first definite reply",
          status == {"running": False} and calls == 1 and not sleeps)
    status, calls, sleeps = retried([ACTIVE, INACTIVE], require_running=True)
    check("post-launch retry: already running on attempt 0 -> no waiting",
          status == ACTIVE and calls == 1 and not sleeps)
    status, calls, sleeps = retried([{"running": False}], require_running=True)
    check("post-launch retry: app never comes up -> not running after every attempt",
          status == {"running": False} and calls == 3 and len(sleeps) == 2)
    status, calls, sleeps = retried([None], require_running=True)
    check("post-launch retry: every query fails -> None",
          status is None and calls == 3)

    # -- Amphetamine scripts: the rolling session and the bare interval unit
    check("start script: bare interval:minutes (a quoted \"minutes\" fails in AppleScript)",
          "duration:%d, interval:minutes, displaySleepAllowed:true" % ROLL_MIN
          in amph_script("start") and '"minutes"' not in amph_script("start"))
    check("start script only ever asks for a ROLL_MIN-minute session",
          amph_script("start").startswith(
              'tell application "Amphetamine" to start new session with options')
          and str(ROLL_MIN) in amph_script("start"))
    check("end script ends the session", amph_script("end") == AMPH_END
          and amph_script("renew") == amph_script("start"))

    # -- State file, schema 2
    FRESH = {"version": 2, "last_working_ts": None, "last_activity_source": None,
             "owned": False, "owned_until": None}
    check("fresh state is schema 2 without any working set",
          default_state() == FRESH and "working" not in default_state())
    check("empty state object -> fresh, owned=false",
          sanitize_state({}) == FRESH)
    check("non-dict state -> owned=false", not sanitize_state([1, 2])["owned"])
    v1_file = {"version": 1, "owned": True, "owned_until": NOW + 600, "activity_ts": NOW,
               "hashes": {"block:a": {"h": "ab", "fg": "pi", "script": "", "argv0": "", "n": 5}},
               "last_activity_source": {"block_id": "block:a", "fg": "node"}}
    check("v1 state file -> start fresh, owned=false (the v1 session is left alone)",
          sanitize_state(v1_file) == FRESH)
    check("state without a version -> fresh, owned=false",
          sanitize_state({"owned": True, "owned_until": NOW + 600}) == FRESH)
    check("state with a string version -> fresh, owned=false",
          not sanitize_state({"version": "2", "owned": True,
                              "owned_until": NOW + 600})["owned"])
    check("owned=true without owned_until -> owned=false",
          not sanitize_state({"version": 2, "owned": True})["owned"])
    check("owned=true with None owned_until -> owned=false",
          not sanitize_state({"version": 2, "owned": True, "owned_until": None})["owned"])
    check("owned=true with string owned_until -> owned=false",
          not sanitize_state({"version": 2, "owned": True,
                              "owned_until": "123"})["owned"])
    check("owned=true with NaN owned_until -> owned=false",
          not sanitize_state({"version": 2, "owned": True,
                              "owned_until": float("nan")})["owned"])
    check("owned=true with bool owned_until -> owned=false",
          not sanitize_state({"version": 2, "owned": True, "owned_until": True})["owned"])
    state = sanitize_state({"version": 2, "owned": True, "owned_until": NOW + 600})
    check("valid ownership survives load",
          state["owned"] and state["owned_until"] == NOW + 600)
    check("last_working_ts is read back",
          sanitize_state({"version": 2, "last_working_ts": NOW})["last_working_ts"] == NOW)
    check("non-numeric last_working_ts -> never worked",
          sanitize_state({"version": 2, "last_working_ts": "x"})["last_working_ts"] is None)
    check("activity source is read back in its block/app/msg shape",
          sanitize_state({"version": 2, "last_activity_source": {
              "block_id": "block:a", "app": "pi", "msg": "task"}})["last_activity_source"]
          == {"block_id": "block:a", "app": "pi", "msg": "task"})
    check("non-dict source -> none",
          sanitize_state({"version": 2, "last_activity_source": "pi"})["last_activity_source"] is None)
    state = sanitize_state({"version": 2, "last_activity_source": {
        "block_id": "block:a", "app": "p\x1b]0;x\ni", "msg": "a\x07b\x7f c\td"}})
    check("control characters are stripped from a loaded source",
          state["last_activity_source"] == {"block_id": "block:a", "app": "p]0;x i",
                                             "msg": "ab c d"})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "nested" / "state.json"
        check("missing state file -> defaults", load_state(path) == FRESH)
        full = sanitize_state({"version": 2, "owned": True, "owned_until": NOW + 600,
                               "last_working_ts": NOW,
                               "last_activity_source": {"block_id": "block:a",
                                                        "app": "pi", "msg": "task"}})
        save_state(full, path)
        loaded = load_state(path)
        check("v2 state round-trips through an atomic save", loaded == full)
        data = json.loads(path.read_text(encoding="utf-8"))
        check("state file holds exactly the schema-2 fields (the working set is never persisted)",
              set(data) == {"version", "last_working_ts", "last_activity_source",
                            "owned", "owned_until"} and data["version"] == 2)
        check("atomic save leaves no temp file",
              [p.name for p in path.parent.iterdir()] == ["state.json"])
        path.write_text("{not json", encoding="utf-8")
        check("corrupt state file -> fresh defaults, owned=false",
              load_state(path) == FRESH)
        path.write_text(json.dumps(v1_file), encoding="utf-8")
        check("v1 state file on disk -> fresh, owned=false", load_state(path) == FRESH)
        path.write_text(json.dumps({"version": 2, "owned": True, "owned_until": None}),
                        encoding="utf-8")
        check("incomplete state file -> owned=false", not load_state(path)["owned"])

        # -- Log self-trim with hysteresis
        logs = Path(tmp) / "logs"
        logs.mkdir()
        log_path = logs / "app.log"
        # 4000 lines of 121 bytes = ~469 KB, above the 384 KB trim threshold
        log_path.write_bytes(b"".join(b"line-%05d %s\n" % (i, b"x" * 110) for i in range(4000)))
        check("log above the limit is trimmed", trim_log(log_path))
        size = log_path.stat().st_size
        data = log_path.read_bytes()
        check("log trimmed to ~keep bytes on a line boundary",
              0 < size <= 256 * 1024 + 121 and data.startswith(b"line-")
              and data.count(b"\n") == len(data.splitlines()))
        check("log is not trimmed again until it outgrows the limit",
              not trim_log(log_path) and log_path.stat().st_size == size)
        check("no temp file left beside the log",
              [p.name for p in logs.iterdir()] == ["app.log"])

    # -- Program Status events
    def changed(block_id, state, rec_id="", app="pi", msg="task"):
        return {"block_id": block_id, "name": STATUS_CHANGED, "session_id": "session:s",
                "payload": {"id": rec_id, "reason": "report",
                             "record": {"state": state, "app": app, "msg": msg,
                                        "effective_app": app,
                                        "owner": {"pid": 87332, "name": "node"}}}}

    def removed(block_id, *ids):
        recs = [{"id": i} for i in ids]
        return {"block_id": block_id, "name": STATUS_REMOVED, "session_id": "session:s",
                "payload": {"records": recs}}

    def held(app="pi", msg="task", since=NOW):
        return {"state": "working", "app": app, "msg": msg, "since": since}

    working = {}
    info = apply_status_event(working, changed("block:a", "working", "r1"), NOW)
    check("working report upserts the record under (block, record id)",
          working == {"block:a": {"r1": held()}} and info["changed"]
          and info["block_working"] and info["state"] == "working")
    info = apply_status_event(working, changed("block:a", "working", "r1"), NOW + 5)
    check("a repeated working report is not a change and keeps `since`",
          not info["changed"] and working["block:a"]["r1"]["since"] == NOW)
    info = apply_status_event(working, changed("block:a", "working", "r2", msg="other"), NOW + 5)
    check("a second working record joins the block",
          set(working["block:a"]) == {"r1", "r2"} and info["changed"])
    info = apply_status_event(working, changed("block:a", "done", "r2", msg="other"), NOW + 6)
    check("a secondary record going done removes only that record",
          info["changed"] and working == {"block:a": {"r1": held()}}
          and info["block_working"])
    info = apply_status_event(working, changed("block:a", "working", "r1", msg="next"), NOW + 7)
    check("a changed msg on a held record is a change with `since` preserved",
          info["changed"] and working["block:a"]["r1"] == held(msg="next"))

    for state_name in ("done", "idle", "blocked", "error", "clear"):
        working = {"block:b": {"": held()}}
        info = apply_status_event(working, changed("block:b", state_name, ""), NOW)
        check("%s report removes the record and then the block" % state_name,
              info["changed"] and working == {} and not info["block_working"])
    working = {"block:c": {"": held()}, "block:d": {"": held()}}
    apply_status_event(working, changed("block:c", "done", ""), NOW)
    check("a report on one block leaves other blocks alone", set(working) == {"block:d"})
    info = apply_status_event(working, changed("block:d", "done", "", app="other\x1b\nharness",
                                               msg="x" * 300 + "\x07"), NOW)
    check("app and msg are stripped of control characters and capped on ingest",
          info["app"] == "other harness" and info["msg"] == "x" * MSG_MAX)

    working = {"block:e": {"": held(), "x": held(msg="other")}}
    info = apply_status_event(working, removed("block:e", ""), NOW)
    check("removed with id=\"\" drops only that record, keeping the sibling working record",
          info["changed"] and working == {"block:e": {"x": held(msg="other")}}
          and info["block_working"])
    info = apply_status_event(working, removed("block:e", "x"), NOW)
    check("removed with a string id drops that record and then the empty block",
          info["changed"] and working == {} and not info["block_working"])
    for label, payload in (("missing", {}), ("empty", {"records": []}),
                           ("no string ids", {"records": [{"state": "done"}]}),
                           ("mixed ids", {"records": [{"id": ""}, 5]})):
        working = {"block:f": {"": held(), "x": held(msg="other")}}
        info = apply_status_event(working, {"block_id": "block:f", "name": STATUS_REMOVED,
                                            "payload": payload}, NOW)
        check("removed with a %s record list removes the whole block" % label,
              info["changed"] and working == {} and not info["block_working"])
    working = {"block:g": {"": held()}}
    info = apply_status_event(working, removed("block:g", "zzz"), NOW)
    check("removed naming an unknown record is not a change",
          not info["changed"] and working == {"block:g": {"": held()}})
    info = apply_status_event(working, removed("block:unknown", ""), NOW)
    check("removed for an unknown block is a no-op", not info["changed"] and working == {"block:g": {"": held()}})

    working = {"block:h": {"": held()}}
    for label, event in (("not a dict", "junk"), ("no block_id", {"name": STATUS_CHANGED, "payload": {}}),
                         ("empty block_id", changed("", "working")),
                         ("non-string block_id", {"block_id": 5, "name": STATUS_CHANGED, "payload": {}}),
                         ("no name", {"block_id": "block:h", "payload": {}}),
                         ("no payload", {"block_id": "block:h", "name": STATUS_CHANGED}),
                         ("non-dict payload", {"block_id": "block:h", "name": STATUS_CHANGED, "payload": 1}),
                         ("no record", {"block_id": "block:h", "name": STATUS_CHANGED, "payload": {"id": ""}}),
                         ("non-dict record", {"block_id": "block:h", "name": STATUS_CHANGED, "payload": {"record": "done"}}),
                         ("unknown name", {"block_id": "block:h", "name": "title_changed", "payload": {"record": {}}})):
        before = json.dumps(working, sort_keys=True)
        info = apply_status_event(working, event, NOW)
        check("malformed event (%s) is a no-op that does not throw" % label,
              info is None and json.dumps(working, sort_keys=True) == before)
    working = {}
    check("a changed report without a record id uses \"\" as its id",
          apply_status_event(working, {"block_id": "block:i", "name": STATUS_CHANGED,
                                  "payload": {"record": {"state": "working", "app": "pi"}}}, NOW) is not None
          and set(working) == {"block:i"})
    working = {}
    check("malformed events never leave an empty block entry behind",
          apply_status_event(working, {"block_id": "block:j", "name": STATUS_CHANGED,
                                  "payload": {"record": {"state": "done"}}}, NOW) is not None
          and working == {})

    # -- Sweeps
    def row(block_id, state="working", rec_id="", app="pi", msg="task"):
        return {"block_id": block_id, "id": rec_id, "state": state, "app": app, "msg": msg}

    def sweep(records, seen=None, failed=None, errors=0):
        return {"records": records, "seen": seen if seen is not None else sorted({r["block_id"] for r in records}),
                "failed": failed or [], "errors": errors}

    working = {}
    info = apply_sweep(working, [("Work", sweep([row("block:a"), row("block:a", rec_id="r2"),
                                                 row("block:b", "done"), row("block:c", "blocked")]))], NOW)
    check("sweep seeds every working record and nothing else",
          working == {"block:a": {"": held(), "r2": held()}}
          and info["clean"] and info["replaced"] == 1 and info["removed"] == [])
    working["block:old"] = {"": held()}
    info = apply_sweep(working, [("Work", sweep([row("block:a")]))], NOW + 1)
    check("a clean second sweep replaces the set: stale secondary record and vanished blocks pruned",
          working == {"block:a": {"": held()}} and info["clean"]
          and info["replaced"] == 1 and info["removed"] == ["block:old"])
    working = {"block:a": {"": held(), "r2": held()}}
    info = apply_sweep(working, [("Work", sweep([row("block:a")], errors=1, failed=["block:z"]))], NOW + 1)
    check("a failed-listed block elsewhere does not stop a clean_seen block being replaced",
          working == {"block:a": {"": held(since=NOW)}} and not info["clean"])
    working = {"block:old": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([]))], NOW)
    check("a clean sweep with no working records prunes vanished blocks",
          working == {} and info["clean"] and info["removed"] == ["block:old"])
    info = apply_sweep({"block:old": {"": held()}}, [], NOW, True)
    check("no sessions at all is a clean sweep and clears everything",
          info["clean"] and info["removed"] == ["block:old"])
    working = {"block:a": {"": held()}, "block:old": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([row("block:a")]))], NOW, False)
    check("ls_ok=False -> nothing replaced and nothing pruned", not info["clean"]
          and set(working) == {"block:a", "block:old"})
    working = {"block:stuck": {"": held(msg="stale")}}
    info = apply_sweep(working, [("Work", None)], NOW)
    check("a failed session keeps its blocks untouched", not info["clean"]
          and working == {"block:stuck": {"": held(msg="stale")}} and info["failed"] == 1)
    working = {"block:a": {"": held(msg="stale")}, "block:b": {"": held(msg="old")}}
    info = apply_sweep(working, [("Work", None), ("Other", sweep([row("block:b")]))], NOW)
    check("a failed session's blocks are never pruned while a healthy session's blocks update",
          not info["clean"] and working["block:a"][""]["msg"] == "stale"
          and working["block:b"] == {"": held(since=NOW)} and info["replaced"] == 1)
    working = {"block:a": {"": held(msg="stale")}, "block:b": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([row("block:b", "done")], seen=["block:b"])),
                               ("Other", None)], NOW)
    check("a cleanly queried block with no working records is removed (the other kept)",
          working == {"block:a": {"": held(msg="stale")}} and info["removed"] == ["block:b"])
    working = {"block:a": {"": held(msg="stale")}, "block:b": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([row("block:b")], seen=["block:a", "block:b"], errors=1,
                                                 failed=["block:a"]))], NOW)
    check("a block in a session's failed list is never replaced or pruned",
          working["block:a"][""]["msg"] == "stale" and "block:a" in working
          and working["block:b"] == {"": held(since=NOW)} and not info["clean"])
    info = apply_sweep(working, [("Work", {"records": {}, "seen": {}, "failed": {}, "errors": 0})], NOW)
    check("Lua empty tables ({}) are accepted for records/seen/failed as a clean sweep",
          info["clean"] and working == {}
          and sorted(info["removed"]) == ["block:a", "block:b"])
    working = {"block:a": {"": held()}, "block:b": {"": held()}}
    info = apply_sweep(working, [("Work", {"records": [row("block:a")], "seen": {}, "failed": {},
                                       "errors": 0})], NOW)
    check("only blocks in a clean sweep's `seen` are replaced; the rest count as vanished",
          info["clean"] and working == {})
    for label, result in (("boolean errors", sweep([], errors=False)),
                          ("string errors", sweep([], errors="1")),
                          ("missing errors", {"records": [], "seen": [], "failed": []})):
        working = {"block:old": {"": held()}}
        info = apply_sweep(working, [("Work", result)], NOW)
        check("malformed %s is not clean -> no vanished-block pruning" % label,
              not info["clean"] and working == {"block:old": {"": held()}}
              and info["failed"] == 0)
    for label, result in (("records as a dict", {"records": {"block:a": row("block:a")}, "seen": [], "failed": [], "errors": 0}),
                          ("seen as a dict", {"records": [], "seen": {"block:a": 1}, "failed": [], "errors": 0}),
                          ("failed as a dict", {"records": [], "seen": [], "failed": {"block:a": 1}, "errors": 0}),
                          ("missing seen", {"records": [], "failed": [], "errors": 0}),
                          ("a list", [1, 2]), ("a string", "junk")):
        working = {"block:old": {"": held()}}
        info = apply_sweep(working, [("Work", result)], NOW)
        check("malformed sweep (%s) is a failed session -> nothing pruned" % label,
              not info["clean"] and working == {"block:old": {"": held()}} and info["failed"] == 1)
    working = {"block:old": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([{"block_id": 5, "id": "", "state": "working"}]))], NOW)
    check("an unreadable row makes the sweep unclean (no pruning)", not info["clean"]
          and working == {"block:old": {"": held()}})
    info = apply_sweep(working, [("Work", sweep([row("block:new", rec_id=7, app="claude", msg="build")]))], NOW + 5)
    check("rows with odd ids/apps are normalized: non-string id -> \"\", app/msg cleaned",
          info["clean"] and working["block:new"][""] == held(app="claude", msg="build", since=NOW + 5))
    working = {"block:a": {"": held(since=NOW)}}
    info = apply_sweep(working, [("Work", sweep([row("block:a")]))], NOW + 300)
    check("an unchanged record keeps its original `since` across a sweep",
          working["block:a"][""]["since"] == NOW and info["replaced"] == 0)

    # -- desired_on and the grace window
    working = {"block:a": {"": held()}}
    check("a working block -> desired_on", compute_desired_on(working, None, NOW))
    check("a working block wins over a stale last_working_ts",
          compute_desired_on(working, NOW - 10 ** 6, NOW))
    check("empty within IDLE_AFTER_S of the last working report -> desired_on",
          compute_desired_on({}, NOW - IDLE_AFTER_S, NOW))
    check("empty just past IDLE_AFTER_S -> not desired_on",
          not compute_desired_on({}, NOW - IDLE_AFTER_S - 0.5, NOW))
    check("never worked -> not desired_on", not compute_desired_on({}, None, NOW))
    check("non-numeric last_working_ts -> not desired_on",
          not compute_desired_on({}, "x", NOW))
    check("clock moved back -> still desired_on", compute_desired_on({}, NOW + 50, NOW))
    check("an empty inner table is not activity",
          not compute_desired_on({"block:a": {}}, None, NOW))

    @contextlib.contextmanager
    def quiet():
        """The stream tests log; keep that out of the test output."""
        global log
        real = log
        log = lambda msg: None
        try:
            yield
        finally:
            log = real

    def drain_into(stream_queue, working, state, now):
        fake = types.SimpleNamespace(queue=stream_queue)
        return drain_stream(fake, state, working, now)

    state = sanitize_state({"version": 2})
    q = queue.Queue()
    q.put(("event", changed("block:a", "working")))
    q.put(("event", changed("block:a", "done")))
    q.put(("event", {"block_id": None, "name": "title_changed"}))
    working = {}
    with quiet():
        working_seen, eof, touched = drain_into(q, working, state, NOW)
    check("short turn (working and done in one drain) still refreshes last_working_ts",
          working_seen and working == {} and state["last_working_ts"] == NOW
          and touched == {"block:a"} and eof is None)
    check("short turn -> on for the grace window, off after it",
          compute_desired_on(working, state["last_working_ts"], NOW + IDLE_AFTER_S)
          and not compute_desired_on(working, state["last_working_ts"], NOW + IDLE_AFTER_S + 1))
    check("a working event records its block/app/msg as the source",
          state["last_activity_source"] == {"block_id": "block:a", "app": "pi", "msg": "task"})
    state = sanitize_state({"version": 2})
    working = {}
    check("an empty queue drains to nothing", drain_into(queue.Queue(), {}, state, NOW) == (False, None, set()))
    q = queue.Queue()
    q.put(("event", changed("block:a", "working")))
    q.put(("warn", "malformed event line: {"))
    q.put(("eof", "stdout closed"))
    working = {}
    with quiet():
        working_seen, eof, _ = drain_into(q, working, state, NOW)
    check("typed queue hand-off: event, warn and eof all arrive from one drain",
          working_seen and eof == "stdout closed" and set(working) == {"block:a"})
    check("EOF clears the working set at once and refreshes the grace window",
          drop_working(state, working, NOW + 1) == 1 and working == {}
          and state["last_working_ts"] == NOW + 1
          and compute_desired_on(working, state["last_working_ts"], NOW + 1 + IDLE_AFTER_S))
    check("...and the grace expires IDLE_AFTER_S after the EOF",
          not compute_desired_on(working, state["last_working_ts"], NOW + 2 + IDLE_AFTER_S))
    state = sanitize_state({"version": 2, "last_working_ts": NOW})
    check("clearing an already empty set preserves last_working_ts",
          drop_working(state, {}, NOW + 1) == 0 and state["last_working_ts"] == NOW)

    # A turn longer than the window: the tick keeps last_working_ts current, so
    # the final `done` gets the full window.
    state = sanitize_state({"version": 2})
    working = {}
    apply_status_event(working, changed("block:a", "working"), NOW)
    note_working(state, working, NOW)
    for minutes in range(1, 6):
        note_working(state, working, NOW + minutes * 60)
    apply_status_event(working, changed("block:a", "done"), NOW + 300)
    check(">120 s turn: tick refreshes keep last_working_ts current, so done gets full grace",
          state["last_working_ts"] == NOW + 300
          and compute_desired_on(working, state["last_working_ts"], NOW + 300 + IDLE_AFTER_S)
          and not compute_desired_on(working, state["last_working_ts"], NOW + 301 + IDLE_AFTER_S))
    state = sanitize_state({"version": 2})
    working = {}
    apply_sweep(working, [("Work", sweep([row("block:a")]))], NOW)
    if any_working(working):
        note_working(state, working, NOW)
    check("startup seed refreshes last_working_ts and fills in the source",
          state["last_working_ts"] == NOW
          and state["last_activity_source"] == {"block_id": "block:a", "app": "pi", "msg": "task"})
    note_working(state, working, NOW + 5)  # the next tick: the block still works
    apply_status_event(working, changed("block:a", "done"), NOW + 10)
    check("a seeded block going done right after still gets the full grace",
          working == {}
          and compute_desired_on(working, state["last_working_ts"], NOW + 5 + IDLE_AFTER_S)
          and not compute_desired_on(working, state["last_working_ts"], NOW + 6 + IDLE_AFTER_S))
    check("note_working: ...never overwrites a source that a working event recorded",
          note_source(state, "block:b", "pi", "other")
          and not note_working(state, {"block:a": {"": held()}}, NOW + 6)
          and state["last_activity_source"] == {"block_id": "block:b", "app": "pi", "msg": "other"}
          and state["last_working_ts"] == NOW + 6)
    state = default_state()
    check("note_working: ...but fills the source in while it is unset",
          note_working(state, {"block:b": {"": held(msg="other")}, "block:a": {"": held()}}, NOW)
          and state["last_activity_source"] == {"block_id": "block:a", "app": "pi", "msg": "task"}
          and not note_working(state, {"block:a": {"": held()}}, NOW + 5))
    check("note_source: an unchanged source is not a change, a new one is",
          not note_source(state, "block:a", "pi", "task")
          and note_source(state, "block:b", "pi", "other")
          and state["last_activity_source"] == {"block_id": "block:b", "app": "pi", "msg": "other"})

    # -- Stream backoff, probe and reader thread (no Rex needed)
    check("backoff: 10 s doubling to the 60 s cap",
          [backoff_delay(n) for n in (1, 2, 3, 4, 5, 9, 10 ** 9)] == [10, 20, 40, 60, 60, 60, 60])
    check("backoff: a zero attempt count still waits one step", backoff_delay(0) == STREAM_BACKOFF_S)

    def fake_stream(lines):
        proc = types.SimpleNamespace(stdout=iter(lines))
        return types.SimpleNamespace(proc=proc, queue=queue.Queue(), dead=False)

    stream = fake_stream([])
    sleeps, clock_now = [], [0.0]

    def tick():
        clock_now[0] += 0.1
        return clock_now[0]
    with quiet():
        up = stream_up(stream, [False], sleep=sleeps.append, clock=tick)
    check("a stream that stays up is confirmed after STREAM_PROBE_S",
          up and not stream.dead and len(sleeps) > 1
          and STREAM_PROBE_S <= clock_now[0] <= STREAM_PROBE_S + 0.2)

    def die(seconds):
        sleeps.append(seconds)
        stream.dead = True
    sleeps.clear()
    stream = fake_stream([])
    check("a stream that dies during the probe is reported dead",
          not stream_up(stream, [False], sleep=die) and len(sleeps) == 1)
    sleeps.clear()
    check("the stop flag ends the probe without sleeping",
          stream_up(fake_stream([]), [True], sleep=sleeps.append) and not sleeps)

    def wire(name, payload, block_id="block:a", event_type="block_event"):
        """One `rex events` line as Rex sends it: session_event -> block_event."""
        return json.dumps({"type": "session_event", "payload": {
            "session_id": "session:s",
            "event": {"type": event_type, "payload": {
                "block_id": block_id, "name": name, "payload": payload}}}}) + "\n"

    lines = [wire("title_changed", {"title": "program_status in a title"}),
             "{not json program_status\n", "junk\n",
             json.dumps({"type": "client_joined", "payload": {}}) + "\n",
             wire("session_destroyed", {}, event_type="session_destroyed"),
             wire(STATUS_CHANGED, {"id": "", "reason": "report",
                                  "record": {"state": "working", "app": "pi", "msg": "task"}}),
             wire(STATUS_REMOVED, {"records": [{"id": ""}]}),
             wire(STATUS_CHANGED, {"id": "",
                                  "record": {"state": "done", "app": "pi", "msg": "task"}})]
    fake = fake_stream(lines)
    _read_stream(fake)
    check("reader: only status events, one warning and a final eof reach the queue",
          [m[0] for m in list(fake.queue.queue)] == ["warn", "event", "event", "event", "eof"]
          and fake.dead)
    msgs = list(fake.queue.queue)
    check("reader: events carry block, name and payload",
          msgs[1][1] == {"block_id": "block:a", "name": STATUS_CHANGED, "session_id": "session:s",
                         "payload": {"id": "", "reason": "report",
                                     "record": {"state": "working", "app": "pi", "msg": "task"}}}
          and msgs[2][1]["name"] == STATUS_REMOVED and msgs[3][1]["name"] == STATUS_CHANGED)
    check("reader: the malformed line is reported without its newline", msgs[0][1].startswith(
        "malformed event line: {not json program_status (1 malformed"))

    class Boom:
        def __iter__(self):
            return self

        def __next__(self):
            raise OSError("pipe gone")

    fake = types.SimpleNamespace(proc=types.SimpleNamespace(stdout=Boom()),
                                 queue=queue.Queue(), dead=False)
    _read_stream(fake)
    check("reader: a read error still emits eof from finally", fake.dead
          and list(fake.queue.queue) == [("eof", "read error: pipe gone")])
    fake = fake_stream(["{bad program_status\n"] * 250)
    _read_stream(fake)
    warns = [m for m in list(fake.queue.queue) if m[0] == "warn"]
    check("reader: malformed-line warnings are throttled (first %d, then 1 in 100)"
          % WARN_LIMIT, len(warns) == WARN_LIMIT + 2 and list(fake.queue.queue)[-1][0] == "eof")

    flag = [False]
    armed = _set_sigterm(flag)
    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    check("SIGTERM handler raises a plain flag", armed and flag == [True])
    _set_sigterm(None)
    state = sanitize_state({"version": 2})
    rt = new_runtime()
    rt["working"]["block:a"] = {"": held()}
    with quiet():
        stream_lost(state, rt, "stdout closed")
    check("stream loss clears working, keeps the grace and schedules a backoff retry",
          rt["working"] == {} and state["last_working_ts"] > NOW and rt["stream"] is None
          and rt["next_stream_start"] > 0 and rt["failures"] == 1
          and rt["resync_at"] is None)
    check("sleep_slices returns at once when stopped", sleep_slices(5, [True]) is None)

    # -- Sweeps with no session list: `rex ls` failed or the stop flag cut
    #    sweep_sessions short; apply_sweep must neither crash nor prune.
    working = {"block:old": {"": held()}, "block:a": {"": held()}}
    for ls_ok in (False, True):
        info = apply_sweep(working, None, NOW, ls_ok)
        check("apply_sweep: a None sweep (ls_ok=%s) replaces and prunes nothing" % ls_ok,
              working == {"block:old": {"": held()}, "block:a": {"": held()}}
              and not info["clean"] and info["sessions"] == 0
              and info["replaced"] == 0 and info["removed"] == [])
    working = {"block:old": {"": held()}, "block:b": {"": held(msg="old")}}
    info = apply_sweep(working, [("Work", sweep([row("block:b")], seen=["block:b", 5],
                                                   failed=[{"id": 7}]))], NOW)
    check("sweep: non-string seen/failed entries (an unhashable one too) make it unclean; the readable blocks still update",
          not info["clean"] and "block:old" in working
          and working["block:b"] == {"": held(since=NOW)} and info["replaced"] == 1)
    working = {"block:a": {"": held()}}
    info = apply_sweep(working, [("Work", sweep([row("block:a")], seen=["block:a"],
                                                   failed=["block:a", 5]))], NOW)
    check("sweep: an unreadable failed entry keeps its (valid) block from being replaced",
          not info["clean"] and working["block:a"][""]["since"] == NOW and info["replaced"] == 0)

    check("_clean also strips the C1 control characters",
          _clean("a\x9bb\x85c") == "abc" and _clean("x\x7fy\x80z") == "xyz")
    check("_clean keeps printable non-ASCII text (only DEL and C1 go)",
          _clean("v2 \u2014 caf\u00e9 \u2192 ok") == "v2 \u2014 caf\u00e9 \u2192 ok"
          and _clean("\u65e5\u672c\u8a9e") == "\u65e5\u672c\u8a9e"
          and _clean("a\x7fb\x80c\x9fd\xb0e") == "abcd\xb0e"
          and _clean("rex-keepawake v2 \u2014 event-driven")
          == "rex-keepawake v2 \u2014 event-driven")
    info = apply_status_event({"block:k": {"": held()}}, changed("block:k", "done\n"), NOW)
    check("a report's state is cleaned before it is logged or compared",
          info["state"] == "done" and info["changed"])

    class Pipe:
        def __init__(self, lines):
            self.lines, self.closed = lines, False

        def __iter__(self):
            return iter(self.lines)

        def close(self):
            self.closed = True
    pipe = Pipe([wire(STATUS_CHANGED, {"id": "", "record": {"state": "working"}})])
    fake = types.SimpleNamespace(proc=types.SimpleNamespace(stdout=pipe),
                                 queue=queue.Queue(), dead=False)
    _read_stream(fake)
    check("reader: the pipe's stdout is closed when the reader ends",
          pipe.closed and fake.dead and list(fake.queue.queue)[-1] == ("eof", "stdout closed"))

    # -- Orchestration: connect, resync and the tick loop. Everything that
    #    reaches Rex, Amphetamine, the clock or the state file is replaced.
    real_time = time

    def fake_stream():
        return types.SimpleNamespace(queue=queue.Queue(), dead=False, proc=None,
                                      thread=None)

    class Clock:
        """time.time / time.sleep / time.strftime for one loop: the clock
        advances only when the loop sleeps, so minutes take no wall time."""

        def __init__(self, start):
            self.now, self.sleeps, self.on_sleep = start, [], None

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.sleeps.append(seconds)
            self.now += seconds
            if self.on_sleep is not None:
                self.on_sleep()

        def strftime(self, fmt, ts=None):
            return real_time.strftime(fmt, ts)

    @contextlib.contextmanager
    def patched(**names):
        """Swap module globals (the clock, Rex and Amphetamine calls)."""
        real = {name: globals()[name] for name in names}
        globals().update(names)
        try:
            yield
        finally:
            globals().update(real)

    def fake_time(clock):
        return types.SimpleNamespace(time=clock.time, sleep=clock.sleep,
                                     strftime=clock.strftime,
                                     localtime=real_time.localtime)

    # connect(): the probe, the failure path and the stop flag
    state, rt, clock, stream = default_state(), new_runtime(), Clock(NOW), fake_stream()
    rt["failures"] = 2
    closes, sweeps = [], []
    with quiet(), patched(time=fake_time(clock), start_stream=lambda: stream,
                          close_stream=lambda s: closes.append(s),
                          sweep_sessions=lambda stop=None: sweeps.append(1) or []):
        up = connect(state, rt, [False])
    check("connect: a stream up for the whole probe resets failures and schedules the resync",
          up and rt["stream"] is stream and rt["failures"] == 0
          and clock.now - NOW >= STREAM_PROBE_S
          and rt["resync_at"] == clock.now + RESYNC_SECONDS
          and sweeps == [1] and not closes)

    state, rt, clock, stream = default_state(), new_runtime(), Clock(NOW), fake_stream()
    rt["failures"] = 2
    clock.on_sleep = lambda: setattr(stream, "dead", True)
    sweeps = []
    with quiet(), patched(time=fake_time(clock), start_stream=lambda: stream,
                          close_stream=lambda s: closes.append(s),
                          sweep_sessions=lambda stop=None: sweeps.append(1) or []):
        up = connect(state, rt, [False])
    check("connect: a stream that dies in the probe is reaped, counts a failure and seeds nothing",
          not up and rt["stream"] is None and rt["failures"] == 3
          and rt["next_stream_start"] == clock.now + backoff_delay(3)
          and rt["resync_at"] is None and not rt["working"] and closes[-1] is stream
          and sweeps == [])
    rt["failures"], sweeps, closes = 2, [], []
    with quiet(), patched(rex_binary=lambda: None,
                          close_stream=lambda s: closes.append(s),
                          sweep_sessions=lambda stop=None: sweeps.append(1) or []):
        up = connect(state, rt, [False])
    check("connect: no rex binary is a failed attempt with no child and no seed",
          not up and rt["stream"] is None and rt["failures"] == 3
          and rt["next_stream_start"] > 0 and sweeps == []
          and rt["resync_at"] is None and not rt["working"])

    state, rt, clock, stream, stop = (default_state(), new_runtime(), Clock(NOW),
                                        fake_stream(), [False])
    clock.on_sleep = lambda: stop.__setitem__(0, True)
    with quiet(), patched(time=fake_time(clock), start_stream=lambda: stream,
                          close_stream=lambda s: closes.append(s),
                          sweep_sessions=lambda stop=None: sweeps.append(1) or []):
        up = connect(state, rt, stop)
    check("connect: the stop flag raised during the probe tears the healthy child down again",
          up is False and rt["stream"] is None and rt["failures"] == 0
          and rt["resync_at"] is None and closes[-1] is stream and sweeps == [])

    ls, sw = [], []
    stop = [False]

    def cut_short(session_id):
        sw.append(session_id)
        stop[0] = True
        return sweep([])
    with patched(rex_ls=lambda: ls.append(1) or [("s", "S"), ("t", "T")],
                 rex_sweep=cut_short):
        stopped = sweep_sessions([True])
        ls_before = len(ls)
        half = sweep_sessions(stop)
    check("sweep_sessions: a set stop flag returns None before any rex ls",
          stopped is None and ls_before == 0)
    check("sweep_sessions: the stop flag raised mid-sweep cuts it short (None)",
          half is None and sw == ["s"] and len(ls) == 1)

    # resync(): the stream's fate, drift and the self-heal
    def resync_setup(pre=(), during_sweep=None):
        state, rt, stream, clock = default_state(), new_runtime(), fake_stream(), Clock(NOW)
        state["last_working_ts"], rt["failures"] = NOW - 500, 0
        rt["working"]["block:a"], rt["stream"] = {"": held()}, stream
        rt["resync_at"], closes, sweeps = NOW + 300, [], []
        for msg in pre:
            stream.queue.put(msg)

        def fake_sweep_sessions(stop=None):
            sweeps.append(1)
            return during_sweep(stream) if during_sweep is not None else []
        with quiet(), patched(time=fake_time(clock),
                              close_stream=lambda s: closes.append(s),
                              sweep_sessions=fake_sweep_sessions):
            drift = resync(state, rt, [False])
        return state, rt, stream, clock, closes, sweeps, drift

    state, rt, stream, clock, closes, sweeps, drift = resync_setup(
        pre=[("eof", "stdout closed")])
    check("resync: an eof queued before the sweep tears the stream down without sweeping",
          drift == [] and not sweeps and closes == [stream] and rt["stream"] is None
          and rt["resync_at"] is None and rt["working"] == {} and rt["failures"] == 1)
    check("resync: ...after refreshing the grace window for what was working",
          state["last_working_ts"] == NOW
          and compute_desired_on({}, state["last_working_ts"], NOW + IDLE_AFTER_S))

    empty = [("Work", sweep([]))]
    state, rt, stream, clock, closes, sweeps, drift = resync_setup(
        during_sweep=lambda stream: empty)
    check("resync: a block the sweep dropped with no event during the sweep is drift -> stale stream torn down",
          drift == ["block:a"] and closes == [stream] and rt["stream"] is None
          and rt["resync_at"] is None and rt["working"] == {} and rt["failures"] == 1)
    state, rt, stream, clock, closes, sweeps, drift = resync_setup(
        pre=[("event", changed("block:a", "working"))],
        during_sweep=lambda stream: empty)
    check("resync: an event from before the sweep does not mask drift found after it",
          drift == ["block:a"] and rt["stream"] is None and rt["resync_at"] is None)

    def done_during_sweep(stream):
        stream.queue.put(("event", changed("block:a", "done")))
        return empty
    state, rt, stream, clock, closes, sweeps, drift = resync_setup(during_sweep=done_during_sweep)
    check("resync: an event queued during the sweep explains the change: no drift, stream kept",
          drift == [] and rt["stream"] is stream and not closes
          and rt["resync_at"] == NOW + RESYNC_SECONDS and rt["failures"] == 0
          and sweeps == [1])
    def eof_during_sweep(stream):
        stream.queue.put(("eof", "stdout closed"))
        return [("Work", sweep([row("block:a")]))]
    state, rt, stream, clock, closes, sweeps, drift = resync_setup(during_sweep=eof_during_sweep)
    check("resync: an eof queued during the sweep tears the stream down: no drift, no resync, no bogus list",
          drift == [] and sweeps == [1] and closes == [stream] and rt["stream"] is None
          and rt["resync_at"] is None and rt["working"] == {} and rt["failures"] == 1
          and state["last_working_ts"] == NOW)
    state, rt, stream, clock, closes, sweeps, drift = resync_setup(
        during_sweep=lambda stream: None)
    check("resync: a sweep cut short by the stop flag changes nothing and keeps the stream",
          drift == [] and rt["working"] == {"block:a": {"": held()}}
          and rt["stream"] is stream and rt["resync_at"] == NOW + RESYNC_SECONDS)

    # run_loop(): the Amphetamine cadence, --once and SIGTERM
    def drive(state, connect_mock, ticks, ctx, once=False, dry_run=True,
              hook=None, real_sleep=False, stop_sleep=0):
        """Run run_loop on a fake clock with `connect_mock` in place of
        connect() and every other outward call recorded. `hook(tick)` runs
        just before tick `tick` (from the second) for ticks - 1 ticks, then
        the stop flag ends the loop. With real_sleep the real sleep_slices runs
        and the stop flag is raised during sleep number stop_sleep."""
        rt = new_runtime()
        clock = Clock(NOW)
        rec = types.SimpleNamespace(rt=rt, clock=clock, amph=[], resync=[], saved=[],
                                   closes=[], connects=[], stream=fake_stream(),
                                   stop=[False])
        ctx.rec = rec

        def amph(s, status, desired_on, now, dr):
            rec.amph.append((len(clock.sleeps) + 1, desired_on, s["owned"]))

        def fake_resync(s, r, st):
            rec.resync.append(len(clock.sleeps) + 1)
            r["resync_at"] = clock.now + RESYNC_SECONDS
            return []

        def fake_sleep(total, stop, slice_s=0.5):
            clock.sleeps.append(total)
            clock.now += total
            if len(clock.sleeps) >= ticks:
                stop[0] = True
            elif hook is not None:
                hook(len(clock.sleeps) + 1, rec)

        if real_sleep:
            sleeps = []

            def on_sleep():
                sleeps.append(1)
                if len(sleeps) >= stop_sleep:
                    rec.stop[0] = True
            clock.on_sleep = on_sleep
        with quiet(), patched(time=fake_time(clock), connect=connect_mock,
                              resync=fake_resync, apply_amphetamine=amph,
                              amph_status=lambda: NOT_RUNNING,
                              save_state=lambda s: rec.saved.append(1),
                              close_stream=lambda s: rec.closes.append(1)
                              if s is not None else None,
                              sleep_slices=sleep_slices if real_sleep else fake_sleep):
            run_loop(state, rt, rec.stop, dry_run, once)
        return rec

    def no_server(state, rt, stop):
        """The server is down: nothing is seeded and a backoff retry is set."""
        rec = ctx.rec
        rt["stream"], rt["failures"] = None, rt["failures"] + 1
        rt["next_stream_start"] = rec.clock.now + backoff_delay(rt["failures"])
        rec.connects.append(len(rec.clock.sleeps) + 1)
        return False

    def seeded(state, rt, stop):
        """A healthy stream with one block seeded as working."""
        rec = ctx.rec
        rec.connects.append(len(rec.clock.sleeps) + 1)
        rt["stream"], rt["failures"] = rec.stream, 0
        rt["resync_at"] = rec.clock.now + 10  # the resync falls due on tick 3
        rt["working"]["block:a"] = {"": held()}
        return True

    ctx = types.SimpleNamespace()
    state = default_state()
    rec = drive(state, no_server, 30, ctx)
    check("loop: apply_amphetamine runs on the first tick although connect() failed (desired_on false)",
          rec.amph == [(1, False, False)] and rec.connects[0] == 1)
    check("loop: with nothing working and nothing owned Amphetamine is left alone after tick 1",
          rec.amph == [(1, False, False)] and rec.rt["working"] == {}
          and state["last_working_ts"] is None and not state["owned"] and not rec.saved)
    check("loop: a failed connect is retried after its backoff (10, 20, 40, 60 s)",
          rec.connects == [1, 3, 7, 15, 27])

    state = default_state()
    state["last_working_ts"] = NOW
    rec = drive(state, no_server, 30, ctx)
    check("loop: apply_amphetamine runs on the first tick although connect() failed (desired_on true)",
          rec.amph[0] == (1, True, False) and rec.connects == [1, 3, 7, 15, 27])
    check("loop: then every AMPH_EVERY_TICKS-th tick while desired_on, and at once on the falling edge",
          [t for t, d, o in rec.amph] == [1] + list(range(3, 25, 3)) + [26]
          and rec.amph[-1][1] is False and len(rec.amph) == 1 + 8 + 1)

    def edges(tick, rec):
        if tick == 5:  # the block reports done before this tick's drain
            rec.stream.queue.put(("event", changed("block:a", "done")))
        elif tick == 32:  # and another block starts working
            rec.stream.queue.put(("event", changed("block:b", "working")))
    rec = drive(default_state(), seeded, 40, ctx, hook=edges)
    expected = [(1, True)] + [(t, True) for t in range(3, 28, 3)] \
        + [(29, False), (32, True), (33, True), (36, True), (39, True)]
    check("loop: seeded -> running every 3rd tick -> done: grace -> edge off at once",
          [(t, d) for t, d, o in rec.amph] == expected)
    check("loop: the resync runs when its time comes (tick 3) and the state file is never written under dry-run",
          rec.resync == [3] and not rec.saved)

    state = sanitize_state({"version": 2, "owned": True, "owned_until": NOW + 600})
    rec = drive(state, no_server, 12, ctx)
    check("loop: an owned session keeps the every-3rd-tick check going with desired_on false",
          rec.amph == [(t, False, True) for t in (1, 3, 6, 9, 12)])

    rec = drive(default_state(), seeded, 5, ctx, once=True)
    check("loop: --once evaluates once (seeded: desired_on true), never sleeps and closes the stream",
          rec.amph == [(1, True, False)] and rec.clock.sleeps == [] and rec.closes == [1]
          and rec.rt["stream"] is None)
    rec = drive(default_state(), no_server, 5, ctx, once=True)
    check("loop: --once with the server down still evaluates once (desired_on false)",
          rec.amph == [(1, False, False)] and rec.clock.sleeps == [])
    rec = drive(default_state(), no_server, 5, ctx, once=True, dry_run=False)
    check("loop: --once for real persists the state exactly once",
          rec.amph == [(1, False, False)] and rec.saved == [1] and rec.clock.sleeps == [])

    rec = drive(default_state(), no_server, 0, ctx, real_sleep=True, stop_sleep=20)
    check("SIGTERM during a tick's sleep: the loop exits without reconnecting (a retry was due)",
          rec.connects == [1] and len(rec.clock.sleeps) == 20 and not rec.closes)
    rec = drive(default_state(), seeded, 0, ctx, real_sleep=True, stop_sleep=20)
    check("SIGTERM during a tick's sleep: ...without a resync sweep; the child is reaped on the way out",
          rec.connects == [1] and rec.resync == [] and len(rec.clock.sleeps) == 20
          and rec.closes == [1] and rec.rt["stream"] is None)

    # -- Install plist and embedded Lua
    data = plistlib.dumps(build_plist("/repo/rex-keepawake.py", "/Users/x"), fmt=plistlib.FMT_XML)
    pl = plistlib.loads(data)
    check("plist: pinned interpreter and subcommand",
          pl["ProgramArguments"] == ["/usr/bin/python3", "/repo/rex-keepawake.py", "run"])
    check("plist: label, RunAtLoad, KeepAlive",
          pl["Label"] == LABEL and pl["RunAtLoad"] is True and pl["KeepAlive"] is True)
    check("plist: separate expanded launchd log paths",
          pl["StandardOutPath"] == "/Users/x/Library/Logs/rex-keepawake.stdout.log"
          and pl["StandardErrorPath"] == "/Users/x/Library/Logs/rex-keepawake.stderr.log")
    check("embedded Lua sweeps program_status and returns rows, seen, failed and errors",
          'method = "program_status"' in LUA_SWEEP
          and "return {records = out, seen = seen, failed = failed, errors = errors}" in LUA_SWEEP)

    say("self-test: %d passed, %d failed" % (passed, failed))
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="rex-keepawake",
        description="Keep the Mac awake via Amphetamine while Rex sessions are busy.")
    parser.add_argument("command", nargs="?", default="run",
                        choices=("run", "status", "install", "uninstall", "self-test"),
                        help="run is the default")
    parser.add_argument("--dry-run", action="store_true",
                        help="no state file, no log file, no Amphetamine changes; "
                             "print the commands instead")
    parser.add_argument("--once", action="store_true",
                        help="start the stream, seed once, decide and exit")
    args = parser.parse_args(argv)
    if args.command == "self-test":
        return self_test()
    if args.command == "status":
        return cmd_status(args)
    if args.command == "install":
        return cmd_install(args)
    if args.command == "uninstall":
        return cmd_uninstall(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
