# Repair

`travelops repair` turns what the journal saw break into tickets, hands a ticket to an agent that nobody
watches (the user starts it; nothing runs on a schedule), and checks the agent's change by gates that the mechanism writes and runs. The patch is left in
`data/repairs/<ticket>/` for the user to apply and commit. Code: `src/travelops/repair.py`; the agent's
instructions: `src/travelops/repair_prompt.md`.

What it can and cannot repair: a loud break (an answer the parser no longer reads, our own exception) that
replays from the journal. A silent break (ok, plausible, wrong) becomes a `check` ticket with the evidence, for
a person to compare with the site; no agent writes a fix for it.

## Commands

```bash
travelops repair scan [--days 7] [--json]   # new tickets only, one line each
travelops repair list                       # every ticket and its state
travelops repair export TICKET DIR          # a data dir with only that ticket's runs
travelops repair run TICKET [--from-tree] [--keep] [--max-turns 60] [--max-budget-usd 5] [--minutes 45]
travelops repair dismiss TICKET [--days 30] [--note "..."]
travelops repair sandbox-check              # once, by hand, on this machine, and again after claude updates
```

`--claude PATH` (or `TRAVELOPS_CLAUDE`) names the claude executable.

## Scan

Each unparsed or failed run of the window has a cause and a break key from `review` (the source, the cause, the
reason without dates, ids and numbers). One key is one break, whatever the number of its runs.

| Cause | Ticket |
|---|---|
| `shape`, `ours`, and a replay on today's code still `unparsed`/`failed` | `repair` |
| `shape`, `ours`, and no run replayable (no tape, no answer) | `needs_live`, with the exact search to type |
| `shape`, `ours`, and the replay is ok | none: already fixed (an open ticket for it becomes `fixed`) |
| `site`, `budget`, `network`, `config` | none: listed in `--json` under `not_ours` |
| alerts `prices_far_off`, `source_diverges`, `answers_dropped`, `empty_where_others_found` | `check`, with the evidence |

Tickets live in `data/repairs/<slug>/ticket.json`. A ticket `dismissed` until a date not yet reached stops a
new one for the same key whatever its kind; one `open` or `pending_patch` (a patch passed and waits for the
user) stops a new one of the same kind; a `fixed` or expired one does not.

## Run

1. A workspace in the temp folder, outside the repository: `work/` from `git archive HEAD` (or, with
   `--from-tree`, the files as they are on disk: tracked ones with their uncommitted changes and untracked ones git
   does not ignore), and `journal-export/` from `export` (a name without `data` in it, which a user's deny
   rule for data folders would match): a fresh journal with only this source's runs of the window and their kept
   answers, a raw cache with only the answers on those runs' tapes (`RawCache.copy_tape`), and the ticket's own
   answers as files under `journal-export/answers/`. No searches, tools, views, outcomes, profile or browser sessions.
