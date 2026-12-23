"""One function per pipeline stage; each returns the next state."""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestrator.agents.base import Access, AgentRequest, AgentResult, Limits
from orchestrator.agents.contracts import (
    REVIEWER_SCHEMA,
    WORKER_SCHEMA,
    ContractError,
    ReviewerResult,
    WorkerResult,
    parse_reviewer,
    parse_worker,
)
from orchestrator.build.runner import StepResult, run_step
from orchestrator.build.selection import selector_for
from orchestrator.config.schema import Role
from orchestrator.docs.confluence import ConfluenceError
from orchestrator.environment import build_env, worktree_venv_bin
from orchestrator.intake.base import TaskSpec
from orchestrator.pipeline import platforms
from orchestrator.pipeline.runtime import Runtime
from orchestrator.pipeline.task import Blocked, Failed, State, TaskState
from orchestrator.reporting import findings as findings_report
from orchestrator.reporting.spec import spec_markdown
from orchestrator.scm import precommit
from orchestrator.scm.git import GitError
from orchestrator.scm.github import ScmError
from orchestrator.scm.worktree import Worktree
from orchestrator.shares.cp import RUN_ENV, TASK_ENV
from orchestrator.shares.grants import stage_helper
from orchestrator.trackers.base import TrackerError

MAX_INLINE_DIFF = 120_000


# ---------------------------------------------------------------------------
# helpers


def _worktree(rt: Runtime, task: TaskState) -> Worktree:
    if not task.worktree_path or not task.branch:
        raise Failed("task has no worktree; cannot continue from this state")
    return Worktree(
        Path(task.worktree_path),
        task.branch,
        rt.cfg.repo.base_branch,
        task.base_sha,
        rt.cfg.repo.remote,
    )


def _context_dir(wt: Worktree) -> Path:
    d = wt.path / ".orchestrator" / "context"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _agent_env(rt: Runtime, role: Role, task: TaskState, wt_path: Path, run_dir: Path) -> dict[str, str]:
    rr = rt.role(role)
    bin_dir, helper_env = stage_helper(run_dir, rr.grants, rt.audit.path, wt_path)
    extra = dict(rt.cfg.build.env)
    extra.update(helper_env)
    extra[TASK_ENV] = task.key
    extra[RUN_ENV] = rt.run_id
    extra["PIP_CACHE_DIR"] = str(rt.cfg.cache_dir / "pip")
    return build_env(
        secrets=rr.secrets, extra=extra, prepend_path=[bin_dir], venv_bin=worktree_venv_bin(wt_path)
    )


def _build_env(rt: Runtime, task: TaskState, wt_path: Path) -> dict[str, str]:
    extra = dict(rt.cfg.build.env)
    extra["PIP_CACHE_DIR"] = str(rt.cfg.cache_dir / "pip")
    return build_env(extra=extra, venv_bin=worktree_venv_bin(wt_path))


HOST = "host"


@dataclass
class GateResult:
    """One gate's outcome on the host and on each platform the task requires. It passes when all of them pass."""

    name: str
    parts: dict[str, StepResult] = field(default_factory=dict)
    """Where it ran to its result: `host` (or the configured platform the host is) first, then each platform."""
    machines: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(step.ok for step in self.parts.values())

    def _label(self, where: str) -> str:
        return f"{where} ({self.machines[where]})" if where in self.machines else where

    def summary(self) -> str:
        if len(self.parts) == 1:
            return next(iter(self.parts.values())).summary()
        return "\n".join(
            f"**{self._label(where)}: {'passed' if step.ok else 'FAILED'}**\n{step.summary()}"
            for where, step in self.parts.items()
        )

    def failure_excerpt(self, lines: int = 60) -> str:
        failed = {where: step for where, step in self.parts.items() if not step.ok}
        if len(self.parts) == 1:
            return "\n\n".join(step.failure_excerpt(lines) for step in failed.values())
        return "\n\n".join(
            f"=== on {self._label(where)} ===\n{step.failure_excerpt(lines)}"
            for where, step in failed.items()
        )


def host_label(rt: Runtime) -> str:
    """What the host's own build is called: the configured platform it is, else `host`."""
    names = platforms.host_platforms(rt.cfg)
    return names[0] if names else HOST


def _stated_requirements(rt: Runtime, task: TaskState) -> None:
    """Record what the operator, the worker, and the reviewer have said the change needs; each is audited once."""
    sources: list[tuple[str, list[dict[str, Any]]]] = [
        ("operator", [{"trait": t} for t in rt.also_on] + platforms.instructed(task)),
        ("worker", list((task.worker_result or {}).get("platform_requirements") or [])),
        (
            "reviewer",
            [
                {"trait": t, "path": f.get("path") or "", "reason": f.get("title") or ""}
                for f in (task.review_result or {}).get("findings", [])
                for t in f.get("requires_platforms") or []
            ],
        ),
    ]
    for source, entries in sources:
        for added in platforms.add_requirements(task, entries, source):
            rt.audit.record("platform_requirement", task.key, **added)


async def _ready_platform(rt: Runtime, task: TaskState, wt: Worktree, platform: str) -> None:
    """Give the task a machine of the platform, a directory there at the base commit, and the setup steps run."""
    state = task.machines.setdefault(platform, {})
    if "host" not in state:
        machine, info = await rt.remote.pick(platform)
        state.update(host=machine.host, tree=None, ready=False)
        rt.audit.record(
            "platform_required",
            task.key,
            platform=platform,
            machine=machine.host,
            covers=task.platforms_required.get(platform, []),
            arch=info.get("arch"),
            node_version=info.get("version"),
        )
        rt.store.save_task(rt.run_id, task)
    rt.event(task.key, task.state, f"preparing {platform} ({state['host']})")
    await rt.remote.prepare(rt, task, platform)
    if rt.cfg.build.setup:
        step = await rt.remote.run_step(
            rt,
            task,
            wt,
            platform,
            "setup",
            rt.cfg.build.setup,
            timeout_seconds=rt.cfg.build.timeout_minutes * 60,
            log_dir=rt.task_dir(task.key) / "logs" / platform,
        )
        if not step.ok:
            raise Failed(f"build.setup failed on {platform} ({state['host']}):\n{step.failure_excerpt()}")
    state["ready"] = True
    rt.store.save_task(rt.run_id, task)


