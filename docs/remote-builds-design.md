# Remote Builds: Design

Status: proposal, 2026-09-27; identity model revised 2026-10-08; platform model revised
2026-12-23. The core of R1 is implemented with the earlier model, in which a task is pinned to
one platform (section 13); the 2026-12-23 revision is not implemented yet. This extends
`design-plan.md`: a task's builds and tests run on a build machine for every platform its change
touches, while the agents stay on the orchestrator host.

Settled on 2026-09-27, revised 2026-10-08 and 2026-12-23:

- **The operator's own identity.** The orchestrator is run by a regular user, with that user's
  identity and permissions (`design-plan.md` section 2). It reaches a build machine with the
  login the operator already uses there, the same command they would type, for example:

  ```
  ssh -i ~/.ssh/engineering-dl.pem rocky@10.200.0.78
  ```

  That holds whether the account is personal or shared, and whatever it is allowed to do. The
  orchestrator creates no accounts, keys, or `authorized_keys` entries, and needs no
  administrator on the machine.
- **Commands move, agents never do.** A build machine runs build and test commands and the
  node script that starts them, nothing else. No agent CLI, agent login, MCP server, or
  orchestrator credential is ever placed on or run on a build machine.
- **Machines the operator can reach.** Any machine the operator can ssh to for a platform can
  be a build machine. Dedicated machines are preferred. Shared ones, including Jenkins CI
  agents, are allowed with a per-machine command limit (`max_concurrent_builds`).
- Each machine is configured with a **root directory** to work in and, optionally, the path of
  an existing **checkout** of the repository there.
- **A task is never pinned to one platform.** The product is cross-platform and most changes
  touch some platform-specific code, so a task builds and tests on every platform its change
  needs (section 3), before the pull request opens.
- **The code decides, and the agent reads it.** A remote build happens only for platform-specific
  code the host does not compile or execute. The worker, fixer, or reviewer finds that by
  examining the code the change touches; the operator can add a platform too. No platform is
  built by default.
- **As general as the code.** A requirement is stated at the level the code is specific to.
  Code that is Linux-specific but not architecture-specific is covered by one Linux machine of
  either architecture; code for every non-Windows system is covered by any one of them.
- **CI's matrix is not repeated.** CI builds most platforms on every pull request. A task builds
  the fewest platforms that compile and run each piece of its platform-specific code once.
- **The host always does the commits.** Pre-commit, the commit, the push, and the pull request
  happen on the orchestrator host, including for an issue reported on "Linux 64" or "Windows 32"
  that cannot be reproduced there.
- **One build at a time per machine.** A machine runs one step at a time. The slot is held for
  that step, not for the task: when case 1's build on a machine finishes, case 2's can start
  there, and case 1's next step waits its turn.
- **One orchestrator.** It runs as a single daemon. That one process owns the machines' slots and
  the task directories on them; the design does not coordinate several orchestrators sharing a
  machine.
- **CI is the second check, never the first.** No platform-specific code reaches a pull request
  without having been compiled and tested on a platform that compiles it. When a needed platform has no
  reachable machine, the task stops and says so; it does not hand the question to CI.

## 1. Goal

The software is cross-platform: Windows, macOS on two architectures, Linux on two, AIX. Most
issues involve some platform-specific code, either because the bug only occurs on one platform or
because a fix in shared code needs a counterpart in each platform's branch. A build on the
orchestrator host compiles only the host's branches, so a worker on Windows that edits a
`localtime_r` call for Unix produces code nobody has compiled when the pull request opens.

The goal is that every piece of platform-specific code in a change is compiled and exercised
once before the pull request opens: a task's build, red-check, and test gates run on the host
and on the fewest other platforms that cover the code the host does not, and the worker and
fixer can build on those platforms while they work. A pull request states, for each platform,
what was built and tested there.

Jenkins CI still runs on every pull request. Its role is secondary verification: it repeats the
check on the full matrix and catches what the orchestrator's set of platforms missed. It is not
where a change is compiled for the first time.

Out of scope: repeating CI's matrix. Shared code that the host compiles and runs is not rebuilt
elsewhere, and code specific to an operating system is not built on each of its architectures.
Also out of scope: platforms no machine is configured for (section 3.4 says what happens when
one of those is needed), and more than one orchestrator using the same machines.

## 2. Decisions

