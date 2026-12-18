#!/usr/bin/env python3
"""UserPromptSubmit hook: nudge the model into ticket-flow on ticket starts.

Skill auto-triggering is a model judgment and it misses: "let's work on
3074" (no "fizzy" in it) loaded the plain fizzy skill instead, so the
orchestrated flow never ran. This hook matches the user's actual phrasing
deterministically and injects one line of context. It never blocks.

Pattern: a start/resume verb, then within 30 chars an optional
fizzy/ticket/card/bug word and a 4-5 digit number. Replayed on every past
prompt (Nov 2026): 31/31 ticket starts caught, 0 false positives — 3-digit
numbers ("merge 608", "630 receipts") and Stop-hook feedback are excluded.

Nudges once per (session, ticket); markers in ~/.claude/until/nudged/.
Set UNTIL_NUDGE_DIR to redirect (tests).

Adoption: /until state is keyed by session, so a loop would be lost when the
work continues in a fresh session (which the context budget asks for). When
the prompt names a ticket whose loop was released (state has "handoff" set
and fizzy_card == ticket), this hook moves that state file — and its check
pins — to the current session and says so. Only released loops are adopted;
a loop another live session still owns is left alone. UNTIL_STATE_DIR
redirects (tests).

Handoff without a loop: the until gate lets a session with no loop armed
release itself at the context budget by writing a "handoff_only" state
(note + optional ticket, no check). "continue <ticket>" then consumes that
state instead of adopting it (there is no loop to move) and points the new
session at the note; non-ticket work resumes with "continue from handoff
<note path>", which this hook answers the same way, without a ticket nudge.

Keep working here: when the user sends a prompt in a session whose OWN state
is released (handoff set), they are carrying on in this session, so the
release is cancelled (handoff_only files are removed, a loop keeps running
with the flag dropped) and a pending auto-clear typer is killed. 103d3ec4
(14 Dec) ran 3 h with a stale flag after the user typed over the auto-clear.
Slash commands are ignored (auto-clear's own /clear must not cancel).
"""
import json
import os
import re
import signal
import sys
import time

STATE_DIR = os.environ.get("UNTIL_STATE_DIR",
                           os.path.expanduser("~/.claude/until/state"))
PINS_DIR = os.path.join(os.path.dirname(STATE_DIR), "pins")
NUDGE_DIR = os.environ.get("UNTIL_NUDGE_DIR",
                           os.path.expanduser("~/.claude/until/nudged"))
VERB = (r"(?:work(?:ing)?\s+on|continue(?:\s+(?:on|with))?|resume|pick\s+up|"
        r"fix(?:ing)?|start(?:ing)?\s+on|tackle|back\s+to|let'?s\s+do|implement)")
TICKET_RE = re.compile(
    VERB + r"\b[^.\n?]{0,30}?(?<![\w.])(?:(?:fizzy|ticket|card|bug)\s*)?#?"
    r"(\d{4,5})\b(?!\s*(?:ms|s|mb|gb|kb|rows|users|px|%|x)\b)", re.I)
# a number that is really a PR/port/version/line reference
NOT_TICKET_RE = re.compile(r"(?:\bpr|pull|\bmr|port|line|version|\bv)\s*#?\s*$",
                           re.I)
SKIP_PREFIXES = ("Stop hook feedback", "Base directory for this skill", "<")
HANDOFF_RE = re.compile(r"^\s*continue from handoff\s+(\S+)\s*$", re.I)


def _same_path(a, b):
    try:
        return (os.path.realpath(os.path.expanduser(str(a)))
                == os.path.realpath(os.path.expanduser(str(b))))
    except Exception:
        return False


def resume_from_note(note):
    """'continue from handoff <note>': consume the matching release."""
    try:
        names = sorted(os.listdir(STATE_DIR))
    except Exception:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(STATE_DIR, name)
        try:
            with open(path) as f:
                state = json.load(f)
        except Exception:
            continue
        handoff = state.get("handoff")
        if (state.get("handoff_only") and isinstance(handoff, dict)
                and _same_path(handoff.get("note"), note)):
            try:
                os.remove(path)
            except Exception:
                pass
            break
    if not os.path.isfile(os.path.expanduser(note)):
        return (f"[ticket-nudge] The handoff note {note} does not exist (it is "
                f"pruned after 7 days). Ask the user where the work stood.")
    return (f"[ticket-nudge] Resuming work an earlier session handed off at "
            f"its context budget. Read the handoff note {note} FIRST and "
            f"continue from its next step; do not re-derive what it records.")


