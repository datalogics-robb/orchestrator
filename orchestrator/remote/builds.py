"""Remote builds for the pipeline: a task's directory on a machine of each platform it needs, kept in sync.

A task keeps one machine per required platform for its whole life (`task.machines`). A gate
(setup, build, red check, tests) syncs the local worktree to that machine and then runs there.
A machine runs one step at a time (`max_concurrent_builds`): the slot is taken for the step and
released when it ends, so tasks take turns on a machine while each keeps its own directory. The
slots live in this process: the orchestrator is one daemon, and nothing else shares the machines
through it. Output naming the machine's source directory is rewritten to the local worktree, so
excerpts and logs point at files the agents can open.
"""

from __future__ import annotations

import asyncio
import weakref
from pathlib import Path
from typing import TYPE_CHECKING

from orchestrator.build.runner import CommandResult, StepResult
from orchestrator.config.schema import Config, PlatformConfig
from orchestrator.pipeline.task import Failed, TaskState
from orchestrator.remote import delta
from orchestrator.remote.client import Machine, NodeClient, NodeError, Transport, machines

if TYPE_CHECKING:
    from orchestrator.pipeline.runtime import Runtime
    from orchestrator.scm.worktree import Worktree

INDEX_FILE = "node-index"
PAYLOAD_FILE = "node-sync.tar"


def _per_platform(name: str, platform: str) -> str:
    """A task's sync files are kept per platform: each machine has received its own history of syncs."""
    return f"{name}-{platform}"


def _failed(e: NodeError) -> Failed:
    return Failed(str(e), transient=e.transient)