| Topic | Decision | Why |
|---|---|---|
| Which platforms a task builds on | The host, plus the fewest configured platforms that cover the task's **requirements**: the platform traits (`linux`, `unix`, `macos`, `armv8`, ...) of the platform-specific code the host does not compile or execute. No platform is required by default. Requirements only grow during a task. | Remote builds cost machine time on machines shared with CI, which will build the whole matrix anyway. The orchestrator's job is the first compile of code the host skipped, once. |
| How specific a requirement is | As specific as the code. Code under a Linux conditional requires `linux`, met by `linux-x64` or `linux-armv8`; code for all non-Windows systems requires `unix`, met by any Linux, macOS, or AIX platform; only architecture-specific code names an architecture. | Building both Linux architectures for code that does not differ between them doubles the machine time and proves nothing new. |
| Pinning | None. A task has one build directory per required platform, each on one machine, and its gates run on all of them in parallel. | One platform per task cannot verify a change that has a Windows branch and a Unix branch, which is the common case. |
| Who decides | The agent states requirements by examining the code: which conditionals, platform directories, and per-platform build files the change touches, or the bug's code path runs through. The orchestrator checks each trait is known and chooses the platforms. An agent can add a requirement; nothing an agent says removes one. | What a change needs is a fact about the code's conditionals, which the agent has read. The issue's wording ("Linux 64") is a lead to follow into the code, not a trigger by itself. Making every request additive removes the need for the quoted-evidence check of the earlier model. |
| Instances | One orchestrator daemon. Machine slots and task directories are owned by that process. | It is deployed as a daemon. Coordinating several processes would need locking on the machines for a case that is not planned. |
| The host | Always builds, and always runs pre-commit, the commit, the push, and the PR. A bug in code the host does not execute need not reproduce on the host. | The agents, the clone, and the credentials are there. A host build still catches compile errors in shared code quickly. |
| Machine sharing | One step at a time per machine (`max_concurrent_builds: 1`). The slot is taken for one step and released when it ends, so tasks take turns on a machine while each keeps its own build directory there. | The machines are CI agents. Holding a machine for a task's whole life would idle it during agent turns, which are most of a task's time. |
| A needed platform with no machine | The task is blocked with reason `missing-platform`, naming the platform and why it was needed. The operator can answer "continue without X", which is recorded in the PR body. | Skipping silently would make CI the first build again. The decision to go without belongs to a person and must be visible. |
| Role of CI | Secondary verification on the full matrix after the PR opens. | It is slower to answer, and its failures arrive after review. It still covers platforms the rules judged unaffected. |
| Where agents run | Always on the orchestrator host. Only build and test commands move. | The Claude subscription login is tied to the operator's login session. Claude Code doesn't run on AIX. Hooks, MCP, `orchestrator-cp`, and the audit log all assume the host. Keeping agents off the machines also keeps their logins and tokens off them. |
| Identity on the machine | The operator's own ssh login: their user, key, `known_hosts`, and ssh config, as in `ssh -i ~/.ssh/engineering-dl.pem rocky@10.200.0.78`. | The orchestrator acts as the operator everywhere (`design-plan.md` section 2). Asking for a dedicated account would mean an administrator, and a second identity, on every machine. |
| Machines | Any machine the operator can ssh to for the platform. Dedicated ones are preferred; shared ones, such as CI agents, get a low `max_concurrent_builds`. | A dedicated machine leaves CI's CPU and disk alone. When the only machines for a platform are CI agents, a command limit and a separate `root` let both share them. |
| Transport | ssh, with the options pinned by the orchestrator (batch mode, strict host-key checking). | sshd already provides authentication, encryption, and running commands on every platform we build on. A node service would mean deploying, upgrading, and securing a daemon on AIX and Windows too. |
| What runs on the machine | A single standard-library Python script, `orchestrator-node`, run as an ordinary remote command over that login: `ssh ... python3 <root>/node.py <operation> ...`. No daemon, nothing installed outside `root`. | A machine that builds pdfl18 needs Python 3 for mkenv and invoke anyway. One script gives every platform the same operations, process handling, and path checks. |
| Directories | `root` (required): where per-task directories go. `checkout` (optional): an existing clone that task directories are created from as git worktrees. | With a checkout, starting a task sends only the task's changes, not the whole repository. Without one, the first sync sends every tracked file. |
| Moving source | git on the host works out what changed since the last sync; a gzipped tar stream built with Python's `tarfile` carries it, and the node script unpacks it. | git already knows which files changed and which are ignored, so the machine keeps no manifest. The stream doesn't depend on rsync or GNU tar, which AIX lacks. |
| Build directories | One task directory per required platform, each on one machine, kept for the task's whole life. | Incremental builds: a pdfl18 build is allowed 180 minutes, so a full rebuild every round is not an option. |
| How agents reach a machine | An `orchestrator-build --on PLATFORM` helper that asks the orchestrator process to run a command on that platform's machine. `ssh`, `scp`, `rsync`, and `sftp` join the commands agents are denied. | Same model as `orchestrator-cp`: every remote command is checked against an allowlist, bounded, and audited, and the agent never needs the key. |
| Jenkins | Not driven by the orchestrator. Its agents may be build machines, reached over ssh like any other. | CI keeps running on every PR as the second check. Starting Jenkins jobs from a task would put the first build back in CI's queue and behind its credentials. |

## 3. Which platforms a task builds on

```
CONTEXT ──▶ WORKTREE ──▶ WORKING ──▶ BUILDING ──▶ TESTING ──▶ COMMITTING ──▶ REVIEWING ──▶ PR
              │             │            │  each gate fans out to every required platform  │
              │             │            └──────────────── FIXING ◀── any platform failed ─┘
   requirements = none      │
   (the host always         └─ the worker names the traits of code the host skips, through the
    builds)                    helper or in its result; so do the fixer, reviewer, and operator
```

### 3.1 Requirements and the platforms that meet them

A task carries `requirements`: a list of traits, each with who stated it and why. It starts empty
and only grows. From it the orchestrator derives `platforms_required`, the platforms it builds on
besides the host.

**Traits.** Each configured platform lists the traits it has (section 4), from general to
specific: for `linux-armv8`, `unix`, `linux`, `armv8`, `64-bit`. A requirement is one trait or a
combination that one platform must have together (`linux+armv8`), or a platform's own name.

**Who states a requirement:**

| Source | When | How |
|---|---|---|
| The worker or fixer, while working | Any time in its turn | `orchestrator-build --on TRAIT` (section 7). |
| The worker or fixer, in its result | End of its turn | `platform_requirements`: one entry per piece of platform-specific code the change touches or the bug runs through, with the trait and the file and conditional it comes from. |
| The reviewer | In its review | A finding may name a trait whose code the change touches but that no built platform covered. It is added, and the finding goes to the fixer like any other. |
| The operator | Any time | `run --also-on NAME` (repeatable), "build on NAME" in the task's Slack thread or web page, or `resume --also-on`. |

No requirement exists by default, and nothing in the configuration creates one. The agent states
them from the code, and its prompt says how:

- It is given the traits of the host and of each configured platform, with their `aliases`.
- **It looks at the code, not the issue's label.** For each file it changes, and each code path
  the bug runs through, it finds what selects that code: a preprocessor conditional, a platform
  directory, a per-platform build file, a runtime check of the operating system.
- **Code the host compiles and runs needs nothing more.** Shared code, and code specific to the
  host's own platform, is covered by the host build. CI builds it everywhere else.
- **Code the host does not compile or execute is a requirement**, stated as generally as the
  conditional allows: `#ifdef __linux__` is `linux`, `#ifndef _WIN32` on a Windows host is
  `unix`, `#if defined(__aarch64__)` is `armv8`, a macOS-only source file is `macos`.