def _missing_platform(rt: Runtime, unmet: list[dict[str, str]], problems: dict[str, str]) -> Blocked:
    lines = [
        "The change has platform-specific code that no available build machine can compile, so it would reach "
        "CI without ever having been built:",
        "",
        *(f"- {platforms.describe(r)}" for r in unmet),
        "",
    ]
    if problems:
        lines += ["Machines that were tried:", "", *(f"- {p}: {why}" for p, why in problems.items()), ""]
    configured = ", ".join(
        f"{name} ({', '.join(sorted(platforms.traits_of(name, rt.cfg) - {name.lower()})) or 'no traits'})"
        for name in rt.cfg.platforms
    )
    lines += [
        f"Configured platforms: {configured or 'none'}.",
        "",
        "Fix or configure a machine and retry, or tell the task to `continue without NAME` for each requirement "
        "to go on without building it; the pull request will say so.",
    ]
    return Blocked("missing-platform", "\n".join(lines))


async def ensure_platforms(rt: Runtime, task: TaskState, wt: Worktree) -> list[str]:
    """The platforms this task's gates run on besides the host, each with a machine that is ready.

    Requirements stated since the last gate are added, the fewest platforms that cover them are
    chosen, and new ones are prepared. A requirement nothing can build blocks the task as
    `missing-platform` unless the operator waived it.
    """
    if rt.local_only or not rt.cfg.platforms:
        return []
    _stated_requirements(rt, task)
    problems: dict[str, str] = {}
    while True:
        unmet = platforms.choose(rt.cfg, task, queue=rt.remote.queue, unusable=frozenset(problems))
        if unmet:
            rt.store.save_task(rt.run_id, task)
            raise _missing_platform(rt, unmet, problems)
        pending = [p for p in task.platforms_required if not task.machines.get(p, {}).get("ready")]
        outcomes = await asyncio.gather(
            *(_ready_platform(rt, task, wt, p) for p in pending), return_exceptions=True
        )
        retry = False
        for platform, outcome in zip(pending, outcomes, strict=True):
            if not isinstance(outcome, BaseException):
                continue
            if "host" in task.machines.get(platform, {}) or not isinstance(outcome, Failed):
                raise outcome  # the platform has a machine and the failure is that machine's own
            # no machine of the platform answered: another platform with the same traits may do
            problems[platform] = str(outcome)
            task.machines.pop(platform, None)
            task.platforms_required.pop(platform, None)
            rt.audit.record("platform_unusable", task.key, platform=platform, error=str(outcome))
            retry = True
        if not retry:
            rt.store.save_task(rt.run_id, task)
            return list(task.platforms_required)


async def run_gate(
    rt: Runtime,
    task: TaskState,
    wt: Worktree,
    name: str,
    commands: list[list[str]],
    *,
    timeout_seconds: int,
    serialize: bool = False,
) -> GateResult:
    """A build, red-check, or test step, on the host and on every platform the task requires, at the same time."""
    log_dir = rt.task_dir(task.key) / "logs"
    remote = await ensure_platforms(rt, task, wt)
    local = run_step(
        name,
        commands,
        cwd=wt.path,
        env=lambda: _build_env(rt, task, wt.path),
        timeout_seconds=timeout_seconds,
        log_dir=log_dir,
        serialize=serialize,
    )
    steps = await asyncio.gather(
        local,
        *(
            rt.remote.run_step(
                rt, task, wt, p, name, commands, timeout_seconds=timeout_seconds, log_dir=log_dir / p
            )
            for p in remote
        ),
        return_exceptions=True,
    )
    for step in steps:
        if isinstance(step, BaseException):
            raise step
    gate = GateResult(name, machines={p: task.machines[p]["host"] for p in remote})
    for where, step in zip([host_label(rt) if remote else HOST, *remote], steps, strict=True):
        assert isinstance(step, StepResult)
        gate.parts[where] = step
    if remote:
        rt.audit.record(
            "gate", task.key, name=name, results={where: step.ok for where, step in gate.parts.items()}
        )
    return gate


def _limits(rt: Runtime, role: Role) -> Limits:
    rc = rt.cfg.agents.role(role)
    return Limits(
        timeout_seconds=rc.timeout_minutes * 60,
        max_turns=rc.max_turns,
        max_budget_usd=rc.max_budget_usd,
    )


def _access(rt: Runtime, role: Role) -> Access:
    rc = rt.cfg.agents.role(role)
    return Access(worktree=rc.access, grants=rt.role(role).grants)


