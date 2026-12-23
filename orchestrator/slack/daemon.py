"""`orchestrator slack`: the Slack bot as one long-lived process, driving the runs of every routed project.

The bot locks `<state_dir>/slack.pid` in its own state directory, and each project's
`serve.pid` too, so neither a second bot nor `orchestrator serve` drives the same runs alongside
it. Before connecting it runs each project's doctor checks (as `serve` does) and checks the Slack
side: the tokens resolve, the bot token belongs to the configured workspace, the bot is a
member of the channel, and the app token can open a Socket Mode connection. `--stop` works as
it does for `serve`: SIGTERM on POSIX, and a stopfile, `slack.stop`, that the bot polls for on
every platform.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import signal
import socket as sockets
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

from orchestrator.build.runner import BuildSemaphore
from orchestrator.config.loader import ConfigError, load_config, resolve_secret
from orchestrator.config.schema import BotConfig, Config
from orchestrator.pipeline.runtime import redactor_for
from orchestrator.reporting.audit import AuditLog, Redactor
from orchestrator.slack.bot import Project, SlackBot
from orchestrator.slack.client import SlackError, SlackWeb
from orchestrator.slack.socket import Connect, SocketMode, websocket_connect
from orchestrator.slack.threads import ThreadStore
from orchestrator.state.store import Store
from orchestrator.trackers.base import Tracker
from orchestrator.web.api import Health
from orchestrator.web.daemon import (
    DETACH_TOKEN_ENV,
    DaemonFiles,
    DaemonRecord,
    PidLock,
    pidfile,
    probe_logins,
    read_record,
    startup_checks,
    watch_stopfile,
)
from orchestrator.web.runs import LoginProbe, RunManager


def files(cfg: BotConfig) -> DaemonFiles:
    return DaemonFiles(cfg.state_dir, "slack")


class _Stop:
    should_exit = False


async def check_slack(cfg: BotConfig, web: SlackWeb) -> tuple[str | None, list[str]]:
    """The bot's user id, and what is wrong on the Slack side (empty when nothing is)."""
    try:
        auth = await web.auth_test()
    except SlackError as e:
        return None, [f"slack: the bot token was refused ({e.error})"]
    problems = []
    if auth.get("team_id") != cfg.slack.team:
        problems.append(
            f"slack: the bot token belongs to workspace {auth.get('team_id')}, not {cfg.slack.team}"
        )
    try:
        if not await web.is_member(cfg.slack.channel):
            problems.append(f"slack: the bot is not in channel {cfg.slack.channel}; invite it with /invite")
    except SlackError as e:
        problems.append(f"slack: cannot read channel {cfg.slack.channel} ({e.error})")
    return str(auth.get("user_id") or "") or None, problems


def load_projects(cfg: BotConfig) -> dict[Path, Config]:
    """Every project config the bot routes to, by its absolute path."""
    return {path: load_config(path) for paths in cfg.projects.values() for path in paths}