- **An issue reported on one platform** ("Linux 64", "Windows 32") tells it where to look. If
  the code path involved is shared and the bug reproduces on the host, there is no requirement.
  If the path goes through code the host does not execute, that code's trait is the requirement,
  and not reproducing on the host is expected rather than a reason to block.
- It lists each requirement with its file and conditional in its result.

**How the orchestrator chooses platforms.** It picks the fewest configured platforms such that
every requirement is met by at least one of them or by the host:

1. A requirement the host's own traits meet is covered by the host build and adds nothing.
2. A platform the task already builds on is reused before a new one is added. `linux`, then
   later `unix`, is one Linux machine, not two.
3. Among platforms that would do equally, it takes the one whose machines have the shortest
   queue.
4. The choice is kept. A requirement that was met by `linux-armv8` stays there for the task's
   life, so its build directory stays incremental.

So a change with a Windows branch and a `#ifndef _WIN32` branch, on a Windows host, builds on the
host and on one non-Windows platform. It builds on both Linux architectures only if it has code
that differs between them.

A trait that no configured platform has is not refused: it is a requirement nothing can meet,
which section 3.4 handles. A name that is neither a trait nor a platform is returned to whoever
gave it, with the known ones. An agent's result can add requirements and never removes one. The
audit log records each as `platform_requirement` with its source, file, and conditional, and
each platform chosen as `platform_required` with the requirements it meets.

There is no `--platform` pin. `run --local-only` is the one way to keep a run on the host: it is
for working on the orchestrator itself or when no machine is reachable. The agents are then not
asked for requirements at all.

### 3.2 Gates on several platforms

Setup, build, the red check, and the selected tests each run on the host and on every required
platform at the same time, so a gate takes as long as its slowest platform, not the sum.

A machine runs one step at a time. A task takes a machine's slot for one step (a setup, a build,
a test run, or one helper command) and releases it when the step ends. Its build directory stays
on the machine between steps. So while case 1's worker is thinking, case 2 can build on the same
machine, and case 1's next step queues behind it. A step that is waiting for a slot says so in
the task's log and thread.

- **A gate passes when every platform passes.** One failing platform fails the gate.
- **A failure goes to the fixer with its platform.** The fixer's prompt lists each failing
  platform with its log, paths rewritten to the worktree. A platform that passed is listed as
  passed, so the fixer knows what must keep working.
- **After a fix, every required platform runs again**, incrementally in the directories kept
  from the previous round. A fix for one platform's branch can break another's.
- **A platform added mid-task is prepared then** (directory, first sync, `build.setup`), and
  joins the gates from that point. Adding a platform does not use a fix round.
- **The red check** runs the new test on the host and every required platform before the fix. It
  must fail on at least one of them; for an issue reported on another platform, passing on the
  host before the fix is expected. After the fix it must pass on all of them.
- **Commits stay on the host.** Whatever the platforms, pre-commit and the commit run in the
  host's worktree after the gates pass, and the push and PR follow from there.
- **Tests are selected once** and run everywhere; a test that does not apply to a platform says
  so through the project's own mechanism (for pdfl18, the test's `metadata.yaml`), and is
  reported as not applicable rather than passed.

### 3.3 While the agent works

The worker and fixer build and run tests through `orchestrator-build --on TRAIT` (section 7),
which runs on the platform the task already uses for that trait, or states the requirement and
prepares a platform for it (directory, first sync, `build.setup`) before the command runs. A
worker that finds the bug's code path is Linux-only does this as soon as it knows, so the
machine is being set up while it reads on.

The prompts change accordingly: an agent is told which platforms the task builds on, that it
cannot verify other platforms' code on the host, and that it must use the helper for that
instead of reasoning about it. "I could not build this on Linux" stops being a reason to block
or a caveat in the result, because the agent can.

### 3.4 When a platform cannot be built

- **No configured platform has the trait**, or none of those that do has a machine that passes
  `info`: the task is blocked with reason `missing-platform`. The findings name the requirement,
  the code it comes from, and the machines that were tried. Another platform with the same trait
  is tried first: `linux` falls back from one architecture to the other. The operator can fix the machine and retry, or reply "continue without NAME".
  That reply is recorded, and the PR body lists the platform as "not built: waived by NAME".
- **The machine drops out mid-task:** a transient failure, retried. Once retries run out the
  platform is moved to another machine of the same platform, starting from a fresh directory; if
  there is none, the task blocks as above.
- **A platform is busy:** the gate waits for the machine's slot. Other platforms' results are
  kept, not rerun, while it waits.

### 3.5 What the pull request says

The PR body carries one line per platform: the machine, what ran (build, red check, the tests),
and why the platform was required. For example:

```
Built and tested on:
- windows-x64 (host): build, 3 new tests, 217 selected tests
- linux-armv8 (10.200.0.78): build, 2 new tests (1 not applicable), 214 selected tests
    covers unix: DateTime.cpp, `#else` of `#ifdef _WIN32` (worker)
- macos-armv8 (peanut): build, 2 new tests (1 not applicable), 214 selected tests
    covers macos: AGMPrintSessionImpl.h, `AGM_SERIALIZE_PRINT_SESSIONS` (reviewer)
