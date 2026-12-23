"""Which platforms a task builds on: requirements as traits, the fewest platforms, and gates on all of them.

The pipeline tests use a `RemoteBuilds` whose machines are scripted, so they run on any host;
`tests/test_remote.py` drives the real node script on POSIX.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from orchestrator.build.runner import CommandResult, StepResult
from orchestrator.config.loader import load_config
from orchestrator.config.schema import Config, PlatformConfig
from orchestrator.intake.base import ExplicitKeys
from orchestrator.pipeline import platforms
from orchestrator.pipeline.runtime import Runtime, build_runtime
from orchestrator.pipeline.scheduler import run_all
from orchestrator.pipeline.task import Failed, TaskState
from orchestrator.remote.builds import RemoteBuilds
from orchestrator.remote.client import Machine
from tests import fakes

HOST_ID = "testos-testarch"


def _platform(host: str | None, traits: list[str], **extra: object) -> dict:
    raw: dict[str, Any] = {"traits": traits, **extra}
    if host:
        raw |= {"ssh": {"user": "builder"}, "root": "/machine-root", "nodes": [{"host": host}]}
    return raw


PLATFORMS = {
    "win": _platform(None, ["windows"], same_as_host=[HOST_ID]),
    "lin-arm": _platform("arm-1", ["unix", "linux", "armv8"], aliases=["aarch64"]),
    "lin-x64": _platform("x-1", ["unix", "linux", "x64"]),
    "mac": _platform("mac-1", ["unix", "macos"]),
}


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platforms, "host_id", lambda: HOST_ID)
    monkeypatch.setattr(RemoteBuilds, "_load", {})


@pytest.fixture
def cfg(config_dict: dict) -> Config:
    return Config.model_validate({**config_dict, "platforms": PLATFORMS})


def _task(*traits: str) -> TaskState:
    task = TaskState("PROJ-1")
    platforms.add_requirements(task, [{"trait": t} for t in traits], "worker")
    return task


# --- configuration ----------------------------------------------------------------------------


def test_a_platform_needs_machines_or_to_be_the_host() -> None:
    PlatformConfig.model_validate(_platform(None, ["windows"], same_as_host=["win32-amd64"]))
    with pytest.raises(ValueError, match="at least one build machine, or same_as_host"):
        PlatformConfig.model_validate(_platform(None, ["windows"]))
    with pytest.raises(ValueError, match="ssh: required"):
        PlatformConfig.model_validate({"root": "/r", "nodes": [{"host": "a"}]})
    with pytest.raises(ValueError, match="traits"):
        PlatformConfig.model_validate(_platform("a", ["linux arm"]))


def test_the_host_covers_the_traits_of_the_platform_it_is(cfg: Config) -> None:
    assert platforms.host_platforms(cfg) == ["win"]
    assert platforms.host_traits(cfg) == {"win", "windows"}
    assert "armv8" in platforms.known_traits(cfg) and "lin-x64" in platforms.known_traits(cfg)


# --- choosing platforms -----------------------------------------------------------------------


def test_code_for_an_operating_system_builds_on_one_of_its_architectures(cfg: Config) -> None:
    task = _task("linux")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {"lin-arm": ["linux"]}


def test_a_later_requirement_reuses_the_platform_the_task_already_builds_on(cfg: Config) -> None:
    task = _task("linux")
    platforms.choose(cfg, task)
    platforms.add_requirements(task, [{"trait": "unix"}, {"trait": "Linux"}], "reviewer")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {"lin-arm": ["linux", "unix"]}
    assert [r["trait"] for r in task.requirements] == ["linux", "unix"]  # the same trait is stated once


def test_only_architecture_specific_code_names_an_architecture(cfg: Config) -> None:
    task = _task("x64 + linux")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {"lin-x64": ["linux+x64"]}


def test_one_platform_is_chosen_when_it_covers_everything_open(cfg: Config) -> None:
    task = _task("unix", "macos")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {"mac": ["unix", "macos"]}


def test_code_the_host_builds_needs_no_machine(cfg: Config) -> None:
    task = _task("windows", "win")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {}


def test_the_shorter_queue_breaks_a_tie_and_an_unusable_platform_is_passed_over(cfg: Config) -> None:
    task = _task("linux")
    platforms.choose(cfg, task, queue=lambda p: {"lin-arm": 2}.get(p, 0))
    assert list(task.platforms_required) == ["lin-x64"]
    task = _task("linux")
    platforms.choose(cfg, task, unusable=frozenset({"lin-arm"}))
    assert list(task.platforms_required) == ["lin-x64"]


def test_a_last_resort_platform_builds_only_what_nothing_else_can(config_dict: dict) -> None:
    aix = _platform("aix-1", ["unix", "aix"], last_resort=True)
    cfg = Config.model_validate({**config_dict, "platforms": {"aix": aix, **PLATFORMS}})
    task = _task("unix")
    assert platforms.choose(cfg, task, queue=lambda p: 0 if p == "aix" else 9) == []
    assert list(task.platforms_required) == ["lin-arm"]  # however short its queue, and though it comes first
    task = _task("aix", "unix")
    assert platforms.choose(cfg, task) == []
    assert task.platforms_required == {
        "aix": ["aix", "unix"]
    }  # once it is building the task, it covers the rest
    task = _task("unix")
    assert platforms.choose(cfg, task, unusable=frozenset({"lin-arm", "lin-x64", "mac"})) == []
    assert list(task.platforms_required) == ["aix"]


def test_a_requirement_nothing_covers_is_unmet_until_the_operator_waives_it(cfg: Config) -> None:
    task = _task("aix", "linux")
    assert [r["trait"] for r in platforms.choose(cfg, task)] == ["aix"]
    assert list(task.platforms_required) == ["lin-arm"]  # what can be built still is
    task.say("instruction", "Continue without aix, CI covers it.", "operator")
    assert platforms.waived(task) == {"aix"}
    assert platforms.choose(cfg, task) == []


def test_a_checkpoint_pinned_to_one_platform_becomes_a_requirement() -> None:
    old = TaskState("PROJ-1").to_json()
    for name in ("requirements", "platforms_required", "machines"):
        del old[name]
    old |= {"platform": "lin-arm", "platform_trigger": "operator", "node": "arm-1", "node_tree": "abc"}
    task = TaskState.from_json(old)
    assert task.requirements == [{"trait": "lin-arm", "source": "operator"}]
    assert task.platforms_required == {"lin-arm": ["lin-arm"]}
    assert task.machines == {"lin-arm": {"host": "arm-1", "tree": "abc", "ready": True}}


# --- the pipeline, with scripted machines -----------------------------------------------------


class ScriptedMachines(RemoteBuilds):
    """Build machines that record what they were asked and answer as scripted; nothing is contacted."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.down: set[str] = set()
        self.fail_once: set[tuple[str, str]] = set()
        """(platform, step-name prefix) pairs that fail the first time they run."""
        self.steps: list[tuple[str, str]] = []
        self.prepared: list[str] = []
        self.cleaned: list[str] = []

    async def pick(self, platform: str) -> tuple[Machine, dict[str, object]]:
        if platform in self.down:
            raise Failed(f"no build machine for {platform} is usable: connection refused", transient=True)
        pcfg = self.platform(platform)
        return Machine(platform, pcfg, pcfg.nodes[0]), {"arch": "test", "version": 4}

    async def prepare(self, rt: Runtime, task: TaskState, platform: str) -> None:
        self.prepared.append(platform)
        task.machines[platform]["tree"] = None

    async def run_step(  # type: ignore[override]
        self, rt, task, wt, platform, name, commands, *, timeout_seconds, log_dir
    ) -> StepResult:
        self.steps.append((platform, name))
        log_dir.mkdir(parents=True, exist_ok=True)
        fails = next((f for f in self.fail_once if f[0] == platform and name.startswith(f[1])), None)
        if fails:
            self.fail_once.discard(fails)
        log = log_dir / f"{name}-00.log"
        log.write_text(
            f"{wt.path}/agent_change.txt: error on {platform}\n" if fails else "ok\n", encoding="utf-8"
        )
        return StepResult(name, [CommandResult(commands[0], 1 if fails else 0, False, log)])

    async def clean(self, rt: Runtime, task: TaskState) -> None:
        self.cleaned += list(task.machines)


