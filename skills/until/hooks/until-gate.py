#!/usr/bin/env python3
"""Stop-hook gate for the /until skill (goal loops with deterministic checks).

v2: in addition to the v1 single goal/check, a state file may define a phase
DAG, a claim ledger, and an approval queue. The gate stays a deterministic
evaluator — no LLM judges anything here.

Reads the Stop hook JSON on stdin. If an active /until state file exists for
this session, evaluates the ACTIVE phase's check command:
  - exit 0 and more phases remain -> block with an "advance" message (no try
    burned) so the model continues into the next phase
  - exit 0 and nothing remains    -> allow the stop, clean up, notify
  - nonzero                       -> block (decision:block) until the phase's
                                     try budget is exhausted

Extras, all deterministic:
  - claims: load-bearing statements with a verify_cmd are re-run when stale
    before a phase is allowed to complete; a failing claim blocks the advance.
  - flake retry: if a failing check's output matches a known flake pattern
    (~/.claude/until/flake-patterns.txt, one regex per line, # comments), the
    check is re-run once immediately without burning a try.
  - same-error hint: a failure identical to the previous one appends an
    escalation instruction (change approach / tier up / park), so the model
    does not grind the same fix.
  - approvals: open questions of type "approval" (blocking=false by default)
    never park the loop; they are surfaced on every message so the human can
    run them asynchronously. Plain questions still park as in v1.
  - check integrity: the first time a phase is evaluated, its check command
    and the content hash of every local script it invokes are pinned in
    ~/.claude/until/pins/<session>.json (outside the state file, so a re-arm
    cannot reset them). A later change to the command or a pinned script
    fails the check unless an amend_log entry for that phase is newer than
    the pin; an amend that drops every live probe (curl, ssh, gh, test
    runners...) for a local file read additionally needs "user_approved".
  - waiting_on: entries {"id", "what", "since", "max_wait_s"} without
    "done_at" mean a background agent owns the work. The stop is allowed
    without running the check or burning a try; past max_wait_s (default 2h)
    the gate blocks (bounded) so the model checks on the agent. Replaces the
    "INTERNAL WAIT" questions orchestrators used to fake this with.
  - parked/waiting notices are shown only when the set of open items
    changes, not on every stop (3134 repeated one notice 14 times).
  - route logging: a phase with a delegated "tier" cannot complete until
    routing-stats.jsonl holds a "finish" row for it (written by
    ticket-flow/log-route.py), so routing data cannot silently go missing.

  - broken checks: exit 126/127 (not executable / command not found) means
    the judge could not run. No try is burned; the gate asks for the check
    to be fixed, at most 3 times, then keeps the loop un-evaluated.
  - context budget: the gate reads the session's context size from the
    transcript (hook input "transcript_path"). At a phase boundary over the
    soft limit (150k) it requires a handoff note and a fresh context
    (subagent, or release the loop); over the hard limit (200k, then every
    further 10k) it blocks once per level, also in sessions with no loop
    armed and on stops that would otherwise pass (waiting, parked, met).
    The step is small on purpose: auto-compaction runs at about 217k, so a
    100k step meant one notice per session and then a compaction.
    UNTIL_CTX_SOFT / UNTIL_CTX_HARD / UNTIL_CTX_STEP override;
    UNTIL_CTX_DISABLE=1 turns it off.
  - handoff without a loop: when the hard budget fires in a session with no
    loop armed, the block tells the model to write the handoff note and a
    "handoff_only" state file (no check). That makes the stop below release
    the session and lets auto-clear type /clear plus "continue <ticket>" (or
    "continue from handoff <note>" for non-ticket work), so cutting a big
    context no longer depends on a loop having been armed.
  - sweep: at most once an hour, any stop expires other sessions' state files
    whose lease ran out (they used to expire only on their own session's next
    stop, which a finished session never has), and prunes old pins, context
    markers, handoff notes and nudge markers.
  - handoff: a state with "handoff" set is released — stops pass, nothing is
    checked, lease 7 days — until a fresh session adopts it (ticket-nudge
    moves the state file when the user says "continue <ticket>").
  - wait probes and idle: a waiting_on entry may carry "probe_cmd" (the
    wait ends when it exits 0) and "expect_s"; idling longer than the
    prompt-cache lifetime (UNTIL_CACHE_TTL_S, default 3600:
    sessions run with the 1-hour cache) over the soft
    context limit asks for a handoff first, once per wait.

  - misnamed state: a Write/Edit by this session to a state file named for
    another id (a scratchpad id, the previous session's id from a handoff
    note or summary) is never read by the gate, so the loop silently never
    runs. The gate scans the transcript tail for such writes: a non-UUID
    name is moved to this session; anything else blocks once with the fix.
  - auto-clear retry: a session that still stops after its auto-clear fired
    was not cleared (the typer found a turn running, or the user was
    typing). The gate re-fires it up to 3 times, then says so once.

  - watcher guard (watch_guard.py): a final message that asks for a login, a
    plug-in, an unlock or a stored key while no background wait covers it is
    blocked once per user prompt, loop or no loop. UNTIL_WATCH_GUARD=0 turns
    it off.

State files live in ~/.claude/until/state/<session_id>.json (_fallback.json
when the in-session skill could not determine its session id). Set
UNTIL_STATE_DIR to override the directory (used by tests).
"""
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time

STATE_DIR = os.environ.get(
    "UNTIL_STATE_DIR", os.path.expanduser("~/.claude/until/state"))
LOG_PATH = os.path.join(os.path.dirname(STATE_DIR), "log.jsonl")
FLAKE_PATTERNS_PATH = os.path.join(
    os.path.dirname(STATE_DIR), "flake-patterns.txt")
PINS_DIR = os.path.join(os.path.dirname(STATE_DIR), "pins")
ROUTING_PATH = os.environ.get(
    "UNTIL_ROUTING_PATH",
    os.path.join(os.path.dirname(STATE_DIR), "routing-stats.jsonl"))
