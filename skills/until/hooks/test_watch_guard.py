#!/usr/bin/env python3
"""Tests for the watcher guard. Run: python3 test_watch_guard.py

Drives the real until-gate.py with synthetic transcripts in a temp dir;
touches nothing in ~/.claude.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import watch_guard as wg  # noqa: E402

TMP = tempfile.mkdtemp(prefix="watch-test-")
STATE = os.path.join(TMP, "state")
os.makedirs(STATE)
ENV = dict(os.environ, UNTIL_STATE_DIR=STATE, UNTIL_AUTO_CLEAR="0")
ok = fail = 0
n = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name)
    ok, fail = ok + bool(cond), fail + (not cond)


def banner(ask, tail=""):
    return f"Status.\n\n━━━ NEEDS YOUR INPUT ━━━\n{ask}\n━━━━━━━━━━━━━━━\n{tail}"


def user(text, uuid="u1"):
    return {"type": "user", "uuid": uuid, "message": {"content": text}}


def bg(cmd, desc, tid="b1", name="Bash", started=None):
    started = started or f"Command running in background with ID: {tid}. Out"
    return [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t" + tid, "name": name,
                 "input": {"command": cmd, "description": desc}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t" + tid,
                 "content": started}]}}]


def done(tid):
    return user(f"<task-notification><task-id>{tid}</task-id>"
                f"<status>completed</status></task-notification>", "n" + tid)


def gate(msg, rows=(), sid=None, field=True, env=ENV, **extra):
    """One stop of the real gate; returns its JSON output."""
    global n
    n += 1
    path = os.path.join(TMP, f"t{n}.jsonl")
    rows = [user("go")] + list(rows) + [{"type": "assistant", "message": {
        "content": [{"type": "text", "text": msg}]}}]
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(r) for r in rows))
    p = {"session_id": sid or f"s{n}", "transcript_path": path, **extra}
    if field:
        p["last_assistant_message"] = msg
    r = subprocess.run([sys.executable, os.path.join(HERE, "until-gate.py")],
                       input=json.dumps(p), capture_output=True, text=True,
                       env=env)
    return json.loads(r.stdout) if r.stdout.strip() else {}


def blocked(r, kind=None):
    return (r.get("decision") == "block" and "[/until watcher]" in r["reason"]
            and (kind is None or f"- {kind}:" in r["reason"]))


AWS = banner("1. Which design?\n4. Please run `aws login` on the dev server.")
AWS_WAIT = bg("until ssh dev 'aws sts get-caller-identity'; do sleep 9; done",
              "Wait for AWS login")

# asks
for text, kind in [
        ("Please run `aws login` on the dev server.", "aws-login"),
        ("Please unlock the Samsung on your desk by hand.", "phone-unlock"),
        ("Can you connect your iPhone 13 mini to this Mac?", "device"),
        ("Unplug the USB cable and the power from .4.", "device"),
        ("Tell me when the ElevenLabs key is updated.", "tell-me"),
        ("Run: aws ssm put-parameter --name /x --value file://-", "secret")]:
    check(f"ask found: {kind}: {text[:30]}", wg.asked_kinds(banner(text)) == [kind])
for text in ["Should I spike fastboot, which may need you to replug the box?",
             "Do you want me to merge PR 12?",
             "Pick A or B. I'm watching, so no need to tell me when it's merged."]:
    check(f"not an ask: {text[:40]}", wg.asked_kinds(banner(text)) == [])
check("plain prose about aws login is not an ask",
      wg.asked_kinds("The aws login expired, so I used the cache.") == [])
check("'Blocked on:' line is an ask",
      wg.asked_kinds("Next: x · Blocked on: `aws login` on dev") == ["aws-login"])
check("'Blocked on: nothing' is not",
      wg.asked_kinds("Blocked on: nothing (aws login again Monday)") == [])

# gate, no loop
check("buried login without watcher blocks", blocked(gate(AWS), "aws-login"))
check("works without last_assistant_message", blocked(gate(AWS, field=False)))
check("matching watcher: silent", gate(AWS, AWS_WAIT) == {})
check("PR watcher does not cover a login", blocked(gate(AWS, bg(
    "until gh pr view 1; do sleep 9; done", "Watch PR 1"))))
check("finished watcher does not count",
      blocked(gate(AWS, AWS_WAIT + [done("b1")])))
check("Monitor counts", gate(AWS, bg(
    "ssh dev 'aws sts get-caller-identity'", "login", "m1", "Monitor",
    "Monitor started (task m1, timeout 1)")) == {})
check("dead watcher (not in background_tasks) does not count",
      blocked(gate(AWS, AWS_WAIT, background_tasks=[])))
check("live one in background_tasks counts", gate(AWS, background_tasks=[
    {"id": "b9", "type": "shell", "status": "running",
     "description": "Wait for AWS login", "command": "aws sts x"}]) == {})

# once per user prompt, again on the next one
check("first time blocks", blocked(gate(AWS, sid="same")))
check("same prompt: silent", gate(AWS, sid="same") == {})
check("task notification is not a new prompt",
      gate(AWS, [done("zz")], sid="same") == {})
check("next user prompt blocks again",
      blocked(gate(AWS, [user("ok", "u2")], sid="same")))
check("switch off", gate(AWS, env=dict(ENV, UNTIL_WATCH_GUARD="0")) == {})

# with a loop
sp = os.path.join(STATE, "loop.json")
loop = {"goal": "g", "session_id": "loop", "created_at": time.time(),
        "cwd": TMP, "check_cmd": "false", "max_tries": 3, "tries_used": 0,
        "questions": [], "claims": [], "amend_log": []}
json.dump(loop, open(sp, "w"))
check("loop armed: guard speaks first", blocked(gate(AWS, sid="loop")))
check("loop armed: no try burned", json.load(open(sp))["tries_used"] == 0)
r = gate(AWS, sid="loop")
check("then the loop check runs", r.get("decision") == "block"
      and not blocked(r) and json.load(open(sp))["tries_used"] == 1)
loop["handoff"] = {"at": time.time(), "note": "/x"}
loop["session_id"] = "ho"
json.dump(loop, open(os.path.join(STATE, "ho.json"), "w"))
check("handed-off session is left alone", not blocked(gate(AWS, sid="ho")))

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