Not built here, left to CI: linux-x64, macos-x64 (no code specific to them)
```

A requirement that was waived appears as "not built: waived by NAME", with its code.

### 3.6 ssh only for platforms the task needs

A run with `--local-only` never opens an ssh connection. `doctor` doesn't contact the machines
unless asked (`doctor --nodes`, or `orchestrator nodes check`), and neither does the web daemon
or the Slack bot at startup. A machine is first contacted when a task needs its platform, and is
checked then (`info`, section 6).

## 4. Machines and directories

```yaml
platforms:
  linux-armv8:
    aliases: [aarch64, arm64, "linux arm", "arm linux"]
    traits: [unix, linux, armv8, 64-bit]   # what code this platform compiles: section 3.1
    same_as_host: [linux-aarch64]      # the host's own build counts as this platform when it matches
    ssh:                               # the operator's own login, as they would type it
      user: rocky
      identity_file: ~/.ssh/engineering-dl.pem
      # known_hosts: omitted, so ~/.ssh/known_hosts; host keys are always checked
    root: /home/rocky/robb/orchestrator   # default for this platform's machines
    checkout: /home/rocky/robb/pdfl18_all # optional default
    max_concurrent_builds: 1           # per machine; these are also CI agents
    shares: {support: /support, raid: /raid}
    share_sync_minutes: 10
    env: {CONAN_HOME: /build/conan}
    agent_commands: []                 # extra allowed prefixes for orchestrator-build
    nodes:
      - host: 10.200.0.78              # uses the platform's root and checkout
      - host: 10.200.0.224
        root: /data/orchestrator       # a per-machine override, for illustration
        checkout: /data/pdfl18_all
  windows-x64:
    aliases: [windows, win32, win64]
    nodes: [{host: win-build-01, root: 'D:\orchestrator'}]
    # ...
```

- **`aliases`**: other names for the platform, shown to the agents so they can recognise it in an
  issue ("Linux 64", "Win32"). The orchestrator does not match them itself.
- **`traits`**: what this platform is, from general to specific. A requirement is met by a
  platform that has all of its traits. The names are the project's own; the agents are shown
  them, so they should match how the code's conditionals divide the platforms.
- **`same_as_host`**: host identifiers (`sys.platform` and the machine architecture, such as
  `win32-amd64` or `darwin-arm64`). When the orchestrator host is one of them, the host's local
  build is this platform's build, its traits are the host's, and none of its `nodes` is used. A platform may have no `nodes`
  at all and exist only this way, which is how a Windows host covers `windows-x64` before R4.
- **`root`** (required, absolute): every task directory lives at
  `<root>/<run id>/<issue key>/`, holding `src/` (the source) and `jobs/` (pid files), and the
  node script lives at `<root>/node.py`. On a shared login, a root inside the operator's own
  folder (`/home/rocky/robb/orchestrator`) keeps the orchestrator's files apart from everyone
  else's. The node script refuses any path outside `root`, except the `checkout` operations
  below.
- **`checkout`** (optional, absolute): an existing clone of `repo.github`, maintained by
  whoever set up the machine. The orchestrator only ever runs `git fetch` in it and adds and
  removes worktrees from it. It never checks out a branch, pulls into its working tree, or
  writes files there, so a person can keep using it. It may be the operator's own clone, even of
  a fork. When set:
  - `prepare` runs `git fetch <fetch_url> <base branch>` in the checkout if the task's base
    commit is missing. Fetching by URL adds no remote. It uses whatever GitHub access the login
    already has. It then runs `git worktree add --detach <root>/<run>/<key>/src <base sha>`.
  - The first sync sends only what differs from the base commit: committed, staged, and unstaged
    changes, and untracked files that aren't ignored.
  - `nodes check` warns when the checkout's remote doesn't look like the repository.
- **Without `checkout`**, `prepare` creates an empty `src/`, and the first sync sends every file
  that isn't ignored.

**How a sync knows what to send.** Each task keeps a private git index file on the host, in its
run directory. Before each gate, `git add -A` into that index (with `GIT_INDEX_FILE`) snapshots
the worktree as a tree: ignored files are left out, and unchanged files are skipped by their stat
data, so a later snapshot costs little. `git diff-tree` between that tree and the tree the
machine last received lists exactly the files to send and the paths to delete:

- **The first comparison** is against the base commit's tree when the machine starts from a
  checkout (the index starts with `git read-tree <base sha>`), or the empty tree when it starts
  empty.
- **After a successful sync**, the new tree id is stored on the task as `node_tree`, and the next
  sync diffs against it.
- **What's carried:** regular files with their executable bit, and symlinks. Gitlinks are
  skipped.
- **On the machine:** the sync applies the deletions and unpacks the tar into `src/`. It keeps no
  manifest, and files it was never sent, such as build output and the venv, survive between
  rounds.

The snapshot writes blobs for untracked files into the host repository's object store, where
`git gc` prunes them later. `prepare` resets the task's index and `node_tree`, so a re-prepared
directory starts from the base again.

**Picking a machine.** When a platform joins a task's required set, the orchestrator picks the
configured machine for it that passes `info` and has the fewest running and waiting steps. The task keeps
that machine for that platform until it ends, so its build directory stays incremental. The
choice is per platform: a task that requires three platforms holds three machines. If one is
unreachable later, section 3.4 applies. Each platform has its own sync state (`node_tree`), since
each machine has received a different history of syncs.

## 5. What runs where

| Step | Where |
|---|---|
| Worker, fixer, reviewer (the agents themselves) | orchestrator host |
| `build.local_setup` (the local venv pre-commit needs; for pdfl18, `python3 mkenv.py`) | orchestrator host |
| `build.setup`, `build.commands`, red check, selected tests | the host and every required platform's machine, in parallel |
| The agent's own builds and tests | the host directly; another platform through `orchestrator-build --on NAME` |
| Pre-commit, commit, review (the reviewer reads the diff), push, PR, Jira | orchestrator host, always |

A DONE task's machine directories are removed under the same rule as its local worktree: they
are kept with `--keep-worktrees` or in a dry run, and blocked or failed ones are always kept.
Removing one also runs `git worktree remove` in the checkout. `orchestrator clean` removes
machine directories older than its cutoff, but only for machines the store says it has used.

## 6. The node script: `orchestrator-node`

One file, standard library only, copied to `<root>/node.py` by `orchestrator nodes install`,
or automatically when a task first uses a machine whose copy is missing or older. It runs as
an ordinary command over the operator's login, every word shell-quoted:

```
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -i ~/.ssh/engineering-dl.pem rocky@10.200.0.78 \
    -- python3 /home/rocky/robb/orchestrator/node.py info --root /home/rocky/robb/orchestrator ...