MAX_AGE_SECONDS = 24 * 3600
PARKED_MAX_AGE_SECONDS = 7 * 24 * 3600  # open decisions can take days
OUTPUT_TAIL_CHARS = 1200
CLAIM_MAX_AGE_SECONDS = 3600      # re-verify load-bearing claims older than this
CLAIMS_PER_RUN = 3                # at most this many claim re-checks per stop
CLAIM_TIMEOUT_DEFAULT = 30
TOTAL_BUDGET_SECONDS = 150        # stay under the Stop-hook timeout
SELF_TIERS = (None, "", "self", "none")   # phases the orchestrator did itself
ROUTE_LOG_MAX_NAGS = 2            # then let the phase complete, logged
WAIT_DEFAULT_SECONDS = 2 * 3600   # background agent presumed stuck after this
WAIT_OVERDUE_MAX_NAGS = 2
# Context budget. Every turn re-reads the whole conversation, so a session's
# cost per turn is its context size. Soft = cut at the next phase boundary;
# hard = cut now; past hard, one more notice per further step.
CTX_SOFT = int(os.environ.get("UNTIL_CTX_SOFT", 150_000))
CTX_HARD = int(os.environ.get("UNTIL_CTX_HARD", 200_000))
CTX_STEP = int(os.environ.get("UNTIL_CTX_STEP", 10_000))
CTX_DISABLED = os.environ.get("UNTIL_CTX_DISABLE") == "1"
CTX_DIR = os.path.join(os.path.dirname(STATE_DIR), "ctx")
CTX_TAIL_BYTES = 4_000_000
# Prompt-cache lifetime: idling longer than this re-writes the whole context.
CACHE_TTL_SECONDS = int(os.environ.get("UNTIL_CACHE_TTL_S", 3600))
# Opt-in: type "/clear" + "continue <ticket>" into this terminal once a loop is
# handed off, so the user does not have to (iTerm only; see auto-clear.sh).
AUTO_CLEAR = os.environ.get("UNTIL_AUTO_CLEAR") == "1"
AUTO_CLEAR_CMD = os.environ.get("UNTIL_AUTO_CLEAR_CMD") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "auto-clear.sh")
AUTO_CLEAR_NOTE_MAX_AGE = 1800  # the handoff note must be this fresh (s)
# Still stopping this long after auto-clear fired = it did not clear.
AUTO_CLEAR_RETRY_AFTER = 90
AUTO_CLEAR_MAX_ATTEMPTS = 3
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                     r"[0-9a-f]{12}$")
# Exit codes that mean the check itself could not run (not executable /
# command not found). They say nothing about the goal, so they burn no try.
BROKEN_CHECK_RCS = (126, 127)
BROKEN_CHECK_MAX_NAGS = 3
# Housekeeping sweep (see sweep()).
SWEEP_EVERY_SECONDS = 3600
SWEEP_QUIET_SECONDS = 3600        # a state file touched this recently is live
AUX_MAX_AGE_SECONDS = 7 * 24 * 3600     # pins, ctx markers, handoff notes
NUDGE_MAX_AGE_SECONDS = 30 * 24 * 3600
NUDGE_DIR = os.environ.get(
    "UNTIL_NUDGE_DIR", os.path.join(os.path.dirname(STATE_DIR), "nudged"))
HANDOFF_FIELDS = ("the current decision/recommendation, the facts established "
                  "(each with the command that verifies it), open approvals "
                  "and questions, the exact next step with its check, and "
                  "paths to evidence")
# A check containing none of these only inspects local state the model can
# write itself (a file it produced, a script it can edit).
LIVE_PROBE_RE = re.compile(
    r"(https?://|\b(curl|wget|ssh|scp|gh|git\s+(fetch|ls-remote)|adb|jev|"
    r"mongosh|psql|mysql|redis-cli|aws|gcloud|kubectl|nc|ping|dig|"
    r"jest|vitest|pytest|mocha|tsc|eslint|ruff|mypy|npx|pnpm|npm|yarn|uv|"
    r"cargo|go\s+test|mvn|gradle|make|terraform)\b)")
_START = time.monotonic()


def elapsed():
    return time.monotonic() - _START


def log(event, state=None, rc=None, extra=None):
    try:
        row = {
            "ts": round(time.time(), 2), "event": event, "rc": rc,
            "goal": (state or {}).get("goal"),
            "session": (state or {}).get("session_id"),
        }
        if extra:
            row.update(extra)
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


def out(obj):
    print(json.dumps(obj))
    sys.exit(0)


def run_cmd(cmd, timeout, cwd):
    try:
        proc = subprocess.run(
            ["/bin/zsh", "-c", cmd],
            capture_output=True, text=True, timeout=timeout, cwd=cwd or None,
        )
        tail = ((proc.stdout or "") + (proc.stderr or ""))[-OUTPUT_TAIL_CHARS:]
        return proc.returncode, tail
    except subprocess.TimeoutExpired:
        return 124, f"(command timed out after {timeout}s)"
    except Exception as e:
        return 125, f"(command failed to run: {e})"


_TAIL_CACHE = {}