class RemoteBuilds:
    """Every build machine the config names. Each machine's command limit is shared across the event loop."""

    _semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]] = (
        weakref.WeakKeyDictionary()
    )
    _load: dict[str, int] = {}
    """Steps running or waiting on each machine (`platform/host`), across every task in the process."""

    def __init__(self, cfg: Config, transport: Transport | None = None) -> None:
        self.cfg = cfg
        self.transport = transport

    def platform(self, name: str) -> PlatformConfig:
        try:
            return self.cfg.platforms[name]
        except KeyError:
            raise Failed(f"platform {name!r} is not configured under platforms") from None

    def machine(self, task: TaskState, platform: str) -> Machine:
        """The machine the task keeps for the platform."""
        host = task.machines[platform]["host"]
        cfg = self.platform(platform)
        node = cfg.node(host)
        if node is None:
            raise Failed(f"{host} is no longer configured for platform {platform}")
        return Machine(platform, cfg, node)

    def queue(self, platform: str) -> int:
        """Steps running or waiting on the platform's least busy machine."""
        hosts = [f"{platform}/{n.host}" for n in self.platform(platform).nodes]
        return min((RemoteBuilds._load.get(h, 0) for h in hosts), default=0)

    def client(self, machine: Machine) -> NodeClient:
        return NodeClient(machine, self.transport)

    def _semaphore(self, machine: Machine) -> asyncio.Semaphore:
        per_loop = RemoteBuilds._semaphores.setdefault(asyncio.get_running_loop(), {})
        key = f"{machine.platform}/{machine.host}"
        sem = per_loop.get(key)
        if sem is None:
            sem = per_loop[key] = asyncio.Semaphore(machine.cfg.max_concurrent_builds)
        return sem

    async def pick(self, platform: str) -> tuple[Machine, dict[str, object]]:
        """The reachable machine of the platform with the fewest running and waiting steps (config order breaks ties)."""
        candidates = machines(platform, self.platform(platform))
        answers = await asyncio.gather(
            *(self.client(m).ensure_installed() for m in candidates), return_exceptions=True
        )
        usable: list[tuple[int, int, Machine, dict[str, object]]] = []
        problems: list[str] = []
        for i, (m, info) in enumerate(zip(candidates, answers, strict=True)):
            if isinstance(info, BaseException):
                problems.append(str(info))
                continue
            checkout = info.get("checkout")
            if m.checkout and not (isinstance(checkout, dict) and checkout.get("exists")):
                problems.append(f"{m.host}: checkout {m.checkout} does not exist")
                continue
            busy = int(info.get("running_jobs", 0)) + RemoteBuilds._load.get(f"{platform}/{m.host}", 0)  # type: ignore[call-overload]
            usable.append((busy, i, m, info))
        if not usable:
            raise Failed(f"no build machine for {platform} is usable: " + "; ".join(problems), transient=True)
        _, _, machine, info = min(usable, key=lambda u: (u[0], u[1]))
        return machine, info

    def fetch_url(self, machine: Machine) -> str:
        return machine.cfg.fetch_url or f"git@github.com:{self.cfg.repo.github}.git"

    async def ensure_mounts(self, rt: Runtime, task: TaskState, machine: Machine) -> None:
        """The task fails unless every share its platform needs is mounted on the machine, mounting what is not."""
        if not machine.cfg.mounts:
            return
        client = self.client(machine)
        try:
            await client.ensure_installed()  # a task started earlier may meet a node script without `mounts`
            states = await client.mounts()
        except NodeError as e:
            raise _failed(e) from e
        for m in states:
            if m["state"] == "mounted_now":
                rt.audit.record("node_mount", task.key, machine=machine.host, path=m["path"], url=m["url"])
        missing = [
            f"{m['path']} ({m['detail'] or m['state']})"
            for m in states
            if not m["state"].startswith("mounted")
        ]
        if missing:
            rt.audit.record("node_mount_error", task.key, machine=machine.host, missing=missing)
            raise Failed(f"{machine.host}: required share not mounted: " + "; ".join(missing))

    async def prepare(self, rt: Runtime, task: TaskState, platform: str) -> None:
        """A fresh task directory on the platform's machine at the base commit; the next sync starts from there."""
        machine = self.machine(task, platform)
        assert task.base_sha
        await self.ensure_mounts(rt, task, machine)
        try:
            await self.client(machine).prepare(
                rt.run_id, task.key, task.base_sha, self.fetch_url(machine), self.cfg.repo.base_branch
            )
        except NodeError as e:
            raise _failed(e) from e
        (rt.task_dir(task.key) / _per_platform(INDEX_FILE, platform)).unlink(missing_ok=True)
        task.machines[platform]["tree"] = None
        rt.audit.record(
            "node_prepare", task.key, platform=platform, machine=machine.host, base_sha=task.base_sha
        )

    async def sync(self, rt: Runtime, task: TaskState, wt: Worktree, platform: str) -> None:
        """Send the worktree's changes since the platform's last sync to its machine."""
        machine = self.machine(task, platform)
        state = task.machines[platform]
        base = task.base_sha if machine.checkout else None
        index = rt.task_dir(task.key) / _per_platform(INDEX_FILE, platform)
        new_tree = await delta.snapshot(wt.path, index, base)
        old_tree = state.get("tree") or (f"{base}^{{tree}}" if base else delta.EMPTY_TREE)
        changes = await delta.changes(wt.path, old_tree, new_tree)
        if changes:
            payload = rt.task_dir(task.key) / _per_platform(PAYLOAD_FILE, platform)
            counts = delta.write_payload(wt.path, changes, payload)
            try:
                await self.client(machine).sync(rt.run_id, task.key, payload)
            except NodeError as e:
                raise _failed(e) from e
            finally:
                payload.unlink(missing_ok=True)
            rt.audit.record("node_sync", task.key, platform=platform, machine=machine.host, **counts)
        state["tree"] = new_tree
        rt.store.save_task(rt.run_id, task)

    async def run_step(
        self,
        rt: Runtime,
        task: TaskState,
        wt: Worktree,
        platform: str,
        name: str,
        commands: list[list[str]],
        *,
        timeout_seconds: int,
        log_dir: Path,
    ) -> StepResult:
        """Like `build.runner.run_step`, on the platform's machine: sync, then run each command until one fails.

        The step holds one of the machine's slots from its first command to its last, so another
        task's step starts there only when this one has ended.
        """
        machine = self.machine(task, platform)
        client = self.client(machine)
        step = StepResult(name)
        log_dir.mkdir(parents=True, exist_ok=True)
        remote_src = machine.task_src(rt.run_id, task.key)
        key = f"{machine.platform}/{machine.host}"
        RemoteBuilds._load[key] = RemoteBuilds._load.get(key, 0) + 1
        try:
            async with self._semaphore(machine):
                await self.ensure_mounts(rt, task, machine)
                await self.sync(rt, task, wt, platform)
                for i, argv in enumerate(commands):
                    job = f"{name}-{i:02d}"
                    try:
                        outcome = await client.run(
                            rt.run_id, task.key, job, argv, dict(machine.cfg.env), timeout_seconds
                        )
                    except NodeError as e:
                        raise _failed(e) from e
                    text = outcome.stdout + ("\n--- stderr ---\n" + outcome.stderr if outcome.stderr else "")
                    log_path = log_dir / f"{job}.log"
                    log_path.write_text(text.replace(remote_src, str(wt.path)), encoding="utf-8")
                    step.results.append(CommandResult(argv, outcome.exit_code, outcome.timed_out, log_path))
                    rt.audit.record(
                        "remote_command",
                        task.key,
                        platform=platform,
                        machine=machine.host,
                        argv=argv,
                        exit_code=outcome.exit_code,
                        timed_out=outcome.timed_out,
                    )
                    if not step.results[-1].ok:
                        break
        finally:
            RemoteBuilds._load[key] -= 1
        return step

    async def clean(self, rt: Runtime, task: TaskState) -> None:
        """Remove the task's directory on every machine it used. A failure is audited, never raised."""
        for platform, state in task.machines.items():
            try:
                machine = self.machine(task, platform)
                await self.client(machine).clean(rt.run_id, task.key)
                rt.audit.record("node_clean", task.key, platform=platform, machine=machine.host)
            except (NodeError, Failed) as e:
                rt.audit.record(
                    "node_clean_error", task.key, platform=platform, machine=state.get("host"), error=str(e)
                )