```

The operation and its arguments, including the root and checkout, come from its command line:

| Operation | Does |
|---|---|
| `info` | Prints JSON: script version, OS, architecture, Python version, free disk under the root, which share paths exist, and whether the checkout exists and which remote it has. |
| `prepare <run> <key> <base sha>` | Creates the task directory. With a checkout: fetches if needed and adds a detached worktree at the base commit. Without one: creates an empty `src/`. |
| `sync <run> <key>` | Reads a JSON header line (the deletion list) and then a tar stream on stdin into `src/`. Refuses any member path that is absolute, contains `..`, enters `.git`, or is a symlink pointing outside `src/`. |
| `run <run> <key> <job> -- argv...` | Runs argv in `src/` in a new process group, with a scrubbed environment plus the configured variables, and streams output. Writes `jobs/<job>.pid`. If the ssh connection drops (stdin reaches EOF, or SIGHUP or SIGTERM arrives), it kills the group. |
| `cancel <run> <key> <job>` | Kills a job's process group, with SIGTERM and then SIGKILL. |
| `clean <run> [<key>]`, `clean --older-than 7d` | Removes task directories, and their worktree registrations in the checkout. |

The script never runs a job through a shell: argv is executed directly. (The login shell does
parse the quoted command line that starts the script.)

## 7. The agent's helper: `orchestrator-build`

Staged into the agent's `PATH` next to `orchestrator-cp` for every task of a run that is not
`--local-only`:

```
orchestrator-build --on unix invoke -e build --config=Release
orchestrator-build --on macos invoke -e test --config=Release --tests=SF41157
orchestrator-build --list                   # the traits and platforms, and which this task builds on
```

`--on` takes a trait, a combination (`linux+armv8`), or a platform name. The orchestrator runs
the command on the platform the task already uses for it, or states the requirement, chooses a
platform (section 3.1), and prepares it first, which the output says while it happens. The
output names the platform and machine the command ran on.

- **Transport.** The shim connects to a unix socket in the task's run directory
  (`ORCHESTRATOR_BUILD_SOCKET`). The orchestrator listens on it while that task's agent runs.
  The orchestrator syncs the worktree, runs the command on the machine, and streams the output
  back. The shim prints it and exits with the remote exit code.
- **Allowlist.** The orchestrator accepts argv matching `build.setup`, `build.commands`,
  `test.selection.allowed_prefixes`, or the platform's `agent_commands` prefixes. Anything else
  is refused, with the list of what's allowed. The argv is passed without a shell.
- **Paths.** Before output reaches the agent, the machine's `src/` prefix is rewritten to the
  local worktree path, so compiler errors point at files the agent can open.
- **Limits.** Each call counts against the machine's build limit and the agent's timeout, and
  is audited as `remote_command` with machine, argv, exit code, and duration. A killed agent
  drops the socket connection, which cancels the remote job.
- **Share consistency.** A machine may see `/raid` through a mirror that lags behind. Before
  running tests, the orchestrator checks that every file this task copied with
  `orchestrator-cp` (the audit log has each one's SHA-256) exists on the machine with the same
  hash. It waits up to `share_sync_minutes` for the mirror to catch up and says so in the
  output, rather than letting a test fail on a file that hasn't arrived yet.

## 8. Code changes

What exists today is listed in section 13. The 2026-12-23 revision changes these:

- **`pipeline/task.py`.** `platform`, `node`, `node_tree`, and `platform_trigger` become
  `requirements` (trait, source, file, and conditional), `platforms_required` (name to the
  requirements it meets), and `machines` (name to host, `node_tree`,
  and whether it is prepared and set up). A `waived_platforms` map records the operator's
  "continue without". Loading an older checkpoint turns its single pin into a one-entry set.
- **`agents/contracts.py`.** `WorkerResult` gains `platform_requirements` (trait, file,
  conditional, reason), and a review finding gains optional `platform_requirements`. Both schemas pass `strict_schema()` for Codex. The
  `needs_platform` status and the triage contract of the earlier proposal are dropped.
- **`pipeline/platforms.py` (new).** Merging an agent's or the operator's requirements, checking
  traits, and choosing platforms: the fewest that cover every requirement the host does not,
  reusing the task's existing ones. Pure functions over the task, the config, and the machines'
  queue lengths.
- **`pipeline/stages.py` and `feature.py`.** `run_gate` fans a step out to the host and every
  required platform with `asyncio.gather`, collects one result per platform, and fails the gate
  on any failure. The fixer's input becomes a list of per-platform results. The red check applies
  the rule in section 3.2.
- **`remote/builds.py`.** `pick`, `prepare`, `sync`, and `run_step` take the platform; state is
  kept per platform. The per-machine semaphores are unchanged: one slot per machine, taken per
  step, and shared by every task and run in the daemon, which is the only orchestrator using
  the machines. Moving a platform to another
  machine replaces `resume --repin`.
- **`agents/prompts/`.** `_platform.md` lists the host's traits, the configured platforms with
  their traits and aliases, the ones the task already builds on, and the helper, instead of one target
  platform. The worker, fixer, red, and green prompts gain the rules in section 3.1 for when to
  require a platform; the reviewer prompt gains the rule for naming an unbuilt platform.
- **`shares/`.** Staging the `orchestrator-build` shim, and the per-task socket server, with
  `--on` and `--list`.
- **`agents/runners/common.py`.** `ssh `, `scp `, `rsync `, and `sftp ` join
  `DEFAULT_DENY_COMMANDS`.
- **`config/schema.py`.** Per platform: `traits` and `same_as_host`, each with a description,
  plus the `init` example.
- **`cli.py`.** `run/resume --platform` is removed; `--also-on` and `--local-only` are added.
- **`slack/commands.py` and the web Runs form.** A request may add platforms ("Fix APDFL-1234,
  also on macos-armv8"), and a thread reply accepts "build on NAME" and "continue without NAME".
- **`reporting/`.** The per-platform lines in the PR body and the findings (section 3.5).
- **Web monitor.** The Agents tab shows each task's platforms and, per gate, which have passed.

## 9. Security

- **The operator's identity is the boundary.** The orchestrator, its agents, and its build
  commands all run as the operator. On a build machine, the commands run as the login the
  operator uses there, with that login's permissions, as if the operator ran them by hand. If
  that login can use sudo or write to CI workspaces, so can a build or test command, and a
  test the agent wrote is code the operator chose to run. The design doesn't pretend otherwise,
  and it doesn't require a weaker login to work. An operator who wants a narrower one
  can configure it (a less privileged account, or a key limited with `command=` in
  `authorized_keys`). Supporting such a key means reading the operation from
  `SSH_ORIGINAL_COMMAND`, which is not built yet.
- **Agents never hold the ssh access.** They run on the host as the operator, so they could
  read the key file, as they could read anything else in the operator's home. The controls
  are these:
  - Agents get no `SSH_AUTH_SOCK`.
  - `ssh`, `scp`, `rsync`, and `sftp` are denied to them, like `git push` and `gh`.
  - The only path to a machine is `orchestrator-build`, whose commands are allowlisted, bounded,
    and audited.

  The deny list matches command patterns and is not a sandbox (a command wrapped in
  `bash -c "..."` gets past it). These controls bound what an agent does with the operator's
  access; they are not a second identity.
- **Host keys are checked** against the operator's `known_hosts` (or a file named in
  `ssh.known_hosts`). An unknown or changed key fails the connection rather than being
  accepted.
- **No orchestrator secrets reach a machine.** Jira, GitHub-write, and agent credentials stay
  on the host. What a build needs there (a Conan remote login, GitHub read access for the
  checkout) is whatever the operator's login already has, and `nodes check` reports what it
  can see.
- **An agent can cause builds only on configured platforms.** A trait or platform name in an agent's
  result or in `orchestrator-build --on` is resolved against the configuration, and each machine's
  `max_concurrent_builds` bounds what a task can occupy. An agent cannot name a host, only a
  platform. Because an agent can add a platform but never remove one, a prompt-injected issue can
  waste machine time but cannot get code past a platform's build.
- **Tar extraction is strict** (section 6), because the stream contains files the agent chose.
- **Audit.** Each platform added to a task (source and reason), each machine chosen, waivers,
  syncs (file count, bytes), remote commands,
  cancels, and cleans are recorded in the run's `audit.jsonl` with the machine's name.

## 10. Tests

- **Requirements and the choice of platforms.** Unit tests over `pipeline/platforms.py`: a helper
  call, a worker's result, a reviewer's finding, and the operator each add a requirement with the
  right source; nothing removes one. `linux` is met by either Linux platform and builds on one;
  `linux` then `unix` stays on that one; `linux+armv8` picks the ARM one; a requirement the
  host's traits meet (`same_as_host`) adds no platform; the shorter queue breaks a tie; a trait
  nothing has blocks as `missing-platform`. A task whose agents state nothing, and a
  `--local-only` run, never contact a machine.
- **Taking turns.** Two tasks that require the same single-slot machine: their steps never
  overlap there, the second task's step starts when the first's ends rather than when the first
  task ends, and each keeps its own directory.
- **Gates on several platforms.** The fake-agent pipeline runs with two "remote" platforms
  reached through `DirectTransport`. The tests cover: every gate ran in both machine directories
  and locally; one platform failing sends that platform's log to the fixer and reruns all of
  them; a platform added by the fixer's result is prepared and joins without using a fix round;
  a red check that fails on a required platform and passes on the host is accepted, and the
  commit still happens in the host's worktree; an unreachable platform blocks the
  task as `missing-platform`, and "continue without" lets it finish with the waiver in the PR
  body.
- **The node script without ssh.** `DirectTransport` runs `node.py` directly as a subprocess,
  with the same command line ssh would carry, against a temporary root and a temporary checkout
  (a clone of the test repository). That covers prepare with and without a checkout, a first
  sync that sends only the delta from the base commit, incremental syncs, deletions, ignored
  files kept, the path-escape refusals, run with streaming and exit codes, cancel, and EOF
  killing a job.
- **Pipeline.** The fake-agent pipeline tests run with a "remote" platform reached through
  that transport. They check which steps ran in the machine directory and which locally,
  and that a DONE task's directory and checkout worktree are removed, except in a dry run.
- **The helper.** Allowlist acceptance and refusal, path rewriting, and cancelling when the
  shim's connection drops.
- **Real machines.** `orchestrator nodes check` and an opt-in `orchestrator nodes smoke <host>`,
  which prepares, syncs, and runs `python3 -c ...` in a scratch task directory.

## 11. Milestones

| # | Scope | Exit criterion |
|---|---|---|
| R0 | `platforms` config, `build.local_setup`, `stages.run_gate` (done, with a single `--platform` pin; the triage and escalation parts of the original R0 are dropped) | Behaviour is unchanged for tasks that stay local |
| R1 | `node.py`, `NodeClient` over ssh, the git-based sync, root and checkout handling, `nodes install/check/clean`, remote setup, build, red check, and test gates on Linux x86_64 and armv8 | A real Linux-only bug whose report says so goes through a dry run with every gate on the machine. Cancelling mid-build leaves no process there |
| P1 | `traits` and `same_as_host`; requirements from the worker's and fixer's `platform_requirements`, a review finding, and the operator (`--also-on`, Slack and web); the choice of the fewest platforms; per-platform machine state and gates fanned out to them; the prompts' rules for finding requirements in the code; the red-check rule; `missing-platform` and waivers; per-platform lines in the PR body; `--platform` removed | A change with a Windows branch and a `#ifndef _WIN32` branch, started from Slack on a Windows host, builds and tests on the host and on exactly one non-Windows machine before its PR opens, because the worker named `unix` from the code, and the PR body says so. A change to shared code contacts no machine. Two tasks take turns on one machine |
| P2 | The `orchestrator-build --on` helper and socket server, the deny list, path rewriting, the share consistency wait | A worker given an issue reported on "Linux 64", whose code path is Linux-only, reproduces it on a Linux machine of either architecture through the helper while it investigates, fixes it there, and the commit is made on the host |
| R3 | AIX | An AIX bug goes through a dry run end to end |
| R4 | Windows: OpenSSH Server, the node script's process handling through job objects, PowerShell or cmd build commands | A Win32 bug goes through a dry run end to end |