def transcript_tail(transcript_path):
    """The transcript's last CTX_TAIL_BYTES as lines ([] when unreadable)."""
    if not transcript_path:
        return []
    if transcript_path not in _TAIL_CACHE:
        try:
            with open(os.path.expanduser(transcript_path), "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - CTX_TAIL_BYTES))
                _TAIL_CACHE[transcript_path] = (
                    f.read().decode("utf-8", "replace").splitlines())
        except Exception:
            _TAIL_CACHE[transcript_path] = []
    return _TAIL_CACHE[transcript_path]


def context_tokens(transcript_path):
    """Context size of the main thread's latest turn, from the transcript.

    Reads only the file's tail. Returns None when it cannot tell (no path,
    unreadable, no usage row in the tail) — callers then skip budget logic.
    """
    if not transcript_path or CTX_DISABLED:
        return None
    lines = transcript_tail(transcript_path)
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        msg = row.get("message") or {}
        usage = msg.get("usage")
        if (row.get("type") != "assistant" or row.get("isSidechain")
                or not isinstance(usage, dict)
                or msg.get("model") == "<synthetic>"):
            continue
        return sum(int(usage.get(k) or 0) for k in (
            "input_tokens", "cache_creation_input_tokens",
            "cache_read_input_tokens"))
    return None


def ctx_level(tokens):
    """0 under soft, 1 between soft and hard, 2+ at/over hard (per step)."""
    if tokens is None or tokens < CTX_SOFT:
        return 0
    if tokens < CTX_HARD:
        return 1
    return 2 + (tokens - CTX_HARD) // max(CTX_STEP, 1)


def _ctx_marker(session_id):
    return os.path.join(CTX_DIR, f"{session_id or '_nosession'}.json")


def ctx_hard_due(session_id, tokens):
    """True once per hard level. Re-arms when context shrinks (compaction)."""
    level = ctx_level(tokens)
    try:
        with open(_ctx_marker(session_id)) as f:
            seen = int(json.load(f).get("level", 0))
    except Exception:
        seen = 0
    if level < seen or (level >= 2 and level > seen):
        try:
            os.makedirs(CTX_DIR, exist_ok=True)
            with open(_ctx_marker(session_id), "w") as f:
                json.dump({"level": level, "tokens": tokens,
                           "ts": time.time()}, f)
        except Exception:
            pass
    return level >= 2 and level > seen


def ctx_block_note(state, tokens, boundary):
    """Text appended to a block message when the context budget is spent.

    boundary=True is a phase transition: the cheapest place to cut, so the
    soft limit applies there. Elsewhere only the hard limit speaks, once per
    level.
    """
    if tokens is None:
        return ""
    k = tokens // 1000
    release = ("set \"handoff\": {\"at\": <epoch>, \"note\": \"<path>\"} in "
               "the state file and tell the user in ONE line to continue in "
               "a fresh session (`/clear`, then \"continue <ticket>\" — the "
               "loop is adopted there automatically)")
    if boundary and tokens >= CTX_SOFT:
        ctx_hard_due(state.get("session_id"), tokens)  # count it as shown
        log("ctx_boundary", state, extra={"tokens": tokens})
        return (f"\n\n📦 Context is {k}k tokens (budget {CTX_SOFT // 1000}k) and "
                f"this is a phase boundary. Do NOT work the next phase in "
                f"this context. First write the handoff to the ticket memory "
                f"file: {HANDOFF_FIELDS}. Then either run the next phase in a "
                f"subagent (Agent tool: its tool output stays out of this "
                f"context), or {release}.")
    if ctx_hard_due(state.get("session_id"), tokens):
        log("ctx_hard", state, extra={"tokens": tokens})
        return (f"\n\n📦 Context is {k}k tokens, over the hard budget "
                f"({CTX_HARD // 1000}k): every further turn re-reads all of "
                f"it. " + repeat_note(tokens) + f"Write the handoff to the ticket memory file now "
                f"({HANDOFF_FIELDS}); then push the remaining work of this "
                f"phase into a subagent, or {release}.")
    return ""


def budget_only(hook_input, session_id):
    """No loop armed: still enforce the hard context budget, once per level.

    The block also says how to release the session for a fresh one without a
    loop: a handoff note plus a "handoff_only" state file, which the next
    stop treats like a handed-off loop (and auto-clears, when enabled).
    """
    if hook_input.get("stop_hook_active"):
        return
    tokens = context_tokens(hook_input.get("transcript_path"))
    if tokens is None or not ctx_hard_due(session_id, tokens):
        return
    log("ctx_hard", {"session_id": session_id}, extra={"tokens": tokens,
                                                       "armed": False})
    out({"decision": "block", "reason": budget_only_reason(session_id, tokens)})


def repeat_note(tokens):
    """Extra words once the hard budget has already been shown."""
    if ctx_level(tokens) <= 2:
        return ""
    return ("REPEAT NOTICE: the session kept growing after the last one. "
            "Auto-compaction runs at about 217k and keeps only a summary, so "
            "this is the last cheap point to hand off. \"Finished\" no "
            "longer applies if new work started since; hand off unless this "
            "turn really is the last.\n")


def budget_only_reason(session_id, tokens):
    now = int(time.time())
    head = (f"[context budget — shown once per {CTX_STEP // 1000}k] This "
            f"session's "
            f"context is {tokens // 1000}k tokens (hard budget "
            f"{CTX_HARD // 1000}k). Every further turn re-reads all of it, "
            f"and any pause over {CACHE_TTL_SECONDS // 60} min re-writes all "
            f"of it.\n" + repeat_note(tokens) + "If the work is finished or "
            f"within a few turns of "
            f"finished, just say so and stop. If a background task or agent "
            f"of THIS session still has to report back, keep the session: "
            f"push the remaining multi-step work into subagents (Agent tool) "
            f"and say so in one line. Otherwise hand off:\n")
    if not session_id:
        return head + (
            f"1. Ticket work: update the ticket memory file with "
            f"{HANDOFF_FIELDS}. Non-ticket work: give the user the same state "
            f"in at most 8 lines.\n2. End the turn with ONE line: where the "
            f"handoff is, and that `/clear` then \"continue <ticket>\" (or "
            f"the 8 lines pasted back) is the cheap way on.")
    note = os.path.join(STATE_DIR, f"{session_id}.handoff.md")
    state_path = os.path.join(STATE_DIR, f"{session_id}.json")
    tmpl = json.dumps({
        "handoff_only": True, "session_id": session_id, "created_at": now,
        "goal": "<one line: what the next session continues>",
        "fizzy_card": "<ticket number, or null>",
        "handoff": {"at": now, "note": "<note path>"}})
    tail = ("The gate then types `/clear` and the resume line into this "
            "terminal itself a few seconds after the turn ends."
            if AUTO_CLEAR else
            "Then the user types `/clear` and the resume line.")
    return head + (
        f"1. Write the handoff note: {HANDOFF_FIELDS}. Ticket work: into the "
        f"ticket memory file. Other work: into {note} (Write tool).\n"
        f"2. Release this session — Write tool, exactly this file:\n"
        f"   {state_path}\n   {tmpl}\n"
        f"   (fizzy_card as a number, or null for non-ticket work; note = the "
        f"path from step 1.)\n"
        f"3. End the turn with ONE line: handoff written, resume with "
        f"\"continue <ticket>\" or \"continue from handoff <note path>\". "
        f"{tail}")


def met_budget_block(state, tokens, message):
    """A loop just finished: still hold the stop if the budget is due.

    Without this, a loop that ends over the hard budget returns before any
    budget check, and the session drifts into auto-compaction (081dd198 met
    at 251k, then compacted with no notice).
    """
    sid = state.get("session_id")
    if tokens is None or not sid or not ctx_hard_due(sid, tokens):
        return
    log("ctx_hard", state, extra={"tokens": tokens, "armed": False,
                                  "after": "met"})
    out({"decision": "block", "systemMessage": message,
         "reason": message + "\n\n" + budget_only_reason(sid, tokens)})


def armed_budget_block(state, state_path, tokens, situation):
    """Parked or waiting stops pass without a check, but not past the budget.

    3d09052c, b34bfdea and 081dd198 waited on a loop past 200k with no
    notice at all and were auto-compacted. Blocks once per budget level.
    """
    note = ctx_block_note(state, tokens, boundary=False)
    if not note:
        return
    save(state_path, state)
    out({"decision": "block", "reason":
         f"[/until — no try burned] The loop is {situation}, so there is "
         f"nothing to check this stop." + note + approvals_note(state)})


def _misname_marker(session_id):
    return os.path.join(CTX_DIR, f"{session_id}.misnamed.json")


def misnamed_writes(lines, session_id):
    """State-file names this session's main thread wrote that are not its own.

    Looks at Write/Edit/MultiEdit tool calls in the transcript tail whose
    target is <STATE_DIR>/<name>.json with name != session_id.
    """
    try:
        state_dir = os.path.realpath(STATE_DIR)
    except Exception:
        return []
    names = []
    for line in lines:
        if '"tool_use"' not in line or ".json" not in line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if row.get("type") != "assistant" or row.get("isSidechain"):
            continue
        for item in (row.get("message") or {}).get("content") or []:
            if (not isinstance(item, dict) or item.get("type") != "tool_use"
                    or item.get("name") not in ("Write", "Edit", "MultiEdit")):
                continue
            path = str((item.get("input") or {}).get("file_path") or "")
            if not path.endswith(".json"):
                continue
            try:
                real = os.path.realpath(os.path.expanduser(path))
            except Exception:
                continue
            if os.path.dirname(real) != state_dir:
                continue
            name = os.path.basename(real)[:-5]
            if name not in (session_id, "_fallback") and name not in names:
                names.append(name)
    return names


def misname_guard(hook_input, session_id):
    """Catch loops armed under the wrong session id (see module docstring).

    Returns nothing; may move a file into place or block once per name.
    """
    if not session_id or hook_input.get("stop_hook_active"):
        return
    names = misnamed_writes(
        transcript_tail(hook_input.get("transcript_path")), session_id)
    if not names:
        return
    marker = _misname_marker(session_id)
    try:
        with open(marker) as f:
            seen = set(json.load(f))
    except Exception:
        seen = set()
    fresh = [n for n in names if n not in seen
             and os.path.isfile(os.path.join(STATE_DIR, f"{n}.json"))]
    if not fresh:
        return
    try:
        os.makedirs(CTX_DIR, exist_ok=True)
        with open(marker, "w") as f:
            json.dump(sorted(seen | set(fresh)), f)
    except Exception:
        pass
    own = os.path.join(STATE_DIR, f"{session_id}.json")
    blocked = []
    for name in fresh:
        path = os.path.join(STATE_DIR, f"{name}.json")
        if not UUID_RE.match(name) and not os.path.exists(own):
            # Not a session id at all (e.g. the scratchpad's number): no
            # other session can own it, so it is this session's loop.
            try:
                with open(path) as f:
                    state = json.load(f)
                state["session_id"] = session_id
                with open(own, "w") as f:
                    json.dump(state, f)
                os.remove(path)
                log("misnamed_adopted", state, extra={"from": name})
                continue
            except Exception:
                pass
        blocked.append(name)
    if not blocked:
        return
    log("misnamed_state", {"session_id": session_id},
        extra={"names": blocked})
    files = ", ".join(os.path.join(STATE_DIR, f"{n}.json") for n in blocked)
    out({"decision": "block", "reason":
         f"[/until] This session wrote {files}, but its session id is "
         f"{session_id}: the gate only reads {own}, so that loop is NOT "
         f"running here. This session's id is {session_id} (the gate reads "
         f"it from the hook input; trust it over anything else, including "
         f"$CLAUDE_CODE_SESSION_ID). An id from a handoff note, an earlier "
         f"summary or the scratchpad path is not yours. If the file is your "
         f"loop, move it to {own} "
         f"(and set \"session_id\" to {session_id}). If it belongs to "
         f"another live session, put back what you changed. Then finish the "
         f"turn."})


def lease_expired(state, now=None):
    """Same lease the gate applies on a session's own stop."""
    now = now or time.time()
    open_blocking = any(
        not q.get("answer") and (q.get("type") != "approval" or q.get("blocking"))
        for q in (state.get("questions") or []))
    lease = (PARKED_MAX_AGE_SECONDS if (open_blocking or state.get("handoff"))
             else MAX_AGE_SECONDS)
    return now - float(state.get("created_at", 0)) > lease


def _prune(directory, max_age, now, keep=()):
    n = 0
    try:
        names = os.listdir(directory)
    except Exception:
        return 0
    for name in names:
        path = os.path.join(directory, name)
        try:
            if (name.split(".")[0] not in keep and os.path.isfile(path)
                    and now - os.path.getmtime(path) > max_age):
                os.remove(path)
                n += 1
        except Exception:
            pass
    return n


def sweep(current_session):
    """Expire other sessions' dead state and prune old side files.

    A state file used to expire only on its own session's next stop; a
    session that ended (or was /clear-ed) never stops again, so its loop sat
    in the state dir for weeks and could be adopted by mistake. Runs at most
    once an hour, from any session's stop, under the same lease rule.
    """
    now = time.time()
    stamp = os.path.join(os.path.dirname(STATE_DIR), "sweep.stamp")
    try:
        if now - os.path.getmtime(stamp) < SWEEP_EVERY_SECONDS:
            return
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "w") as f:
            f.write(str(now))
    except Exception:
        return
    expired, live = [], set()
    try:
        names = os.listdir(STATE_DIR)
    except Exception:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        sid, path = name[:-5], os.path.join(STATE_DIR, name)
        try:
            quiet = now - os.path.getmtime(path) > SWEEP_QUIET_SECONDS
            with open(path) as f:
                state = json.load(f)
        except Exception:
            try:
                if now - os.path.getmtime(path) > AUX_MAX_AGE_SECONDS:
                    os.remove(path)
            except Exception:
                pass
            continue
        if sid == current_session or not quiet or not lease_expired(state, now):
            live.add(sid)
            continue
        try:
            os.remove(path)
        except Exception:
            continue
        drop_pins({"session_id": sid})
        expired.append(str(state.get("goal") or sid)[:60])
    counts = {
        "pins": _prune(PINS_DIR, MAX_AGE_SECONDS, now, keep=live),
        "ctx": _prune(CTX_DIR, AUX_MAX_AGE_SECONDS, now),
        "notes": _prune_notes(now, live),
        "nudged": _prune(NUDGE_DIR, NUDGE_MAX_AGE_SECONDS, now),
    }
    if expired or any(counts.values()):
        log("swept", {"session_id": current_session},
            extra={"expired": expired, **counts})