2. `uv sync --offline --frozen` in the copy; `travelops` must import from the copy (the import runs in the
   gates' sandbox). A failure is status `infra`.
3. `claude -p` in `work/`, the prompt on standard input, with `--setting-sources ""` (none of the user's or the
   copy's settings files: their allow rules, hooks and env would merge in), `--strict-mcp-config` and an empty
   MCP config (no travel-ops tools, no mail, no Drive), `--permission-mode dontAsk`, an allowlist (Read, Glob
   and Grep in the workspace, Edit in `work/` but not `work/.claude/`, `uv run pytest`, `uv run travelops
   replay|reparse`), `--max-turns`, `--max-budget-usd`, and settings with the sandbox on (`failIfUnavailable`, no
   unsandboxed retry, no allowed domains with `strictAllowlist`, writes only to `work/`, `journal-export/` and
   `tmp/`), hooks off. Its environment is an allowlist (PATH, HOME, locale, terminal, the API key and proxy
   variables claude needs): the shell's other tokens and keys stay out. No flag stops claude by the clock:
   after `--minutes` the runner sends SIGTERM to its process group, then SIGKILL.
4. Then nothing the agent could touch is trusted: the code before (`base`) is copied again, the change is read as
   the difference between `base` and `work` (outside `.venv`, caches and `.git`) and put onto a fresh copy
   (`check`), and the data is exported again for the gates.
5. The static gates (G3, G5, the static half of G2) read the change. Only when all pass is anything of it run:
   the environments of `base` and `check`, then G2's tests, G1 and G4.
6. `report.md`, `report.json` and `patch.diff` in `data/repairs/<slug>/`, and `git apply --check` of the patch
   against the user's tree as it is (it writes nothing). The workspace is deleted unless `--keep`. The ticket
   becomes `pending_patch` when the status is `ready`, and stays `open` otherwise.

Statuses: `ready` (every gate `pass`, G4 may be `no_data`), `rejected` (a gate failed), `no_patch` (the agent
changed nothing, or was stopped by the clock before it did), `infra` (the environment, or a suite that fails the
same way on the code before).

## Gates

The gates' commands (the import probe, `pytest`, `travelops replay --json` with each copy's own code and
`TRAVELOPS_DATA` on a fresh copy of the export) run under macOS `sandbox-exec`: no network at all, localhost
included; nothing read from the home folder, the travel-ops data or the profile beyond the copy, the Python it
runs on and uv's cache; writes only inside that copy and its scratch folder; no Apple events and none of the
services that open a URL or resolve a name. Their environment is an allowlist (PATH, a scratch HOME, locale,
TMPDIR, uv offline).

- **G1, the ticket's runs.** The mechanism replays them by number: at least one must break on `base`
  (`unparsed`/`failed`), and every one that breaks there must be `ok` on `check`. The agent's own test cannot
  stand in for this (a test with a new import or a fixture of its own passes anything). A replay that matched
  answers by method and address only (`inexact`: the request's key changed since the run) is flagged.
- **G2, tests.** Every test id that `pytest --collect-only` gives on `base` is collected on `check` too (a
  shorter parametrize list, a rename or a `live` mark, which the suite deselects, loses one). The whole suite
  green on `check`; when it is not, the suite on `base` says whether the failures are the change's (`fail`) or
  the machine's (`infra`). Before anything runs: no test file deleted, no test function removed, no
  `conftest.py` added or changed, no `skip`, `skipif`, `xfail`, `importorskip`, `live`, `pytestmark`,
  `pytest_plugins` or pytest hook added. Existing tests may change (a site does change): every one that did is
  shown to the user as a diff of the whole function (a `return` before the assertions shows there), and every
  existing fixture that changed is listed with the size of its change.
- **G3, what the change touches and calls.** Only files under `src/travelops/` and `tests/`; none of
  `net/`, `sources/base.py`, the journal and replay, the search runner, the CLI, `app.py`, `review.py`,
  `scrub.py` or the repair code itself (each of those is what a gate runs on). The AST of every call on
  `ctx.net`/`ctx.browser`, or handed `ctx` (a source's MCP client, a page helper), with its arguments, the
  same in every module of `base` and `check`; `RULES` the same; every assignment at module or class level in
  `src/travelops/sources/` the same (the addresses, parameters and headers of requests live there; a new
  constant goes inside its function). Every import is resolved, relative ones from the file's package, name by
  name: nothing beyond the standard library's text and number helpers, and nothing of travel-ops' network
  layer, search, journal, replay, CLI, app, MCP server, review, scrub, profile or repair code (tests may import
  travel-ops outside `net` and `repair`, and `pytest`, `pathlib`, `gzip`, `tests`); no name such as `os`
  imported from anywhere. No new `eval`, `exec`, `compile`, `open`, `__import__`, `getattr`, `setattr`,
  `delattr`, `vars`, `globals`, dunder attributes (`__globals__`, `__dict__`, ...), attributes of an imported
  module set from here, use of `os`, `subprocess`, `socket`, `sys`, `importlib`, `shutil`, `urllib`, `http`, file
  writes or process calls; no new URL or host literal in source code (in tests, flagged); no code that looks for the test run; at most 150 changed code lines;
  bidirectional and invisible characters fail, other non-ASCII lines are flagged. No binary files, no links.
- **G4, the source's other answers.** Every other run of the source since the break, replayed on `base` and on
  `check`: none that was `ok` may stop being `ok`, none may lose more than half its offers. Flagged for the
  user: offer counts that moved, a cheapest price that moved by more than 1 %, a field whose share of None
  rose. Under five replayable answers the gate says `no_data`, not `pass`.
- **G5, fixtures.** Every text file the change adds under `tests/` goes through `scrub.py` (written back when
  that changes what it holds), and then must hold no JWT, cookie, bearer token, token in a URL, e-mail address
  (other than example.com) or IP address (other than loopback). The user's airports from `profile.yml` and the
  ticket's travel dates in a fixture are flagged: fixtures go into a public repository. The journal itself is not
  scrubbed: a replay must see what the parser saw.

What the gates do not see: a change in how the arguments of a network call are built in a function away from
the call (a helper that builds the parameters; module and class settings are held), behaviour that only a live search shows (coverage and notes of Booking's and
Airbnb's walks), and anything about a silent break.

## The sandbox

The permission rules match command text and are not a security boundary (`sh -c` gets around them); the
sandbox is, for Bash and its children. Read, Edit and other built-in tools follow the permission rules only.
Whether the sandbox applies in `claude -p` the documentation does not say: `travelops repair sandbox-check`
runs `claude -p` once with the agent's settings, allows by rule a `curl` to a site and a write outside the copy
(through Python, where no command check sees the path), and records in `data/repairs/sandbox-check.json`
whether the sandbox stopped both. Some of the settings (`strictAllowlist`, keys newer than the installed claude)
may be ignored by an older claude; the check is what counts. `repair run` refuses until a check passed with the
`claude --version` it is about to run.

The agent runs as the `claude` on `PATH` (or `--claude`, `TRAVELOPS_CLAUDE`), logged in as its owner: run
`claude` once in a terminal and `/login` there. The runner starts it without the variables of whatever Claude
Code session launched the runner, so a desktop session's own login does not carry over. A check that ends with
"Not logged in" did not run its commands and proves nothing.