## 12. Open questions

- **Which platform first after Linux.** AIX (R3) comes before Windows (R4) because it needs no
  new process handling. If Win32 bugs are more common, swap them.
- **Platforms with no machine configured.** `linux-x64` has machines available (`cougar`, `remus`,
  and `rea`) that are not configured yet, by decision on 2026-12-23. Until they are, `linux` and `unix`
  are met by `linux-armv8`, and only code specific to x86_64 Linux would block and need a waiver. `windows-x64` exists only as the host,
  through `same_as_host`, so an orchestrator on a Mac or Linux host cannot build it before R4.
  ReleaseTSan runs need a Linux machine; whether `linux-armv8` can run them is unchecked.
- **An agent that states too little.** With the agent as the only automatic source, a worker
  that misses a conditional ships unbuilt code to CI, which is the case this revision exists to
  prevent. The reviewer is the check on that; whether it is enough will show in use.
- **The trait vocabulary.** The traits must match how the code divides platforms (`unix`, `linux`,
  `macos`, `aix`, `windows`, `armv8`, `x64`, `32-bit`, ...). pdfl18's own macros and directory
  names should be surveyed before the list is fixed in `configs/`.
- **Runtime-only differences.** Code the host compiles but that behaves differently elsewhere
  (byte order, a system library's behaviour) has no conditional to find. The agent can still
  state a requirement for it with its reason; the prompt does not ask it to hunt for these.
- **More than one step per machine.** One at a time for now. Raising `max_concurrent_builds` on a
  machine with spare cores is a configuration change, not a design change.
- **Checkout upkeep.** Whether the orchestrator should ever advance a checkout (for example
  `git fetch` on a schedule) or leave that entirely to whoever maintains the machine. The plan
  fetches only when a task's base commit is missing.

## 13. Implementation status

**P1 of the 2026-12-23 revision is implemented** (2026-12-23), replacing the pin described further
down, which is kept as the record of R1. Before it, a task was pinned to one platform by
`run --platform` and a run started from Slack or the web page always built on the host alone;
that is how APDFL-7027, run from Slack on a Windows host, came to change Unix and macOS code that
was never compiled.

What P1 does:

- `platforms.<name>.traits` and `same_as_host`; a platform may have no `nodes` when it is only
  ever the host. The checked-in configs give the three machine platforms their traits and add
  `windows-x64` as a host-only platform.
- `pipeline/platforms.py`: requirements, waivers, and the choice of the fewest platforms.
- `WorkerResult.platform_requirements` and a review finding's `requires_platforms`; the worker,
  fixer, red, green, and reviewer prompts carry the rules of section 3.1.
- `stages.run_gate` runs each gate on the host and on every required platform at once and
  returns one result per platform; `ensure_platforms` gives a newly required platform a machine,
  a directory, and `build.setup`. A review that names unbuilt code sends the task back to the
  build gate without using a fix round.
- `remote/builds.py` keeps a machine and a sync state per platform, and a step holds the
  machine's slot from its first command to its last.
- `missing-platform`, with a fallback to another platform that has the trait; "continue without
  NAME" and "build on NAME" as instructions to the task; `run`/`resume --also-on` and
  `--local-only`; `--platform` is gone. The PR body lists what was built where.
- `build.local_setup` is no longer used: the host always runs `build.setup`.

Where P1 differs from sections 3 and 8:

- **A requirement is never refused as unknown.** A trait no configured platform has is a
  requirement nothing can build, and blocks the task like any other; only `--also-on` checks its
  argument against the configuration.
- **The red check has no per-platform rule yet.** The tests must fail somewhere, which the
  combined result already expresses; it does not check which platform they failed on.
- **Tests that do not apply to a platform** are whatever the project's test runner reports;
  nothing marks them "not applicable" in the PR body.
- **A machine that drops out mid-task** fails the task as a transient error and is retried on the
  same machine; moving the platform to another machine is not built.
- **Not from a Slack request or the web form.** A platform can be added in a task's thread
  ("build on NAME"), not in the message that starts the run.

Checked with scripted machines on Windows (`tests/test_platforms.py`). The tests that drive the
real node script (`tests/test_remote.py`) need POSIX and were updated but not run on the Windows
host where P1 was written, and no task has yet built on two platforms for real.

Implemented on 2026-10-08: the core of R1, driven by the operator only. `run --platform NAME` (and
`resume --platform` for tasks not yet pinned) pins every new task of the run to a machine of that
platform, and its setup, build, red check, and test gates run there.

- `remote/node.py`: the node script, with `info`, `prepare`, `sync`, `run`, `cancel`, and `clean`.
- `remote/client.py`: `NodeClient` over `SshTransport`, plus a `DirectTransport` that runs the
  script as a local subprocess for the tests.
- `remote/delta.py`: what a sync sends. `remote/builds.py`: pinning, prepare, sync, remote steps,
  per-machine limits, cleanup.
- `stages.run_gate` sends a pinned task's gates to its machine. `build.local_setup` runs on the
  host for pinned tasks only.
- `orchestrator nodes check | install | clean`, and the `platforms` config.

R1's exit criterion was met on the two `linux-armv8` machines (10.200.0.78 and 10.200.0.224) on
2026-10-11:

- **Machine operations:** `nodes check`, `nodes install`, prepare (including a fetch by URL),
  sync, run, a timeout that killed the remote job, and clean.
- **No process survives:** a job with three child processes was stopped two ways, by cancelling
  the task and by SIGKILLing the orchestrator's ssh with no cancel sent. On both machines nothing
  was left running and `running_jobs` read 0.
- **pdfl18 without an agent:** develop-21 set up and built on .224 with the configured commands,
  a real clang-20 armv8 build (mkenv 29s, bootstrap 31s, build 199s).
- **A Linux-only bug through a dry run:** `run --platform linux-armv8 --dry-run APDFL-6605` (a
  rendering bug reported on Linux, fixed by a change that only affects non-Windows, non-Mac
  builds). The worker ran on macOS. Setup, build, and the worker's new SF47475 DevTest ran on .78,
  where the test read its input from `/raid`, and log paths came back rewritten to the worktree.
  Two fix rounds followed, each a delta sync (3 and 2 files) and a rebuild and test run on .78;
  every remote gate passed. The task ended blocked on the reviewer's last finding (a missing
  16-bit test case), the pipeline's normal outcome when review rounds run out.

