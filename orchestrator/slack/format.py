"""Slack `mrkdwn` for the bot's thread messages. Agent and Jira text is escaped, never trusted as markup."""

from __future__ import annotations

import re
from datetime import datetime

from orchestrator.pipeline.task import TaskState
from orchestrator.web.status import TaskDetail

STAGES: dict[str, str] = {
    "QUEUED": "waiting for a free slot",
    "CONTEXT": "reading the issue",
    "WORKTREE": "preparing a worktree",
    "SPECIFYING": "writing a specification",
    "AWAITING_APPROVAL": "waiting for the specification to be approved",
    "RED_REVIEW": "waiting for the failing tests to be approved",
    "TEST_WRITING": "writing the failing tests",
    "RED_CHECK": "checking that the new tests fail",
    "IMPLEMENTING": "implementing",
    "WORKING": "working on the change",
    "BUILDING": "building",
    "TESTING": "testing",
    "COMMITTING": "committing",
    "REVIEWING": "reviewing the change",
    "FIXING": "addressing build, test, or review findings",
    "PUSHING": "pushing the branch",
    "OPENING_PR": "opening the pull request",
    "REPORTING": "reporting back to Jira",
    "DONE": "done",
    "BLOCKED": "blocked",
    "FAILED": "failed",
}

ICONS: dict[str, str] = {
    "DONE": ":white_check_mark:",
    "BLOCKED": ":octagonal_sign:",
    "FAILED": ":x:",
    "AWAITING_APPROVAL": ":hourglass_flowing_sand:",
    "RED_REVIEW": ":hourglass_flowing_sand:",
    "QUEUED": ":clock3:",
}

REACTIONS: dict[str, str] = {
    "DONE": "white_check_mark",
    "BLOCKED": "octagonal_sign",
    "FAILED": "x",
    "AWAITING_APPROVAL": "hourglass_flowing_sand",
    "RED_REVIEW": "hourglass_flowing_sand",
}
"""The reaction left on the request when its task stops."""


def escape(text: str) -> str:
    """Text shown as written: Slack would otherwise read `<`, `>`, and `&` as markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url: str, label: str) -> str:
    return f"<{url}|{escape(label)}>"


_FENCE = re.compile(r"(```.*?```)", re.S)
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$", re.M)
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BULLET = re.compile(r"^(\s*)[-*]\s+", re.M)


def mrkdwn(markdown: str) -> str:
    """GitHub-style Markdown, as agents write it, turned into Slack's dialect; code blocks are left alone."""
    parts = _FENCE.split(escape(markdown))
    out = []
    for part in parts:
        if part.startswith("```"):
            out.append(part)
            continue
        part = _HEADING.sub(r"*\1*", part)
        part = _BOLD.sub(lambda m: f"*{m.group(1) or m.group(2)}*", part)
        part = _MD_LINK.sub(r"<\2|\1>", part)
        part = _BULLET.sub(r"\1• ", part)
        out.append(part)
    return "".join(out)


def since(iso: str) -> str:
    """A Slack date token: each reader sees the time in their own zone."""
    when = datetime.fromisoformat(iso)
    return f"<!date^{int(when.timestamp())}^{{time}}|{when:%H:%M} UTC>"


def task_line(task: TaskState, issue_url: str) -> str:
    icon = ICONS.get(task.state, ":gear:")
    what = STAGES.get(task.state, task.state)
    line = f"{icon} {link(issue_url, task.key)} — {what}"
    if not task.terminal and not task.paused and task.state != "QUEUED":
        line += f" since {since(task.updated)}"
    if task.round:
        line += f" · fix round {task.round}"
    if task.cost_usd:
        line += f" · ${task.cost_usd:.2f}"
    if task.pr_url:
        line += f" · {link(task.pr_url, 'pull request')}"
    return line


def status_text(tasks: list[TaskState], base_url: str, *, run_status: str, dry_run: bool) -> str:
    """The thread's status message, edited in place as the run moves."""
    lines = [task_line(t, f"{base_url}/browse/{t.key}") for t in tasks]
    footer = f"_run {run_status}_" + (" · _dry run_" if dry_run else "")
    return "\n".join([*lines, footer])


