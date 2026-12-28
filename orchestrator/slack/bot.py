"""SlackBot: starts work from channel messages and keeps each request's thread up to date.

A message in the channel that asks for an issue ("Fix Jira card APDFL-1234") is routed by the
issue's project key to a project config and submitted to that config's RunManager; the thread
under the message then follows the run. The run managers report what their runs do through a
`RunListener`, which only queues the news: one reporter task posts it, in order, so the thread
reads in the order things happened. Starting a thread holds the same lock as the reporter, so a
run's first events wait until its thread exists.

Replies in a thread reach the work through the same RunManager calls the web page uses: a question
for the worker, an instruction for a blocked task, an approval or revision for a paused one, and
`cancel`, `resume`, and `retry`. Who said it is recorded as `slack:<user id> (<name>)`, in the
task's conversation and in the audit logs.

Only top-level messages and thread replies from people in the configured channel and workspace
are read; bots, edits, joins, and everything else are ignored.
"""

from __future__ import annotations

import asyncio
import functools
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestrator.config.schema import BotConfig, Config
from orchestrator.pipeline.task import PAUSED, TERMINAL, TaskState
from orchestrator.reporting.audit import AuditLog
from orchestrator.slack import format as fmt
from orchestrator.slack.client import SlackError, SlackWeb
from orchestrator.slack.commands import HELP, Reply, StartRequest, parse_reply, parse_start, plain
from orchestrator.slack.threads import Thread, ThreadStore
from orchestrator.state.store import RunStatus, Store, effective_status
from orchestrator.web.runs import ControlError, RunManager
from orchestrator.web.status import task_detail

SEEN = 1000
"""How many recent messages are remembered, so one Slack delivers twice is handled once."""

Job = Callable[[], Awaitable[object]]


@dataclass
class Project:
    """One project config the bot can start work in, with its store and run manager."""

    path: Path
    cfg: Config
    store: Store
    runs: RunManager
    names: frozenset[str] = field(default=frozenset())
    """What a person may call it: the config file's stem and the repository's name."""

    @property
    def label(self) -> str:
        return self.cfg.repo.github.rsplit("/", 1)[-1]


def project_names(path: Path, cfg: Config) -> frozenset[str]:
    repo = cfg.repo.github.lower()
    return frozenset({path.stem.lower(), repo, repo.rsplit("/", 1)[-1]})


class _Listener:
    """A project's RunListener: queues each piece of news for the bot's reporter."""

    def __init__(self, bot: SlackBot, path: Path) -> None:
        self.bot = bot
        self.path = path

    def event(self, run_id: str, key: str, state: str, note: str) -> None:
        self.bot.queue(functools.partial(self.bot.on_event, self.path, run_id, key, state))

    def answered(self, run_id: str, key: str, entry: dict[str, str]) -> None:
        self.bot.queue(functools.partial(self.bot.on_answer, run_id, key, entry))

    def run_ended(self, run_id: str, status: RunStatus) -> None:
        self.bot.queue(functools.partial(self.bot.on_run_ended, self.path, run_id, status))


