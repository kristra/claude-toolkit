---
name: until
description: Goal-based loop with a deterministic exit check. Use when the user invokes /until, or asks to keep iterating until a condition that a shell command can verify is met (tests pass, PR checks green, device reports a state, a file/metric crosses a threshold), with a bounded number of tries. Supports multi-phase goals (a DAG of checks), a claim ledger, and a non-blocking human-approval queue. Not for conditions only judgeable from conversation (use built-in /goal) or open-ended periodic polling (use /loop).
---

# /until — goal loops with command-verified exit criteria

You define what "done" looks like as **shell commands that exit 0 when met**.
A Stop hook (`until-gate.py`, installed in the user's settings.json) runs the
active check every time you try to end your turn:

- check exits **0**, more phases remain → your stop is blocked with a
  "phase met, advance" message (**no try burned**); announce the transition
  and work the next phase
- check exits **0**, nothing remains → the stop is allowed, "✅ goal met"
- check exits **nonzero** → your stop is **blocked** and you get the check's
  output back as feedback; keep working, then end your turn to re-check
- after a phase's `max_tries` blocked stops the loop gives up and lets you
  stop, telling the user the goal was NOT met
- check exits **126/127** (not executable / command not found) → the check
  is **broken**, not failed: no try burned, you are asked to fix the check
  (at most 3 times; then the loop is kept but not evaluated)

The evaluator is deterministic — no LLM judges the condition. That is the
point: this complements the built-in `/goal` (LLM evaluator, conversation-only
evidence) for criteria that are objectively checkable.

## Invocation forms

```
/until <goal description>
/until <goal description> --check "<shell command>" --tries N --timeout S
/until status
/until cancel
/until ask "<question>"                      # park the loop on an open decision
/until ask "<desc>" --approval --command "<cmd>" [--blocking]
                                             # queue a human approval (non-blocking by default)
/until answer <id> "<decision>"              # record an answer / mark an approval done
/until claim "<statement>" --verify "<cmd>"  # record a load-bearing claim with its re-check
/until amend --check "<new command>" --reason "<why>"   # single-goal mode
/until amend --phase <id> --check "<new>" --reason "<why>"
/until wait <id> "<what>" [--max S] [--expect S] [--probe "<cmd>"]
                                             # an agent, a process or the human owns the next step
/until waited <id>                           # that wait is over
/until handoff "<note path>"                 # release the loop to a fresh session
```

## What to do on invocation

1. **Derive the check command(s)** if `--check` was not given. Each must:
   - exit 0 exactly when its criterion is met, nonzero otherwise;
   - be safe to run repeatedly (read-only probes, test runs — never a
     mutation);
   - finish within the timeout (default 120s; long test suites: pass a
     bigger `--timeout`). The gate's total budget per stop is ~150s, so a
     very slow check forfeits flake-retry and claim re-checks on that stop.
   If the goal cannot be verified by a command (pure judgment, "make it look
   nicer"), say so and point the user at the built-in `/goal` instead — do
   not write a state file.
2. **Echo the contract** in one short line before starting: the goal, the
   exact check command(s), and the try budget, so the user can object.
3. **Write the state file** with the **Write tool** (a shell heredoc gets
   blocked by the shell guard) to
   `~/.claude/until/state/<SESSION_ID>.json` — run
   `mkdir -p ~/.claude/until/state` and `date +%s` first. Single-goal form:

   ```json
   {
     "goal": "<goal description>",
     "check_cmd": "<shell command>",
     "check_timeout": 120,
     "max_tries": 5,
     "tries_used": 0,
     "created_at": <epoch seconds from date +%s>,
     "cwd": "<absolute cwd the check should run in>",
     "fizzy_card": <card number or null>,
     "questions": [],
     "waiting_on": [],
     "claims": [],
     "amend_log": []
   }
   ```

   **Multi-phase form** (a ticket-sized goal): drop `check_cmd`/`max_tries`
   and add `phases` — an ordered array the gate walks as a DAG:

   ```json
   "phases": [
     {"id": "impl",    "goal": "contract test green locally",
      "check_cmd": "npx jest src/x.test.ts --silent",
      "max_tries": 5, "tries_used": 0, "status": "pending", "needs": []},
     {"id": "ci",      "goal": "PR checks green",
      "check_cmd": "gh pr checks 123 --repo org/repo",
      "check_timeout": 60, "max_tries": 8, "tries_used": 0,
      "status": "pending", "needs": ["impl"]},
     {"id": "staging", "goal": "staging E2E probe passes",
      "check_cmd": "~/probes/staging-e2e.sh",
      "max_tries": 3, "tries_used": 0, "status": "pending", "needs": ["ci"]}
   ]
   ```

   The gate runs the first phase whose `needs` are all `met`. A phase may
   set its own `cwd`/`check_timeout`. When every phase is `met` the loop
   completes; an exhausted phase that others depend on ends the loop as
   "no runnable phase left".

   This write requires the allow rule
   `Edit(//Users/nimbly/.claude/until/state/**)` in user settings (installed
   alongside the hook); without it the ~/.claude write guard blocks arming
   the loop.

   `<SESSION_ID>`: run `echo $CLAUDE_CODE_SESSION_ID` (with the `date +%s`
   above) and use exactly that. Do NOT take it from the scratchpad path
   (it often has no session id in it), from a handoff note, or from an
   earlier summary (those name the PREVIOUS session). A loop under the
   wrong name never runs; the gate catches such writes on the next stop
   and its message names the real id: use that one if it differs.
   Only if the variable is empty, name the file `_fallback.json`.
4. **Work the task.** End your turn at natural checkpoints — the hook
   re-checks on every stop, and a blocked stop costs one try (phase
   transitions are free). Don't burn tries by stopping when you already know
   the check will fail.
5. Defaults: `--tries 5`, `--timeout 120`. Honor explicit flags.

## Claims — the ledger of load-bearing facts

Any statement that gates a decision ("the index exists", "staging runs the
new revision", "nothing else uses this credential") goes in `claims` with a
command that re-verifies it:

```json
{"id": 1, "claim": "prod sitegroups has the sites.id index",
 "verify_cmd": "ssh dev 'mongosh \"$URI\" --quiet --eval ...' | grep -q sites_query",
 "verify_timeout": 30, "verified_at": <epoch>, "status": "verified"}
```

- Before a phase is allowed to complete, the gate re-runs stale claims
  (older than 1h, up to 3 per stop). A failing claim **blocks the advance**
  with instructions to re-establish it — a phase never completes on an
  invalidated premise. A claim that failed stays due: it is re-verified on
  every subsequent stop and keeps blocking until it verifies again (fixing
  the world is enough — no state edit needed) or you correct/reclassify
  the claim entry.
- A claim you cannot express as a command is an **inference**: record it
  with `"status": "inference"` and no `verify_cmd`. Inferences never gate,
  and you must not treat them as facts later — turn them into a
  verification task or an open question instead. The gate **enforces** this:
  a claim marked `verified` without a `verify_cmd` is silently demoted to
  `inference` (logged as `claims_demoted`). "I checked it by hand" does not
  count — if it mattered enough to check, write the command you checked
  it with.

## Approvals — the non-blocking human queue

Human-only actions (permission-classifier denials, destructive git,
credential provisioning, 4-eyes gates) go in `questions` with
`"type": "approval"` and the exact ready-to-run command:

```json
{"id": 2, "type": "approval", "q": "delete merged shadow branch",
 "command": "git -C ~/work/repo push origin --delete shadow-branch",
 "asked_at": <epoch>, "answer": null}
```

- Approvals do **not** park the loop (unless `"blocking": true`): work
  continues, and every gate message appends the pending queue with its
  `! <command>` one-liners so the human can clear them asynchronously.
- When the user runs or declines one, record it via `answer`.
- **Never** retry a classifier-denied action yourself or route it through
  another agent — queueing it here is the only correct move.

## Subcommands

- `status` — print the state file for this session (or `_fallback.json`)
  from `~/.claude/until/state/`, including phases with their tries, open
  questions, pending approvals, claims, and amend history.
- `cancel` — delete this session's state file and confirm. Also do this
  unprompted if the user interrupted the loop and asks you to drop the goal,
  or the goal becomes impossible (then explain why).
- `ask "<question>"` — append `{"id": <next int>, "q": "...", "asked_at":
  <epoch>, "answer": null}` to `questions` (Edit tool). Use this the moment
  you hit a decision you cannot make yourself. While any plain question is
  unanswered the gate **parks** the loop: stops are allowed with a
  "❓ until parked" notice, no tries burn, no check runs, and the state's
  lease extends from 24h to 7 days. If `fizzy_card` is set, also post the
  question as a comment on that card (fizzy skill) so the reporter can
  answer without the user relaying. With `--approval --command "<cmd>"` it
  becomes a queue entry as described above instead of parking.
- `answer <id> "<decision>"` — fill in `answer` + `answered_at`. When the
  user answers in chat (or says they ran an approval), record it this way
  yourself — don't ask them to type the subcommand. Once no blocking
  question is open, the gate resumes on the next stop. If the answer changes
  what "done" means, follow with `amend`.
- `claim "<statement>" --verify "<cmd>"` — append to `claims` (status
  "verified", `verified_at` = now if you just ran the command; otherwise 0
  so the gate verifies it first).
- `wait <id> "<what>" [--max S]` — append `{"id", "what", "since": <now>,
  "max_wait_s": S (default 7200)}` to `waiting_on`. While any wait lacks
  `done_at`, stops are allowed without running the check or burning a try;
  past `max_wait_s` the gate blocks (twice at most) so you check on the
  agent. Use it whenever you end a turn with a background agent working.
  `--expect S` records how long you expect to idle (`"expect_s"`);
  `--probe "<cmd>"` (`"probe_cmd"`, read-only, exits 0 when the awaited
  thing is true) lets the gate end the wait by itself — see "Waiting on the
  human's hands" below.
- `waited <id>` — set `done_at` on that entry; the next stop runs the check.
- `handoff "<note path>"` — after writing the handoff note, set
  `"handoff": {"at": <epoch>, "note": "<path>"}` in the state file (Edit
  tool). The loop is then released: stops pass, nothing is checked, the
  lease is 7 days. See "Context budget and handoff".
- `amend` — replace a check (`--phase <id>` targets a phase), appending
  `{"ts", "phase", "old_check", "new_check", "reason"}` to `amend_log`. The
  log is the audit trail of how the definition of done evolved; quote it in
  the PR/ticket summary when relevant. Editing a check **script** the
  command runs is also an amend (old/new check may be equal; say what
  changed in `reason`). If the amend replaces a live probe (curl, ssh, gh,
  a test runner…) with a read of local files, ask the user first and only
  after they explicitly agree add `"user_approved": true` to the entry.

## Context budget and handoff

Every turn re-reads the whole conversation, so a session's cost per turn is
its context size; any pause longer than the prompt cache's lifetime (1 hour by
default, `UNTIL_CACHE_TTL_S`) re-writes all of it. The gate reads the context size from the
transcript on every stop and enforces a budget:

- **Phase boundary over 150k** → the advance message tells you not to work
  the next phase in this context.
- **Over 200k anywhere**, then again every further 10k → appended to the
  next block message; on stops that would otherwise pass (no loop armed,
  waiting, parked, goal just met) it is a block of its own. Auto-compaction
  runs at about 217k, so the repeat at 210k is the last cheap cut: from the
  second notice on, "finished" only counts if this turn really is the last.
- **A wait with `expect_s` over the cache lifetime, over 150k** → asked once
  to hand off before idling.

What to do when told:
1. Write the **handoff** into the ticket memory file (no ticket: tell the
   user the same in at most 8 lines, no new file). It holds only what the
   next context needs: the current decision/recommendation, the facts
   established with the command that verifies each, open approvals and
   questions, the exact next step with its check, and paths to evidence.
   If the next context would have to ask you something, the note failed.
2. Then get a fresh context, in this order of preference:
   - **subagent**: run the next phase in an Agent with a brief built from
     the note — nothing is needed from the user;
   - **fresh session**: `/until handoff "<note path>"`, then one line to the
     user: handoff written, continue with "continue <ticket>" after `/clear`.
     The ticket-nudge hook moves the state file (and pins) to whichever
     session next names that ticket, so the loop survives the switch. Needs
     `fizzy_card` set; loops without a ticket use the subagent route.
   With `UNTIL_AUTO_CLEAR=1` (opt-in, iTerm only) the gate then types
   `/clear` and `continue <ticket>` into this terminal itself, a few seconds
   after the turn ends, and the fresh session adopts the loop. It does so
   only when the loop has a `fizzy_card`, the note file exists and was
   written in the last 30 min, and every open wait carries a `probe_cmd`
   (a wait without one is only heard in this session). So before a handoff:
   write the note, and give each open wait a probe or close it. Never set
   the handoff flag while a background task or agent of this session still
   has to report back. If the gate says "auto-clear skipped", tell the user
   the one-line `/clear` instruction as before.
3. If the user keeps working in this session anyway, the ticket-nudge hook
   cancels the handoff on their next prompt (a `handoff_only` file is
   removed, a loop just loses the flag) and stops a pending auto-clear. The
   gate asks again at the next 10k step; update the note then. If the
   session still stops 90 s after auto-clear fired with no prompt in
   between, the gate fires it again, up to 3 times, then says so.

**No loop armed.** At 200k the one-time block also covers sessions without a
loop. Releasing works the same way, but there is no loop to hand over. The
block names the exact file to write with the Write tool,
`~/.claude/until/state/<session>.json`:
`{"handoff_only": true, "session_id", "created_at", "goal", "fizzy_card"
(number or null), "handoff": {"at", "note"}}`. The note goes in the ticket
memory file for ticket work. Otherwise it goes in
`~/.claude/until/state/<session>.handoff.md`. The next stop treats the
release like a handed-off loop. Auto-clear then types `continue <ticket>`,
or `continue from handoff <note path>` when there is no ticket. The
ticket-nudge hook consumes the release and points the fresh session at the
note. If the user takes it back, delete `"handoff"` and the gate removes the
file. Do not release while a background task or agent of this session still
has to report back.

**Housekeeping.** At most once an hour, any session's stop sweeps the state
dir. State files whose lease ran out (24 h, or 7 days when parked or handed
off) and that have not been touched for an hour are removed, with their pins.
Context markers and `*.handoff.md` notes older than 7 days are pruned, and
nudge markers older than 30 days. Each sweep is logged as `swept`.

Do not argue with the number or defer the note: writing it costs one turn,
carrying 300k of stale context costs every turn after.

## Waiting on the human's hands

Whenever you ask the user to do something by hand (`aws login`, plug in or
unlock a device, reflash, store a key, approve in a browser, merge a PR),
start a watcher for it **before** you end the turn. This holds for every such
request, not only your main blocker: also when it is optional, when you can
carry on without it, and when it is item 4 in a list of questions.

1. Say once, in one line, what you need them to do, and that you are watching
   for it. Never write "tell me when it's done".
2. Start a background probe that exits when it is true: Bash with
   `run_in_background`. The harness re-invokes you when it exits, so the work
   resumes by itself.
   - AWS login on the dev server: `until ssh -o ConnectTimeout=10
     dev.skynet.nimbly 'aws sts get-caller-identity' >/dev/null 2>&1; do
     sleep 15; done` (without the ssh for a login on this Mac)
   - Android connected: `until adb devices | grep -q '<serial>.*device$'; do
     sleep 5; done`
   - Android unlocked: `until adb -s <serial> shell dumpsys window | grep -q
     'mDreamingLockscreen=false'; do sleep 5; done`
   - iPhone connected: `until ioreg -p IOUSB -l -w0 | grep -q '"USB Product
     Name" = "iPhone"'; do sleep 5; done` (devicectl also lists phones paired
     over Wi-Fi, and its state is not simply "connected")
   - serial board / box on the LAN: `ls /dev/cu.usbmodem*` / `ping -c1 <ip>`
   - key stored: `aws ssm get-parameter --name <name> --query Parameter.Name`
     (never print the value)
   - PR merged: `until gh pr view <n> --repo <r> --json state --jq .state |
     grep -qE 'MERGED|CLOSED'; do sleep 60; done`
   Run the probe once first: it must fail now, or it proves nothing.
3. If a loop is armed, register it too: `/until wait <id> "<what>" --probe
   "<same test, one shot>" --expect <seconds>`. This alone does not wake you;
   the background probe does.

Use this only where a command can really observe the event; a judgment
("is the room quiet enough?") is still a question for the user. When nothing
can observe it, say so in one line.

The stop gate enforces this (`hooks/watch_guard.py`), with or without a loop:
a final message that asks for a login, a plug-in, an unlock or a stored key
while no matching wait runs is blocked once per user prompt. PR merges and
browser approvals are not enforced, only expected.

## Check integrity — the judge is pinned

On a phase's first evaluation the gate pins its check command and the
SHA-256 of every local script it executes (in `~/.claude/until/pins/`, so
re-writing the state file does not reset it). Afterwards, a changed command
or script without a newer `amend_log` entry for that phase fails the check
(burns a try) with an `INTEGRITY` message, and so does an amend that turns
a live probe into self-attestation without `user_approved`. Files a check
merely reads (test files, JSON) are not pinned — but a check that only
reads files you wrote proves nothing; prefer probing the real system.

## Flake patterns

`~/.claude/until/flake-patterns.txt` holds one regex per line (`#` comments).
When a check fails and its output matches a pattern, the gate re-runs it once
immediately, free. Add a pattern when you diagnose a new environmental flake
(port collisions, registry timeouts) — that is how the loop learns. Never add
a pattern that could mask a real failure of the thing being checked.

## Escalation on repeated failure

If a check fails with output **identical** to the previous failure, the gate
tells you so. Do not re-apply the same fix: change the approach, hand the
problem to a stronger agent with fresh context (state what you ruled out),
or park it with `ask`. Two identical failures means your model of the
problem is wrong somewhere — consult the claims ledger for an inference
masquerading as fact.

## Resuming a parked loop

The gate never calls the network — answers are collected in-session. When a
session (re)starts, or the user returns, and `status` shows open questions
with `fizzy_card` set: fetch that card's new comments via the fizzy skill,
match replies to open questions, record them with `answer`, `amend` if
needed, and continue. For multi-day waits the user can run a standing
`/loop` that does exactly this poll; don't set one up unasked.

## Check-command presets (this user's recurring workflows)

- **PR babysit to green**:
  `gh pr checks <num> --repo <org>/<repo> 2>&1 | grep -qv -e pending -e fail && gh pr checks <num> --repo <org>/<repo>`
  (simplest robust form: `gh pr checks <num>` exits nonzero while anything
  fails; verify pending-handling for the repo's CI before relying on it)
- **Tests pass**: `npm test --silent` / `npx jest <path>` /
  `pytest -q <path>` with `--timeout` sized to the suite
- **Device is back** (the "we coo?" probe): `adb get-state` /
  `adb -s <serial> shell getprop sys.boot_completed | grep -q 1` /
  a curl against the device registry
- **Soak/capture threshold**: a `find ... | wc -l` or file-size/line-count
  comparison against a target number
- **Staging deploy live**: `curl -fsS <staging-health-url>` or a version
  probe comparing the deployed hash
- **UI renders correctly** (when only a browser can tell — rendering, login
  flows, error toasts; API-level facts stay curl):
  `ssh <you>@dev.skynet.nimbly 'jev python <probe>.py'` — the probe
  navigates with jev agent actions (headless, logged-in via JEV_SECRETS,
  `jev chrome start` keeps the session across re-checks) and ends in
  **deterministic asserts** (`page.url`, `page.run(js)` reading the DOM);
  the assert is the exit code. jev executes, it never judges — see the
  nimbly:jev-browser skill for the probe API.

## Limits and safety

- A user **interrupt** does not fire the Stop hook, so the state file
  survives; the next natural stop re-enters the loop. If the user interrupted
  to change course, run `/until cancel`.
- State files older than 24h are discarded automatically (7 days while
  parked on a blocking question).
- Claude Code also has its own guard: 8 consecutive hook-blocked stops
  without a tool call force-end the turn.
- Never put a mutating command in a check or a claim verify; they run on
  every stop attempt.
- Approvals carry commands the HUMAN runs; never execute a queued approval
  command yourself.
