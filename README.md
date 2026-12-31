# promoter-bot

**The admission gate and launcher of [squid-bot](https://github.com/squid-protocol/squid-bot): it decides which issues get worked, when, and how many at once, starts headless coding agents on them, and stops starting them when the host, CI, the budget or the network says so.**

Its partner, integrase-bot (in the squid-bot repo, formerly `shepherd`), screens the finished pull requests and merges the verified ones. The squid-bot README has the picture of the whole loop, the numbers it produces, and a table of every control loop with its rule and the incident that set it.

> **Status: one repository's production system, published.** promoter-bot runs [GitGalaxy](https://github.com/squid-protocol/gitgalaxy) every day, and it is still tied to it: it calls that repository's gate scripts (`tests/tools/pr_gates.py`, `tests/tools/box/heavy-run.sh`) and a private agent skill for its model ticks. Read it for the design and the code; expect work before it runs anywhere else. The program is one file, `promoter-bot`. Its old name, `churn`, still works as a command and survives where it is data: the state files (`churn-state.json`, `churn-log.md`), the systemd unit names, the `churn/<issue>-...` branches workers push, and the messages the program prints.

## Requirements

- Linux with systemd user units, Python 3.10+, `git`, and the GitHub CLI (`gh`) signed in.
- [Claude Code](https://claude.com/claude-code) signed in (the workers are `claude -p` sessions).
- A target repository with labelled issues, and the merge bot from squid-bot to merge what the workers open.

## Install

```bash
git clone https://github.com/squid-protocol/promoter-bot ~/.local/src/promoter-bot
ln -s ~/.local/src/promoter-bot/promoter-bot ~/.local/bin/promoter-bot
ln -s ~/.local/src/promoter-bot/promoter-bot ~/.local/bin/churn      # the old name: workers and the units still call it
mkdir -p ~/.config/promoter-bot && $EDITOR ~/.config/promoter-bot/config.json   # see the keys below
```

Then start the gate: [`systemd/first-install/`](systemd/first-install/README.md) has the timer units and the commands. `promoter-bot status` shows what is running, queued and spent; `promoter-bot inbox` lists what waits on you; `promoter-bot stop --hours 8 --reason "..."` pauses it.

## What the workers can touch

Workers are not confined in a container. By default each one runs as the user who started the gate, with that user's GitHub login and ssh keys, in its own git worktree, under Claude Code's `auto` permission mode. Know these four things before pointing it at a repository:

- **Anyone who can file an issue can put text in front of a worker.** Workers read the issue they are given and its comments, and nothing in the code filters by author. On a public repository, limit who can open issues, or queue only issues you have read. Text from a stranger is input to a program with a shell.
- **A model approves the merges.** The gate's review step, a model session on your login, decides whether a pull request is merged; a person sees only what it escalates. With the default single login, nothing but the worker's instructions stops a worker from approving its own work.
- **The launcher updates itself.** Every hour it fetches this repository's `main`, runs its tests and fast-forwards. Whatever is on that branch runs on your host, outside any sandbox, so protect the branch and do not give workers a token that can push to it.
- **Model sessions that drive the system are never sandboxed.** The settings below apply to workers. The gate's own model ticks and the rescue session run with your login.

Two settings narrow what a worker can do. Both are off by default:

- **A separate GitHub identity.** `"worker_token_file": "~/.config/promoter-bot/worker.token"` (a file only you can read) makes every worker's `gh` and `git push` use that token instead of your login. Use a bot account, or a fine-grained token limited to the one repository with contents, pull requests and issues read/write and nothing else. Workers then write as the bot while the review step still approves as you. If the file is missing, empty or readable by others, the worker does not start. On its own this changes only what `gh` and `git` use: your own login and keys are still on disk, readable by the same user, until the sandbox is on too.
- **A sandbox.** `"sandbox": {"enabled": true}` turns on Claude Code's Bash sandbox for workers: outbound connections only to an allowlist (GitHub is on it), writes only in the worktree, the temp directory, the primary checkout's `.git` and listed paths. With a worker token set, it also makes `~/.ssh`, `~/.config/gh` and the token file unreadable. `promoter-bot sandbox probe` checks a host first. docker cannot run inside it and is excluded by default, so a worker that uses docker is not contained.

With both on, a worker has a token for one repository, cannot read your credentials, and can reach only the listed hosts. It is still the same Unix user on the same machine; this is a narrower blast radius, not isolation.

## When a worker dies

A run that ends without a result (its process vanished, the network dropped, a usage limit cut it off) is taken over in its own worktree. A hook records each finished step (commits, the push, the pull request, the gates' verdict) with the commit it was done at, and the run that takes over is told what is finished and must not be done again. `promoter-bot steps RUN` shows that list for any run.

## What it does

- **Gate (`promoter-bot tick`, every 10 min from a systemd user timer).** Cheap checks first: stop file, usage-limit
  pause, internet reachability, finished workers, PR state, box capacity (`box_status`). It starts a headless model
  tick only when something needs judgment (a review, a refill, a stalled need).
- **Workers.** Detached headless coding-agent runs (Claude Code; an agy/Gemini lane), each in its own git worktree,
  paced by box capacity and a rolling spend ledger; a usage limit pauses until the reset (weekly resets included).
- **Queue.** Tiered and self-refilling (rules, then a model refill, then standing call-graph work).
- **Goal measure (`promoter-bot goal`, owner 2026-10-21).** The goal's ordered stages became the focus on 2026-10-25
  and were removed on 2026-11-21; the evidence measure is what is left. With `goal_reports` set, `promoter-bot goal
  measure` (the gate every 6 h) reads the repo's evidence reports, counts programs per level, writes `progress-snapshots/goal-*.json` and names
  the programs that do not translate whole and no open issue mentions; the model tick is asked to file those. A
  checklist line that merged 3 partial slices is requeued as "SPLIT FIRST" so it gets broken up instead of cycling.
- **Checklists.** A worker's PR body reports on its issue's `- [ ]` lines (`Checklist: done|partial [c:<key>]`, or
  `Checklist: none -- <why>`); `selfcheck` and the precheck send back one that says nothing, or that closes an issue
  with lines not reported done. The gate ticks the boxes: at the merge for the PRs it watches, every 30 min for every
  other landed PR (headed sessions, golden-group members), and once a day for lines that name graph-shape cases main's
  catalogs have settled (`case_catalogs`, `""` = off).
- **Housekeeping.** Removes finished worktrees, reaps stale containers, keeps a daily scorecard.
- **Alerts (ntfy).** Gate crashes, Claude or GitHub login failures, disk RED, long or looping usage limits, worker
  failure streaks, owner items waiting 12 h, a stale gate (hourly watchdog), a reboot, and a summary after an
  internet outage. A stop with no expiry pages every `stop_remind_h` (6).
- **Stop (`promoter-bot stop --hours H --reason R` / `promoter-bot start`).** A stop lifts itself after `--hours` (default
  `stop_default_h`, 8); `--indefinite` or a bare `touch churn.stop` never expires but keeps reminding the owner.
- **Rescue (`promoter-bot rescue` status / `brief` / `now`; off unless `rescue.enabled`).** When no Claude worker has run
  for `rescue.after_h` (2) and nothing legitimate explains it (a stop, a usage-limit or battery pause, offline,
  max_workers 0, box RED), the hourly watchdog starts one detached Opus session as on-call: it diagnoses the idle box,
  uses churn's own levers (unblock waits, queue focus steps, open filler, `promoter-bot tick`) and reports to the owner. It
  never lifts a stop, changes limits, merges or edits churn. The host's config orders its choice of work:
  `"rescue": {"enabled": true, "priorities": ["..."], "rules": ["..."], "after_h": 2, "cooldown_h": 4,
  "max_per_day": 3, "model": "opus", "budget_usd": 10}`. A stalled need is asked again after `stall_rearm_h` (2).

Host settings live outside the code in `~/.config/promoter-bot/config.json` (or `$PROMOTER_BOT_CONFIG`); every key is
optional:

```json
{
  "project_root": "/data/myproject",
  "state_dir": "/data/myproject/handoffs",
  "repo_dir": "/data/myproject/repo",
  "worktree_dir": "/data/myproject-worktrees",
  "repo": "your-org/your-repo",
  "dashboard_repo": "your-org/squid-bot",
  "tick_cwd": "/home/you",
  "python": "/data/myproject/venv/bin/python",
  "goal_reports": {"fetch": "generated", "ref": "origin/generated", "path": "docs/language_status/evidence_report"}
}
```

`PROMOTER_BOT_HOME` (or its older name, `CHURN_HOME`) overrides the state directory.

Between gate ticks, `promoter-bot poll` (every 2 min, `systemd/churn-poll.timer`) makes one gh call and starts the gate at
once when a watched PR changed (a red check labelled needs-fix, a push, a merge), so a fix starts within minutes.
It is installed with the gate ([`systemd/first-install/`](systemd/first-install/README.md)).

Sync pulse: hourly, the gate fetches this install's own checkout and, when origin/main is ahead, runs origin/main's
tests (config `python`, which needs pytest) in a temp worktree, fast-forwards, and installs new or changed
`systemd/` units (enabling new timers). It waits up to 3 h for running workers, never touches a dirty or diverged
checkout (it alerts instead), and alerts once when a main fails its tests here. `promoter-bot sync` runs it now; `churn
status` shows the install's version and how far behind it is.

Skills: host-private files live in the private repo `promoter-bot-private`, checked out at
`~/.local/src/promoter-bot-private` (config `private_dir`). The same pulse fast-forwards it to its upstream and links
each `skills/<name>/<file>` into `~/.claude/skills/<name>/<file>` when that file is missing or identical; a copy that
differs is left alone and alerts once a day. `promoter-bot skills` runs it now. One-time setup per host:
`gh repo clone squid-protocol/promoter-bot-private ~/.local/src/promoter-bot-private`.

Tests: `python3 -m pytest -q tests` (each test runs against a tmp `CHURN_HOME`, never the live state).

## The RSI lane

The system's weekly look at itself is one lane, on by default and outside the focus, running one job at a time. `promoter-bot rsi`
shows it.

- **Retro** (`promoter-bot retro`): prunes and promotes the rules workers read, from the week's run data.
- **Conflict job** (`promoter-bot rsi conflicts` prints the measure): plan holds are per file, so a file many slices edit makes
  them run one at a time. Each week churn measures, with no model and no GitHub, which files held runs and took commits.
  A code or test file past the thresholds launches one capped Opus session, which splits it without changing behaviour,
  following the repo's `hot-file-split` skill. A week with no candidate spends nothing. Set it up with
  `promoter-bot rsi set conflicts issue N`, where N is a standing issue in the target repo.

## The credit lane

Prepaid API credit (`promoter-bot credit add USD`; key in `~/.config/promoter-bot/anthropic-credit.key`) runs extra workers
whose `claude -p` bills the API, with their own ledger, floor and `max_running`. `promoter-bot credit` shows it.

**Credit ticks** (opt-in, off by default: `promoter-bot credit ticks on|off`). While the plan is paused on its limit, churn
normally stops reviewing. With this switch on and the lane funded, the gate runs in full during the pause: the model
tick that reviews, merges and sends back bills the API key (capped per tick), and every Claude launch or send-back while
paused goes on the credit lane (key, credit budget cap, credit ledger) or is refused, never on the plan. The tick's status
file tells it so. RSI and experiment launches wait for the reset. Caps (`promoter-bot credit set KNOB V`): `tick_cap_sonnet`
$1.50, `tick_cap_opus` $4, `ticks_per_hour` 3, `tick_day_usd` $25 of ticks per 24 h, plus the lane's `floor_usd` and
`max_running`. With the switch off, no key, a rate-limit hold, or not enough credit for one tick, a pause behaves as it
always has. `promoter-bot status` and `promoter-bot credit` show the switch, its spend, and whether it is running now.

## The solver lane

A token-free lane (owner 2026-11-02; off by default: `promoter-bot solver on`). It runs gitgalaxy's
`tests/tools/strengthen.py` with `tests/tools/branch_solver.py backend` as the input source instead of a model, so new
equivalence inputs cost no tokens. `promoter-bot solver` shows it (`pick` names the next case; `forget CASE`, `set KNOB V`).

- **Gate (each tick, also during a plan pause and on credit ticks).** Off, workers paused, a run already live, the
  solver's `backend` not on origin/main (the gate's `churn-tools` checkout), no free heavy slot (box GREEN with
  `free_slots` >= 1), `max_per_day` (6) runs in 24 h, `cooldown_min` (30) since the last, or z3 missing in the config
  `python` (re-checked every `z3_recheck_h`, 6): it stays quiet and keeps the reason for `promoter-bot solver`.
- **Pick.** Burned-estate call / CICS cases (`estate4_draw.BURNED_NAMES` plus cics-crucible) with open net branch gaps:
  `det_sweep_coverage/<case>.json` uncovered outcomes minus `infeasible_outcomes/<case>.json`, most gaps first. A case
  is skipped while its fingerprint (the blobs of its case, coverage and infeasible records and of the solver and
  strengthen scripts at origin/main) matches its last attempt, so it is tried again only when main changes one of them.
- **Run (`promoter-bot _solver RUN`, detached).** A detached gitgalaxy worktree at that main; strengthen (`--rounds 1
  --no-mutation`) under `heavy-run.sh`. Covered branches up and the case still proven: the candidate case goes over
  `case.json` (same indentation), `ladder_refresh.py` refreshes the ledgers, and a DRAFT PR opens (no labels; body =
  strengthen's report plus the refresh log; a failed refresh is flagged at the top). No PR over the 5-file rule or when
  a watched PR or live worker holds the same `case.json`. A port that differs on a new input is a port gap: no PR, the
  owner is told. Every outcome is booked under `solver.attempts`; the worktree goes, and so does the work dir unless a
  person should look at it.
- **Host config (optional).** `"solver": {"env": {"CICS_CRUCIBLE_PATH": "..."}}` in the config file adds environment
  for the run; JAVA_HOME (JDK 17) and the corpora path come from the worker environment.

## The mechanical rebless

A token-free fix for the commonest conflict (owner 2026-12-09; on by default, `"auto_rebless": false` in the config file
turns it off). When an open PR conflicts with main ONLY in golden masters (`tests/golden_master_audit/`,
`tests/golden_master_zero_dep_audit/`), the gate books it as due instead of queueing a worker, and a detached
`promoter-bot _rebless RUN` does what the worker's regenerate brief said: merge origin/main into the PR branch in a
scratch worktree, take main's golden masters, re-bless both legs with `crucible_check.py --update --yes` under
`golden-lock.sh`, run `pr_gates --fast`, and push an ordinary merge commit (never forced).

- **A conflict's own label does not count as a red.** The shepherd marks every conflicting PR `shepherd:needs-fix`. The
  gate triages such a PR first: with no real red at its head it takes the conflict paths (update-branch, JSON merge, this
  lane); a real red, a send-back or an unreadable triage goes to a worker. Liveness leaves a PR alone while this lane has
  it or a run on it is settling, so no model tick queues a worker in between.
- **One try per head.** A failed bless, red gates, a refused push, any other conflicting file, a run that dies, or a PR
  waiting past `auto_rebless_wait_h` (6) goes to today's worker, whose brief says what the gate's try hit. A PR pushed
  4 times in 24 h is looping and goes to a worker too. A PR in an open rebless batch is the batch's.
- **One golden-moving PR at a time.** One run at a time (box GREEN with a free heavy slot, workers not paused, churn not
  stopped), and after a push the next waits until that PR has merged, closed, moved or conflicts again (at most
  `auto_rebless_wait_h`): a re-bless made while another golden PR is about to land is wasted when it lands.
- **Counting.** Runs live in `churn-runs/rebless-*` with no `pr` key, so they are never model fix runs; the scorecard's
  `quality.mechanical` counts `rebless` (pushed) and `rebless_fallback` (left to a worker). `promoter-bot status` shows
  the lane on one line.

## The local model lane

Small one-shot judgements can run on a local GPU through [Ollama](https://ollama.com) instead of Claude. Settings go in
`config.json` under `local_llm` (all optional): `url` (default `http://127.0.0.1:11434`), `model` (`gemma4:12b`),
`num_ctx`, `timeout_s`, `fallback` (the Claude model used when the local call fails, default `haiku`) and `shadow`.

- `cause_model` / `lesson_model` set to `"local"` (or `"local:<ollama model>"`) send the fix-run cause labels and the
  lesson grades to the local model. A failed call falls back to Claude, so a busy or stopped Ollama drops nothing.
- `"shadow": ["followup"]`: the gate asks the local model whether each merged "Part of" PR finished its issue (two per
  pass, outside the state lock) and never acts on the answer. `churn followup done` records Claude's decision beside
  it in `local-shadow.jsonl`. `churn local shadow` reports the agreement against chance (always giving Claude's most
  common answer) and lists the disagreements, so a job moves to the local model only on evidence.
- `churn local status` shows the settings; `churn local test` makes one call and times it.

## License

MIT License. Copyright (c) 2026 Joe Esquibel / Squid Protocol. See [LICENSE](LICENSE).
