"""Did this stop ask for the user's hands without starting a watcher?

Used by until-gate.py on every stop, loop or no loop. The skill text already
said "start a background probe", yet agents skipped it whenever the request
was not their only blocker ("item 4: please run `aws login`"), and the user
had to come back and type "aws login done". So the gate checks it.

Deterministic, no LLM: regexes over the part of the final message that asks
(the NEEDS YOUR INPUT banner and the "Blocked on:" line), compared with the
background waits still running (the hook input's background_tasks, or the
transcript when that field is missing).
"""
import json
import os
import re

TAIL_BYTES = 40_000_000

# kind -> (what an ask looks like, what a matching watcher mentions, probe)
KINDS = {
    "aws-login": (
        r"\baws (sso )?login\b|\blog(ged)? (back )?in(to)? (to )?aws\b"
        r"|\blog aws back in\b",
        r"\baws\b",
        "until ssh -o ConnectTimeout=10 dev.skynet.nimbly 'aws sts "
        "get-caller-identity' >/dev/null 2>&1; do sleep 15; done "
        "(drop the ssh for a login on this Mac)"),
    "gcloud-login": (
        r"\bgcloud auth\b[^\n]{0,30}\blogin\b",
        r"\bgcloud\b",
        "until gcloud auth print-access-token >/dev/null 2>&1; do sleep 15; "
        "done"),
    "phone-unlock": (
        r"\bunlock (the|your|it|zahid|that|this)\b|\bleave it unlocked\b",
        r"\badb\b|devicectl|unlock",
        "until adb -s <serial> shell dumpsys window | grep -q "
        "'mDreamingLockscreen=false'; do sleep 5; done"),
    "device": (
        r"\b(re|un)?plug(ging)? (in |the |it |its |both |only |your |\.\d)"
        r"|\bpower[- ]cycl(e|ing)\b|\bconnect (your|the|an?|zahid\S*) "
        r"[^\n]{0,40}\b(usb|phone|iphone|ipad|cable|mac)\b"
        r"|\bput [^\n]{0,40}\b(in|into) loader mode\b|\bhold the toothpick\b",
        r"\badb\b|devicectl|usb|/dev/|\bping\b|\bssh\b|loader|rkdevelop"
        r"|ioreg|system_profiler|serial|replug|\blog\b",
        "until adb devices | grep -q '<serial>.*device$'; do sleep 5; done "
        "(iPhone: `ioreg -p IOUSB -l -w0 | grep -q 'Name\" = \"iPhone'`; box: `ping -c1 <ip>`; serial: `ls /dev/cu.usbmodem*`)"),
    "secret": (
        r"\bssm put-parameter\b|\bgh secret set\b|\bsecrets (create|versions "
        r"add)\b",
        r"\bssm\b|secret|\bkey\b",
        "until aws ssm get-parameter --name <name> --query Parameter.Name "
        ">/dev/null 2>&1; do sleep 15; done (never print the value)"),
    "tell-me": (
        r"\b(tell|ping|message) me (when|once)\b|\blet me know (when|once)\b"
        r"|\bsay \W?done\b|\bsend me any message\b",
        r"",  # any running wait will do
        "a loop on whatever command shows the thing happened"),
}
_KINDS = {k: (re.compile(a, re.I), re.compile(w, re.I), p)
          for k, (a, w, p) in KINDS.items()}
BANNER_RE = re.compile(r"NEEDS YOUR INPUT[^\n]*\n(.*?)(?:\n\s*━{6,}|\Z)", re.S)
BLOCKED_RE = re.compile(r"Blocked on:([^\n]*)", re.I)
# "no need to tell me when it's done" is the wanted behaviour, not an ask
NEGATED_RE = re.compile(r"\b(don'?t|do not|no) need (for you )?to (tell|message"
                        r"|ping) me[^\n.]*|\bneedn'?t tell me[^\n.]*", re.I)
# "Should I spike fastboot (each try needs a replug)?" offers work, it does
# not ask for hands; a line with nothing blocked asks for nothing either.
OFFER_RE = re.compile(r"(?:^|(?<=[.?!:] ))[\s\d.*\-•()a-z]{0,8}(should i|shall i|do you "
                      r"want|want me|which|how (should|are)|did|is|are)\b"
                      r"[^\n?]*\?", re.I | re.M)
NOTHING_RE = re.compile(r"^[\s*]*nothing\b", re.I)
WAIT_CMD_RE = re.compile(r"\b(until|while|for)\b.*\bsleep\b|--watch\b"
                         r"|\bgh run watch\b|\bwait-for", re.S)
WAIT_DESC_RE = re.compile(r"\b(wait|watch|wake|follow|poll)", re.I)
STARTED_RE = re.compile(r"(?:with ID: |\(ID: |\(task )(\w+)")
ENDED_RE = re.compile(r"<task-id>(\w+)</task-id>")
SYSTEM_PREFIXES = ("<", "This session is being continued", "Stop hook feedback",
                   "Base directory for this skill", "[Request interrupted",
                   "Another Claude session")


