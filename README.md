# orchestrator

Turns Jira issues into reviewed GitHub pull requests. Each issue is handed to a worker
agent in its own git worktree, the result is built and tested locally, a second agent from
a different vendor reviews it, review findings go back to the worker, and a draft pull
request is opened. Work that cannot be completed produces a findings report that is
attached to the Jira issue and published to Confluence.

The design is in [`docs/design-plan.md`](docs/design-plan.md). This README covers setup
and daily use.

## Requirements

- macOS, Linux, or Windows 10/11 (see [Windows](#windows)).
- Python 3.13 or newer, `git`, and the `gh` CLI (authenticated or with a token).
- The agent CLIs you configure: `claude` for Claude Code, `codex` for Codex, and
  optionally `gemini`, `opencode`, `hermes`.
- A `~/.netrc` entry for `datalogics.jfrog.io` so mkenv can install packages.
- Credentials as environment variables or `~/.netrc` entries: a Jira API token, a GitHub
  token with `repo` scope, and an API key for each agent runtime.

## Setup

```bash
python mkenv.py                      # creates python-env-<hostname> with all dependencies
bin/orchestrator init                # writes a commented orchestrator.yaml
$EDITOR orchestrator.yaml
bin/orchestrator doctor              # checks credentials, adapters, shares, MCP sources
```

`bin/orchestrator` runs the package from the mkenv virtual environment without activating
it. Activate the environment instead if you prefer:

```bash
. ./python-env-$(hostname -s | tr '[:upper:]' '[:lower:]')/bin/activate
python -m orchestrator --help
```

On Windows, run `bin\orchestrator` (`bin/orchestrator.cmd`) from PowerShell or cmd; the
environment's programs are in `python-env-<hostname>\Scripts`.

`doctor` exits non-zero while anything is wrong. It also lists, per role, which limits the
chosen runtime enforces natively and which the orchestrator enforces softly.

Unless `--offline` is given, it sends one throwaway prompt through each role's own login and
model. A credential or model name is only settled by the service, and the reviewer runs last,
so without that probe a bad one surfaces after a worker, a build and a test suite are paid for.

## Windows

The orchestrator runs natively on Windows; under WSL it is simply the Linux build. Natively,
these things differ:

- **Git for Windows is required**, not just a `git.exe`: Claude Code runs its Bash tool in Git
  Bash (set `CLAUDE_CODE_GIT_BASH_PATH` if `bash` is not on PATH), and `git push` runs the
  orchestrator's one-off credential helper with Git's `sh`.
- **Launcher:** `bin\orchestrator` runs the venv's Python in UTF-8 mode. Without it Python
  3.13 reads and writes files in the Windows code page; the package names UTF-8 for its own
  files, but third-party output would not.
- **Credentials:** `netrc_machine` reads `%USERPROFILE%\.netrc`, or `%USERPROFILE%\_netrc`
  when there is no `.netrc`, as curl and git do.
- **Shares** take a `windows:` path, a UNC path or a mapped drive:
  `paths: {darwin: /Volumes/raid, linux: /raid, windows: '\\server\raid'}`. Mapped drives
  belong to a logon session, so a daemon started outside your session sees only UNC paths.
- **Programs are looked up on the agent's or build's own PATH**, as on POSIX, with `PATHEXT`.
  Agent CLIs installed with npm are `.cmd` shims; the orchestrator runs the shim's node script
  directly, because cmd.exe would re-parse the arguments (Claude Code's JSON schema among them).
  Any other `.bat` or `.cmd` program, in `build:` or `test:` for example, runs only when none of
  its arguments contains `" % ! ^ & | < > ( )` or a newline.
- **Build and test commands run without a shell**, as everywhere, so they must be Windows
  programs: `python -m pytest`, not `./run-tests.sh`. A repository whose commands differ by
  platform needs a separate config for Windows. Windows venvs have no `python3.exe`.
- **Stopping agents:** a timeout or cancel kills the agent's whole process tree with
  `taskkill /T /F`; there is no SIGTERM-first grace period.
- **Command-line length:** Windows caps a command line at 32,767 characters. OpenCode and Hermes
  take the prompt as an argument, so a long prompt fails there; Claude Code, Codex, and Gemini
  CLI read it from stdin.
- **Codex's sandbox** on Windows is not the Seatbelt (macOS) or Landlock (Linux) sandbox that
  keeps the reviewer read-only elsewhere, and `doctor` warns about it. Confirm that your Codex
  version enforces `--sandbox read-only` before relying on it.
- **The daemon:** `serve --detach` starts it with its own hidden console, so it survives the
  terminal and the agents it starts open no windows. `serve --stop` creates
  `<state_dir>\serve.stop`, which the daemon polls for, since Windows has no SIGTERM; Ctrl-C and
  Ctrl-Break stop a foreground daemon. To start it at logon, use a Task Scheduler task that runs
  as you, only when you are logged on.

The test suite drives fake agents through POSIX shell scripts, so it runs on macOS and Linux;
`tests/test_windows.py` covers the Windows-only logic there. On Windows, prove each adapter with
`orchestrator conformance <runner>` instead.

## Running

```bash
bin/orchestrator run PROJ-123 PROJ-140 --dry-run    # everything except push, PR, Jira, Confluence
bin/orchestrator run PROJ-123 PROJ-140              # the real thing
bin/orchestrator run EPIC-7                         # expands to the epic's children, dependency-ordered
bin/orchestrator run PROJ-123 --show-prompt         # fetch context and print the worker prompt only
bin/orchestrator status                             # recent runs
bin/orchestrator status 20260903-141500-a1b2c3      # one run's tasks
bin/orchestrator resume 20260903-141500-a1b2c3      # continue an interrupted run
bin/orchestrator run PROJ-200 --workflow feature    # spec -> approval -> red tests -> implementation
bin/orchestrator resume <run> --approve PROJ-200 --decisions answers.md   # accept the spec, with answers
bin/orchestrator resume <run> --revise PROJ-200 --decisions changes.md    # send the spec back
bin/orchestrator clean --older-than 7d              # remove old run directories and worktrees
bin/orchestrator conformance codex --role reviewer  # prove an adapter works (spends tokens)
bin/orchestrator config-reference                   # every accepted YAML key, from the schema
bin/orchestrator --help                             # the workflow, inputs, outputs, exit codes
```

Every command accepts `--help`. `orchestrator --help` explains the workflow and what the tool
reads and writes; `orchestrator config-reference` documents each configuration key with its
type, default, and meaning (`--format markdown` for a document, `--section agents` to narrow).

Bugs take the default path: implement, build, test, commit, review, PR. Feature work (routed by
Jira issue type through `workflows.feature_issue_types`, or forced with `--workflow feature`)
adds a specification phase and red/green test discipline:

1. **Specify.** The worker reads the issue and the code and writes acceptance criteria, the
   public API surface, the tests that will prove each criterion, assumptions, and questions.
   The reviewer critiques it. The task stops at `AWAITING_APPROVAL`; the spec is attached to
   the Jira issue and saved as `spec.md` in the task directory.
2. **Approve or revise.** `resume --approve KEY` continues; `--decisions FILE` attaches your
   answers and binding instructions, which the worker, the reviewer, and the PR all see.
   `resume --revise KEY --decisions FILE` makes the worker rewrite the specification. Both can
   also be done from the web page's Approvals tab (see below).
3. **Red.** The worker writes the tests and only the interface stubs they need. The
   orchestrator builds, runs them, and requires them to fail as assertions (not build errors or
   resource problems, see `red_reject_patterns`), then commits them as the red commit. With
   `pause_after_red: true` the task stops at `RED_REVIEW` with `red.md` attached to the issue so
   a person can inspect the tests and their inputs; `resume --approve` starts the
   implementation and `--revise` sends the tests back.
4. **Green.** The worker implements the specification. Build, the red tests plus anything the
   worker adds, pre-commit, and the green commit follow. The red commit is never folded into
   the green commit, whatever `commit.squash` says; the PR always shows the tests failing
   before the change and passing after it. `commit.squash` (`phases`, the default; `all`;
   `none`) only decides what happens to checkpoint commits the agent made itself.
5. **Review against the spec.** The reviewer judges each acceptance criterion. Findings that
   ask for behaviour the spec does not cover are marked `spec_gap` and go into the PR as open
   design questions instead of consuming fix rounds.

`run` exits 3 when every remaining task is waiting for approval.

Each run writes to `<state_dir>/runs/<run-id>/`: per-issue prompts, agent transcripts,
build and test logs, the diff sent for review, the PR body, `findings.md` when blocked,
and `audit.jsonl` recording every external side effect and every share copy.

## Web monitor

```bash
bin/orchestrator serve                  # foreground; Ctrl-C or SIGTERM stops it (Windows: --stop)
bin/orchestrator serve --detach         # background, output to <state_dir>/serve.log
bin/orchestrator serve --status         # pid and URL of the running daemon
bin/orchestrator serve --stop
```

`serve` runs one daemon per config and serves a status page, `http://127.0.0.1:8765/` by
default (`web.host`, `web.port`, or `--host`/`--port`). The Agents tab lists every worker and
reviewer in recent runs, including runs started with `orchestrator run` in a terminal: which
runtime and model, what it is doing (`work`, `fix-2`, `review-1`), its status, the task's stage,
elapsed time, turns, and cost. It refreshes every 5 seconds.

The Runs tab lists recent runs and adds work: enter issue or epic keys, pick a workflow, and
submit. **Dry run** is unchecked by default, since a dry run still spends tokens; submitting a real
run asks for confirmation, because it pushes, opens PRs, and writes to Jira. The daemon reads the issues from Jira first (an epic
expands to its children), so a bad key is refused on the spot, and so is a key that already has
an unfinished task in a queued, running, or paused run. Each submission becomes one run, which
waits as `queued` while `web.max_concurrent_runs` runs (default 1) are already going, and while
the agents' logins fail their probe.

Each run in the table has the actions that apply to it. **Cancel** stops a queued or running run
this daemon drives: its agents are killed, its tasks stay checkpointed where they were, and the
run is left `cancelled`. **Resume** queues an interrupted or cancelled run again from those
checkpoints, and **Retry failed** / **Retry blocked** reopen those tasks at the stage they
stopped in, like `resume --retry-failed` and `--retry-blocked`. Runs started with
`orchestrator run` can't be cancelled from the page while their process is alive, but once it has
stopped they can be resumed there. Resuming or retrying a run that isn't a dry run asks for
confirmation.

Each task on the Agents tab has a **details** link (**why?** when it is blocked or failed), and
so does each task in the Runs tab's Tasks column, for runs that have left the Agents tab. It
opens a panel that says plainly where the task stands. For a task that ended without a PR, the
panel shows the stage it stopped in and why, the worker's questions for the reporter, the findings
report, the branch and worktree, and the cost. Once the run has stopped, the panel also has a
message box for talking to the task's worker:

- **Ask** sends a question. The worker answers from its own session, so it remembers what it did,
  with read-only access to the worktree and shares. The task doesn't change. The run is held while
  the worker answers, and the answer appears in the panel's conversation.
- **Instruct and retry** (blocked and failed bugfix tasks only) records your instruction, reopens
  just that task, and resumes the run. A task the worker blocked goes back to the worker; one that
  ran out of fix rounds or had nothing to commit goes back as a fix round. A failed task stopped
  on an orchestrator error, so the stage that failed runs again. The worker's session continues
  with your instruction, which every later worker prompt also carries. If the task then completes,
  the usual build, tests, review, and PR follow.

Questions and instructions are kept with the task and recorded in the run's audit log.

The **Approvals** tab lists every feature task that waits for a person, longest wait first, and
shows their number in the tab's name. **Review** opens the task's panel with the specification
(`spec.md`) or the failing tests (`red.md`) rendered, and the message box then offers:

- **Approve** accepts it and resumes the run, as `resume --approve` does. Anything written in
  the box is attached as your decisions, which the worker, the reviewer, and the PR all see.
- **Send back** makes the worker rewrite it to what you wrote, as `resume --revise` does. It
  needs text, and a specification can be sent back `workflows.feature.spec_revisions` times.

This works for any paused run, whether the page or `orchestrator run` started it.

**Shut down**, in the page header, stops the daemon just as `serve --stop` or SIGTERM does,
after a confirmation that says how many runs it will interrupt. Stopping the daemon, by any of
these, leaves the runs it was driving `interrupted`. With `web.resume_on_start: true`
a restarted daemon queues them again; runs you cancelled, and runs started from the CLI, are left
alone. It is off by default, so a restart never spends money unasked.

Before opening the port the daemon runs doctor's checks, including a one-line prompt through
each role's own login, and refuses to start if anything fails (`--offline` skips the probes and
connectivity checks). Run it as your own user in your login session, from a terminal, `--detach`,
or a per-user LaunchAgent or `systemctl --user` unit, so agents can use your Claude subscription
login; on macOS that login lives in your login keychain, which a system-wide service cannot
reach.

Only one operator controls the daemon. Listening on anything other than a loopback address
requires `web.auth`, which names where the operator's token lives; browsers log in as user
`operator` with the token as password. `web.public_read: true` lets others view without it, and
`web.tls` serves HTTPS. The design, including the control tabs still to come, is in
[`docs/web-monitor-design.md`](docs/web-monitor-design.md).

## Slack intake

`orchestrator slack` lets anyone in one Slack channel start work and follow it. A message in
the channel that begins with a request starts a run for that issue:

> Fix Jira card APDFL-1234
> Look at NOR-1234
> Fix APDFLINT-12 in docling, dry run

A key mentioned in passing ("did anyone fix APDFL-1234?") starts nothing. The bot reacts 👀,
picks the config for the issue's project key, and follows the run in the message's thread. It
posts an opening message, keeps one status message up to date (stage, fix round, cost), and
posts each fix round and the outcome. The outcome is the pull request link, why the task was
blocked and its questions for the reporter, the error, or the specification or failing tests
waiting for approval. When the task stops, a ✅, 🛑, ❌, or ⏳ reaction marks the request.

Replies in the thread reach the work. They do the same things as the web page's task panel:

- **A question** (ending in `?`, or starting `ask:`) goes to the worker, which answers in its
  own session with read-only access. The answer is posted in the thread.
- **For a blocked or failed task,** any other reply is an instruction. The task is reopened with
  it: a blocked task goes back to the worker, and a failed one runs the stage that failed again.
- The bot says in the thread how it took each reply, and what to reply when it took it wrong.
- **For a task waiting for approval,** `approve` (or `approve: <decisions>`) accepts it. Any other
  reply sends it back to be rewritten.
- `status`, `cancel`, `resume` (after a restart or a cancel), `retry` (failed and blocked tasks),
  and `help`.

The worker can be reached only once it has stopped. While it is working, the bot says so; reply
`cancel` first if it should stop. When a run has several issues (an epic), start the reply with
the key: `APDFL-12: try the other branch`.

**Setting it up:**

1. Create the channel, `#orchestrator` (private, so membership is deliberate).
2. Create the Slack app from `docs/slack-app-manifest.yaml` and install it. Generate an
   app-level token with scope `connections:write` (`xapp-…`), and copy the bot token (`xoxb-…`).
   Put both in environment variables or `~/.netrc`; never in YAML. Invite the bot to the channel.
3. `bin/orchestrator init --slack` writes `slack.yaml`. Fill in the channel and workspace IDs, and
   map each Jira project key to the config that works on it. A project whose issues live in
   several repositories maps to a list; the bot asks which one unless the message names it.
   `config-reference --slack` lists every key.
4. Keep `dry_run: true` until a run has gone end to end, then turn it off.

```bash
bin/orchestrator slack --check            # every startup check, including Slack; then exit
bin/orchestrator slack                    # foreground; Ctrl-C or SIGTERM stops it (Windows: --stop)
bin/orchestrator slack --detach           # background, output to <state_dir>/slack.log
bin/orchestrator slack --status
bin/orchestrator slack --stop
```

The bot connects to Slack over Socket Mode, an outbound websocket, so nothing listens on a port
and the machine needs no inbound access. It drives the runs itself, the way `serve` does, with
each project's `web.max_concurrent_runs` and `web.resume_on_start`. It locks each project's
`serve.pid`, so `serve` and the bot never drive the same runs: stop `serve` for a project before
starting the bot. The bot's own state (the thread-to-run map and its audit log of Slack
requests) lives in its `state_dir`; the runs stay in each project's.

**Who can do what:** anyone in the channel (and in the configured workspace) can start work and
talk to the worker. Everyone in the channel is an operator. Each request and reply is recorded
as `slack:<user id> (<name>)` in the bot's audit log, in the run's audit log, and in the task's
conversation. Messages from other channels, direct messages, bots, and people from other
workspaces are ignored. Slack text reaches agents only the way the web page's does: as a
question or an instruction in the task's conversation.

**Running it as a build user on Windows** (`devauto`, for example). The bot runs as an ordinary,
unprivileged account dedicated to it. That account holds the agents' logins, the GitHub and Jira
credentials, and the ssh keys for the build machines:

- Start it from a Task Scheduler task that runs as that user, *whether the user is logged on or
  not*, with the password stored so that the user's profile and Credential Manager are loaded.
  Run `slack --check` from the same task once: it probes every agent login the way the bot
  will. A login that works only in an interactive session (a subscription login kept by the
  desktop session, for example) fails there and needs an API key (`token_env`) instead.
- Shares must be UNC paths; mapped drives belong to a logon session.
- Builds for other platforms use `platforms:` as below. Windows' own OpenSSH client (`ssh.exe`)
  is the transport, and its keys and `known_hosts` live in that user's `%USERPROFILE%\.ssh`. Run
  `orchestrator doctor` (online) as that user to check every build machine.

## Builds on other platforms

The product is cross-platform, and a change often touches code this host does not compile: a
branch under `#ifdef __linux__`, a file in a macOS directory. That code is built and tested on a
platform that compiles it before the pull request opens, so CI is the second check and not the
first build.

No task is pinned to a platform, and nothing is built elsewhere by default. The worker, fixer, and
reviewer examine the code the change touches and state what the host cannot build as traits, as
general as the code: `linux` for code under a Linux conditional, `unix` for code for every
non-Windows system, an architecture only for architecture-specific code. Each platform under
`platforms:` lists its `traits`, and the orchestrator builds on the fewest platforms that cover
what was stated: code that is only `linux`-specific builds on one Linux machine of either
architecture. CI's matrix is not repeated.

Setup, the build, the red check, and the tests then run on this host and on each of those
platforms over ssh, at the same time. A failure on any of them goes back to the worker with that
platform's log, its paths rewritten to the local worktree. The agents, pre-commit, the commit, the
review, and the PR always stay on this host. A machine runs one step at a time, so tasks take
turns on it. The PR says what was built where and why.

When no reachable machine can build a requirement, the task is blocked as `missing-platform`
rather than sent to CI unbuilt. Tell the task `continue without NAME` to go on without it, or
`build on NAME` to add a platform; `run --also-on NAME` adds one for a whole run, and
`run --local-only` keeps a run on this host. A platform with `same_as_host` is this host's own
build when the orchestrator runs there, which is how a Windows host covers `windows` code with
no Windows build machine. `docs/remote-builds-design.md` has the rules.

```bash
bin/orchestrator nodes check            # connect to each machine and report what it has (read-only)
bin/orchestrator nodes install          # copy the node script to <root>/node.py on each machine
bin/orchestrator run --also-on linux --dry-run APDFL-1234   # build on a Linux machine whatever the agents find
bin/orchestrator nodes clean --older-than 7d
```

Each machine needs ssh access with a host key already in `known_hosts`, Python 3, and git. With
`checkout:` set, task directories start as git worktrees of that clone, so the first sync sends
only the task's changes. `max_concurrent_builds` limits the orchestrator's commands per machine.
The design and its current status are in
[`docs/remote-builds-design.md`](docs/remote-builds-design.md).

## Configuration

One YAML file per target repository; `orchestrator init` writes a commented example.
Points worth knowing:

- **Secrets never live in the file.** `auth:` blocks name an environment variable
  (`token_env`), a `~/.netrc` machine (`netrc_machine`), or `use_cli_login: true` to reuse a
  tool's own login: `gh auth token` for GitHub, the Claude Code subscription login for
  `claude-code`, and the Codex ChatGPT login for `codex`. With a CLI login, Claude Code runs
  from its default config directory rather than an isolated one; MCP servers, hooks, and
  tool denials still apply per run. The loader refuses files containing anything shaped like
  a token.
- **Agents are chosen per role.** `agents.worker` and `agents.reviewer` each pick a
  `runner` (`claude-code`, `codex`, `gemini-cli`, `opencode`, `hermes`, or a third-party
  adapter registered under the `orchestrator.runners` entry-point group), a model, limits,
  share grants, MCP servers, and adapter-specific `options`.
- **Network shares.** `shares:` declares mounts with per-platform paths. Roles get `read`
  or `read-write` grants; `write_under` narrows where writes may land. Agents copy between
  shares with `orchestrator-cp <share>:<path> <share>:<path>`, which enforces the grants
  and logs every file. A file an agent generated, such as a test input, goes to a share
  the same way from the reserved source `worktree:<path>`. The helper never overwrites in
  place: a destination file whose bytes differ is first renamed to
  `<name>.<run id>.bak`, so a share keeps every version an agent
  replaced.
- **MCP servers.** The orchestrator reads the servers already configured for each CLI
  (`~/.claude.json`, `~/.codex/config.toml`, and so on) and passes only the allowlisted
  names to each role. `mcp.deny_tools` keeps specific tools off even when their server is
  allowed.
- **Build and tests.** `build.commands` run under a global semaphore; `test.selection`
  picks a subset by `changed-paths`, `named-suite`, or `agent-chosen`. The full suite is
  never run; the PR body says so.
- **Commits run the repository's pre-commit hooks.** When the target has a
  `.pre-commit-config.yaml`, the orchestrator installs pre-commit's git hook in each
  worktree (so an agent's own `git commit` runs the hooks) and runs `pre-commit run
  --files` on the staged files before its own commit. Hooks that rewrite files are re-run
  once; a failure goes back to the worker as a fix round. Agents are denied
  `git commit --no-verify`, `-n`, and any change to `core.hooksPath` or `.git/hooks`.
  `pre-commit` itself comes from the worktree venv (list it in the target's
  `requirements.in`); `commit.pre_commit: false` turns the gate off.

## What is shared between runs

Two things deliberately cross the per-run isolation boundary. Know them before relying on
the isolation elsewhere.

- **The Claude Code configuration directory**, when the worker uses `use_cli_login`. The
  subscription login is bound to the default `~/.claude` directory (an isolated
  `CLAUDE_CONFIG_DIR` reports "not logged in" even with the account record copied), so the
  worker runs from the developer's own config directory without `--bare`. Consequences:
  the developer's global `CLAUDE.md`, skills, plugins, and hooks are loaded alongside the
  orchestrator's; session transcripts land under `~/.claude/projects/`; and concurrent
  worktrees share that directory. Still isolated per run: MCP servers (`--strict-mcp-config`
  with only the allowlisted servers), tool denials, and the orchestrator's PreToolUse hook.
  An `ANTHROPIC_API_KEY` in `token_env` restores full isolation.
- **The Conan cache**, `~/.conan2` by default. Agents and builds inherit `HOME`, so every
  worktree's `conan install` reads and writes the developer's cache and reuses its remote
  logins. This is what makes bootstrap fast (packages download once) and what lets CI-style
  builds work without extra credentials; it also means parallel worktrees populate one
  cache concurrently, which Conan 2 supports with its own locking, and that a corrupted
  package affects every worktree. Set `build.env: {CONAN_HOME: ...}` to point runs at a
  separate cache when that trade is unwanted.

## Development

```bash
python-env-*/bin/pytest                 # unit tests plus dry-run pipeline tests with fake agents
python-env-*/bin/ruff format . && python-env-*/bin/ruff check .
python-env-*/bin/mypy orchestrator
python-env-*/bin/mypy --platform win32 orchestrator   # the Windows branches, checked from anywhere
```

The pipeline tests build a temporary git repository and drive the whole state machine with
fake worker and reviewer runners, so no tokens are spent. Real adapters are exercised with
`orchestrator conformance <runner>`.