def cancel_own_release(session, prompt, ticket=None):
    """The user kept talking in a session that released itself. Returns a note."""
    if not session or session == "_nosession" or prompt.lstrip().startswith("/"):
        return None
    path = os.path.join(STATE_DIR, f"{session}.json")
    try:
        with open(path) as f:
            state = json.load(f)
    except Exception:
        return None
    handoff = state.get("handoff")
    if not handoff:
        return None
    pid = handoff.get("auto_clear_pid") if isinstance(handoff, dict) else None
    if pid:
        try:
            os.killpg(int(pid), signal.SIGTERM)  # typer runs in its own group
        except Exception:
            pass
    if ticket and str(state.get("fizzy_card")) == str(ticket):
        return None  # "continue <its ticket>" here: adopt() takes it over
    try:
        if state.get("handoff_only"):
            os.remove(path)
        else:
            state.pop("handoff", None)
            state.pop("notice_sig", None)
            with open(path, "w") as f:
                json.dump(state, f)
    except Exception:
        return None
    return ("[ticket-nudge] This session had handed itself off at its context "
            "budget, but the user kept talking here, so the handoff is "
            "cancelled" + (" and the pending auto-clear stopped" if pid else "")
            + ". Answer the user here. The gate asks for a fresh handoff at the "
            "next budget step; update the note then.")


def find_ticket(prompt):
    text = re.sub(r"<pasted_content.*?</pasted_content[^>]*>", "", prompt,
                  flags=re.S)
    if not text.strip() or text.lstrip().startswith(SKIP_PREFIXES):
        return None
    for m in TICKET_RE.finditer(text):
        before = text[:m.start(1)].rstrip("#").rstrip()[-12:]
        if not NOT_TICKET_RE.search(before):
            return m.group(1)
    return None


def adopt(ticket, session):
    """Move a released loop for this ticket to this session. Returns a note."""
    try:
        names = sorted(os.listdir(STATE_DIR))
    except Exception:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(STATE_DIR, name)
        try:
            with open(path) as f:
                state = json.load(f)
        except Exception:
            continue
        handoff = state.get("handoff")
        if not handoff or str(state.get("fizzy_card")) != str(ticket):
            continue
        note = handoff.get("note") if isinstance(handoff, dict) else None
        if state.get("handoff_only"):
            # a release without a loop: nothing to move, just consume it
            try:
                os.remove(path)
            except Exception:
                return None
            return (
                f"[ticket-nudge] An earlier session on #{ticket} handed off at "
                f"its context budget (no /until loop was armed). Read the "
                f"handoff note FIRST"
                + (f" ({note})" if note else " (the ticket memory file)")
                + " and continue from its next step; do not re-pull or "
                "re-derive what it records. Arm a loop if that step has a "
                "check.")
        old = state.get("session_id") or name[:-5]
        state.pop("handoff", None)
        state.pop("notice_sig", None)
        if old != session:
            state["prev_sessions"] = (state.get("prev_sessions") or []) + [old]
            state["session_id"] = session
        state.setdefault("adopt_log", []).append(
            {"ts": round(time.time()), "from": old, "to": session})
        new_path = os.path.join(STATE_DIR, f"{session}.json")
        try:
            with open(new_path, "w") as f:
                json.dump(state, f)
            if new_path != path:
                os.remove(path)
                old_pins = os.path.join(PINS_DIR, f"{old}.json")
                if os.path.isfile(old_pins):
                    os.replace(old_pins, os.path.join(PINS_DIR, f"{session}.json"))
        except Exception:
            return None
        phases = state.get("phases") or []
        active = next((p for p in phases
                       if p.get("status") not in ("met", "exhausted")), None)
        return (
            f"[ticket-nudge] Adopted the in-flight /until loop for #{ticket} "
            f"from an earlier session (goal: {state.get('goal', '?')}; "
            f"active phase: {(active or {}).get('id', 'single goal')}). "
            f"Read the handoff note FIRST"
            + (f" ({note})" if note else " (the ticket memory file)")
            + " and continue from its next step; do not re-pull or re-derive "
            "what it records, and do not re-arm — the loop is already live "
            "in this session.")
    return None


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    prompt = data.get("prompt") or ""
    cancelled = cancel_own_release(data.get("session_id") or "", prompt,
                                   find_ticket(prompt))
    lead = cancelled + "\n" if cancelled else ""
    m = HANDOFF_RE.match(prompt)
    if m:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": lead + resume_from_note(m.group(1))}}))
        return
    ticket = find_ticket(prompt)
    if not ticket:
        if cancelled:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": cancelled}}))
        return
    session = data.get("session_id") or "_nosession"
    adopted = adopt(ticket, session) if session != "_nosession" else None
    marker = os.path.join(NUDGE_DIR, f"{session}-{ticket}")
    if os.path.exists(marker) and not adopted:
        if cancelled:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": cancelled}}))
        return
    try:
        os.makedirs(NUDGE_DIR, exist_ok=True)
        open(marker, "w").close()
    except Exception:
        pass
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": lead + (
            f"[ticket-nudge] This prompt starts or resumes work on Fizzy "
            f"#{ticket}. Invoke the ticket-flow skill first (it loads the "
            f"fizzy skill itself) unless ticket-flow is already driving "
            f"#{ticket} in this session, or the user is only viewing or "
            f"discussing the card.") + ("\n" + adopted if adopted else ""),
    }}))


if __name__ == "__main__":
    main()