def asked_kinds(message):
    """Kinds of hands-on request in the asking part of a final message."""
    banner = "\n".join(BANNER_RE.findall(message or ""))
    blocked = [b for b in BLOCKED_RE.findall(message or "")
               if not NOTHING_RE.search(b)]
    ask = NEGATED_RE.sub("", "\n".join([OFFER_RE.sub("", banner)] + blocked))
    found = [k for k, (a, _, _) in _KINDS.items() if a.search(ask)]
    if len(found) > 1 and "tell-me" in found:
        found.remove("tell-me")  # the specific kind says it better
    return found


def _text(content):
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict):
            if b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif b.get("type") == "tool_result":
                parts.append(_text(b.get("content")))
    return "\n".join(parts)


class Session:
    """Transcript rows in, running waits / last message / last prompt out."""

    def __init__(self):
        self.calls, self.running = {}, {}
        self.last_text, self.prompt_id = "", ""

    def feed(self, row):
        if row.get("isSidechain"):
            return
        content = (row.get("message") or {}).get("content")
        if row.get("type") == "assistant":
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    self.last_text = b.get("text") or ""
                elif b.get("type") == "tool_use":
                    i = b.get("input") or {}
                    if b.get("name") in ("Bash", "Monitor"):
                        self.calls[b.get("id")] = (b["name"], i)
                    elif b.get("name") == "TaskStop":
                        self.running.pop(i.get("task_id"), None)
        elif row.get("type") == "user":
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    call = self.calls.pop(b.get("tool_use_id"), None)
                    m = call and STARTED_RE.search(_text(b.get("content"))[:600])
                    if m:
                        self.running[m.group(1)] = call
            text = content if isinstance(content, str) else "\n".join(
                b.get("text") or "" for b in blocks
                if isinstance(b, dict) and b.get("type") == "text")
            self._ended(text)
            if (text.strip() and not row.get("isMeta")
                    and not text.lstrip().startswith(SYSTEM_PREFIXES)):
                self.prompt_id = row.get("uuid") or ""
        elif "<task-id>" in json.dumps(row):  # queued notifications
            self._ended(json.dumps(row))

    def _ended(self, text):
        if "<status>" in text:  # a Monitor event has no status: still running
            for t in ENDED_RE.findall(text):
                self.running.pop(t, None)

    def keep_only(self, tasks):
        """Trust the harness's own list of live background tasks.

        The transcript alone keeps waits that died with an earlier process
        (a resumed session) looking alive.
        """
        live = {}
        for t in tasks:
            if isinstance(t, dict) and t.get("status", "running") == "running":
                name = ("Monitor" if "monitor" in str(t.get("type")).lower()
                        else "Bash")
                live[t.get("id")] = self.running.get(t.get("id")) or (name, t)
        self.running = live

    def waits(self):
        found = []
        for name, i in self.running.values():
            cmd, desc = str(i.get("command") or ""), str(i.get("description") or "")
            if (name == "Monitor" or WAIT_CMD_RE.search(cmd)
                    or WAIT_DESC_RE.search(desc)):
                found.append(cmd + "\n" + desc)
        return found

    def missing(self, message=None):
        """Asked-for kinds that no running wait covers."""
        waits = self.waits()
        return [k for k in asked_kinds(message or self.last_text)
                if not any(_KINDS[k][1].search(w) for w in waits)]


def load(path):
    s = Session()
    with open(os.path.expanduser(path), "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - TAIL_BYTES))
        for line in f:
            try:
                s.feed(json.loads(line))
            except Exception:
                continue
    return s


def _first_time(marker, kinds, prompt_id):
    """Kinds not yet raised for this user prompt ("tell-me": this session)."""
    try:
        with open(marker) as f:
            seen = json.load(f)
    except Exception:
        seen = {}
    fresh = [k for k in kinds if k not in seen
             or (k != "tell-me" and seen[k] != prompt_id)]
    if fresh:
        seen.update({k: prompt_id for k in fresh})
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w") as f:
            json.dump(seen, f)
    return fresh


def nudge(hook_input, marker):
    """(kinds, block reason) when a watcher is missing, else ([], "")."""
    message = hook_input.get("last_assistant_message")
    path = hook_input.get("transcript_path")
    if not path or (message and not asked_kinds(message)):
        return [], ""  # the common stop: nothing asked, transcript not read
    s = load(path)
    if isinstance(hook_input.get("background_tasks"), list):
        s.keep_only(hook_input["background_tasks"])
    kinds = s.missing(message)
    kinds = _first_time(marker, kinds, s.prompt_id) if kinds else []
    if not kinds:
        return [], ""
    probes = "\n".join(f"- {k}: `{_KINDS[k][2]}`" for k in kinds)
    return kinds, (
        "[/until watcher] You asked the user to do something by hand, but no "
        "background wait is running for it, so they would have to come back "
        "and type \"done\". This applies even if it is optional or not your "
        "main blocker.\nStart one now (Bash, run_in_background: true), adapted "
        "to this case:\n" + probes + "\nCheck first: if it is already true, "
        "just carry on. Then end your turn with the same request in the usual "
        "banner, short, saying you are watching for it. If no command can "
        "observe it, start nothing and say so in one line. This is asked once.")
