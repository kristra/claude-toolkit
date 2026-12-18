#!/usr/bin/env python3
"""Tests for loop adoption (ticket-nudge.py) and pr-arm-nudge.py.

Run: python3 test_adopt_and_pr_arm.py — uses a temp dir, touches nothing in
~/.claude.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="adopt-test-")
STATE = os.path.join(TMP, "state")
PINS = os.path.join(TMP, "pins")
NUDGED = os.path.join(TMP, "nudged")
for d in (STATE, PINS):
    os.makedirs(d)
ENV = dict(os.environ, UNTIL_STATE_DIR=STATE, UNTIL_NUDGE_DIR=NUDGED)

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name)
    ok, fail = ok + bool(cond), fail + (not cond)


def run(script, payload):
    p = subprocess.run(["python3", os.path.join(HERE, script)],
                       input=json.dumps(payload), capture_output=True,
                       text=True, env=ENV)
    if not p.stdout.strip():
        return ""
    return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]


def put(name, state):
    with open(os.path.join(STATE, name + ".json"), "w") as f:
        json.dump(state, f)


def get(name):
    path = os.path.join(STATE, name + ".json")
    return json.load(open(path)) if os.path.exists(path) else None


def nudge(prompt, session):
    return run("ticket-nudge.py", {"prompt": prompt, "session_id": session})


loop = {"goal": "two-beam firmware", "fizzy_card": 3229, "session_id": "old",
        "phases": [{"id": "impl", "status": "met"},
                   {"id": "pr-ci", "status": "pending"}]}

# 1. a released loop is adopted by the session that continues the ticket
put("old", {**loop, "handoff": {"at": 1, "note": "/mem/ticket_3229.md"}})
with open(os.path.join(PINS, "old.json"), "w") as f:
    json.dump({"goal": "two-beam firmware", "phases": {}}, f)
out = nudge("continue 3229", "new")
s = get("new")
check("adoption announced", "Adopted" in out and "pr-ci" in out
      and "/mem/ticket_3229.md" in out)
check("ticket-flow still nudged", "ticket-flow" in out)
check("state moved to new session", s is not None and get("old") is None)
check("handoff flag cleared", s is not None and "handoff" not in s)
check("session ids updated", s is not None and s["session_id"] == "new"
      and s["prev_sessions"] == ["old"])
check("pins moved", os.path.exists(os.path.join(PINS, "new.json"))
      and not os.path.exists(os.path.join(PINS, "old.json")))
os.remove(os.path.join(STATE, "new.json"))

# 2. a loop that was NOT released stays with its session
put("live", {**loop, "session_id": "live"})
out = nudge("continue 3229", "other")
check("live loop not adopted", "Adopted" not in out and get("live") is not None
      and get("other") is None)
os.remove(os.path.join(STATE, "live.json"))

# 3. a released loop for another ticket is left alone
put("old2", {**loop, "fizzy_card": 3185, "session_id": "old2",
             "handoff": {"at": 1}})
out = nudge("let's work on 3229", "s3")
check("other ticket not adopted", "Adopted" not in out
      and get("old2") is not None)
os.remove(os.path.join(STATE, "old2.json"))

# 4. continuing in the SAME session drops the handoff flag (marker exists)
nudge("continue 3229", "same")          # first contact: writes the marker
put("same", {**loop, "session_id": "same", "handoff": {"at": 1}})
out = nudge("continue 3229", "same")
s = get("same")
check("same-session resume announced", "Adopted" in out)
check("same-session handoff cleared", s is not None and "handoff" not in s
      and "prev_sessions" not in s)
os.remove(os.path.join(STATE, "same.json"))

# 5. fizzy_card stored as a string still matches
put("old5", {**loop, "fizzy_card": "3229", "session_id": "old5",
             "handoff": {"at": 1}})
check("string card id adopted", "Adopted" in nudge("resume 3229", "s5"))
os.remove(os.path.join(STATE, "s5.json"))

# 5b. a release WITHOUT a loop (handoff_only) is consumed, not adopted
put("ho", {"handoff_only": True, "session_id": "ho", "fizzy_card": 3343,
           "goal": "debug 3343", "handoff": {"at": 1, "note": "/mem/t3343.md"}})
out = nudge("continue 3343", "fresh")
check("handoff_only consumed on continue <ticket>",
      "handed off" in out and "/mem/t3343.md" in out and "Adopted" not in out
      and get("ho") is None and get("fresh") is None)
check("handoff_only still nudges ticket-flow", "ticket-flow" in out)

# 5c. non-ticket work resumes from the note path
NOTE = os.path.join(STATE, "ho2.handoff.md")
open(NOTE, "w").write("next step: rerun the QA flow")
put("ho2", {"handoff_only": True, "session_id": "ho2", "fizzy_card": None,
            "goal": "QA OTA", "handoff": {"at": 1, "note": NOTE}})
out = nudge("continue from handoff " + NOTE, "fresh2")
check("continue from handoff points at the note",
      NOTE in out and "FIRST" in out and "ticket-flow" not in out)
check("continue from handoff consumes the release", get("ho2") is None)
check("uuid digits in the note path are not a ticket",
      "ticket-flow" not in nudge("continue from handoff /x/0463ab3b-4b65-4629"
                                 "-8919-42492a611765.handoff.md", "fresh3"))
check("missing note says so", "does not exist" in nudge(
    "continue from handoff /nope/x.handoff.md", "fresh4"))


def pr(command, stdout, session="p1"):
    return run("pr-arm-nudge.py", {
        "tool_name": "Bash", "session_id": session,
        "tool_input": {"command": command},
        "tool_response": {"stdout": stdout, "stderr": ""}})


URL = "https://github.com/acme/api-x/pull/412"

# 6. an opened PR produces the arm instruction, once
out = pr("gh pr create --fill --base master", URL + "\n")
check("pr-arm fires on create", "gh pr checks 412 --repo acme/api-x" in out)
check("pr-arm fires once per PR", pr("gh pr create --fill", URL + "\n") == "")

# 7. silent when it is not a create, or the create printed no URL
check("pr-arm ignores other commands", pr("gh pr view 412", URL, "p2") == "")
check("pr-arm ignores failed create",
      pr("gh pr create --fill", "a pull request already exists", "p3") == "")

# 8. silent when the session's loop already checks that PR
put("p4", {"goal": "g", "phases": [
    {"id": "pr-ci", "status": "pending",
     "check_cmd": "gh pr checks 412 --repo acme/api-x"}]})
check("pr-arm silent when phase exists",
      pr("gh pr create --fill", URL, "p4") == "")
put("p5", {"goal": "g", "phases": [
    {"id": "pr-ci", "status": "pending",
     "check_cmd": "gh pr checks 99 --repo acme/api-x"}]})
check("pr-arm fires when the loop checks a different PR",
      "412" in pr("gh pr create --fill", URL, "p5"))

# 9. string tool_response is handled
out = run("pr-arm-nudge.py", {"tool_name": "Bash", "session_id": "p6",
                               "tool_input": {"command": "cd x && gh pr create -f"},
                               "tool_response": "Creating...\n" + URL})
check("pr-arm handles string response", "412" in out)

# K. the user keeps talking in a session that released itself
import signal as _signal
import time as _time
typer = subprocess.Popen(["sleep", "60"], start_new_session=True)
put("keep1", {"handoff_only": True, "session_id": "keep1", "goal": "g",
              "fizzy_card": None,
              "handoff": {"at": 1, "note": "/x.md", "auto_clear_pid": typer.pid}})
out = nudge("1939 conflicted", "keep1")
_time.sleep(0.2)
check("keep talking: handoff_only release removed", get("keep1") is None)
check("keep talking: pending typer killed", typer.poll() is not None)
check("keep talking: model told", "cancelled" in out)

put("keep2", {**loop, "session_id": "keep2", "fizzy_card": 4239,
              "handoff": {"at": 1, "note": "/x.md"}})
out = nudge("what other outstanding task?", "keep2")
s = get("keep2")
check("keep talking: armed loop kept, flag dropped",
      s is not None and "handoff" not in s and "cancelled" in out)
os.remove(os.path.join(STATE, "keep2.json"))

put("keep3", {"handoff_only": True, "session_id": "keep3", "goal": "g",
              "handoff": {"at": 1, "note": "/x.md"}})
check("slash command does not cancel", nudge("/clear", "keep3") == ""
      and get("keep3") is not None)
out = nudge("continue 3988", "other-session")
check("another session's prompt does not cancel", get("keep3") is not None)
os.remove(os.path.join(STATE, "keep3.json"))

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