async def _run_agent(
    rt: Runtime,
    role: Role,
    task: TaskState,
    *,
    cwd: Path,
    prompt: str,
    schema: dict[str, Any],
    session: str | None,
    label: str,
    access: Access | None = None,
) -> AgentResult:
    """Run one agent invocation, recorded in the store and the audit log. `access` overrides the role's."""
    rr = rt.role(role)
    rc = rt.cfg.agents.role(role)
    run_dir = rt.task_dir(task.key) / label
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    system_prompt = rt.render(f"{role}.system.md", role=rc, task=task)
    request = AgentRequest(
        cwd=cwd,
        prompt=prompt,
        role=role,
        schema=schema,
        limits=_limits(rt, role),
        access=access or _access(rt, role),
        env=_agent_env(rt, role, task, cwd, run_dir),
        run_dir=run_dir,
        model=rc.model,
        session=session if rr.runner.capabilities.session_resume else None,
        system_prompt=system_prompt,
        mcp_servers=rr.mcp_servers,
        deny_tools=rr.deny_tools,
        options=dict(rc.options),
        prompt_and_parse=not rr.runner.capabilities.structured_output,
        cli_login=rr.cli_login,
    )
    rt.audit.record("agent_start", task.key, role=role, runner=rr.runner.name, label=label, model=rc.model)
    agent_id = rt.store.agent_started(rt.run_id, task.key, role, label, rr.runner.name, rc.model)
    try:
        result = await rr.runner.run(request)
    except asyncio.CancelledError:
        rt.store.agent_ended(agent_id, ok=False, termination="killed", error="cancelled")
        raise
    except Exception as e:
        rt.store.agent_ended(agent_id, ok=False, termination="error", error=rt.redactor.redact(repr(e)))
        raise
    rt.store.agent_ended(
        agent_id,
        ok=result.ok,
        termination=result.termination,
        cost_usd=result.cost_usd,
        turns=result.num_turns,
        session=result.session_id,
        error=rt.redactor.redact(result.error) if result.error else None,
    )
    (run_dir / "result.json").write_text(
        json.dumps(rt.redactor.redact_obj(result.__dict__), indent=2, default=str), encoding="utf-8"
    )
    if result.cost_usd:
        task.cost_usd += result.cost_usd
    rt.audit.record(
        "agent_end",
        task.key,
        role=role,
        label=label,
        ok=result.ok,
        termination=result.termination,
        cost_usd=result.cost_usd,
        turns=result.num_turns,
        session=result.session_id,
        error=result.error,
    )
    budget = rc.max_budget_usd
    if budget and result.cost_usd and result.cost_usd > budget and not rr.runner.capabilities.budget_cap:
        raise Failed(f"{role} spent ${result.cost_usd:.2f}, over the ${budget:.2f} budget")
    return result


def check_task_budget(rt: Runtime, task: TaskState) -> None:
    """Feature tasks carry a total spend ceiling; crossing it is a blocked outcome for a person to weigh.

    Called by the scheduler after a stage has finished and its results are on the task, so the
    work already paid for is kept and `resume --retry-blocked` continues from the next stage.
    """
    cap = rt.cfg.workflows.feature.max_cost_usd if task.workflow == "feature" else None
    if cap is not None and task.cost_usd > cap:
        raise Blocked(
            "budget",
            f"Agent spend on this task reached ${task.cost_usd:.2f}, over the ${cap:.2f} ceiling set by "
            "`workflows.feature.max_cost_usd`. The work so far is kept in the worktree. Raise the ceiling "
            f"and run `orchestrator resume {rt.run_id} --retry-blocked --only {task.key}` to continue from "
            f"the {task.state} stage, or pick the work up by hand.",
        )


def _rounds(rt: Runtime, task: TaskState) -> int:
    return rt.cfg.review_rounds(task.workflow)


async def review_cwd(rt: Runtime, task: TaskState, wt: Worktree) -> Path:
    """Where the reviewer runs: the worktree, or a snapshot when the runtime cannot enforce read-only."""
    rr = rt.role("reviewer")
    if rt.cfg.agents.reviewer.access == "read-only" and not rr.runner.capabilities.read_only_mode:
        return await rt.worktrees.snapshot_copy(wt, rt.cfg.repo.worktree_root / f"{task.key}-review")
    return wt.path


async def precommit_gate(
    rt: Runtime, task: TaskState, wt: Worktree, files: list[str], label: str
) -> str | None:
    """Run the repository's hooks on the staged files; returns the failure text, or None when clean."""
    if not files or not rt.cfg.commit.pre_commit or not precommit.config_present(wt.path):
        return None
    result = await precommit.run_on_files(
        wt.path,
        files,
        _build_env(rt, task, wt.path),
        rt.task_dir(task.key) / "logs" / f"pre-commit-{label}.log",
    )
    if result.autofixed:
        await rt.worktrees.restage(wt, files)
    rt.audit.record(
        "pre_commit", task.key, ok=result.ok, autofixed=result.autofixed, round=task.round, label=label
    )
    return None if result.ok else result.output


def commit_message(rt: Runtime, spec: TaskSpec, task: TaskState, summary: str, phase: str = "") -> str:
    model = rt.cfg.agents.worker.model or rt.role("worker").runner.name
    suffix = f" ({phase})" if phase else ""
    return (
        f"{task.key}: {spec.issue.summary}{suffix}\n\n{summary}\n\n"
        f"Orchestrator-Run: {rt.run_id}\nAgent: {rt.role('worker').runner.name} {model}"
    )


def _reprompt_text(error: str) -> str:
    return (
        "Your previous final message did not match the required JSON contract:\n\n"
        f"{error}\n\nReply again with only the corrected JSON object."
    )