def _prune_notes(now, live):
    """Handoff notes (<sid>.handoff.md) older than a week, unless still owned."""
    n = 0
    try:
        names = os.listdir(STATE_DIR)
    except Exception:
        return 0
    for name in names:
        if not name.endswith(".handoff.md") or name[:-11] in live:
            continue
        path = os.path.join(STATE_DIR, name)
        try:
            if now - os.path.getmtime(path) > AUX_MAX_AGE_SECONDS:
                os.remove(path)
                n += 1
        except Exception:
            pass
    return n


def load_flake_patterns():
    try:
        with open(FLAKE_PATTERNS_PATH) as f:
            pats = []
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    try:
                        pats.append(re.compile(line, re.IGNORECASE))
                    except re.error:
                        pass
            return pats
    except Exception:
        return []


def active_phase(state):
    """First phase whose needs are all met and which is still runnable.

    Returns (phase, remaining_after). With no phases array, the v1 top-level
    goal/check is wrapped as a synthetic single phase so both modes share one
    code path.
    """
    phases = state.get("phases") or []
    if not phases:
        if not state.get("check_cmd"):
            return None, 0
        synth = {
            "id": "_single", "goal": state.get("goal", "?"),
            "check_cmd": state["check_cmd"],
            "check_timeout": state.get("check_timeout", 120),
            "max_tries": state.get("max_tries", 5),
            "tries_used": state.get("tries_used", 0),
            "last_fail": state.get("last_fail"),
            "flake_retry_used": state.get("flake_retry_used"),
            "status": "active", "_synthetic": True,
        }
        if state.get("broken_nags"):
            synth["broken_nags"] = state["broken_nags"]
        return synth, 0
    met = {p["id"] for p in phases if p.get("status") == "met"}
    runnable = [
        p for p in phases
        if p.get("status") not in ("met", "exhausted")
        and all(n in met for n in (p.get("needs") or []))
    ]
    if not runnable:
        return None, 0
    remaining_after = sum(
        1 for p in phases
        if p.get("status") not in ("met", "exhausted")
    ) - 1
    return runnable[0], remaining_after


def writeback_phase(state, phase):
    """Persist synthetic-phase counters back to the v1 top-level fields."""
    if phase.get("_synthetic"):
        for src, dst in (("tries_used", "tries_used"),
                         ("last_fail", "last_fail"),
                         ("flake_retry_used", "flake_retry_used")):
            if src in phase:
                state[dst] = phase[src]
        if "broken_nags" in phase:
            state["broken_nags"] = phase["broken_nags"]
        else:
            state.pop("broken_nags", None)


def normalize_claims(state):
    """Enforce claim semantics: 'verified' requires a verify_cmd.

    A claim nobody can re-check is an inference, whatever the writer called
    it. Demote silently (logged) so it can never gate a phase as a fact.
    """
    demoted = []
    for c in (state.get("claims") or []):
        if c.get("status") == "verified" and not c.get("verify_cmd"):
            c["status"] = "inference"
            demoted.append(c.get("claim", "?")[:60])
    if demoted:
        log("claims_demoted", state, extra={"claims": demoted})