Decisions that differ from the sections above:

The `linux-armv8` machines are the `apdfl-armv8-rocky9` Jenkins agents, reached as the
operator reaches them, `rocky@` with `~/.ssh/engineering-dl.pem`. That login is shared and has
passwordless sudo; section 9 covers what that means. `max_concurrent_builds: 1` leaves CI room,
and the root and checkout are in the operator's folder (`/home/rocky/robb`). The checkout is the
operator's clone of their fork; base commits come from `fetch_url` (default
`git@github.com:<repo.github>.git`).

A second platform, `macos-armv8`, was configured on 2026-12-13: the Jenkins agents `peanut`
(macOS 26) and `acorn` (macOS 15), reached as `devauto@` with the operator's default ssh key, with
the root in `/Users/devauto/robb/orchestrator` and no checkout. A non-interactive ssh login there
gets only the system PATH, whose `python3` is 3.9: that runs the node script, and the platform's
`env` gives build commands the PATH the Jenkins node definitions set (Python 3.13 first). Checked
on both machines: `nodes install`, `nodes check`, prepare, run with that environment, a timeout
that left `running_jobs` at 0, and clean. No build or task has run there yet.

**Required mounts.** A platform's `mounts` (mount point to share URL) names the shares each of its
machines must have mounted; `macos-armv8` lists `/Volumes/raid` and `/Volumes/support`. The node
script's `mounts` operation (script version 3) checks them when a task's directory is prepared
and before each of its steps. On macOS it mounts a missing one by asking Finder, which runs in the
login's desktop session and reads the share's password from that login's keychain: an ssh session
cannot read the keychain, and no credential travels from the orchestrator host. That needs the
login to be signed in at the console with the password saved. On any other system, or when Finder
fails, the task fails naming the share. `nodes check` reports an unmounted share and leaves it
alone. Checked on 2026-12-21: `support` unmounted on `acorn` was reported, then mounted again.