def _config_path(config_dict: dict, tmp_path: Path) -> Path:
    path = tmp_path / "platforms.yaml"
    path.write_text(yaml.safe_dump({**config_dict, "platforms": PLATFORMS}), encoding="utf-8")
    return path


def _worker(*requirements: dict[str, str], **extra: Any) -> dict:
    return {
        "status": "completed",
        "summary": "Changed agent_change.txt.",
        "changed_paths": ["agent_change.txt"],
        "platform_requirements": list(requirements),
        "tests_selected": [f"{fakes.PYQ} -c pass"],
        "test_rationale": "smoke",
        "copied_files": [],
        "_write": "v1",
        **extra,
    }


UNIX = {"trait": "unix", "path": "src/DateTime.cpp", "conditional": "#ifndef _WIN32", "reason": "localtime_r"}


async def _run(path: Path, **runtime: Any):
    tracker = fakes.FakeTracker({"PROJ-1": fakes.issue("PROJ-1")})
    cfg = load_config(path)
    rt = build_runtime(cfg, path, dry_run=True, keep_worktrees=True, tracker=tracker, **runtime)
    machines = ScriptedMachines(cfg)
    rt.remote = machines
    rt.store.create_run(rt.run_id, path, ["PROJ-1"], True)
    return rt, machines, tracker


