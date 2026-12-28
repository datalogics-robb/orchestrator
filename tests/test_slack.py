"""The Slack bot: parsing requests and replies, routing, thread updates, and steering runs from a thread."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
import yaml

from orchestrator.config.loader import ConfigError, SecretError, load_bot_config
from orchestrator.config.schema import BotConfig, Config
from orchestrator.pipeline.scheduler import reopen
from orchestrator.reporting.audit import AuditLog, Redactor
from orchestrator.slack import format as fmt
from orchestrator.slack.bot import Project, SlackBot
from orchestrator.slack.client import SlackWeb
from orchestrator.slack.commands import parse_reply, parse_start
from orchestrator.slack.daemon import serve_bot
from orchestrator.slack.socket import SocketMode
from orchestrator.slack.threads import ThreadStore
from orchestrator.state.store import Store
from orchestrator.web.runs import RunManager
from tests import fakes
from tests.test_web import _config, _Hanging, _states
from tests.test_web_tasks import BLOCKED_OUTPUT

CHANNEL = "C0ORCH"
TEAM = "T0TEAM"


# -- parsing ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "key", "hint", "dry"),
    [
        ("Fix Jira card APDFL-1234", "APDFL-1234", None, False),
        ("Look at Jira NOR-1234", "NOR-1234", None, False),
        ("look into apdflint-12 in docling, dry run", "APDFLINT-12", "docling", True),
        ("<@U0BOT> please fix the bug APDFL-1", "APDFL-1", None, False),
        (
            "Fix <https://x.atlassian.net/browse/APDFL-77|https://x.atlassian.net/browse/APDFL-77>",
            "APDFL-77",
            None,
            False,
        ),
        ("Work on APDFLINT-3 in the tag-processor repo", "APDFLINT-3", "tag-processor", False),
    ],
)
def test_a_request_names_the_issue(text: str, key: str, hint: str | None, dry: bool) -> None:
    request = parse_start(text)
    assert request is not None
    assert (request.key, request.repo_hint, request.dry_run) == (key, hint, dry)


@pytest.mark.parametrize(
    "text",
    [
        "did anyone fix APDFL-1234?",
        "APDFL-1234 is broken",
        "Fix the build please",
        "fix APDFL",
        "lunch?",
    ],
)
def test_chatter_starts_nothing(text: str) -> None:
    assert parse_start(text) is None


@pytest.mark.parametrize(
    ("text", "state", "action", "rest"),
    [
        ("status", "WORKING", "status", ""),
        ("Cancel.", "WORKING", "cancel", ""),
        ("help", "DONE", "help", ""),
        ("Why did the test fail?", "BLOCKED", "ask", "Why did the test fail?"),
        ("Use SetModifiedDate instead.", "BLOCKED", "instruct", "Use SetModifiedDate instead."),
        ("Name the flag strict_dates.", "AWAITING_APPROVAL", "revise", "Name the flag strict_dates."),
        ("approve", "AWAITING_APPROVAL", "approve", ""),
        ("approve: keep the old default", "AWAITING_APPROVAL", "approve", "keep the old default"),
        ("ask: which files changed", "BLOCKED", "ask", "which files changed"),
        ("What did you change", "DONE", "ask", "What did you change"),
        ("retry", "FAILED", "retry", ""),
        (
            "The build machine is fixed, continue there.",
            "FAILED",
            "instruct",
            "The build machine is fixed, continue there.",
        ),
        ("What failed?", "FAILED", "ask", "What failed?"),
        ("Carry on", "FIXING", "ask", "Carry on"),
    ],
)
def test_a_reply_means_what_the_task_can_take(text: str, state: str, action: str, rest: str) -> None:
    reply = parse_reply(text, state)
    assert (reply.action, reply.text) == (action, rest)


def test_a_reply_can_name_the_task_it_is_about() -> None:
    reply = parse_reply("PROJ-2: try the other branch", "BLOCKED")
    assert (reply.key, reply.action, reply.text) == ("PROJ-2", "instruct", "try the other branch")


def test_agent_text_cannot_become_slack_markup() -> None:
    text = fmt.mrkdwn("## Cause\n**<!channel>** see [the log](https://ci/x?a=1&b=2)\n- one\n```\n<x>\n```")
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    assert text.startswith("*Cause*") and "<https://ci/x?a=1&amp;b=2|the log>" in text and "• one" in text


# -- config ----------------------------------------------------------------------------------------


def _bot_yaml(tmp_path: Path, projects: dict[str, Any], **extra: Any) -> Path:
    path = tmp_path / "slack.yaml"
    data = {
        "version": 1,
        "slack": {
            "channel": CHANNEL,
            "team": TEAM,
            "bot_auth": {"token_env": "TEST_SLACK_BOT"},
            "app_auth": {"token_env": "TEST_SLACK_APP"},
        },
        "state_dir": str(tmp_path / "bot"),
        "projects": projects,
        **extra,
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_bot_config_resolves_project_paths_relative_to_itself(tmp_path: Path, config_path: Path) -> None:
    other = config_path.parent / "other.yaml"
    other.write_text(config_path.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = load_bot_config(
        _bot_yaml(tmp_path, {"PROJ": config_path.name, "MULTI": [config_path.name, "other.yaml"]})
    )
    assert cfg.projects == {
        "PROJ": [config_path.resolve()],
        "MULTI": [config_path.resolve(), other.resolve()],
    }


def test_bot_config_refuses_tokens_missing_configs_and_bad_keys(tmp_path: Path, config_path: Path) -> None:
    with pytest.raises(SecretError):
        load_bot_config(_bot_yaml(tmp_path, {"PROJ": config_path.name}, note="xoxb-1234567890-abcdefghij"))
    with pytest.raises(ConfigError, match="not found"):
        load_bot_config(_bot_yaml(tmp_path, {"PROJ": "missing.yaml"}))
    with pytest.raises(ConfigError, match="not a Jira project key"):
        load_bot_config(_bot_yaml(tmp_path, {"proj": config_path.name}))


# -- a fake Slack ----------------------------------------------------------------------------------


def _form(request: httpx.Request) -> dict[str, Any]:
    """A call's arguments, which must arrive form-encoded: Slack's read methods refuse a JSON body."""
    if request.content:
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    return dict(parse_qsl(request.content.decode("utf-8"), keep_blank_values=True))


class FakeSlack:
    """The Web API as an httpx transport: records every call and answers like Slack would."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._ts = 1000

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = _form(request)
        self.calls.append((method, body))
        result: dict[str, Any] = {"ok": True}
        if method == "chat.postMessage":
            self._ts += 1
            result["ts"] = f"{self._ts}.000"
        elif method == "users.info":
            result["user"] = {"name": "robb", "profile": {"display_name": "Robb"}}
        elif method == "chat.getPermalink":
            result["permalink"] = f"https://slack.example/{body['message_ts']}"
        elif method == "auth.test":
            result |= {"user_id": "U0BOT", "team_id": TEAM}
        elif method == "conversations.info":
            result["channel"] = {"is_member": True}
        elif method == "apps.connections.open":
            result["url"] = "wss://fake"
        return httpx.Response(200, json=result)

    def web(self, redactor: Redactor | None = None) -> SlackWeb:
        return SlackWeb(
            "xoxb-test-token", redactor or Redactor(), transport=httpx.MockTransport(self.handler)
        )

    def posts(self, thread_ts: str | None = None) -> list[str]:
        return [
            b["text"]
            for m, b in self.calls
            if m == "chat.postMessage" and (thread_ts is None or b.get("thread_ts") == thread_ts)
        ]

    def updates(self) -> list[str]:
        return [b["text"] for m, b in self.calls if m == "chat.update"]

    def reactions(self, ts: str) -> list[str]:
        return [b["name"] for m, b in self.calls if m == "reactions.add" and b["timestamp"] == ts]