Finder only obeys an ssh session the login has allowed: macOS records the consent for
`sshd-keygen-wrapper` to control Finder under Privacy & Security > Automation. Without it the
request times out (AppleEvent error -1712), and the task fails saying so.

**`macos-x64`**, configured on 2026-12-22: the Intel Jenkins agents `kratos`, `pinecone`, and
`pinesol` (macOS 15), set up like `macos-armv8`. The same operations were checked on all three.
Mounting a missing share works on `pinecone`; on `kratos` and `pinesol` that consent was not
granted, so there the shares must already be mounted.

**`linux-x64`**, configured on 2026-12-23: the Jenkins agents `cougar` and `rea` (Rocky Linux 9),
reached as `devauto@` with the root in `/devlocal/devauto/robb/orchestrator` and no checkout.

**`aix-ppc64`**, configured on 2026-12-23, ahead of milestone R3: `kantipur` (AIX 7.2, PowerPC
64-bit), reached as `devauto@kantipur`. The login's
own PATH has Python 3.14, which runs the node script unchanged; the platform's `env` gives build
commands the PATH the Jenkins node definition sets (Python 3.11, cmake 3.31, git under
`/opt/nolib/bin`). Checked there: install, prepare, two syncs, a step with that environment, a
timeout that left `running_jobs` at 0, and clean. `/raid` is present and `/support` is not. No
build has run there. `nodes check` shows its architecture as the machine's hardware id, which is
what Python reports on AIX.

The platform is `last_resort: true`: it has the `unix` trait, but a requirement another platform
can build never goes to it, however short its queue. It is chosen for what only it has (`aix`,
`ppc64`, `big-endian`), and once it is building a task it covers that task's other requirements
too.

Where the implementation goes beyond the sections above:

- **The node script is installed or upgraded automatically** when a task is pinned and the
  machine's copy is missing or older. It is a file in `root`, written with the operator's login,
  and `pinned` records the script version in the audit log.
- **`build.local_setup` runs only for pinned tasks.** A local task runs `build.setup` alone, which
  should cover it, so pdfl18 doesn't run `mkenv` twice locally.
- **The node script kills its job on SIGTERM, SIGHUP, and SIGINT**, as well as on stdin EOF. A
  dropped connection can arrive as either, and the orchestrator's own timeout stops the local end
  with SIGTERM.
- **Pinned tasks' prompts name the target platform.** The worker, fixer, red, and green prompts
  say every gate runs on the platform's machine and that not reproducing on the host is expected,
  not a reason to block. This is the part of R2's remote-task prompts that R1 needs: without it a
  worker on macOS blocked on a Linux-only bug because it could not verify the fix locally.

Not done yet:

- The parts of P1 listed above as differing from the design.
- P2 (R2 in the earlier numbering): the agent's `orchestrator-build --on` helper, the deny list,
  and the share consistency wait.
  The worker can't build on a machine while it investigates; only the orchestrator's gates run
  there.
- Platforms on the web page's Runs form and Agents tab, and `orchestrator clean` reaching the
  machines.
- Reading the operation from `SSH_ORIGINAL_COMMAND`, for an operator who restricts their key
  with `command=` (section 9).