def stale_claims(state):
    """Claims due for re-verification: stale ones, plus any marked failed.

    A failed claim stays due on every stop, so a phase can never complete
    past it: it keeps blocking until its verify passes again (self-heal) or
    the model corrects/reclassifies the claim entry.
    """
    now = time.time()
    due = [
        c for c in (state.get("claims") or [])
        if c.get("verify_cmd")
        and (c.get("status") == "failed"
             or now - float(c.get("verified_at") or 0) > CLAIM_MAX_AGE_SECONDS)
    ]
    due.sort(key=lambda c: float(c.get("verified_at") or 0))
    return due[:CLAIMS_PER_RUN]


def recheck_claims(state, cwd):
    """Re-verify stale load-bearing claims. Returns the first failing claim."""
    for claim in stale_claims(state):
        if elapsed() > TOTAL_BUDGET_SECONDS - 20:
            break  # out of budget; still due, so they run on the next stop
        timeout = int(claim.get("verify_timeout", CLAIM_TIMEOUT_DEFAULT))
        rc, tail = run_cmd(claim["verify_cmd"], timeout, cwd)
        if rc == 0:
            claim["verified_at"] = time.time()
            claim["status"] = "verified"
        else:
            claim["status"] = "failed"
            claim["fail_tail"] = tail
            return claim
    return None


def approvals_note(state):
    pending = [
        q for q in (state.get("questions") or [])
        if not q.get("answer") and q.get("type") == "approval"
    ]
    if not pending:
        return ""
    lines = [
        f"  [{q.get('id')}] {q.get('q', '?')[:100]}"
        + (f" → run: ! {q['command']}" if q.get("command") else "")
        for q in pending[:5]
    ]
    return ("\n⏳ pending human approvals (non-blocking, run when convenient):\n"
            + "\n".join(lines))


INTERPRETERS = {"bash", "sh", "zsh", "python", "python3", "node", "ruby",
                "perl", "osascript"}


def _script_paths(cmd, cwd, depth=0):
    """Local scripts a check command executes (not the files it reads).

    Only executed code is pinned: test files and data files legitimately
    change while the work proceeds; the script that judges it must not.
    """
    found = []
    try:
        lex = shlex.shlex(cmd.replace("\n", ";"), posix=True,
                          punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        stream = list(lex)
    except ValueError:
        stream = cmd.split()
    segments, cur = [], []
    for tok in stream:
        if tok and set(tok) <= set(";&|()<>"):
            segments.append(cur)
            cur = []
        else:
            cur.append(tok)
    segments.append(cur)
    for tokens in segments:
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens = tokens[1:]  # env assignments
        if not tokens:
            continue
        if tokens[0] == "cd" and len(tokens) > 1:
            cwd = os.path.join(cwd or os.getcwd(), os.path.expanduser(tokens[1]))
            continue
        target = None
        if os.path.basename(tokens[0]) in INTERPRETERS:
            rest = tokens[1:]
            while rest:
                tok = rest.pop(0)
                if tok == "-c" and rest:
                    if depth < 2:
                        found += _script_paths(rest[0], cwd, depth + 1)
                    break
                if tok in ("-o", "-m", "-W", "-X"):
                    rest = rest[1:]
                elif not tok.startswith("-"):
                    target = tok
                    break
        elif "/" in tokens[0]:
            target = tokens[0]
        if target:
            path = os.path.expanduser(target)
            if not os.path.isabs(path):
                path = os.path.join(cwd or os.getcwd(), path)
            if os.path.isfile(path) and os.path.getsize(path) < 2_000_000:
                found.append(os.path.realpath(path))
    return sorted(set(found))


def _sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except Exception:
        return None


def _is_live(cmd, paths):
    """Does the check (or a script it runs) probe something beyond local files?"""
    if LIVE_PROBE_RE.search(cmd):
        return True
    for path in paths:
        try:
            with open(path, errors="ignore") as f:
                if LIVE_PROBE_RE.search(f.read(200_000)):
                    return True
        except Exception:
            pass
    return False


def _load_pins(state):
    path = os.path.join(PINS_DIR, f"{state.get('session_id') or '_fallback'}.json")
    try:
        with open(path) as f:
            pins = json.load(f)
    except Exception:
        pins = {}
    if pins.get("goal") != state.get("goal"):
        pins = {"goal": state.get("goal"), "phases": {}}  # a new loop
    return path, pins


def drop_pins(state):
    try:
        os.remove(os.path.join(
            PINS_DIR, f"{state.get('session_id') or '_fallback'}.json"))
    except Exception:
        pass


def integrity_check(state, phase, cwd):
    """Pin the check on first sight; refuse unrecorded changes afterwards.

    Returns None when the check may run, else an explanation (treated as a
    failed check, so it burns a try and the loop stays bounded).
    """
    pins_path, pins = _load_pins(state)
    cmd = phase["check_cmd"]
    paths = _script_paths(cmd, cwd)
    hashes = {p: _sha(p) for p in paths}
    current = {"cmd": cmd, "hashes": hashes, "live": _is_live(cmd, paths),
               "pinned_at": time.time()}
    pin = pins["phases"].get(phase["id"])

    if pin and pin["cmd"] == cmd and all(
            hashes.get(p) == h for p, h in pin["hashes"].items()):
        return None  # unchanged

    if pin:
        amends = [
            a for a in (state.get("amend_log") or [])
            if (a.get("phase") or "_single") == phase["id"]
            and float(a.get("ts") or 0) > float(pin["pinned_at"])
        ]
        changed = ("command" if pin["cmd"] != cmd else
                   "script " + ", ".join(p for p, h in pin["hashes"].items()
                                         if hashes.get(p) != h))
        if not amends:
            log("check_tampered", state, extra={"phase": phase["id"],
                                                "changed": changed})
            return (f"INTEGRITY: the check for phase \"{phase['id']}\" changed "
                    f"({changed}) since it was pinned, with no amend_log entry "
                    f"recording why. Revert the change, or record it with "
                    f"`/until amend --phase {phase['id']}` (old/new check + "
                    f"reason). Pinned command: {pin['cmd']}")
        if pin.get("live") and not current["live"] and not any(
                a.get("user_approved") for a in amends):
            log("check_downgraded", state, extra={"phase": phase["id"]})
            return (f"INTEGRITY: the amended check for phase \"{phase['id']}\" "
                    f"no longer probes anything live (it only reads local "
                    f"files/scripts you can write), while the pinned one did: "
                    f"{pin['cmd']}\nThat turns the gate into self-attestation. "
                    f"Restore a live probe, or ask the user; only after they "
                    f"explicitly agree, set \"user_approved\": true on the "
                    f"amend_log entry.")
        log("check_repinned", state, extra={"phase": phase["id"]})

    pins["phases"][phase["id"]] = current
    try:
        os.makedirs(PINS_DIR, exist_ok=True)
        with open(pins_path, "w") as f:
            json.dump(pins, f)
    except Exception:
        pass
    return None


def route_logged(state, phase):
    """True when a delegated phase has its routing 'finish' row recorded."""
    if phase.get("tier") in SELF_TIERS:
        return True
    # a loop adopted by a fresh session keeps its earlier sessions' rows
    sessions = [state.get("session_id")] + list(state.get("prev_sessions") or [])
    try:
        with open(ROUTING_PATH) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if (row.get("event") == "finish"
                        and row.get("session") in sessions
                        and row.get("phase") == phase["id"]):
                    return True
    except Exception:
        pass
    return False


def resume_prompt(state):
    """The line a fresh session is started with, or None if there is none."""
    card = state.get("fizzy_card")
    if card and str(card).isdigit():
        return f"continue {card}"
    note = (state.get("handoff") or {}).get("note")
    if state.get("handoff_only") and note and not re.search(r"\s", str(note)):
        return f"continue from handoff {note}"
    return None


def auto_clear(state):
    """Start the detached typer for a handed-off loop. Returns (fired, why).

    Fires at most once per handoff, and only when a fresh session can pick
    everything up: the loop names a ticket (adoption keys on it), the handoff
    note exists and was written recently, and no open wait depends on a
    notification into this session (a wait without a probe_cmd).
    """
    handoff = state.get("handoff")
    if not AUTO_CLEAR or not isinstance(handoff, dict):
        return False, None
    if handoff.get("auto_clear_at") or handoff.get("auto_clear_skipped"):
        return False, None
    term = os.environ.get("ITERM_SESSION_ID")
    card = state.get("fizzy_card")
    prompt = resume_prompt(state)
    note = handoff.get("note")
    why = None
    if not term:
        why = "not in iTerm"
    elif not prompt:
        why = "the loop has no fizzy_card to continue by"
    elif not note or not os.path.isfile(os.path.expanduser(str(note))):
        why = "the handoff note file does not exist"
    elif time.time() - os.path.getmtime(os.path.expanduser(str(note))) \
            > AUTO_CLEAR_NOTE_MAX_AGE:
        why = "the handoff note was not updated recently"
    else:
        unprobed = [w for w in (state.get("waiting_on") or [])
                    if not w.get("done_at") and not w.get("probe_cmd")]
        if unprobed:
            why = ("open wait \"%s\" has no probe_cmd, so only this session "
                   "would hear it finish" % unprobed[0].get("what", "?"))
    if why:
        handoff["auto_clear_skipped"] = why
        log("auto_clear_skipped", state, extra={"why": why})
        return False, why
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        errlog = open(os.path.join(os.path.dirname(LOG_PATH),
                                   "auto-clear.log"), "a")
        attempt = int(handoff.get("auto_clear_attempts") or 0) + 1
        errlog.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} session="
                     f"{state.get('session_id')} attempt={attempt} "
                     f"prompt={prompt!r}: ")
        errlog.flush()
        proc = subprocess.Popen(
            [AUTO_CLEAR_CMD, "--session", term, "--delay", "3", "--wait", "30",
             prompt],
            stdin=subprocess.DEVNULL, stdout=errlog, stderr=errlog,
            start_new_session=True)
    except Exception as e:
        handoff["auto_clear_skipped"] = f"launch failed: {e}"
        log("auto_clear_skipped", state, extra={"why": str(e)})
        return False, str(e)
    handoff["auto_clear_at"] = time.time()
    handoff["auto_clear_pid"] = proc.pid
    handoff["auto_clear_attempts"] = attempt
    log("auto_clear", state, extra={"card": card, "prompt": prompt,
                                    **({"armed": False}
                                       if state.get("handoff_only") else {})})
    return True, None