async def _agent_with_contract(
    rt: Runtime,
    role: Role,
    task: TaskState,
    parse: Any,
    **kwargs: Any,
) -> tuple[Any, AgentResult]:
    result = await _run_agent(rt, role, task, **kwargs)
    if result.termination == "timeout":
        raise Failed(f"{role} timed out after {_limits(rt, role).timeout_seconds // 60} minutes")
    if result.termination in ("max_turns", "max_budget"):
        raise Failed(f"{role} hit its {result.termination.replace('_', ' ')} limit")
    if not result.ok and result.structured_output is None:
        if result.termination == "error" and result.session_id and role == "worker":
            # the runtime died under the agent (API, network); the session is resumable, so retry it
            task.worker_session = result.session_id
            task.interrupted = f"{kwargs['label']}: {result.error or 'runtime error'}"
            rt.audit.record("interrupted", task.key, role=role, label=kwargs["label"], error=result.error)
            raise Failed(f"{role} runtime failed mid-session: {result.error}", transient=True)
        raise Failed(f"{role} failed: {result.error or result.termination}\n{result.stderr_tail}")
    if role == "worker":
        task.interrupted = None
    try:
        return parse(result.structured_output or {}), result
    except ContractError as e:
        # one corrective pass, resuming the same session where possible
        retry = await _run_agent(
            rt,
            role,
            task,
            cwd=kwargs["cwd"],
            prompt=_reprompt_text(str(e)),
            schema=kwargs["schema"],
            session=result.session_id or kwargs.get("session"),
            label=kwargs["label"] + "-reformat",
        )
        try:
            return parse(retry.structured_output or {}), retry
        except ContractError as e2:
            raise Failed(f"{role} output did not match the contract twice: {e2}") from e2


# ---------------------------------------------------------------------------
# stages