async def _finish(rt: Runtime, tracker: fakes.FakeTracker):
    results = await run_all(rt, await ExplicitKeys(tracker, ["PROJ-1"]).tasks())
    events = [json.loads(line) for line in rt.audit.path.read_text(encoding="utf-8").splitlines()]
    return results[0], events


@pytest.mark.usefixtures("fake_runners")
async def test_shared_code_builds_on_the_host_alone(config_dict: dict, tmp_path: Path) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    task, events = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert machines.steps == [] and machines.prepared == [] and task.platforms_required == {}
    assert not any(e["event"].startswith(("platform_", "node_", "remote_")) for e in events)
    prompt = fakes.CALLS["worker"][0].prompt
    # the worker is told what this host builds, what else can be built, and how to ask
    assert "which is `win`" in prompt and "`lin-arm`: `unix`, `linux`, `armv8`; also called aarch64" in prompt
    assert '"platform_requirements"' in prompt
    assert "Built and tested on" not in (rt.task_dir("PROJ-1") / "pr-body.md").read_text(encoding="utf-8")


@pytest.mark.usefixtures("fake_runners")
async def test_code_the_host_does_not_build_is_built_on_one_platform_that_does(
    config_dict: dict, tmp_path: Path
) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    fakes.SCRIPT["worker"].append(_worker(UNIX, {"trait": "windows", "path": "src/win/Print.cpp"}))
    task, events = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    # one non-Windows machine, set up once, then every gate there as well as here
    assert task.platforms_required == {"lin-arm": ["unix"]}
    assert task.machines["lin-arm"]["host"] == "arm-1" and task.machines["lin-arm"]["ready"]
    assert machines.prepared == ["lin-arm"]
    assert machines.steps == [("lin-arm", "setup"), ("lin-arm", "build-r0"), ("lin-arm", "test-r0")]
    assert task.commit_sha  # the commit was made here, on the host
    required = [e for e in events if e["event"] == "platform_required"]
    assert [(e["platform"], e["machine"], e["covers"]) for e in required] == [("lin-arm", "arm-1", ["unix"])]
    gates = [e for e in events if e["event"] == "gate"]
    assert gates[0]["results"] == {"win": True, "lin-arm": True}
    body = (rt.task_dir("PROJ-1") / "pr-body.md").read_text(encoding="utf-8")
    assert (
        "- lin-arm (arm-1)\n    covers unix: src/DateTime.cpp, `#ifndef _WIN32` - localtime_r (worker)"
        in body
    )
    assert "- win (the orchestrator host)\n    covers windows: src/win/Print.cpp (worker)" in body
    assert "Left to CI (no code specific to them): lin-x64, mac." in body
    review = fakes.CALLS["reviewer"][-1].prompt
    assert "- `lin-arm` (`arm-1`)" in review and "all of them passed on each" in review


@pytest.mark.usefixtures("fake_runners")
async def test_a_failure_on_one_platform_goes_to_the_fixer_and_every_platform_runs_again(
    config_dict: dict, tmp_path: Path
) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    machines.fail_once.add(("lin-arm", "build"))
    fakes.SCRIPT["worker"] += [_worker(UNIX), _worker(UNIX, _write="v2")]
    task, _ = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert task.round == 1
    fix = fakes.CALLS["worker"][1].prompt
    assert "**lin-arm (arm-1): FAILED**" in fix and "**win: passed**" in fix
    assert "=== on lin-arm (arm-1) ===" in fix and "agent_change.txt: error on lin-arm" in fix
    assert "Requirements already stated for this task" in fix and "unix: src/DateTime.cpp" in fix
    assert machines.prepared == ["lin-arm"]  # the directory is kept between rounds
    assert machines.steps.count(("lin-arm", "build-r1")) == 1 and ("lin-arm", "test-r1") in machines.steps


@pytest.mark.usefixtures("fake_runners")
async def test_a_platform_with_no_machine_falls_back_to_another_with_the_trait(
    config_dict: dict, tmp_path: Path
) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    machines.down.add("lin-arm")
    fakes.SCRIPT["worker"].append(_worker({"trait": "linux"}))
    task, events = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert task.platforms_required == {"lin-x64": ["linux"]}
    assert [e["platform"] for e in events if e["event"] == "platform_unusable"] == ["lin-arm"]


