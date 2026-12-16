#!/usr/bin/python3
"""rex-keepawake.py - keep the Mac awake via Amphetamine while Rex sessions are busy.

A busy agent redraws its terminal every frame; an idle one does not. Every
POLL_SECONDS this daemon hashes the visible tail of every terminal block in
every Rex session (through the Rex API, so it works for any harness) and
treats a block as active when its hash changes. While any block has been
active within the last IDLE_AFTER_S seconds, it holds a rolling ROLL_MIN-minute
Amphetamine session, renewing it as needed. Once everything is quiet it ends
its own session and lets the Mac sleep.

It only ever ends or replaces a session it started itself (tracked in the
state file as owned/owned_until), so a manual or Trigger Amphetamine session
is never touched.

Terminal content is never logged or stored - only block ids, hashes, process
names and session labels leave the Rex API.

Subcommands:
  run            the loop (default)
  status         print state, desired_on and the last activity source (read-only)
  install        write and load the ~/Library/LaunchAgents agent
  uninstall      unload the agent and remove its plist
  self-test      exercise the pure decision functions

Flags (accepted with or without an explicit `run`):
  --dry-run      no state file, no log file, no Amphetamine changes; prints the
                commands it would run instead
  --once         same as --cycles 1
  --cycles N     run N cycles then exit (default: until killed)

Must run on the system Python (/usr/bin/python3, 3.9): no match statements,
no `X | Y` unions.
"""

import argparse
import json
import math
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

# --- Config -----------------------------------------------------------------

POLL_SECONDS = 15
IDLE_AFTER_S = 120
ROLL_MIN = 10
RENEW_WITHIN_S = 60
OWNED_SLACK_S = 120
# Mirrors of the literals in LUA_POLL below (self-test checks they agree).
MAX_BYTES = 65536
TAIL_BYTES = 16384
BLOB_MAX = 131072
AUTO_LAUNCH = True
# Always-animating TUIs that would otherwise defeat idle sleep.
IGNORE_FG = ("top", "htop", "btop", "glances", "watch", "tail", "zenith",
             "s-tui", "rexdeck")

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

# --- Embedded Lua poll script ----------------------------------------------
# One `rex do` per session. Rex embeds Lua 5.1 (IEEE doubles), hashes the live
# tail via blob_read, and omits any block whose calls fail rather than
# fabricating a hash. Method kwargs must nest in args={}.