class SlackBot:
    def __init__(
        self,
        cfg: BotConfig,
        web: SlackWeb,
        threads: ThreadStore,
        audit: AuditLog,
        *,
        log: Callable[[str], None] = print,
    ) -> None:
        self.cfg = cfg
        self.web = web
        self.threads = threads
        self.audit = audit
        self.log = log
        self.channel = cfg.slack.channel
        self.bot_user: str | None = None
        """The bot's own user id, from auth.test; its own messages are ignored."""
        self.projects: dict[Path, Project] = {}
        self._jobs: asyncio.Queue[Job] = asyncio.Queue()
        self._lock = asyncio.Lock()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._reporter: asyncio.Task[None] | None = None

    # -- setup -----------------------------------------------------------------------------------

    def listener_for(self, path: Path) -> _Listener:
        return _Listener(self, path)

    def add_project(self, project: Project) -> None:
        project.names = project_names(project.path, project.cfg)
        self.projects[project.path] = project

    def start(self) -> None:
        self._reporter = asyncio.create_task(self._report())
        for project in self.projects.values():
            project.runs.start()

    async def resume_interrupted(self) -> None:
        """Queue the runs a restart interrupted, for projects whose web.resume_on_start allows it."""
        for project in self.projects.values():
            if not project.cfg.web.resume_on_start:
                continue
            for run_id in await project.runs.resume_interrupted():
                thread = self.threads.for_run(run_id)
                if thread:
                    self.queue(
                        functools.partial(
                            self._say, thread.thread_ts, ":arrow_forward: Resumed after a restart."
                        )
                    )

    async def close(self, *, timeout: float = 15.0) -> None:
        """Interrupt every run, then give the reporter a moment to post that it did."""
        for project in self.projects.values():
            await project.runs.shutdown(client="slack bot shutdown")
        try:
            await asyncio.wait_for(self._jobs.join(), timeout)
        except TimeoutError:
            self.log("slack: shut down with thread updates still queued")
        if self._reporter:
            self._reporter.cancel()

    # -- reporting -------------------------------------------------------------------------------

    def queue(self, job: Job) -> None:
        self._jobs.put_nowait(job)

    async def _report(self) -> None:
        while True:
            job = await self._jobs.get()
            try:
                async with self._lock:
                    await job()
            except Exception as e:  # noqa: BLE001 - one failed post must not stop the reporting
                self.log(f"slack: could not post an update: {e!r}")
            finally:
                self._jobs.task_done()

    async def _say(self, thread_ts: str, text: str) -> str:
        return await self.web.post(self.channel, text, thread_ts=thread_ts)

    async def _react(self, ts: str, name: str) -> None:
        try:
            await self.web.react(self.channel, ts, name)
        except SlackError as e:
            self.log(f"slack: reaction {name} not added: {e}")

    async def _refresh_status(self, project: Project, thread: Thread) -> None:
        run = project.store.get_run(thread.run_id)
        if run is None:
            return
        tasks = project.store.load_tasks(thread.run_id)
        status = effective_status(run, any_paused=any(t.paused for t in tasks.values()))
        if thread.run_id in project.runs.run_ids and status not in ("queued", "running"):
            status = "running"
        text = fmt.status_text(
            list(tasks.values()), project.cfg.tracker.base_url, run_status=status, dry_run=run.dry_run
        )
        if thread.status_ts:
            await self.web.update(self.channel, thread.status_ts, text)
        else:
            ts = await self._say(thread.thread_ts, text)
            self.threads.set_status_ts(thread.channel, thread.thread_ts, ts)

    async def on_event(self, path: Path, run_id: str, key: str, state: str) -> None:
        thread = self.threads.for_run(run_id)
        project = self.projects.get(path)
        if thread is None or project is None:
            return  # a run nobody started from Slack
        await self._refresh_status(project, thread)
        task = project.store.load_tasks(run_id).get(key)
        if task is None or task.state != state:
            return
        if state == "FIXING":
            await self._say(thread.thread_ts, fmt.fix_round_text(task))
        elif state in TERMINAL or state in PAUSED:
            detail = task_detail(project.store, project.cfg, run_id, key)
            if detail:
                await self._say(thread.thread_ts, fmt.outcome_text(detail))
            await self._react(thread.thread_ts, fmt.REACTIONS[state])

    async def on_answer(self, run_id: str, key: str, entry: dict[str, str]) -> None:
        thread = self.threads.for_run(run_id)
        if thread:
            await self._say(thread.thread_ts, fmt.answer_text(key, entry))

    async def on_run_ended(self, path: Path, run_id: str, status: RunStatus) -> None:
        thread = self.threads.for_run(run_id)
        project = self.projects.get(path)
        if thread is None or project is None:
            return
        await self._refresh_status(project, thread)
        note = fmt.ended_text(status)
        if note:
            await self._say(thread.thread_ts, note)

    # -- incoming messages -----------------------------------------------------------------------

    def _ours(self, event: dict[str, Any]) -> bool:
        """A person's new message in our channel and workspace."""
        if event.get("type") != "message" or event.get("subtype") or event.get("bot_id"):
            return False
        if event.get("channel") != self.channel or not event.get("user") or event["user"] == self.bot_user:
            return False
        team = event.get("user_team") or event.get("team")
        if team and team != self.cfg.slack.team:
            return False
        seen = (str(event["channel"]), str(event.get("ts")))
        if seen in self._seen:
            return False
        self._seen[seen] = None
        while len(self._seen) > SEEN:
            self._seen.popitem(last=False)
        return True

    async def handle(self, event: dict[str, Any]) -> None:
        """One Slack event, as Socket Mode delivers it."""
        if not self._ours(event):
            return
        thread_ts = event.get("thread_ts")
        if thread_ts and thread_ts != event.get("ts"):
            await self._reply(event, str(thread_ts))
            return
        request = parse_start(str(event.get("text", "")))
        if request:
            await self._start(event, request)

    async def _who(self, user: str) -> str:
        return f"slack:{user} ({await self.web.user_name(user)})"

    def _match(self, paths: list[Path], words: str | None) -> Path | None:
        """The one config `words` names, by file stem or repository; None when it names none or several."""
        if not words:
            return None
        said = {w.strip(".,;:!?`*_").lower() for w in words.split()} | {words.strip().lower()}
        hits = [p for p in paths if p in self.projects and self.projects[p].names & said]
        return hits[0] if len(hits) == 1 else None

    async def _start(self, event: dict[str, Any], request: StartRequest) -> None:
        ts = str(event["ts"])
        by = await self._who(str(event["user"]))
        await self._react(ts, "eyes")
        prefix = request.key.rsplit("-", 1)[0]
        paths = self.cfg.projects.get(prefix)
        if not paths:
            known = ", ".join(sorted(self.cfg.projects)) or "none"
            await self._say(
                ts,
                f":question: I don't know which repository works on {prefix} issues. Projects I know: {known}.",
            )
            return
        dry_run = request.dry_run or self.cfg.dry_run
        path = paths[0] if len(paths) == 1 else self._match(paths, request.repo_hint)
        if path is None:
            self.threads.add_pending(self.channel, ts, request.key, paths, dry_run, by)
            names = ", ".join(f"`{self.projects[p].label}`" for p in paths if p in self.projects)
            await self._say(
                ts, f":question: {request.key} could belong to {names}. Which one? Reply with its name."
            )
            return
        await self._submit(ts, request.key, path, dry_run, by)

    async def _submit(self, ts: str, key: str, path: Path, dry_run: bool, by: str) -> None:
        project = self.projects[path]
        async with self._lock:
            try:
                submitted = await project.runs.submit([key], workflow=None, dry_run=dry_run, client=by)
            except ControlError as e:
                text = f":warning: {fmt.escape(str(e))}"
                prior = self.threads.latest_for_key(key)
                if str(e).startswith("already in progress") and prior and prior.thread_ts != ts:
                    try:
                        text += f" Follow it in {fmt.link(await self.web.permalink(prior.channel, prior.thread_ts), 'its thread')}."
                    except SlackError:
                        pass
                await self._say(ts, text)
                await self._react(ts, "x")
                return
            self.threads.add(self.channel, ts, key, path, submitted.run_id, by)
            self.audit.record(
                "slack_start",
                key,
                by=by,
                run_id=submitted.run_id,
                config=str(path),
                dry_run=dry_run,
                thread=ts,
            )
            self.log(f"slack: {by} started {key} as run {submitted.run_id}")
            tasks = project.store.load_tasks(submitted.run_id)
            summary = tasks[key].summary if key in tasks else f"{len(tasks)} issues"
            issue_url = f"{project.cfg.tracker.base_url}/browse/{key}"
            await self._say(
                ts,
                fmt.started_text(key, summary, issue_url, project.cfg.repo.github, submitted.run_id, dry_run),
            )
            thread = self.threads.get(self.channel, ts)
            assert thread is not None
            await self._refresh_status(project, thread)

    async def _choose(self, event: dict[str, Any], thread_ts: str) -> None:
        pending = self.threads.pending(self.channel, thread_ts)
        assert pending is not None
        paths = [Path(p) for p in pending.choices]
        path = self._match(paths, plain(str(event.get("text", ""))))
        if path is None:
            names = ", ".join(f"`{self.projects[p].label}`" for p in paths if p in self.projects)
            await self._say(thread_ts, f"Reply with one of {names}.")
            return
        self.threads.drop_pending(self.channel, thread_ts)
        await self._submit(thread_ts, pending.key, path, pending.dry_run, await self._who(str(event["user"])))

    def _pick_task(self, tasks: dict[str, TaskState], reply: Reply) -> TaskState | None:
        if reply.key:
            return tasks.get(reply.key)
        if len(tasks) == 1:
            return next(iter(tasks.values()))
        waiting = [t for t in tasks.values() if t.state in ("BLOCKED", "FAILED") or t.paused]
        return waiting[0] if len(waiting) == 1 else None

    async def _reply(self, event: dict[str, Any], thread_ts: str) -> None:
        if self.threads.pending(self.channel, thread_ts):
            await self._choose(event, thread_ts)
            return
        thread = self.threads.get(self.channel, thread_ts)
        if thread is None:
            return  # a conversation that is not about a run
        project = self.projects.get(Path(thread.config_path))
        if project is None:
            await self._say(
                thread_ts, ":warning: The config this run used is no longer in the bot's projects."
            )
            return
        text = str(event.get("text", ""))
        tasks = project.store.load_tasks(thread.run_id)
        first = parse_reply(text, "")
        task = self._pick_task(tasks, first)
        reply = parse_reply(text, task.state if task else "")
        by = await self._who(str(event["user"]))
        self.audit.record(
            "slack_reply", task.key if task else None, by=by, action=reply.action, run_id=thread.run_id
        )
        try:
            await self._act(project, thread, task, tasks, reply, by, str(event["ts"]))
        except ControlError as e:
            await self._say(thread_ts, f":warning: {fmt.escape(str(e))}")

    async def _act(
        self,
        project: Project,
        thread: Thread,
        task: TaskState | None,
        tasks: dict[str, TaskState],
        reply: Reply,
        by: str,
        reply_ts: str,
    ) -> None:
        runs, run_id, here = project.runs, thread.run_id, thread.thread_ts
        running = run_id in runs.run_ids
        action = reply.action
        if action == "help":
            await self._say(here, HELP)
        elif action == "status":
            await self._say(
                here,
                fmt.status_text(
                    list(tasks.values()),
                    project.cfg.tracker.base_url,
                    run_status="running" if running else self._status(project, run_id, tasks),
                    dry_run=bool((row := project.store.get_run(run_id)) and row.dry_run),
                ),
            )
        elif action == "cancel":
            if not running:
                await self._say(here, "Nothing is running in this thread.")
                return
            await self._react(reply_ts, "no_entry_sign")
            await runs.cancel(run_id, client=by)
        elif action in ("resume", "retry"):
            retry = action == "retry"
            await runs.resume(run_id, retry_failed=retry, retry_blocked=retry, client=by)
            await self._react(reply_ts, "arrow_forward")
            await self._say(
                here,
                ":arrow_forward: Running the failed and blocked tasks again from where they stopped."
                if retry
                else ":arrow_forward: Carrying on with the run from where it stopped.",
            )
        elif task is None:
            keys = ", ".join(tasks)
            await self._say(
                here,
                f"This run has several issues ({keys}); start your reply with the one you mean, e.g. `{next(iter(tasks))}: ...`.",
            )
        elif running:
            await self._say(
                here,
                f":hourglass: {task.key} is {fmt.STAGES.get(task.state, task.state)}; the worker can be reached only "
                "once it stops. Reply `cancel` to stop it now.",
            )
        elif action == "approve":
            await runs.approve(run_id, task.key, reply.text, client=by)
            await self._react(reply_ts, "thumbsup")
            await self._say(here, f":thumbsup: Approved {task.key}; the run carries on.")
        elif action == "revise":
            await runs.revise(run_id, task.key, reply.text, client=by)
            await self._say(
                here, f":leftwards_arrow_with_hook: Sent {task.key} back to the worker with your changes."
            )
        elif action == "instruct":
            await runs.instruct(run_id, task.key, reply.text, client=by)
            now = project.store.load_tasks(run_id)[task.key].state
            await self._say(here, fmt.instructed_text(task.key, task.state, now))
        elif action == "ask":
            await runs.ask(run_id, task.key, reply.text, client=by)
            await self._react(reply_ts, "thinking_face")
            await self._say(here, fmt.asked_text(task))

    @staticmethod
    def _status(project: Project, run_id: str, tasks: dict[str, TaskState]) -> str:
        run = project.store.get_run(run_id)
        return effective_status(run, any_paused=any(t.paused for t in tasks.values())) if run else "unknown"