def started_text(key: str, summary: str, issue_url: str, repo: str, run_id: str, dry_run: bool) -> str:
    dry = (
        "\n:test_tube: *Dry run:* nothing is pushed, no pull request is opened, and Jira is left alone."
        if dry_run
        else ""
    )
    return (
        f"Working on {link(issue_url, key)}: {escape(summary)}\n"
        f"Repository `{repo}` · run `{run_id}`{dry}\n"
        "I'll post progress here. Reply in this thread to talk to the worker; `help` lists what you can say."
    )


def fix_round_text(task: TaskState) -> str:
    reason = (task.fix_reason or "").strip().splitlines()
    first = reason[0].lstrip("#* ").strip() if reason else "the gates asked for changes"
    return f":repeat: {task.key}: fix round {task.round} — {escape(first[:300])}"


def _questions(detail: TaskDetail) -> str:
    if not detail.questions:
        return ""
    return "\n*Questions for the reporter:*\n" + "\n".join(f"• {escape(q)}" for q in detail.questions)


def outcome_text(detail: TaskDetail) -> str:
    """What a task that stopped did, and what the thread can say to it next."""
    key = detail.key
    if detail.state == "DONE":
        if detail.pr_url:
            return (
                f":white_check_mark: {key} passed its build, tests, and review. Pull request: {detail.pr_url}"
            )
        if detail.dry_run:
            return f":white_check_mark: {key} passed its build, tests, and review (dry run: no pull request)."
        return f":white_check_mark: {key} completed without a pull request."
    if detail.state == "BLOCKED":
        explanation = detail.blocked_details or detail.worker_summary or detail.findings_markdown or ""
        text = (
            f":octagonal_sign: {key} is blocked in {detail.stopped_at} "
            f"({escape(detail.reason or 'no reason recorded')}); no pull request was opened."
        )
        if explanation:
            text += "\n" + mrkdwn(explanation.strip())
        text += _questions(detail)
        if detail.workflow == "bugfix":
            text += "\nReply with an instruction and the worker carries on, or ask it a question."
        return text
    if detail.state == "FAILED":
        return (
            f":x: {key} hit an orchestrator error in {detail.stopped_at}: "
            f"{escape((detail.reason or '').splitlines()[0] if detail.reason else 'unknown')}. "
            "That is an infrastructure problem, not the issue; reply `retry` once it is fixed"
            + (
                ", or reply with an instruction to run that step again with it."
                if detail.workflow == "bugfix"
                else "."
            )
        )
    if detail.review:
        doc = mrkdwn((detail.review.markdown or "(the document is missing)").strip())
        return (
            f":hourglass_flowing_sand: {key}: the {detail.review.what} waits for approval.\n{doc}\n"
            "Reply `approve` (or `approve: <decisions>`), or reply with what to change to send it back."
        )
    return f"{key}: {STAGES.get(detail.state, detail.state)}."


def asked_text(task: TaskState) -> str:
    """How a reply taken as a question was read, and what to reply to have the task act instead."""
    text = (
        f":thinking_face: I took that as a question for the worker on {task.key}. It answers read-only, and "
        f"{task.key} stays {STAGES.get(task.state, task.state)}."
    )
    if task.state in ("BLOCKED", "FAILED"):
        if task.workflow == "bugfix":
            return text + " To have it acted on, start the reply with `instruct:`; or reply `retry`."
        return text + " Reply `retry` to run it again."
    if task.paused:
        return text + " Reply `approve`, or start the reply with `revise:` to send it back."
    if task.state == "DONE":
        return text
    return text + " Reply `resume` to carry on with the task."


def instructed_text(key: str, was: str, now: str) -> str:
    """How a reply taken as an instruction was read, and what the task does with it."""
    text = f":arrow_forward: Reopened {key} with your instruction; "
    if was == "FAILED":
        return (
            text
            + f"it is {STAGES.get(now, now)} again, and the worker sees the instruction at its next turn."
        )
    return text + "the worker carries on."


def answer_text(key: str, entry: dict[str, str]) -> str:
    if entry.get("kind") == "answer":
        return f":speech_balloon: *Worker on {key}:*\n{mrkdwn(entry.get('text', ''))}"
    return f":warning: {key}: {escape(entry.get('text', ''))}"


def ended_text(status: str) -> str | None:
    """A note for a run that stopped without its tasks ending; None when the task messages said it all."""
    if status == "cancelled":
        return ":no_entry_sign: Cancelled. Reply `resume` to carry on from where it stopped."
    if status == "interrupted":
        return ":double_vertical_bar: Interrupted (the bot stopped or the run hit an error). Reply `resume` to carry on."
    return None