LUA_POLL = r'''
local sid = rex.args.session_id
local v = rex.call("session.view", {session_id = sid})
local out = {}
local errors = 0
for _, w in ipairs(v.windows or {}) do
  for _, l in ipairs(w.layers or {}) do
    for _, b in ipairs(l.blocks or {}) do
      local fg, script, argv0 = "", "", ""
      local ok_p, p = pcall(rex.call, "block.method",
        {session_id = sid, block_id = b.block_id, method = "process", args = {}})
      if ok_p and p and p.foreground then
        fg = p.foreground.name or ""
        script = p.foreground.script or ""
        argv0 = p.foreground.argv0 or ""
      end
      local ok_f, f = pcall(rex.call, "block.method",
        {session_id = sid, block_id = b.block_id, method = "format", args = {max_bytes = 65536}})
      if not ok_p or not ok_f or not f then
        errors = errors + 1  -- omit block entirely; never fabricate a hash
      else
        local c
        if f.eof then
          c = f.content or ""
        elseif f.id and f.total then
          -- fetch the live tail so output at the bottom is visible
          local ok_b, bl = pcall(rex.call, "block.method",
            {session_id = sid, block_id = b.block_id, method = "blob_read",
             args = {id = f.id, offset = math.max(0, f.total - 16384), max_bytes = 131072}})
          if not ok_b or not bl or bl.data == nil then
            errors = errors + 1
            c = nil
          else
            c = tostring(f.total) .. "\0" .. bl.data
          end
        else
          errors = errors + 1
        end
        if c ~= nil then
          -- Lua 5.1-safe hash: 65599 * (2^32-1) + 255 < 2^48 << 2^53
          local h = 2166136261
          for i = 1, #c do h = (h * 65599 + string.byte(c, i)) % 4294967296 end
          out[b.block_id] = {h = string.format("%x", h), fg = fg,
                             script = script, argv0 = argv0, n = #c}
        end
      end
    end
  end
end
return {blocks = out, errors = errors}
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

def default_state():
    return {"version": 1, "hashes": {}, "activity_ts": None,
            "last_activity_source": None, "owned": False, "owned_until": None}


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _text(value):
    return value if isinstance(value, str) else ""


def sanitize_state(obj):
    """Fail-safe view of a parsed state file: anything missing or malformed
    drops to its default, and owned=true without a finite owned_until is
    never trusted (owned=false)."""
    state = default_state()
    if not isinstance(obj, dict):
        return state
    hashes = obj.get("hashes")
    if isinstance(hashes, dict):
        for block_id, ent in hashes.items():
            if isinstance(block_id, str) and isinstance(ent, dict) \
                    and isinstance(ent.get("h"), str):
                state["hashes"][block_id] = {
                    "h": ent["h"], "fg": _text(ent.get("fg")),
                    "script": _text(ent.get("script")),
                    "argv0": _text(ent.get("argv0")),
                    "n": ent.get("n") if _is_number(ent.get("n")) else 0}
    if _is_number(obj.get("activity_ts")):
        state["activity_ts"] = float(obj["activity_ts"])
    src = obj.get("last_activity_source")
    if isinstance(src, dict):
        state["last_activity_source"] = {
            "block_id": _text(src.get("block_id")),
            "fg": _text(src.get("fg")),
            "session_label": _text(src.get("session_label"))}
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


# --- Pure: activity decision -----------------------------------------------

def is_ignored(fg, script, argv0):
    """IGNORE_FG matches the foreground name or the basename of the script or
    argv0, ignoring any leading '-' (e.g. login shells report '-bash')."""
    for value in (fg, script, argv0):
        name = _text(value).rsplit("/", 1)[-1].lstrip("-")
        if name in IGNORE_FG:
            return True
    return False


def evaluate_activity(prev_hashes, session_polls, ls_ok, now):
    """Compare one cycle's poll results against the previous hashes.

    session_polls: [(session_label, result)] where result is None (the poll
    failed) or {blocks: {block_id: {h, fg, script, argv0, n}}, errors: <int>}.
    Returns (hashes, events, clean): the new hash table, the activity events
    (first observation of a block is not an event), and `clean`, which is True
    only when `rex ls` and every session poll succeeded with errors == 0.
    Stale hashes are pruned only on a clean cycle; a block omitted because of
    a poll error keeps its previous hash entry (no activity, no deletion).
    A session that reports errors still contributes the blocks the Lua script
    did return: one failing block must not silence its healthy neighbours.
    """
    hashes = dict(prev_hashes)
    events = []
    clean = bool(ls_ok)
    seen = set()
    for label, result in session_polls:
        if not isinstance(result, dict) or not isinstance(result.get("blocks"), dict):
            clean = False
            continue
        errors = result.get("errors", 0)
        # Only a number equal to 0 is a clean count (a bare False is not).
        if not _is_number(errors) or errors != 0:
            clean = False
        for block_id, ent in result["blocks"].items():
            if not isinstance(block_id, str) or not isinstance(ent, dict) \
                    or not isinstance(ent.get("h"), str):
                clean = False
                continue
            seen.add(block_id)
            prev = hashes.get(block_id)
            if prev is not None and prev.get("h") != ent["h"] \
                    and not is_ignored(ent.get("fg"), ent.get("script"), ent.get("argv0")):
                events.append({"block_id": block_id, "fg": _text(ent.get("fg")),
                                "session_label": label})
            hashes[block_id] = {"h": ent["h"], "fg": _text(ent.get("fg")),
                                 "script": _text(ent.get("script")),
                                 "argv0": _text(ent.get("argv0")),
                                 "n": ent.get("n") if _is_number(ent.get("n")) else 0}
    if clean:
        for block_id in [b for b in hashes if b not in seen]:
            del hashes[block_id]
    return hashes, events, clean


def compute_desired_on(activity_ts, now):
    """The Mac should stay awake while any activity happened within IDLE_AFTER_S."""
    return _is_number(activity_ts) and now - activity_ts <= IDLE_AFTER_S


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


def rex_poll(session_id):
    """The Lua poll result for one session, or None if it failed. `rex do`
    can report errors on stdout with exit 0, so only valid JSON counts."""
    argv = [rex_binary(), "do", "-s", session_id, "--autostart=false",
            "--args", json.dumps({"session_id": session_id}), "--json",
            "-e", LUA_POLL]
    proc = _run(argv, REX_TIMEOUT) if argv[0] else None
    if proc is None or proc.returncode != 0:
        log("session %s: poll failed (exit=%s) %s"
            % (session_id, getattr(proc, "returncode", "n/a"),
               _short(getattr(proc, "stderr", "")) or "timed out"))
        return None
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict) or not isinstance(result.get("blocks"), dict):
        log("session %s: poll returned no readable block table %s"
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
            '{duration:%d, interval:"minutes", displaySleepAllowed:true}' % ROLL_MIN)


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


def run_cycle(state, dry_run):
    """One poll -> compare -> decide -> act -> persist cycle."""
    now = time.time()
    before = dict(state["hashes"])
    sessions = rex_ls()
    polls = [(label, rex_poll(session_id)) for session_id, label in sessions] \
        if sessions is not None else []
    hashes, events, clean = evaluate_activity(before, polls, sessions is not None, now)
    state["hashes"] = hashes
    for label, result in polls:
        if not isinstance(result, dict):
            log("session %s: poll failed; hashes kept, no activity recorded" % label)
        elif result.get("errors"):
            log("session %s: %s block(s) omitted by poll errors; their hashes kept"
                % (label, result["errors"]))
    for event in events:
        log("activity: block=%s fg=%s session=%s"
            % (event["block_id"], event["fg"], event["session_label"]))
    if events:
        state["activity_ts"] = now
        state["last_activity_source"] = events[-1]
    pruned = [block_id for block_id in before if block_id not in hashes]
    if pruned:
        log("pruned %d stale block hash(es)" % len(pruned))
    desired_on = compute_desired_on(state["activity_ts"], now)
    log("cycle: sessions=%d blocks=%d activity_events=%d poll_clean=%s desired_on=%s"
        % (len(polls), len(hashes), len(events), clean, desired_on))
    apply_amphetamine(state, amph_status(), desired_on, now, dry_run)
    if not dry_run:
        save_state(state)


def _fmt_ts(ts):
    if ts is None:
        return "None"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + " (%.0f)" % ts


def _fmt_source(source):
    if not source:
        return "None"
    return "block=%s fg=%s session=%s" % (source.get("block_id"),
                                              source.get("fg"),
                                              source.get("session_label"))


# --- Subcommands ------------------------------------------------------------

def cmd_run(args):
    global _LOG_TO_FILE
    _LOG_TO_FILE = not args.dry_run
    cycles = 1 if args.once else args.cycles
    state = load_state()
    log("rex-keepawake starting: dry_run=%s cycles=%s owned=%s owned_until=%s "
        "tracked_blocks=%d"
        % (args.dry_run, cycles or "unlimited", state["owned"],
          _fmt_ts(state["owned_until"]), len(state["hashes"])))
    done = 0
    last_heartbeat = None
    try:
        while not cycles or done < cycles:
            now = time.time()
            if last_heartbeat is None or now - last_heartbeat >= HEARTBEAT_S:
                log("heartbeat: cycle=%d tracked_blocks=%d owned=%s last_activity=%s"
                    % (done + 1, len(state["hashes"]), state["owned"],
                      _fmt_ts(state["activity_ts"])))
                last_heartbeat = now
            run_cycle(state, args.dry_run)
            done += 1
            if cycles and done >= cycles:
                break
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        log("stopping (interrupted)")
    log("rex-keepawake stopping after %d cycle(s)" % done)
    return 0


def cmd_status(args):
    """Read-only: nothing is written and Amphetamine is only queried."""
    state = load_state()
    now = time.time()
    sessions = rex_ls()
    polls = [(label, rex_poll(session_id)) for session_id, label in sessions] \
        if sessions is not None else []
    hashes, events, clean = evaluate_activity(state["hashes"], polls,
                                               sessions is not None, now)
    say("state file: %s (%s)" % (STATE_PATH, "present" if STATE_PATH.exists() else "missing"))
    say("owned: %s   owned_until: %s" % (state["owned"], _fmt_ts(state["owned_until"])))
    say("tracked blocks: %d   activity_ts: %s   last_activity_source: %s"
        % (len(state["hashes"]), _fmt_ts(state["activity_ts"]),
          _fmt_source(state["last_activity_source"])))
    say("this poll: sessions=%d blocks=%d activity_events=%d poll_clean=%s"
        % (len(polls), len(hashes), len(events), clean))
    for event in events:
        say("  activity: block=%s fg=%s session=%s"
            % (event["block_id"], event["fg"], event["session_label"]))
    for label, result in polls:
        if not isinstance(result, dict):
            say("  session %s: poll failed" % label)
    if not state["hashes"]:
        say("note: no earlier observations on record, so this poll only recorded hashes;"
            " activity shows once a block's hash changes between two polls")
    desired_on = compute_desired_on(state["activity_ts"], now) or bool(events)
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
    post-action commit rule and activity edge case. Exits non-zero on failure."""
    import tempfile

    global AUTO_LAUNCH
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

    # -- State file fail-safety
    check("empty state object -> owned=false", not sanitize_state({})["owned"])
    check("non-dict state -> owned=false", not sanitize_state([1, 2])["owned"])
    check("owned=true without owned_until -> owned=false",
          not sanitize_state({"owned": True})["owned"])
    check("owned=true with None owned_until -> owned=false",
          not sanitize_state({"owned": True, "owned_until": None})["owned"])
    check("owned=true with string owned_until -> owned=false",
          not sanitize_state({"owned": True, "owned_until": "123"})["owned"])
    check("owned=true with NaN owned_until -> owned=false",
          not sanitize_state({"owned": True, "owned_until": float("nan")})["owned"])
    state = sanitize_state({"owned": True, "owned_until": NOW + 600})
    check("valid ownership survives load", state["owned"] and state["owned_until"] == NOW + 600)
    state = sanitize_state({"hashes": {"block:a": {"h": "ab", "n": 5}, 5: {},
                                   "block:b": "junk", "block:c": {}}})
    check("hash table keeps only well-formed entries",
          list(state["hashes"]) == ["block:a"])
    state = sanitize_state({"activity_ts": NOW, "last_activity_source": {"block_id": "block:a", "fg": "pi"}})
    check("activity source is read back",
          state["activity_ts"] == NOW and state["last_activity_source"]["block_id"] == "block:a")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "nested" / "state.json"
        check("missing state file -> defaults", load_state(path) == default_state())
        full = sanitize_state({"owned": True, "owned_until": NOW + 600,
                               "hashes": {"block:a": {"h": "ab", "fg": "pi"}},
                               "activity_ts": NOW})
        save_state(full, path)
        loaded = load_state(path)
        check("state round-trips through an atomic save",
              loaded["owned"] and loaded["owned_until"] == NOW + 600
              and loaded["hashes"]["block:a"]["h"] == "ab"
              and loaded["activity_ts"] == NOW)
        check("atomic save leaves no temp file",
              [p.name for p in path.parent.iterdir()] == ["state.json"])
        path.write_text("{not json", encoding="utf-8")
        check("corrupt state file -> defaults, owned=false",
              load_state(path) == default_state())
        path.write_text(json.dumps({"owned": True, "owned_until": None}), encoding="utf-8")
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

    # -- Activity decision, Section 5
    def entry(h, fg="pi", script="", argv0=""):
        return {"h": h, "fg": fg, "script": script, "argv0": argv0, "n": 1}

    def poll(*entries, errors=0):
        return {"blocks": dict(entries), "errors": errors}

    hashes, events, clean = evaluate_activity({}, [("s", poll(("block:a", entry("1"))))], True, NOW)
    check("first observation records the hash but is not activity",
          not events and clean and hashes["block:a"]["h"] == "1")
    prev = {"block:a": entry("1")}
    hashes, events, clean = evaluate_activity(prev, [("Work", poll(("block:a", entry("2"))))], True, NOW)
    check("changed hash -> activity with block, fg and session label",
          clean and len(events) == 1 and events[0] == {"block_id": "block:a", "fg": "pi", "session_label": "Work"}
          and hashes["block:a"]["h"] == "2")
    hashes, events, clean = evaluate_activity(prev, [("Work", poll(("block:a", entry("1"))))], True, NOW)
    check("unchanged hash -> no activity", not events)
    for name, fg, script, argv0 in (("fg", "top", "", ""),
                                  ("script", "python3.13", "/Users/x/bin/rexdeck", ""),
                                  ("argv0", "", "", "-htop")):
        hashes, events, clean = evaluate_activity(
            prev, [("Work", poll(("block:a", entry("2", fg, script, argv0))))], True, NOW)
        check("changed hash on an ignored identity (%s) -> no activity, hash updated" % name,
              not events and hashes["block:a"]["h"] == "2")
    prev = {"block:a": entry("1"), "block:b": entry("5")}
    hashes, events, clean = evaluate_activity(
        prev, [("Work", poll(("block:b", entry("5")), errors=1))], True, NOW)
    check("error-omitted block keeps its previous hash, no activity, not pruned",
          not events and hashes["block:a"] == prev["block:a"] and not clean)
    hashes, events, clean = evaluate_activity(
        prev, [("Work", poll(("block:b", entry("6")), errors=1))], True, NOW)
    check("healthy block in an errors=1 session: changed hash -> activity, new hash recorded",
          clean is False
          and events == [{"block_id": "block:b", "fg": "pi", "session_label": "Work"}]
          and hashes["block:b"]["h"] == "6" and hashes["block:a"] == prev["block:a"])
    hashes, events, clean = evaluate_activity(
        {"block:a": entry("1"), "block:b": entry("6")},
        [("Work", poll(("block:b", entry("6")), errors=1))], True, NOW)
    check("healthy block in an errors=1 session: unchanged hash -> no activity",
          clean is False and not events and set(hashes) == {"block:a", "block:b"})
    for label, result in (("boolean errors", {"blocks": {}, "errors": False}),
                          ("string errors", {"blocks": {}, "errors": "1"})):
        hashes, events, clean = evaluate_activity(
            {"block:old": entry("1")}, [("Work", result)], True, NOW)
        check("malformed %s is not a clean count -> no pruning" % label,
              not clean and "block:old" in hashes)
    hashes, events, clean = evaluate_activity(
        {"block:old": entry("1")}, [("Work", poll())], True, NOW)
    check("errors=0 with no blocks -> clean", clean and set(hashes) == set())
    hashes, events, clean = evaluate_activity(
        prev, [("Work", poll(("block:a", entry("1")), ("block:b", entry("9"))))], True, NOW)
    check("clean poll keeps current hashes", clean and set(hashes) == {"block:a", "block:b"})
    stale = {"block:old": entry("1")}
    hashes, events, clean = evaluate_activity(stale, [("Work", poll(("block:new", entry("1"))))], True, NOW)
    check("stale hash pruned when every session succeeds with errors=0",
          clean and set(hashes) == {"block:new"})
    hashes, events, clean = evaluate_activity(stale, [("Work", poll(errors=1))], True, NOW)
    check("no pruning when a poll reports errors", "block:old" in hashes and not clean)
    hashes, events, clean = evaluate_activity(stale, [("Work", None)], True, NOW)
    check("no pruning when a session poll fails", "block:old" in hashes and not clean)
    hashes, events, clean = evaluate_activity(stale, [("Work", poll())], False, NOW)
    check("no pruning when rex ls failed", "block:old" in hashes and not clean)

    check("ignore: fg top", is_ignored("top", "", ""))
    check("ignore: script basename rexdeck under python3.13",
          is_ignored("python3.13", "/Users/x/bin/rexdeck", ""))
    check("ignore: argv0 with leading dash", is_ignored("", "", "-htop"))
    check("ignore: s-tui", is_ignored("s-tui", "", ""))
    check("ignore: watch via script", is_ignored("", "/usr/bin/watch", ""))
    check("not ignored: login shell argv0", not is_ignored("", "", "-bash"))
    for fg, script, argv0 in (("bash", "", ""), ("pi", "", ""), ("nvim", "", ""),
                            ("htopx", "", ""), ("", "/usr/bin/topper", "")):
        check("not ignored: %s %s %s" % (fg, script, argv0), not is_ignored(fg, script, argv0))

    check("activity now -> desired_on", compute_desired_on(NOW, NOW))
    check("activity IDLE_AFTER_S ago -> still desired_on",
          compute_desired_on(NOW - IDLE_AFTER_S, NOW))
    check("activity just past IDLE_AFTER_S -> not desired_on",
          not compute_desired_on(NOW - IDLE_AFTER_S - 0.5, NOW))
    check("no activity ever -> not desired_on", not compute_desired_on(None, NOW))
    check("non-numeric activity_ts -> not desired_on", not compute_desired_on("x", NOW))
    check("clock moved back -> still desired_on", compute_desired_on(NOW + 50, NOW))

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
    check("embedded Lua mirrors MAX_BYTES/TAIL_BYTES/BLOB_MAX",
          "max_bytes = %d" % MAX_BYTES in LUA_POLL and "f.total - %d" % TAIL_BYTES in LUA_POLL
          and "max_bytes = %d" % BLOB_MAX in LUA_POLL)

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
    parser.add_argument("--once", action="store_true", help="same as --cycles 1")
    parser.add_argument("--cycles", type=int, default=0, metavar="N",
                        help="run N cycles then exit (0 = until killed)")
    args = parser.parse_args(argv)
    if args.cycles < 0:
        parser.error("--cycles must be 0 or more")
    if args.once and args.cycles not in (0, 1):
        parser.error("--once and --cycles cannot both be given")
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