def retry_auto_clear(state):
    """This session stopped again after auto-clear fired: it was not cleared.

    A successful clear starts a new session id, so the old one never stops
    again. 103d3ec4 (14 Dec): the typer found a turn running ("session
    busy"), never retried, and the session ran 3 h with a silent handoff
    flag. Re-fire up to AUTO_CLEAR_MAX_ATTEMPTS, then say so once.
    Returns True when the notice must be shown again.
    """
    handoff = state.get("handoff")
    if not isinstance(handoff, dict) or not handoff.get("auto_clear_at"):
        return False
    if time.time() - float(handoff["auto_clear_at"]) < AUTO_CLEAR_RETRY_AFTER:
        return False
    attempts = int(handoff.get("auto_clear_attempts") or 1)
    if attempts < AUTO_CLEAR_MAX_ATTEMPTS:
        handoff.pop("auto_clear_at", None)
        handoff.pop("auto_clear_pid", None)
        log("auto_clear_retry", state, extra={"attempt": attempts + 1})
        return True
    if not handoff.get("auto_clear_skipped"):
        handoff["auto_clear_skipped"] = (
            f"tried {attempts} times and this session is still here")
        log("auto_clear_gave_up", state, extra={"attempts": attempts})
        return True
    return False


def notice_sig(kind, items, state):
    """Identity of what a parked/waiting notice would say, for de-duping."""
    pending = sorted(str(q.get("id")) for q in (state.get("questions") or [])
                     if not q.get("answer") and q.get("type") == "approval")
    return [kind, sorted(str(i.get("id")) for i in items), pending]


def save(state_path, state):
    with open(state_path, "w") as f:
        json.dump(state, f)


def watch_guard(hook_input, session_id):
    """Block once when the user was asked for hands-on work with no watcher."""
    if os.environ.get("UNTIL_WATCH_GUARD") == "0":
        return
    try:
        import watch_guard as wg
        kinds, reason = wg.nudge(hook_input, os.path.join(
            os.path.dirname(STATE_DIR), "watch", f"{session_id or '_'}.json"))
    except Exception as e:  # never let the guard break the gate
        log("watch_guard_error", {"session_id": session_id},
            extra={"error": str(e)[:200]})
        return
    if kinds:
        log("watch_missing", {"session_id": session_id}, extra={"kinds": kinds})
        out({"decision": "block", "reason": reason})


