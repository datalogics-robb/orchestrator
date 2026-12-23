"""Which platforms a task builds on besides the host: requirements stated as traits, and the platforms that cover them.

A requirement names platform-specific code the host does not compile or execute, as generally as
that code is specific: `linux`, `unix`, `macos+armv8`, or a platform's own name. A configured
platform covers a requirement when it has every trait in it. The host covers the traits of the
platforms it is (`same_as_host`), and needs no machine for them. The orchestrator builds on the
fewest platforms that cover every requirement, and keeps each one for the task's whole life.

Everything here is a pure function of the task and the config: no machine is contacted.
"""

from __future__ import annotations

import platform as host_platform
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from orchestrator.config.schema import Config
from orchestrator.pipeline.task import TaskState

_BUILD_ON = re.compile(r"\b(?:also\s+)?build\s+on\s+`?([A-Za-z0-9][A-Za-z0-9._+-]*)", re.IGNORECASE)
_WAIVER = re.compile(r"\bcontinue\s+without\s+`?([A-Za-z0-9][A-Za-z0-9._+-]*)", re.IGNORECASE)


def host_id() -> str:
    """This host as `same_as_host` names it: `sys.platform` and the lower-cased machine architecture."""
    return f"{sys.platform}-{host_platform.machine().lower()}"


def normalize(requirement: str) -> str:
    """One spelling per requirement: lower case, its traits sorted and joined with `+`."""
    return "+".join(sorted({t.strip().lower() for t in requirement.split("+") if t.strip()}))


def traits_of(name: str, cfg: Config) -> frozenset[str]:
    """A platform's traits; its own name is always one of them."""
    return frozenset({name.lower(), *(t.lower() for t in cfg.platforms[name].traits)})


def host_platforms(cfg: Config) -> list[str]:
    """The configured platforms this host is."""
    here = host_id()
    return [name for name, p in cfg.platforms.items() if here in {h.lower() for h in p.same_as_host}]


def host_traits(cfg: Config) -> frozenset[str]:
    """Every trait the host's own build covers."""
    return frozenset().union(*(traits_of(name, cfg) for name in host_platforms(cfg)))


def known_traits(cfg: Config) -> set[str]:
    """Every trait and platform name the config defines."""
    return set().union(*(traits_of(name, cfg) for name in cfg.platforms)) if cfg.platforms else set()


def add_requirements(
    task: TaskState, entries: Iterable[Mapping[str, Any]], source: str
) -> list[dict[str, str]]:
    """Record requirements the task does not have yet; returns the new ones. Nothing is ever removed."""
    have = {r["trait"] for r in task.requirements}
    added: list[dict[str, str]] = []
    for entry in entries:
        trait = normalize(str(entry.get("trait", "")))
        if not trait or trait in have:
            continue
        have.add(trait)
        record = {"trait": trait, "source": source}
        for name in ("path", "conditional", "reason"):
            if entry.get(name):
                record[name] = str(entry[name])
        added.append(record)
    task.requirements.extend(added)
    return added


def waived(task: TaskState) -> set[str]:
    """Requirements the operator told the task to go on without ("continue without NAME")."""
    return {normalize(m.group(1)) for text in task.instructions for m in _WAIVER.finditer(text)}


def instructed(task: TaskState) -> list[dict[str, str]]:
    """Requirements the operator gave the task in an instruction ("build on NAME", "also build on linux")."""
    return [{"trait": m.group(1)} for text in task.instructions for m in _BUILD_ON.finditer(text)]


def describe(requirement: Mapping[str, str]) -> str:
    """One line for a requirement: its trait, the code it comes from, and who stated it."""
    where = requirement.get("path", "")
    if requirement.get("conditional"):
        where = f"{where}, `{requirement['conditional']}`" if where else f"`{requirement['conditional']}`"
    text = requirement["trait"] + (f": {where}" if where else "")
    if requirement.get("reason"):
        text += f" - {requirement['reason']}"
    return f"{text} ({requirement.get('source', 'unknown')})"


def choose(
    cfg: Config,
    task: TaskState,
    *,
    queue: Callable[[str], int] = lambda _platform: 0,
    unusable: frozenset[str] = frozenset(),
) -> list[dict[str, str]]:
    """Extend `task.platforms_required` to cover the task's requirements; returns those nothing can cover.

    A requirement the host covers, one that is waived, and one a platform the task already builds on
    covers add nothing. Otherwise the platform is added that covers the most requirements still
    open, then has the shortest `queue`, then comes first in the config. A `last_resort` platform
    is added only when no other platform covers the requirement. `unusable` platforms (no machine
    answered) are never added.
    """
    on_host = host_traits(cfg)
    skip = waived(task)
    covers = {
        name: traits_of(name, cfg) for name, p in cfg.platforms.items() if p.nodes and name not in unusable
    }
    order = list(covers)
    open_: list[dict[str, str]] = []
    for requirement in task.requirements:
        needs = set(requirement["trait"].split("+"))
        if requirement["trait"] in skip or needs <= on_host:
            continue
        using = next((p for p in task.platforms_required if p in covers and needs <= covers[p]), None)
        if using is None and any(
            needs <= traits_of(p, cfg) for p in task.platforms_required if p in cfg.platforms
        ):
            continue  # covered by a platform chosen earlier, whatever state its machines are in now
        if using is not None:
            if requirement["trait"] not in task.platforms_required[using]:
                task.platforms_required[using].append(requirement["trait"])
            continue
        open_.append(requirement)
    unmet: list[dict[str, str]] = []
    while open_:
        requirement = open_[0]
        needs = set(requirement["trait"].split("+"))
        candidates = [p for p in order if needs <= covers[p]]
        if not candidates:
            unmet.append(open_.pop(0))
            continue
        candidates = [p for p in candidates if not cfg.platforms[p].last_resort] or candidates
        best = min(
            candidates,
            key=lambda p: (
                -sum(set(r["trait"].split("+")) <= covers[p] for r in open_),
                queue(p),
                order.index(p),
            ),
        )
        met = [r for r in open_ if set(r["trait"].split("+")) <= covers[best]]
        task.platforms_required[best] = [r["trait"] for r in met]
        open_ = [r for r in open_ if r not in met]
    return unmet