async def serve_bot(
    cfg: BotConfig,
    config_path: Path,
    repo_root: Path,
    *,
    online: bool = True,
    check_only: bool = False,
    checks: bool = True,
    say: Callable[[str], None] = print,
    web: SlackWeb | None = None,
    connect: Connect = websocket_connect,
    tracker_factory: Callable[[], Tracker] | None = None,
    handle_signals: bool = True,
) -> int:
    """Run the bot until stopped; with `check_only`, run the startup checks and return. The exit code.

    `web`, `connect`, and `tracker_factory` replace Slack and Jira (tests pass fakes).
    """
    where = files(cfg)
    lock = PidLock(where.pid)
    if not lock.acquire():
        running = read_record(where)
        say(
            f"a Slack bot is already running from {cfg.state_dir}"
            + (f" (pid {running.pid})" if running else "")
        )
        return 1
    where.stop.unlink(missing_ok=True)
    held: list[PidLock] = []
    stores: list[Store] = []
    threads: ThreadStore | None = None
    owns_web = web is None
    try:
        try:
            bot_token = resolve_secret(cfg.slack.bot_auth)
            app_token = resolve_secret(cfg.slack.app_auth)
            projects = load_projects(cfg)
        except ConfigError as e:
            say(f"not starting: {e}")
            return 1
        redactor = Redactor()
        redactor.add(bot_token)
        redactor.add(app_token)
        for project_cfg in projects.values():
            redactor.merge(redactor_for(project_cfg))

        locked: set[Path] = set()
        for path, project_cfg in projects.items():
            pid_path = pidfile(project_cfg).resolve()
            if pid_path in locked:
                continue
            project_lock = PidLock(pid_path)
            if not project_lock.acquire():
                say(f"not starting: `orchestrator serve` is running for {path}; stop it first")
                return 1
            project_lock.write(
                DaemonRecord(os.getpid(), sockets.gethostname(), 0, f"slack bot ({config_path})", ready=True)
            )
            held.append(project_lock)
            locked.add(pid_path)

        problems: list[str] = []
        if checks:
            for path, project_cfg in projects.items():
                failures = await startup_checks(project_cfg, repo_root, Health(), online=online)
                problems += [f"{path.name}: {c.area}: {c.detail}" for c in failures]
        if connect is websocket_connect and importlib.util.find_spec("websockets") is None:
            problems.append("slack: the websockets package is not installed; run mkenv to update the venv")
        web = web or SlackWeb(bot_token, redactor)
        bot_user: str | None = None
        if online:
            bot_user, slack_problems = await check_slack(cfg, web)
            problems += slack_problems
            try:
                await web.socket_url(app_token)
            except SlackError as e:
                problems.append(f"slack: the app token cannot open a Socket Mode connection ({e.error})")
        if problems:
            for line in problems:
                say(f"doctor: {redactor.redact(line)}")
            say("not starting: fix the problems above")
            return 1
        if check_only:
            say(f"ready: {len(projects)} project config(s), channel {cfg.slack.channel}")
            return 0

        def log(line: str) -> None:
            say(redactor.redact(line))

        BuildSemaphore.configure(min(c.build.max_concurrent_builds for c in projects.values()))
        threads = ThreadStore(cfg.state_dir / "threads.db")
        bot = SlackBot(cfg, web, threads, AuditLog(cfg.state_dir / "audit.jsonl", "slack", redactor), log=log)
        bot.bot_user = bot_user
        for path, project_cfg in projects.items():
            store = Store(project_cfg.db_path)
            stores.append(store)
            runs = RunManager(
                project_cfg,
                path,
                store,
                log=log,
                login_probe=_login_probe(project_cfg) if online else None,
                tracker_factory=tracker_factory,
                listener=bot.listener_for(path),
            )
            if checks and online:
                runs.last_login_ok = time.monotonic()  # the startup probe just passed
            bot.add_project(Project(path, project_cfg, store, runs))

        token = os.environ.pop(DETACH_TOKEN_ENV, "")  # popped: nothing this process starts inherits it
        host = sockets.gethostname()
        record = DaemonRecord(os.getpid(), host, 0, f"slack:{cfg.slack.channel}", ready=False, token=token)
        lock.write(record)
        stopper = _Stop()

        def connected() -> None:
            if not record.ready:
                record.ready = True
                lock.write(record)
                say(f"listening in Slack channel {cfg.slack.channel} (pid {os.getpid()})")

        restore = _catch_signals(stopper) if handle_signals else {}
        bot.start()
        await bot.resume_interrupted()
        socket_mode = SocketMode(web, app_token, bot.handle, connect=connect, log=log, on_connected=connected)
        reading = asyncio.create_task(socket_mode.run())
        watcher = asyncio.create_task(watch_stopfile(where.stop, stopper))
        try:
            while not stopper.should_exit and not reading.done():
                await asyncio.sleep(0.2)
        finally:
            for sig, handler in restore.items():
                signal.signal(sig, handler)
            watcher.cancel()
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
            await socket_mode.drain()
            await bot.close()
            say("stopped")
        return 0
    finally:
        for store in stores:
            store.close()
        if threads:
            threads.close()
        if web is not None and owns_web:
            await web.aclose()
        for project_lock in held:
            project_lock.release()
        lock.release()


def _login_probe(cfg: Config) -> LoginProbe:
    health = Health()

    async def probe() -> list[str]:
        return [f"{c.area}: {c.detail}" for c in await probe_logins(cfg, health) if c.status == "fail"]

    return probe


def _catch_signals(stopper: _Stop) -> dict[signal.Signals, Any]:
    """Stop on SIGINT and SIGTERM (and Ctrl-Break on Windows); returns the handlers to put back."""

    def handle(signum: int, frame: FrameType | None) -> None:
        stopper.should_exit = True

    signals = [signal.SIGINT, signal.SIGTERM]
    if sys.platform == "win32":
        signals.append(signal.SIGBREAK)
    return {sig: signal.signal(sig, handle) for sig in signals}