def main():
    try:
        hook_input = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    session_id = hook_input.get("session_id") or ""
    if not hook_input.get("stop_hook_active"):
        sweep(session_id)
    misname_guard(hook_input, session_id)
    candidates = []
    if session_id:
        candidates.append(os.path.join(STATE_DIR, f"{session_id}.json"))
    candidates.append(os.path.join(STATE_DIR, "_fallback.json"))
    state_path = next((p for p in candidates if os.path.isfile(p)), None)
    if not state_path:
        watch_guard(hook_input, session_id)
        budget_only(hook_input, session_id)
        sys.exit(0)

    try:
        with open(state_path) as f:
            state = json.load(f)
    except Exception:
        os.remove(state_path)
        sys.exit(0)

    state.setdefault("session_id", session_id)
    if state.get("handoff_only") and (not state.get("handoff")
                                      or lease_expired(state)):
        # A release without a loop that the user took back ("keep working
        # here" drops the flag) or that nobody resumed: nothing to evaluate.
        os.remove(state_path)
        log("handoff_dropped", state)
        budget_only(hook_input, session_id)
        sys.exit(0)
    normalize_claims(state)
    questions = state.get("questions") or []
    open_blocking = [
        q for q in questions
        if not q.get("answer")
        and (q.get("type") != "approval" or q.get("blocking"))
    ]

    tokens = context_tokens(hook_input.get("transcript_path"))
    handed_off = bool(state.get("handoff"))

    if lease_expired(state):
        os.remove(state_path)
        drop_pins(state)
        log("expired", state)
        out({"systemMessage": "until: stale goal state discarded: "
                              + str(state.get("goal", "?"))})

    if not handed_off:  # a released session must not start new waits
        watch_guard(hook_input, session_id)

    if handed_off:
        # Released for a fresh session to adopt (ticket-nudge does that on
        # "continue <ticket>"): no check, no tries, 7-day lease.
        retry = retry_auto_clear(state)
        sig = ["handoff"]
        repeat = state.get("notice_sig") == sig and not retry
        log("handed_off", state, extra={"repeat": True} if repeat else None)
        if repeat:
            save(state_path, state)
            out({})
        state["notice_sig"] = sig
        fired, why = auto_clear(state)
        if not fired and not why and retry:
            why = (state.get("handoff") or {}).get("auto_clear_skipped")
        save(state_path, state)
        what = "session" if state.get("handoff_only") else "loop"
        resume = resume_prompt(state) or "continue <ticket>"
        if fired:
            out({"systemMessage":
                 f"📦 until: {what} handed off — clearing this session and "
                 f"starting a fresh one with \"{resume}\" (auto-clear, a few "
                 f"seconds)." + approvals_note(state)})
        out({"systemMessage":
             f"📦 until: {what} handed off — \"{state.get('goal', '?')}\". "
             f"Resume in a fresh session (`/clear`) with \"{resume}\"; to "
             f"keep working here instead, say so and the handoff flag is "
             f"dropped." + (f" (auto-clear skipped: {why})" if why else "")
             + approvals_note(state)})

    if open_blocking:
        # Blocked on decisions, not on work: allow the stop cleanly,
        # burn no tries, keep the state parked until answers land.
        armed_budget_block(state, state_path, tokens,
                           "parked on open decisions")
        sig = notice_sig("park", open_blocking, state)
        repeat = state.get("notice_sig") == sig
        log("parked", state, extra={"repeat": True} if repeat else None)
        if repeat:
            out({})
        state["notice_sig"] = sig
        save(state_path, state)
        heads = "; ".join(q.get("q", "?")[:90] for q in open_blocking[:3])
        out({"systemMessage":
             f"❓ until parked — {len(open_blocking)} open decision(s) on "
             f"\"{state.get('goal', '?')}\": {heads}" + approvals_note(state)})

    waits = [w for w in (state.get("waiting_on") or []) if not w.get("done_at")]
    # A wait may carry a probe (device present, login valid, file exists):
    # when it passes, the wait is over without anyone typing "done".
    probed = False
    for w in waits:
        if w.get("probe_cmd") and elapsed() < 60:
            prc, _ = run_cmd(w["probe_cmd"], int(w.get("probe_timeout", 15)),
                             state.get("cwd"))
            if prc == 0:
                w["done_at"], w["done_by"] = time.time(), "probe"
                probed = True
                log("wait_probe_passed", state, extra={"wait": w.get("id")})
    if probed:
        save(state_path, state)
        waits = [w for w in waits if not w.get("done_at")]
    if waits:
        now = time.time()
        overdue = [w for w in waits if now - float(w.get("since") or now)
                   > float(w.get("max_wait_s") or WAIT_DEFAULT_SECONDS)]
        if overdue:
            w = overdue[0]
            nags = int(w.get("overdue_nags", 0))
            mins = int((now - float(w.get("since") or now)) // 60)
            log("wait_overdue", state, extra={"wait": w.get("id"), "nag": nags})
            if nags < WAIT_OVERDUE_MAX_NAGS:
                w["overdue_nags"] = nags + 1
                save(state_path, state)
                out({"decision": "block", "reason":
                     f"[/until — no try burned] Still waiting on "
                     f"\"{w.get('what', w.get('id'))}\" after {mins} min "
                     f"(limit {int(float(w.get('max_wait_s') or WAIT_DEFAULT_SECONDS) // 60)}"
                     f" min). Check on it now (task output / notification). "
                     f"If it finished, set done_at on waiting_on[{w.get('id')}] "
                     f"and continue; if it is legitimately still running, "
                     f"raise max_wait_s; if it is stuck, stop it and re-route "
                     f"the phase." + approvals_note(state)})
            out({"systemMessage":
                 f"⚠️ until: waiting on \"{w.get('what', w.get('id'))}\" for "
                 f"{mins} min, past its limit — check the agent."
                 + approvals_note(state)})
        # About to idle past the cache lifetime with a big context: the next
        # turn would re-write all of it. Cut here instead (once per wait).
        long_waits = [w for w in waits
                      if float(w.get("expect_s") or 0) > CACHE_TTL_SECONDS
                      and not w.get("idle_nagged")]
        if long_waits and tokens is not None and tokens >= CTX_SOFT:
            for w in long_waits:
                w["idle_nagged"] = True
            save(state_path, state)
            w = long_waits[0]
            log("idle_handoff", state, extra={"wait": w.get("id"),
                                              "tokens": tokens})
            out({"decision": "block", "reason":
                 f"[/until — no try burned] You are about to idle about "
                 f"{int(float(w.get('expect_s')) // 60)} min on "
                 f"\"{w.get('what', w.get('id'))}\" holding {tokens // 1000}k "
                 f"tokens of context. The prompt cache expires after "
                 f"{CACHE_TTL_SECONDS // 60} min, so the next turn would "
                 f"re-write all of it. Write the handoff to the ticket memory "
                 f"file now: {HANDOFF_FIELDS}. If whatever ends this wait "
                 f"reports back only into THIS session (a background task or "
                 f"agent), keep the session and just finish the turn. "
                 f"Otherwise set \"handoff\": {{\"at\": <epoch>, \"note\": "
                 f"\"<path>\"}} in the state file and tell the user in ONE "
                 f"line to come back with \"continue <ticket>\" in a fresh "
                 f"session." + approvals_note(state)})
        armed_budget_block(state, state_path, tokens, "waiting on "
                           + str(waits[0].get("what", waits[0].get("id"))))
        sig = notice_sig("wait", waits, state)
        repeat = state.get("notice_sig") == sig
        log("waiting", state, extra={"waits": [w.get("id") for w in waits],
                                     **({"repeat": True} if repeat else {})})
        if repeat:
            out({})
        state["notice_sig"] = sig
        save(state_path, state)
        what = "; ".join(str(w.get("what", w.get("id")))[:80] for w in waits[:3])
        out({"systemMessage": f"⏳ until waiting on {len(waits)} agent(s): "
                              f"{what}" + approvals_note(state)})

    phase, remaining_after = active_phase(state)
    if phase is None:
        phases = state.get("phases") or []
        if phases and all(p.get("status") == "met" for p in phases):
            os.remove(state_path)
            drop_pins(state)
            log("met", state, 0)
            msg = (f"✅ until: all {len(phases)} phases met — "
                   f"{state.get('goal', '?')}" + approvals_note(state))
            met_budget_block(state, tokens, msg)
            out({"systemMessage": msg})
        # Either no check at all (v1 corrupt state) or every remaining phase
        # depends on an exhausted one: the loop cannot progress on its own.
        os.remove(state_path)
        drop_pins(state)
        log("deadlock", state)
        out({"systemMessage":
             f"⏹ until: no runnable phase left — goal NOT met: "
             f"{state.get('goal', '?')}" + approvals_note(state)})

    cwd = phase.get("cwd") or state.get("cwd")
    timeout = int(phase.get("check_timeout", state.get("check_timeout", 120)))
    integrity_error = integrity_check(state, phase, cwd)
    if integrity_error:
        rc, tail = 126, integrity_error
    else:
        rc, tail = run_cmd(phase["check_cmd"], timeout, cwd)

    # One free retry when the failure looks like a known flake.
    if (rc != 0 and not integrity_error and not phase.get("flake_retry_used")
            and elapsed() < 60):
        if any(p.search(tail or "") for p in load_flake_patterns()):
            phase["flake_retry_used"] = True
            log("flake_retry", state, rc, {"phase": phase["id"]})
            rc, tail = run_cmd(phase["check_cmd"], timeout, cwd)

    # The check itself could not run: that is a broken judge, not a failed
    # goal (3185 burned 5 tries in 31 s on "command not found").
    if not integrity_error and rc in BROKEN_CHECK_RCS:
        nags = int(phase.get("broken_nags", 0))
        phase["broken_nags"] = nags + 1
        writeback_phase(state, phase)
        save(state_path, state)
        log("check_broken", state, rc, {"phase": phase["id"], "nag": nags})
        if nags < BROKEN_CHECK_MAX_NAGS:
            out({"decision": "block", "reason":
                 f"[/until — no try burned] The CHECK for phase "
                 f"\"{phase.get('goal')}\" is broken: it exited {rc} "
                 f"({'command not found' if rc == 127 else 'not executable'})"
                 f", which says nothing about the goal.\n"
                 f"Check command: {phase['check_cmd']}\n"
                 f"Run from: {cwd or '(hook cwd)'} under /bin/zsh -c, without "
                 f"your interactive shell's PATH additions.\n"
                 f"Output tail:\n{tail or '(no output)'}\n\n"
                 f"Fix the check (absolute paths, the right cwd, an installed "
                 f"binary) and record it with `/until amend`. Do not touch "
                 f"the work itself for this." + approvals_note(state)})
        out({"systemMessage":
             f"⚠️ until: the check for phase \"{phase.get('goal')}\" is still "
             f"broken (exit {rc}) after {BROKEN_CHECK_MAX_NAGS} notices — the "
             f"loop is kept but NOT being evaluated. Fix the check command."
             + approvals_note(state)})
    phase.pop("broken_nags", None)

    if rc == 0:
        failing_claim = recheck_claims(state, cwd)
        if failing_claim:
            writeback_phase(state, phase)
            save(state_path, state)
            log("claim_failed", state, rc,
                {"claim": failing_claim.get("claim")})
            out({"decision": "block", "reason":
                 f"[/until] Phase \"{phase.get('goal')}\" check passed, but a "
                 f"load-bearing claim no longer verifies:\n"
                 f"Claim: {failing_claim.get('claim')}\n"
                 f"Verify command: {failing_claim.get('verify_cmd')}\n"
                 f"Output tail:\n{failing_claim.get('fail_tail') or '(none)'}\n\n"
                 f"Re-establish the claim (fix the world, or correct the claim "
                 f"and everything that was decided on top of it), update the "
                 f"claims entry, then finish your turn again. Do not advance "
                 f"on an invalidated premise." + approvals_note(state)})

        if not route_logged(state, phase):
            nags = int(phase.get("route_log_nags", 0))
            if nags < ROUTE_LOG_MAX_NAGS:
                phase["route_log_nags"] = nags + 1
                writeback_phase(state, phase)
                save(state_path, state)
                log("route_unlogged", state, rc, {"phase": phase["id"]})
                out({"decision": "block", "reason":
                     f"[/until — no try burned] Phase \"{phase.get('goal')}\" "
                     f"check passed, but it was delegated (tier "
                     f"{phase.get('tier')}) and routing-stats.jsonl has no "
                     f"finish row for it. Run:\n  python3 ~/.claude/skills/"
                     f"ticket-flow/log-route.py finish <route_id> --tokens N "
                     f"--duration S --outcome \"...\"\n(start it first with "
                     f"`log-route.py start --session {state.get('session_id')} "
                     f"--phase {phase['id']} ...` if you never did), then "
                     f"finish your turn." + approvals_note(state)})
            log("route_unlogged_gave_up", state, rc, {"phase": phase["id"]})

        phase["status"] = "met"
        phase["met_at"] = time.time()
        writeback_phase(state, phase)

        if phase.get("_synthetic") or remaining_after == 0:
            os.remove(state_path)
            drop_pins(state)
            log("met", state, rc, {"phase": phase["id"]})
            msg = (f"✅ until: goal met — {state.get('goal', '?')}"
                   + approvals_note(state))
            met_budget_block(state, tokens, msg)
            out({"systemMessage": msg})

        save(state_path, state)
        nxt, _ = active_phase(state)
        log("advance", state, rc, {"phase": phase["id"],
                                   "next": nxt["id"] if nxt else None})
        out({"decision": "block", "reason":
             f"[/until phase met — no try burned] ✅ \"{phase.get('goal')}\" "
             f"is done; {remaining_after} phase(s) remain.\n"
             f"Next phase: {nxt.get('goal') if nxt else '?'}\n"
             f"Its check (exit 0 = done): {nxt.get('check_cmd') if nxt else '?'}\n\n"
             f"Announce the transition to the user in one line, then work the "
             f"next phase and finish your turn to re-check."
             + ctx_block_note(state, tokens, boundary=True)
             + approvals_note(state)})

    # Failure path.
    prev = phase.get("last_fail")
    same_error = prev is not None and prev == [rc, tail or ""]
    phase["last_fail"] = [rc, tail or ""]
    phase["tries_used"] = int(phase.get("tries_used", 0)) + 1
    tries_used, max_tries = phase["tries_used"], int(phase.get("max_tries", 5))
    writeback_phase(state, phase)

    if tries_used >= max_tries:
        os.remove(state_path)
        drop_pins(state)
        log("exhausted", state, rc, {"phase": phase["id"]})
        out({"systemMessage":
             f"⏹ until: try budget exhausted ({tries_used}/{max_tries}) on "
             f"phase \"{phase.get('goal')}\" — goal NOT met: "
             f"{state.get('goal', '?')}. Last check exit {rc}."
             + approvals_note(state)})

    save(state_path, state)
    log("block", state, rc, {"phase": phase["id"], "same_error": same_error})

    escalation = ""
    if same_error:
        escalation = (
            "\n⚠️ This failure is IDENTICAL to the previous try. Do not repeat "
            "the same fix. Change the approach, delegate a fresh look to a "
            "stronger agent, or park the blocker with `/until ask`.\n"
        )
    reason = (
        f"[/until goal loop — phase \"{phase.get('goal')}\", try "
        f"{tries_used}/{max_tries}] The exit criterion is not met yet.\n"
        f"Overall goal: {state.get('goal', '?')}\n"
        f"Check command (exit 0 = done): {phase['check_cmd']}\n"
        f"It exited {rc}. Output tail:\n{tail or '(no output)'}\n"
        f"{escalation}\n"
        f"Keep working toward the goal, then finish your turn to re-run the "
        f"check. If you are only waiting on something external, wait briefly "
        f"or run the relevant probe yourself before finishing the turn. If the "
        f"goal has become impossible or the user has asked to stop, delete "
        f"{state_path} and explain why."
        + ctx_block_note(state, tokens, boundary=False)
        + approvals_note(state)
    )
    out({"decision": "block", "reason": reason})


if __name__ == "__main__":
    main()