@pytest.mark.usefixtures("fake_runners")
async def test_code_no_machine_can_build_blocks_the_task_rather_than_going_to_ci(
    config_dict: dict, tmp_path: Path
) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    machines.down.add("mac")
    fakes.SCRIPT["worker"].append(_worker({"trait": "macos", "path": "src/Print_Mac.mm"}))
    task, events = await _finish(rt, tracker)
    assert task.state == "BLOCKED"
    blocked = next(e for e in events if e["event"] == "blocked")
    assert blocked["reason"] == "missing-platform"
    findings = Path(task.findings_path or "").read_text(encoding="utf-8")
    assert (
        "macos: src/Print_Mac.mm (worker)" in findings
        and "mac: no build machine for mac is usable" in findings
    )
    assert "continue without NAME" in findings
    assert machines.steps == [] and not task.commit_sha


@pytest.mark.usefixtures("fake_runners")
async def test_a_review_that_names_unbuilt_code_gets_it_built_without_a_fix_round(
    config_dict: dict, tmp_path: Path
) -> None:
    rt, machines, tracker = await _run(_config_path(config_dict, tmp_path))
    finding = {
        "severity": "minor",
        "path": "src/Print_Mac.mm",
        "title": "The macOS branch changed too",
        "detail": "It was not compiled.",
        "requires_platforms": ["macos"],
    }
    fakes.SCRIPT["reviewer"] += [
        {"verdict": "approve", "findings": [finding], "summary_markdown": "Fine, but build macOS."},
        {"verdict": "approve", "findings": [], "summary_markdown": "Fine."},
    ]
    task, events = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert task.round == 0 and len(fakes.CALLS["reviewer"]) == 2
    assert task.platforms_required == {"mac": ["macos"]}
    assert [s for s in machines.steps if s[0] == "mac"] == [
        ("mac", "setup"),
        ("mac", "build-r0"),
        ("mac", "test-r0"),
    ]
    stated = next(e for e in events if e["event"] == "platform_requirement")
    assert stated["source"] == "reviewer" and stated["trait"] == "macos"


@pytest.mark.usefixtures("fake_runners")
async def test_the_operator_can_add_a_platform_or_keep_the_run_on_the_host(
    config_dict: dict, tmp_path: Path
) -> None:
    path = _config_path(config_dict, tmp_path)
    rt, machines, tracker = await _run(path, also_on=("linux+x64",))
    task, _ = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert task.platforms_required == {"lin-x64": ["linux+x64"]}
    assert task.requirements == [{"trait": "linux+x64", "source": "operator"}]

    fakes.reset()
    rt, machines, tracker = await _run(path, local_only=True)
    fakes.SCRIPT["worker"].append(_worker(UNIX))
    task, _ = await _finish(rt, tracker)
    assert task.state == "DONE", task.error
    assert machines.steps == [] and task.platforms_required == {}
    assert "## Platforms" not in fakes.CALLS["worker"][0].prompt


# --- one step at a time on a machine ----------------------------------------------------------


async def test_two_tasks_take_turns_on_a_machine_step_by_step(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds = RemoteBuilds(cfg)
    running = 0
    order: list[str] = []

    class Client:
        async def run(self, run_id: str, key: str, job: str, argv: list[str], env: dict, timeout: int) -> Any:
            nonlocal running
            running += 1
            assert running == 1, "two steps ran on the machine at once"
            order.append(f"{key}:{job}:start")
            await asyncio.sleep(0.01)
            order.append(f"{key}:{job}:end")
            running -= 1
            return type("Outcome", (), {"stdout": "", "stderr": "", "exit_code": 0, "timed_out": False})()

    async def nothing(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(builds, "client", lambda machine: Client())
    monkeypatch.setattr(builds, "ensure_mounts", nothing)
    monkeypatch.setattr(builds, "sync", nothing)

    class Rt:
        run_id = "run"
        audit = type("Audit", (), {"record": staticmethod(lambda *a, **k: None)})()

    wt = type("Wt", (), {"path": tmp_path})()

    async def step(key: str, name: str) -> None:
        task = TaskState(key, machines={"lin-arm": {"host": "arm-1"}})
        await builds.run_step(
            Rt(),  # type: ignore[arg-type]
            task,
            wt,  # type: ignore[arg-type]
            "lin-arm",
            name,
            [["a"], ["b"]],
            timeout_seconds=5,
            log_dir=tmp_path / key,
        )

    first = asyncio.create_task(step("CASE-1", "build"))
    await asyncio.sleep(0)
    second = asyncio.create_task(step("CASE-2", "build"))
    await asyncio.sleep(0)
    assert builds.queue("lin-arm") == 2  # one running, one waiting
    await asyncio.gather(first, second)
    # a step keeps the machine for all of its commands; the other task's step starts when it ends
    assert [o.split(":")[0] for o in order] == ["CASE-1"] * 4 + ["CASE-2"] * 4
    await step("CASE-1", "test")  # and the first task comes back for its next step
    assert builds.queue("lin-arm") == 0