def _message(text: str, ts: str, thread_ts: str | None = None, **kw: Any) -> dict[str, Any]:
    event = {"type": "message", "channel": CHANNEL, "user": "U0ROBB", "team": TEAM, "text": text, "ts": ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return event | kw


class Harness:
    def __init__(self, bot: SlackBot, slack: FakeSlack, runs: RunManager, store: Store, cfg: Config) -> None:
        self.bot, self.slack, self.runs, self.store, self.cfg = bot, slack, runs, store, cfg

    async def settle(self) -> None:
        """Until every run has stopped and every thread update has been posted."""
        for _ in range(3):
            for run_id in self.runs.run_ids:
                await asyncio.wait_for(self.runs.wait(run_id), 120)
            await asyncio.wait_for(self.bot._jobs.join(), 30)


@asynccontextmanager
async def _bot(
    config_dict: dict,
    config_path: Path,
    tmp_path: Path,
    web_cfg: dict[str, Any] | None = None,
    **bot_cfg: Any,
) -> AsyncIterator[Harness]:
    cfg = _config(config_dict, **(web_cfg or {}))
    store = Store(cfg.db_path)
    slack = FakeSlack()
    web = slack.web()
    bot_config = BotConfig.model_validate(
        {
            "version": 1,
            "slack": {
                "channel": CHANNEL,
                "team": TEAM,
                "bot_auth": {"token_env": "X"},
                "app_auth": {"token_env": "Y"},
            },
            "state_dir": str(tmp_path / "bot"),
            "projects": {"PROJ": [str(config_path)]},
            **bot_cfg,
        }
    )
    threads = ThreadStore(tmp_path / "bot" / "threads.db")
    bot = SlackBot(
        bot_config, web, threads, AuditLog(tmp_path / "bot" / "audit.jsonl", "slack"), log=lambda _: None
    )
    bot.bot_user = "U0BOT"
    tracker = fakes.FakeTracker({k: fakes.issue(k) for k in ("PROJ-1", "PROJ-2")})
    runs = RunManager(
        cfg, config_path, store, tracker_factory=lambda: tracker, listener=bot.listener_for(config_path)
    )
    bot.add_project(Project(config_path, cfg, store, runs))
    for path in {p for paths in bot_config.projects.values() for p in paths} - {config_path}:
        other = Config.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        other_runs = RunManager(
            other, path, store, tracker_factory=lambda: tracker, listener=bot.listener_for(path)
        )
        bot.add_project(Project(path, other, store, other_runs))
    bot.start()
    try:
        yield Harness(bot, slack, runs, store, cfg)
    finally:
        await bot.close()
        threads.close()
        store.close()
        await web.aclose()


# -- the bot ---------------------------------------------------------------------------------------


@pytest.mark.usefixtures("fake_runners")
async def test_a_request_runs_and_the_thread_follows_it(
    config_dict: dict, config_path: Path, tmp_path: Path
) -> None:
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        await h.bot.handle(_message("Fix Jira card PROJ-1", "1.1"))
        await h.settle()
        thread = h.bot.threads.get(CHANNEL, "1.1")
        assert thread is not None and _states(h.store, thread.run_id) == {"PROJ-1": "DONE"}
        posts = h.slack.posts("1.1")
        assert posts[0].startswith("Working on <https://example.atlassian.net/browse/PROJ-1|PROJ-1>")
        assert "Dry run" in posts[0] and "example/target" in posts[0]
        assert any("passed its build, tests, and review (dry run" in p for p in posts)
        # one status message, edited as the run moved
        assert thread.status_ts and any("— done" in u for u in h.slack.updates())
        assert h.slack.reactions("1.1") == ["eyes", "white_check_mark"]
        audit = (tmp_path / "bot" / "audit.jsonl").read_text(encoding="utf-8")
        assert '"event": "slack_start"' in audit and "slack:U0ROBB (Robb)" in audit


@pytest.mark.usefixtures("fake_runners")
async def test_a_blocked_task_is_explained_and_an_instruction_sends_it_back(
    config_dict: dict, config_path: Path, tmp_path: Path
) -> None:
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        fakes.SCRIPT["worker"].append(dict(BLOCKED_OUTPUT))
        await h.bot.handle(_message("look at PROJ-1", "2.1"))
        await h.settle()
        blocked = next(p for p in h.slack.posts("2.1") if p.startswith(":octagonal_sign:"))
        assert "Could not reproduce the mismatch." in blocked and "Which API produced the files?" in blocked
        assert "Reply with an instruction" in blocked
        assert "octagonal_sign" in h.slack.reactions("2.1")

        fakes.SCRIPT["worker"].append({"answer": "The clock is read **twice**."})
        await h.bot.handle(_message("Why no fix?", "2.2", thread_ts="2.1"))
        await h.settle()
        assert any(
            p.startswith(":speech_balloon: *Worker on PROJ-1:*") and "*twice*" in p
            for p in h.slack.posts("2.1")
        )

        await h.bot.handle(_message("Fix it in SetModifiedDate anyway.", "2.3", thread_ts="2.1"))
        await h.settle()
        run_id = h.bot.threads.get(CHANNEL, "2.1").run_id  # type: ignore[union-attr]
        task = h.store.load_tasks(run_id)["PROJ-1"]
        assert task.state == "DONE"
        assert [(m["kind"], m["by"]) for m in task.conversation] == [
            ("question", "slack:U0ROBB (Robb)"),
            ("answer", "worker"),
            ("instruction", "slack:U0ROBB (Robb)"),
        ]
        assert any("Reopened PROJ-1 with your instruction" in p for p in h.slack.posts("2.1"))
        assert any("took that as a question" in p and "`instruct:`" in p for p in h.slack.posts("2.1"))
        resumed = next(c for c in fakes.CALLS["worker"] if "Fix it in SetModifiedDate anyway." in c.prompt)
        assert resumed.session == "worker-session"


@pytest.mark.usefixtures("fake_runners")
async def test_a_failed_task_takes_an_instruction_and_runs_its_stage_again(
    config_dict: dict, config_path: Path, tmp_path: Path
) -> None:
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        fakes.SCRIPT["worker"].append(dict(BLOCKED_OUTPUT))
        await h.bot.handle(_message("look at PROJ-1", "2.1"))
        await h.settle()
        run_id = h.bot.threads.get(CHANNEL, "2.1").run_id  # type: ignore[union-attr]
        task = h.store.load_tasks(run_id)["PROJ-1"]
        reopen(task)
        task.error = "build.setup failed on linux-x64 (cougar)"
        task.transition("FAILED")
        h.store.save_task(run_id, task)

        await h.bot.handle(_message("The machine is fixed, carry on there.", "2.2", thread_ts="2.1"))
        await h.settle()
        task = h.store.load_tasks(run_id)["PROJ-1"]
        assert task.state == "DONE" and task.instructions == ["The machine is fixed, carry on there."]
        assert any(
            "Reopened PROJ-1 with your instruction" in p and "again" in p for p in h.slack.posts("2.1")
        )


@pytest.mark.usefixtures("fake_runners")
async def test_messages_the_bot_must_not_act_on(config_dict: dict, config_path: Path, tmp_path: Path) -> None:
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        await h.bot.handle(_message("Fix PROJ-1", "3.1", channel="C0OTHER"))
        await h.bot.handle(_message("Fix PROJ-1", "3.2", team="T0GUEST"))
        await h.bot.handle(_message("Fix PROJ-1", "3.3", user="U0BOT"))
        await h.bot.handle(_message("Fix PROJ-1", "3.4", bot_id="B1"))
        await h.bot.handle(_message("Fix PROJ-1", "3.5", subtype="message_changed"))
        await h.bot.handle(_message("anyone looked at PROJ-1?", "3.6"))
        await h.bot.handle(_message("status", "3.7", thread_ts="9.9"))  # a thread that is not a run's
        await h.settle()
        assert h.slack.calls == [] and h.store.list_runs() == []


@pytest.mark.usefixtures("fake_runners")
async def test_unknown_projects_duplicates_and_redelivery(
    config_dict: dict, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging = _Hanging(monkeypatch)
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        await h.bot.handle(_message("Fix NOPE-1", "4.1"))
        assert "I don't know which repository works on NOPE issues" in h.slack.posts("4.1")[0]

        first = _message("Fix PROJ-2", "4.2")
        await h.bot.handle(first)
        await h.bot.handle(first)  # Slack delivered it twice
        await asyncio.wait_for(hanging.started.wait(), 30)
        await h.bot.handle(_message("Fix PROJ-2", "4.3"))
        hanging.release()
        await h.runs.cancel(h.runs.run_ids[0], client="test")
        await h.settle()
        assert len(h.store.list_runs()) == 1
        refused = h.slack.posts("4.3")[0]
        assert "already in progress" in refused and "<https://slack.example/4.2|its thread>" in refused
        assert h.slack.reactions("4.3") == ["eyes", "x"]


@pytest.mark.usefixtures("fake_runners")
async def test_an_ambiguous_project_asks_which_repository(
    config_dict: dict, config_path: Path, tmp_path: Path
) -> None:
    second = config_path.parent / "second.yaml"
    second.write_text(
        yaml.safe_dump({**config_dict, "repo": {**config_dict["repo"], "github": "example/other"}})
    )
    async with _bot(
        config_dict, config_path, tmp_path, dry_run=True, projects={"PROJ": [str(config_path), str(second)]}
    ) as h:
        await h.bot.handle(_message("Fix PROJ-1", "5.1"))
        assert "could belong to `target`, `other`" in h.slack.posts("5.1")[0]
        await h.bot.handle(_message("the third one", "5.2", thread_ts="5.1"))
        assert h.slack.posts("5.1")[-1] == "Reply with one of `target`, `other`."
        await h.bot.handle(_message("target", "5.3", thread_ts="5.1"))
        await h.settle()
        thread = h.bot.threads.get(CHANNEL, "5.1")
        assert thread is not None and Path(thread.config_path) == config_path
        assert h.bot.threads.pending(CHANNEL, "5.1") is None


@pytest.mark.usefixtures("fake_runners")
async def test_a_busy_worker_is_not_interrupted_and_cancel_stops_it(
    config_dict: dict, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging = _Hanging(monkeypatch)
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        await h.bot.handle(_message("Fix PROJ-1", "6.1"))
        run_id = h.bot.threads.get(CHANNEL, "6.1").run_id  # type: ignore[union-attr]
        await asyncio.wait_for(hanging.started.wait(), 30)
        await h.bot.handle(_message("Use the other API", "6.2", thread_ts="6.1"))
        assert "the worker can be reached only once it stops" in h.slack.posts("6.1")[-1]
        await h.bot.handle(_message("cancel", "6.3", thread_ts="6.1"))
        await h.settle()
        assert h.store.get_run(run_id).status == "cancelled"  # type: ignore[union-attr]
        assert any(p.startswith(":no_entry_sign: Cancelled") for p in h.slack.posts("6.1"))


async def test_outgoing_text_is_redacted_and_rate_limits_waited_out() -> None:
    seen: list[str] = []
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        seen.append(_form(request)["text"])
        return httpx.Response(200, json={"ok": True, "ts": "1.0"})

    redactor = Redactor()
    redactor.add("hunter2-secret")
    web = SlackWeb("xoxb-t", redactor, transport=httpx.MockTransport(handler))
    await web.post(CHANNEL, "token is hunter2-secret")
    await web.aclose()
    assert seen == ["token is <redacted>"] and attempts["n"] == 2


# -- Socket Mode and the daemon --------------------------------------------------------------------


class FakeSocket:
    """A Socket Mode connection fed from a queue; records the acknowledgements."""

    def __init__(self, inbox: asyncio.Queue[str]) -> None:
        self.inbox = inbox
        self.sent: list[dict[str, Any]] = []

    def __aiter__(self) -> AsyncIterator[str]:
        return self._read()

    async def _read(self) -> AsyncIterator[str]:
        while True:
            yield await self.inbox.get()

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))


def _envelope(event: dict[str, Any], envelope_id: str) -> str:
    return json.dumps({"type": "events_api", "envelope_id": envelope_id, "payload": {"event": event}})


async def test_socket_mode_acknowledges_each_envelope_and_reconnects() -> None:
    slack = FakeSlack()
    web = slack.web()
    inbox: asyncio.Queue[str] = asyncio.Queue()
    sockets: list[FakeSocket] = []
    handled: list[dict[str, Any]] = []

    @asynccontextmanager
    async def connect(url: str) -> AsyncIterator[FakeSocket]:
        sockets.append(FakeSocket(inbox))
        yield sockets[-1]

    async def handle(event: dict[str, Any]) -> None:
        handled.append(event)

    mode = SocketMode(web, "xapp-t", handle, connect=connect, log=lambda _: None)
    for message in (
        json.dumps({"type": "hello"}),
        _envelope({"type": "message", "text": "one"}, "e1"),
        json.dumps({"type": "disconnect", "reason": "refresh_requested"}),
        _envelope({"type": "message", "text": "two"}, "e2"),
    ):
        inbox.put_nowait(message)
    task = asyncio.create_task(mode.run())
    for _ in range(100):
        if len(handled) == 2:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await web.aclose()
    assert [e["text"] for e in handled] == ["one", "two"]
    assert (
        len(sockets) == 2
        and sockets[0].sent == [{"envelope_id": "e1"}]
        and sockets[1].sent == [{"envelope_id": "e2"}]
    )
    assert [m for m, _ in slack.calls].count("apps.connections.open") == 2


@pytest.mark.usefixtures("fake_runners")
async def test_the_daemon_serves_requests_and_holds_the_projects_lock(
    config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator.web import daemon

    monkeypatch.setenv("TEST_SLACK_BOT", "xoxb-test-bot-token-0123456789")
    monkeypatch.setenv("TEST_SLACK_APP", "xapp-test-app-token-0123456789")
    bot_cfg = load_bot_config(_bot_yaml(tmp_path, {"PROJ": config_path.name}, dry_run=True))
    slack = FakeSlack()
    web = slack.web()
    inbox: asyncio.Queue[str] = asyncio.Queue()
    tracker = fakes.FakeTracker({"PROJ-1": fakes.issue("PROJ-1")})

    @asynccontextmanager
    async def connect(url: str) -> AsyncIterator[FakeSocket]:
        yield FakeSocket(inbox)

    said: list[str] = []
    served = asyncio.create_task(
        serve_bot(
            bot_cfg,
            tmp_path / "slack.yaml",
            Path.cwd(),
            online=True,
            checks=False,
            say=said.append,
            web=web,
            connect=connect,
            tracker_factory=lambda: tracker,
            handle_signals=False,
        )
    )
    inbox.put_nowait(json.dumps({"type": "hello"}))
    inbox.put_nowait(_envelope(_message("Fix PROJ-1", "7.1"), "e1"))
    project_cfg = Config.model_validate(yaml.safe_load(config_path.read_text(encoding="utf-8")))
    for _ in range(1200):
        if any("passed its build" in p for p in slack.posts("7.1")):
            break
        await asyncio.sleep(0.05)
    assert any("passed its build" in p for p in slack.posts("7.1")), said
    # `serve` for the project cannot start alongside the bot
    assert daemon.read_record(project_cfg) is not None
    assert daemon.read_record(daemon.DaemonFiles(bot_cfg.state_dir, "slack")).ready  # type: ignore[union-attr]
    daemon.DaemonFiles(bot_cfg.state_dir, "slack").stop.touch()
    assert await asyncio.wait_for(served, 30) == 0
    await web.aclose()
    assert daemon.read_record(project_cfg) is None
    assert any("listening in Slack channel" in line for line in said)


@pytest.mark.usefixtures("fake_runners")
async def test_a_restart_resumes_the_run_in_its_thread(
    config_dict: dict, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging = _Hanging(monkeypatch)
    async with _bot(config_dict, config_path, tmp_path, dry_run=True) as h:
        await h.bot.handle(_message("Fix PROJ-1", "8.1"))
        await asyncio.wait_for(hanging.started.wait(), 30)
        run_id = h.runs.run_ids[0]
    # the bot shut down mid-run: the thread says so, and the run is left interrupted
    assert any(p.startswith(":double_vertical_bar: Interrupted") for p in h.slack.posts("8.1"))
    hanging.release()
    async with _bot(config_dict, config_path, tmp_path, web_cfg={"resume_on_start": True}, dry_run=True) as h:
        await h.bot.resume_interrupted()
        await h.settle()
        assert _states(h.store, run_id) == {"PROJ-1": "DONE"}
        posts = h.slack.posts("8.1")
        assert ":arrow_forward: Resumed after a restart." in posts
        assert any("passed its build, tests, and review" in p for p in posts)


async def test_the_check_refuses_an_app_token_that_cannot_open_a_connection(
    config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_SLACK_BOT", "xoxb-test-bot-token-0123456789")
    monkeypatch.setenv("TEST_SLACK_APP", "xapp-test-app-token-0123456789")
    bot_cfg = load_bot_config(_bot_yaml(tmp_path, {"PROJ": config_path.name}, dry_run=True))
    slack = FakeSlack()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("apps.connections.open"):
            return httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
        return slack.handler(request)

    web = SlackWeb("xoxb-t", Redactor(), transport=httpx.MockTransport(handler))
    said: list[str] = []
    code = await serve_bot(
        bot_cfg,
        tmp_path / "slack.yaml",
        Path.cwd(),
        check_only=True,
        checks=False,
        say=said.append,
        web=web,
        handle_signals=False,
    )
    await web.aclose()
    assert code == 1
    assert any("app token cannot open a Socket Mode connection (invalid_auth)" in line for line in said)