async def stage_context(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    """Fetch issue details and Confluence pages into the task dir (copied into the worktree later)."""
    issue = spec.issue
    ctx_dir = rt.task_dir(task.key) / "context"
    ctx_dir.mkdir(exist_ok=True)
    lines = [
        f"# {issue.key}: {issue.summary}",
        "",
        f"Type: {issue.issue_type}  ",
        f"Status: {issue.status}  ",
        f"URL: {issue.url}",
        "",
    ]
    lines += ["## Description", "", issue.description_markdown or "(none)", ""]
    if issue.acceptance_criteria:
        lines += ["## Acceptance criteria", "", issue.acceptance_criteria, ""]
    if issue.links:
        lines += (
            ["## Linked issues", ""]
            + [f"- {rel}: {key} {summary}" for rel, key, summary in issue.links]
            + [""]
        )
    if issue.attachments:
        lines += ["## Attachments", ""]
    (ctx_dir / "issue.md").write_text("\n".join(lines), encoding="utf-8")
    (ctx_dir / "issue.json").write_text(json.dumps(issue.raw, indent=2), encoding="utf-8")
    if issue.comments:
        parts = ["# Comments", ""]
        for author, created, body in issue.comments:
            parts += [f"## {author} ({created})", "", body, ""]
        (ctx_dir / "comments.md").write_text("\n".join(parts), encoding="utf-8")
    downloaded = []
    for att in issue.attachments:
        if att.size <= rt.cfg.tracker.attachment_max_bytes and att.url:
            dest = ctx_dir / "attachments" / att.filename
            try:
                await rt.tracker.download_attachment(att, dest)
                downloaded.append(
                    f"- {att.filename} ({att.size} bytes, {att.mime_type}) -> attachments/{att.filename}"
                )
            except TrackerError as e:
                downloaded.append(f"- {att.filename}: not downloaded ({e})")
        else:
            downloaded.append(f"- {att.filename} ({att.size} bytes): over the size cap, not downloaded")
    if downloaded:
        with (ctx_dir / "issue.md").open("a", encoding="utf-8") as f:
            f.write("\n".join(downloaded) + "\n")
    if rt.confluence and rt.cfg.confluence:
        conf_dir = ctx_dir / "confluence"
        conf_dir.mkdir(exist_ok=True)
        for url in rt.cfg.confluence.context_pages:
            try:
                title, md = await rt.confluence.fetch_page_markdown(url, rt.cfg.cache_dir)
                safe = (
                    "".join(c if c.isalnum() or c in "-_ " else "_" for c in title).strip().replace(" ", "-")
                )
                (conf_dir / f"{safe}.md").write_text(f"# {title}\n\nSource: {url}\n\n{md}", encoding="utf-8")
            except ConfluenceError as e:
                (conf_dir / "errors.md").open("a", encoding="utf-8").write(f"- {url}: {e}\n")
    task.summary = issue.summary
    return "WORKTREE"


async def stage_worktree(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    try:
        wt = await rt.worktrees.create(task.key, task.summary or spec.issue.summary)
    except GitError as e:
        raise Failed(f"worktree: {e}", transient=True) from e
    task.branch, task.worktree_path, task.base_sha = wt.branch, str(wt.path), wt.base_sha
    rt.audit.record("worktree_created", task.key, path=str(wt.path), branch=wt.branch, base_sha=wt.base_sha)
    # context files move into the worktree so the agent reads files, not a giant prompt
    src = rt.task_dir(task.key) / "context"
    dst = _context_dir(wt)
    if src.exists():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    env = lambda: _build_env(rt, task, wt.path)  # noqa: E731 - venv appears after setup
    if rt.cfg.build.setup:
        step = await run_step(
            "setup",
            rt.cfg.build.setup,
            cwd=wt.path,
            env=env,
            timeout_seconds=rt.cfg.build.timeout_minutes * 60,
            log_dir=rt.task_dir(task.key) / "logs",
            serialize=True,
        )
        if not step.ok:
            raise Failed(f"build.setup failed:\n{step.failure_excerpt()}")
    if rt.cfg.hooks.after_worktree:
        step = await run_step(
            "after_worktree",
            rt.cfg.hooks.after_worktree,
            cwd=wt.path,
            env=env,
            timeout_seconds=rt.cfg.build.timeout_minutes * 60,
            log_dir=rt.task_dir(task.key) / "logs",
        )
        if not step.ok:
            raise Failed(f"hooks.after_worktree failed:\n{step.failure_excerpt()}")
    if rt.cfg.commit.install_hooks and precommit.config_present(wt.path):
        result = await precommit.install_hooks(wt.path, env(), rt.task_dir(task.key) / "logs")
        rt.audit.record("pre_commit_install", task.key, ok=result.ok, note=result.note)
    return "SPECIFYING" if task.workflow == "feature" else "WORKING"


def _prompt_common(rt: Runtime, spec: TaskSpec, task: TaskState, wt: Worktree, role: Role) -> dict[str, Any]:
    ctx = _context_dir(wt)
    rr = rt.role(role)
    files = sorted(str(p.relative_to(wt.path)) for p in ctx.rglob("*") if p.is_file())
    return {
        "issue": spec.issue,
        "task": task,
        "worktree": str(wt.path),
        "base_branch": wt.base,
        "remote": wt.remote,
        "base_ref": wt.base_ref,
        "context_files": files,
        "build": rt.cfg.build,
        "test": rt.cfg.test,
        "shares": [
            {
                "name": g.name,
                "path": str(g.path),
                "mode": g.mode,
                "write_under": [str(p) for p in g.write_under],
            }
            for g in rr.grants
        ],
        "mcp_servers": list(rr.mcp_servers),
        "deny_commands": ["git push", "gh", "curl", "wget"],
        "review_rounds": _rounds(rt, task),
        "workflow": task.workflow,
        "spec_md": spec_markdown(task, with_review=False) if task.spec else "",
        "decisions": task.decisions,
        "interrupted": task.interrupted or "",
        "instructions": task.instructions,
        "platforms": _platform_context(rt, task),
    }


def _platform_context(rt: Runtime, task: TaskState) -> dict[str, Any] | None:
    """What an agent is told about platforms: the host's traits and each configured platform. None when it is moot."""
    if rt.local_only or not any(p.nodes for p in rt.cfg.platforms.values()):
        return None
    return {
        "host": host_label(rt),
        "host_traits": sorted(platforms.host_traits(rt.cfg)),
        "configured": [
            {
                "name": name,
                "traits": [t for t in p.traits if t.lower() != name.lower()],
                "aliases": list(p.aliases),
                "is_host": name in platforms.host_platforms(rt.cfg),
                "machine": task.machines.get(name, {}).get("host", ""),
                "covers": task.platforms_required.get(name, []),
            }
            for name, p in rt.cfg.platforms.items()
        ],
        "required": {name: task.machines.get(name, {}).get("host", "") for name in task.platforms_required},
        "requirements": [platforms.describe(r) for r in task.requirements],
        "waived": sorted(platforms.waived(task)),
    }


def _worker_resumes(rt: Runtime, task: TaskState, *, wants: bool) -> bool:
    """Whether the next worker call continues the stored session: after an interruption, or when the stage asks."""
    can = bool(task.worker_session and rt.role("worker").runner.capabilities.session_resume)
    return can and (wants or bool(task.interrupted))


async def stage_work(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    # an instructed worker continues the session in which it reported the task blocked
    resumed = _worker_resumes(rt, task, wants=bool(task.instructions))
    prompt = rt.render("worker.md", **_prompt_common(rt, spec, task, wt, "worker"), resumed=resumed)
    result_model: WorkerResult
    result_model, result = await _agent_with_contract(
        rt,
        "worker",
        task,
        parse_worker,
        cwd=wt.path,
        prompt=prompt,
        schema=WORKER_SCHEMA,
        session=task.worker_session if resumed else None,
        label="worker",
    )
    task.worker_session = result.session_id
    task.worker_result = result_model.model_dump(by_alias=True)
    if result_model.status == "blocked":
        b = result_model.blocked
        raise Blocked(
            b.reason if b else "technical",
            b.details_markdown
            if b
            else result_model.summary or "The worker declared the task blocked without details.",
            b.questions_for_reporter if b else [],
        )
    return "BUILDING"


async def stage_fix(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    ctx = _prompt_common(rt, spec, task, wt, "worker")
    ctx["fix_reason"] = task.fix_reason or ""
    ctx["previous_summary"] = (task.worker_result or {}).get("summary", "")
    ctx["resumed"] = _worker_resumes(rt, task, wants=True)
    prompt = rt.render("fixer.md", **ctx)
    result_model, result = await _agent_with_contract(
        rt,
        "worker",
        task,
        parse_worker,
        cwd=wt.path,
        prompt=prompt,
        schema=WORKER_SCHEMA,
        session=task.worker_session if ctx["resumed"] else None,
        label=f"fix-{task.round}",
    )
    task.worker_session = result.session_id or task.worker_session
    merged = result_model.model_dump(by_alias=True)
    prev = task.worker_result or {}
    merged["copied_files"] = prev.get("copied_files", []) + merged.get("copied_files", [])
    task.worker_result = merged
    if result_model.status == "blocked":
        b = result_model.blocked
        raise Blocked(
            b.reason if b else "technical",
            b.details_markdown if b else result_model.summary,
            b.questions_for_reporter if b else [],
        )
    return "BUILDING"


def _fail_or_fix(
    rt: Runtime, task: TaskState, reason_md: str, kind: str, details: str, next_state: State = "FIXING"
) -> State:
    rounds = _rounds(rt, task)
    if task.round < rounds:
        task.round += 1
        task.fix_reason = reason_md
        rt.audit.record("fix_round", task.key, round=task.round, kind=kind, next_state=next_state)
        return next_state
    raise Blocked(
        "technical",
        f"{details}\n\nThe allowed number of fix rounds ({rounds}) was used up.\n\n{reason_md}",
    )


async def stage_build(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    if not rt.cfg.build.commands:
        return "TESTING"
    step = await run_gate(
        rt,
        task,
        wt,
        f"build-r{task.round}",
        rt.cfg.build.commands,
        timeout_seconds=rt.cfg.build.timeout_minutes * 60,
        serialize=True,
    )
    rt.audit.record("build", task.key, ok=step.ok, round=task.round)
    if step.ok:
        return "TESTING"
    return _fail_or_fix(
        rt,
        task,
        f"## Build failed\n\n{step.summary()}\n\n```\n{step.failure_excerpt()}\n```",
        "build",
        "The build failed and the worker could not repair it.",
    )


async def stage_test(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    changed = await rt.worktrees.changed_paths(wt)
    agent_choice = (task.worker_result or {}).get("tests_selected", [])
    commands = selector_for(rt.cfg.test.selection).select(changed, agent_choice)
    # the tests that were red always run again, whatever the worker listed
    commands = task.red_tests + [c for c in commands if c not in task.red_tests]
    task.tests_run = commands
    if not commands:
        rt.audit.record("tests", task.key, ok=True, commands=[], note="no tests selected")
        return "COMMITTING"
    step = await run_gate(
        rt, task, wt, f"test-r{task.round}", commands, timeout_seconds=rt.cfg.test.timeout_minutes * 60
    )
    rt.audit.record("tests", task.key, ok=step.ok, commands=commands, round=task.round)
    if step.ok:
        return "COMMITTING"
    return _fail_or_fix(
        rt,
        task,
        f"## Tests failed\n\n{step.summary()}\n\n```\n{step.failure_excerpt()}\n```",
        "test",
        "The selected tests failed and the worker could not repair them.",
    )


async def stage_commit(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    summary = (task.worker_result or {}).get("summary") or spec.issue.summary
    message = commit_message(rt, spec, task, summary, phase="green" if task.phase_commits else "")
    # the red commit is never folded, whatever commit.squash says; it is the point of the workflow
    reset_to = task.phase_commits[-1] if task.phase_commits else None
    try:
        excluded = await rt.worktrees.stage_all(wt, reset_to=reset_to, squash=rt.cfg.commit.squash != "none")
        has_changes = await rt.worktrees.has_staged_changes(wt)
        files = await rt.worktrees.staged_files(wt)
    except GitError as e:
        raise Failed(f"commit: {e}") from e
    task.excluded_from_commit = excluded
    if not has_changes:
        head = await rt.worktrees.head(wt)
        previous = reset_to or wt.base_sha or ""
        if rt.cfg.commit.squash == "none" and head not in (wt.base_ref, previous):
            # the worker committed its own work; that commit is the deliverable
            task.commit_sha = head
            rt.audit.record("commit", task.key, sha=head, excluded=excluded, agent_commit=True)
            return "REVIEWING"
        raise Blocked(
            "technical", "The worker reported completion but the working tree has no changes to commit."
        )
    hook_output = await precommit_gate(rt, task, wt, files, f"r{task.round}")
    if hook_output is not None:
        return _fail_or_fix(
            rt,
            task,
            f"## Pre-commit hooks failed\n\nThe repository's pre-commit hooks rejected the change. "
            f"Fix what they report; do not bypass them.\n\n```\n{hook_output}\n```",
            "pre-commit",
            "The repository's pre-commit hooks rejected the change and the worker could not repair it.",
        )
    try:
        sha = await rt.worktrees.commit_staged(wt, message, env=_build_env(rt, task, wt.path))
    except GitError as e:
        raise Failed(f"commit: {e}") from e
    if sha is None:
        raise Blocked("technical", "Nothing remained to commit after the pre-commit hooks ran.")
    task.commit_sha = sha
    rt.audit.record("commit", task.key, sha=sha, excluded=excluded)
    return "REVIEWING"


async def _review_added_platforms(rt: Runtime, task: TaskState) -> bool:
    """Whether the review named platform-specific code that no gate has built yet."""
    if rt.local_only or not rt.cfg.platforms:
        return False
    _stated_requirements(rt, task)
    unmet = platforms.choose(rt.cfg, task, queue=rt.remote.queue)
    rt.store.save_task(rt.run_id, task)
    return bool(unmet) or any(not task.machines.get(p, {}).get("ready") for p in task.platforms_required)


async def stage_review(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    diff = await rt.worktrees.diff(wt)
    diff_path = rt.task_dir(task.key) / f"diff-r{task.round}.patch"
    diff_path.write_text(diff, encoding="utf-8")
    cwd = await review_cwd(rt, task, wt)
    ctx = _prompt_common(rt, spec, task, wt, "reviewer")
    ctx.update(
        diff=diff if len(diff) <= MAX_INLINE_DIFF else "",
        diff_path=str(diff_path),
        diff_truncated=len(diff) > MAX_INLINE_DIFF,
        worker=task.worker_result or {},
        tests_run=[" ".join(c) for c in task.tests_run],
        round=task.round,
        cwd=str(cwd),
        red_evidence=task.red_evidence,
    )
    prompt = rt.render("reviewer.md", **ctx)
    review: ReviewerResult
    review, result = await _agent_with_contract(
        rt,
        "reviewer",
        task,
        parse_reviewer,
        cwd=cwd,
        prompt=prompt,
        schema=REVIEWER_SCHEMA,
        session=None,
        label=f"review-r{task.round}",
    )
    task.reviewer_session = result.session_id
    task.review_result = review.model_dump()
    rt.audit.record(
        "review",
        task.key,
        verdict=review.verdict,
        findings=len(review.findings),
        spec_gaps=len(review.spec_gaps),
        round=task.round,
    )
    if cwd != wt.path:
        await rt.worktrees.remove(cwd, force=True)
    if review.verdict == "approve" or not review.actionable:
        if await _review_added_platforms(rt, task):
            return (
                "BUILDING"  # code the reviewer found unbuilt is built before the push; no fix round is used
            )
        return "PUSHING"
    md = ["## Review findings to address", ""]
    for f in review.actionable:
        loc = f" ({f.path}:{f.line})" if f.path and f.line else f" ({f.path})" if f.path else ""
        md.append(
            f"- **{f.severity}** {f.title}{loc}\n  {f.detail}"
            + (f"\n  Suggested fix: {f.suggested_fix}" if f.suggested_fix else "")
        )
    return _fail_or_fix(rt, task, "\n".join(md), "review", "The reviewer still had blocking findings.")


async def stage_push(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    if rt.cfg.hooks.before_pr:
        step = await run_step(
            "before_pr",
            rt.cfg.hooks.before_pr,
            cwd=wt.path,
            env=_build_env(rt, task, wt.path),
            timeout_seconds=600,
            log_dir=rt.task_dir(task.key) / "logs",
        )
        if not step.ok:
            raise Failed(f"hooks.before_pr failed:\n{step.failure_excerpt()}")
    if rt.dry_run:
        rt.audit.record("push_skipped", task.key, branch=wt.branch, dry_run=True)
        return "OPENING_PR"
    if not rt.github_token:
        raise Failed("no GitHub token available to push")
    try:
        await rt.worktrees.push(wt, rt.github_token)
    except GitError as e:
        raise Failed(f"push: {rt.redactor.redact(str(e))}", transient=True) from e
    rt.audit.record("push", task.key, branch=wt.branch, sha=task.commit_sha)
    return "OPENING_PR"


def platform_lines(rt: Runtime, task: TaskState) -> list[str]:
    """Where the build and the tests above ran, and which platform-specific code each machine covered."""
    if not task.requirements:
        return []
    by_trait = {r["trait"]: r for r in task.requirements}
    lines = ["", "### Built and tested on", "", f"- {host_label(rt)} (the orchestrator host)"]
    on_host = platforms.host_traits(rt.cfg)
    for requirement in task.requirements:
        if set(requirement["trait"].split("+")) <= on_host:
            lines.append(f"    covers {platforms.describe(requirement)}")
    for platform, traits in task.platforms_required.items():
        lines.append(f"- {platform} ({task.machines.get(platform, {}).get('host', 'no machine')})")
        lines += [f"    covers {platforms.describe(by_trait[t])}" for t in traits if t in by_trait]
    waived = [by_trait[t] for t in sorted(platforms.waived(task)) if t in by_trait]
    if waived:
        lines += ["", "Not built, by the operator's decision:", ""]
        lines += [f"- {platforms.describe(r)}" for r in waived]
    others = [p for p, cfg in rt.cfg.platforms.items() if cfg.nodes and p not in task.platforms_required]
    if others:
        lines += ["", f"Left to CI (no code specific to them): {', '.join(others)}."]
    return lines


def pr_body(rt: Runtime, spec: TaskSpec, task: TaskState) -> str:
    worker = task.worker_result or {}
    review = task.review_result or {}
    lines = [
        f"Resolves [{task.key}]({spec.issue.url}): {spec.issue.summary}",
        "",
        "## Summary",
        "",
        worker.get("summary", ""),
        "",
    ]
    if task.spec:
        lines += ["## Specification", ""]
        lines += [f"{i}. {c}" for i, c in enumerate(task.spec.get("acceptance_criteria", []), 1)]
        if task.decisions:
            lines += ["", "Approver's decisions:", "", task.decisions.strip()]
        lines.append("")
    if task.phase_commits:
        lines += [
            "## Red, then green",
            "",
            "The first commit(s) add the tests and the interface they need; the orchestrator built them and "
            "confirmed they fail. The final commit is the implementation that makes them pass.",
            "",
        ]
        lines += [f"- red: `{sha}`" for sha in task.phase_commits] + [f"- green: `{task.commit_sha}`", ""]
        if task.red_evidence:
            lines += ["<details><summary>Failing output before the implementation</summary>", "", "```"]
            lines += [task.red_evidence, "```", "", "</details>", ""]
    lines += ["## Tests run", ""]
    lines += [f"- `{' '.join(c)}`" for c in task.tests_run] or ["- none selected"]
    lines += platform_lines(rt, task)
    if worker.get("test_rationale"):
        lines += ["", worker["test_rationale"]]
    lines += [
        "",
        "- [ ] The full test suite has **not** been run by the orchestrator; CI remains the authority.",
        "",
    ]
    if worker.get("copied_files"):
        lines += (
            ["## Files copied between shares", ""]
            + [f"- `{c['from']}` -> `{c['to']}`" for c in worker["copied_files"]]
            + [""]
        )
    if review:
        lines += [
            "## Automated review",
            "",
            f"Verdict: **{review.get('verdict', '')}** after {task.round} fix round(s).",
            "",
        ]
        if review.get("summary_markdown"):
            lines += [review["summary_markdown"], ""]
        gaps = [f for f in review.get("findings", []) if f.get("spec_gap")]
        if gaps:
            lines += [
                "Open design questions the reviewer raised beyond the approved specification "
                "(not fixed; for the human reviewer to decide):",
                "",
            ]
            lines += [
                f"- **{f['severity']}** {f['title']}" + (f": {f['detail']}" if f.get("detail") else "")
                for f in gaps
            ]
            lines.append("")
        carried = [
            f
            for f in review.get("findings", [])
            if f.get("severity") in ("minor", "nit") and not f.get("spec_gap")
        ]
        if carried:
            lines += ["Minor notes left for the human reviewer:", ""]
            lines += [
                f"- **{f['severity']}** {f['title']}"
                + (f" (`{f['path']}`)" if f.get("path") else "")
                + (f": {f['detail']}" if f.get("detail") else "")
                for f in carried
            ]
            lines.append("")
    if task.excluded_from_commit:
        lines += ["## Excluded from the commit", ""] + [f"- `{p}`" for p in task.excluded_from_commit] + [""]
    lines += [
        "---",
        f"Orchestrator run `{rt.run_id}` · worker {rt.role('worker').runner.name} ({rt.cfg.agents.worker.model or 'default model'}) · reviewer {rt.role('reviewer').runner.name} ({rt.cfg.agents.reviewer.model or 'default model'})",
    ]
    return "\n".join(lines)


async def stage_pr(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    wt = _worktree(rt, task)
    title = rt.cfg.repo.pr.title_template.format(key=task.key, summary=spec.issue.summary)[:250]
    body = pr_body(rt, spec, task)
    (rt.task_dir(task.key) / "pr-body.md").write_text(body, encoding="utf-8")
    if rt.dry_run or rt.github is None:
        rt.audit.record("pr_skipped", task.key, title=title, dry_run=True)
        task.pr_url = None
        return "REPORTING"
    try:
        pr = await rt.github.open_pr(
            head=wt.branch, base=wt.base, title=title, body=body, draft=rt.cfg.repo.pr.draft
        )
    except ScmError as e:
        raise Failed(f"pull request: {e}", transient=True) from e
    task.pr_url = pr.url
    rt.audit.record("pr_opened", task.key, url=pr.url, number=pr.number)
    return "REPORTING"


async def stage_report(rt: Runtime, spec: TaskSpec, task: TaskState) -> State:
    """Completed path: Jira comment and transition, optional Confluence page."""
    task.outcome = "completed"
    body = f"Agent run {rt.run_id} completed {task.key}."
    body += f"\nPull request: {task.pr_url}" if task.pr_url else "\n(dry run: no pull request opened)"
    if task.tests_run:
        body += "\nTests run: " + "; ".join(" ".join(c) for c in task.tests_run)
    await _jira_writeback(
        rt,
        task,
        comment=body if "pr_opened" in rt.cfg.tracker.comment_on else None,
        status=rt.cfg.tracker.statuses.in_review,
    )
    if (
        rt.confluence
        and rt.cfg.confluence
        and rt.cfg.confluence.publish
        and "completed" in rt.cfg.confluence.publish.when
    ):
        md = findings_report.run_page(rt, spec, task)
        await _confluence_publish(rt, task, f"{task.key} agent run {rt.run_id}", md)
    return "DONE"


async def _jira_writeback(
    rt: Runtime, task: TaskState, *, comment: str | None, status: str | None, attach: Path | None = None
) -> None:
    if rt.dry_run:
        rt.audit.record(
            "jira_skipped",
            task.key,
            comment=comment,
            status=status,
            attach=str(attach) if attach else None,
            dry_run=True,
        )
        return
    try:
        if comment:
            await rt.tracker.comment(task.key, comment)
            rt.audit.record("jira_comment", task.key, body=comment)
        if attach:
            await rt.tracker.attach(task.key, attach)
            rt.audit.record("jira_attach", task.key, file=attach.name)
        if status:
            await rt.tracker.transition(task.key, status)
            rt.audit.record("jira_transition", task.key, status=status)
    except TrackerError as e:
        rt.audit.record("jira_error", task.key, error=str(e))
        task.error = (task.error + "\n" if task.error else "") + f"Jira write-back failed: {e}"


async def _confluence_publish(rt: Runtime, task: TaskState, title: str, markdown: str) -> None:
    if rt.dry_run or not rt.confluence:
        rt.audit.record("confluence_skipped", task.key, title=title, dry_run=True)
        return
    try:
        url = await rt.confluence.publish(title, markdown)
        task.confluence_url = url
        rt.audit.record("confluence_page", task.key, url=url, title=title)
    except ConfluenceError as e:
        rt.audit.record("confluence_error", task.key, error=str(e))
        task.error = (task.error + "\n" if task.error else "") + f"Confluence publish failed: {e}"


async def handle_blocked(rt: Runtime, spec: TaskSpec, task: TaskState, blocked: Blocked) -> None:
    task.outcome = "blocked"
    task.error = blocked.reason
    md = findings_report.findings_markdown(rt, spec, task, blocked)
    path = rt.task_dir(task.key) / "findings.md"
    path.write_text(md, encoding="utf-8")
    task.findings_path = str(path)
    comment = f"Agent run {rt.run_id} could not complete {task.key} ({blocked.reason}). See the attached findings.md."
    await _jira_writeback(
        rt,
        task,
        comment=comment if "blocked" in rt.cfg.tracker.comment_on else None,
        status=rt.cfg.tracker.statuses.blocked,
        attach=path,
    )
    if (
        rt.confluence
        and rt.cfg.confluence
        and rt.cfg.confluence.publish
        and "blocked" in rt.cfg.confluence.publish.when
    ):
        await _confluence_publish(rt, task, f"{task.key} agent findings {rt.run_id}", md)


async def handle_failed(rt: Runtime, spec: TaskSpec, task: TaskState, failed: Failed) -> None:
    task.outcome = "failed"
    task.error = rt.redactor.redact(str(failed))
    if "failed" in rt.cfg.tracker.comment_on:
        await _jira_writeback(
            rt,
            task,
            comment=f"Agent run {rt.run_id} hit an orchestrator error on {task.key}: {task.error[:500]}",
            status=None,
        )


STAGES = {
    "CONTEXT": stage_context,
    "WORKTREE": stage_worktree,
    "WORKING": stage_work,
    "BUILDING": stage_build,
    "TESTING": stage_test,
    "COMMITTING": stage_commit,
    "REVIEWING": stage_review,
    "FIXING": stage_fix,
    "PUSHING": stage_push,
    "OPENING_PR": stage_pr,
    "REPORTING": stage_report,
}
