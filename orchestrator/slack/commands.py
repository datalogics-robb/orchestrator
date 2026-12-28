"""What a channel message or a thread reply asks for. Pure functions over the message text.

A message in the channel starts work only when it begins with a request, such as "Fix Jira card
APDFL-1234" or "Look at NOR-1234": a key mentioned in passing ("did anyone fix APDFL-1234?") starts
nothing, since every run spends money.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_LINK = re.compile(r"<([^<>|]+)(?:\|([^<>]*))?>")
_MENTION = re.compile(r"^\s*<@[UW][A-Z0-9]+>[\s,:]*")
_VERB = r"(?:fix|look\s+(?:at|into)|investigate|work\s+on|start(?:\s+on)?|take|handle|do)"
_FILLER = r"(?:(?:jira|the|this|card|issue|ticket|bug|story|task|case)\s+)*"
_KEY = r"(?:https?://\S+/browse/)?(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)\b"
_START = re.compile(rf"^(?:(?:please|pls|can\s+you|could\s+you)\s+)?{_VERB}\s+{_FILLER}{_KEY}", re.I)
_REPO = re.compile(
    r"\b(?:in|on|for)\s+(?:the\s+)?(?P<repo>[A-Za-z0-9][\w.\-/]*?)(?:\s+repo(?:sitory)?)?(?:[\s,.;!?]|$)"
)
_DRY_RUN = re.compile(r"\bdry[\s-]?run\b", re.I)
_LEADING_KEY = re.compile(r"^(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)\s*[:,\-]?\s*", re.I)


def plain(text: str) -> str:
    """Slack's markup unwrapped: `<url|label>` becomes the label, `<url>` the URL, entities decoded."""

    def unwrap(m: re.Match[str]) -> str:
        target, label = m.group(1), m.group(2)
        if target.startswith(("@", "#", "!")):
            return m.group(0)
        return label if label else target

    text = _LINK.sub(unwrap, text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass(frozen=True)
class StartRequest:
    key: str
    repo_hint: str | None = None
    """A word naming the repository, from "... in docling"; picks among a project's configs."""
    dry_run: bool = False


def parse_start(text: str) -> StartRequest | None:
    """The issue a channel message asks the bot to work on, or None for anything else."""
    body = _MENTION.sub("", plain(text)).strip()
    m = _START.match(body)
    if not m:
        return None
    rest = body[m.end() :]
    hint = _REPO.search(rest)
    return StartRequest(
        key=m.group("key").upper(),
        repo_hint=hint.group("repo").lower() if hint else None,
        dry_run=bool(_DRY_RUN.search(rest)),
    )


Action = Literal["help", "status", "cancel", "resume", "retry", "approve", "revise", "instruct", "ask"]

_COMMANDS: dict[str, Action] = {
    "help": "help",
    "?": "help",
    "status": "status",
    "cancel": "cancel",
    "stop": "cancel",
    "resume": "resume",
    "continue": "resume",
    "retry": "retry",
    "approve": "approve",
    "approved": "approve",
    "lgtm": "approve",
}
_PREFIXED = re.compile(
    r"^(?P<word>approve|revise|send\s+back|instruct|ask|question)\b\s*[:,\-]?\s*(?P<rest>.*)$", re.I | re.S
)
_PREFIX_ACTIONS: dict[str, Action] = {
    "approve": "approve",
    "revise": "revise",
    "send back": "revise",
    "instruct": "instruct",
    "ask": "ask",
    "question": "ask",
}


@dataclass(frozen=True)
class Reply:
    action: Action
    text: str = ""
    """The question, instruction, or decisions; empty for a bare command."""
    key: str | None = None
    """The task the reply names, when it starts with a key (for a thread whose run has several)."""


def parse_reply(text: str, state: str) -> Reply:
    """What a thread reply asks for, given the state of the task it is about.

    A bare word is a command (`status`, `cancel`, `approve`, ...); `ask:`, `instruct:`, `approve:` and
    `revise:` say explicitly what the rest is. Otherwise a question mark makes it a question, and the
    rest depends on the task: an instruction for a blocked or failed task, a revision for one waiting
    for approval, and a question for any other.
    """
    body = _MENTION.sub("", plain(text)).strip()
    key = None
    m = _LEADING_KEY.match(body)
    if m:
        key, body = m.group("key").upper(), body[m.end() :].strip()
    word = body.lower().rstrip(".!")
    if word in _COMMANDS:
        return Reply(_COMMANDS[word], key=key)
    m = _PREFIXED.match(body)
    if m:
        action = _PREFIX_ACTIONS[re.sub(r"\s+", " ", m.group("word").lower())]
        return Reply(action, m.group("rest").strip(), key)
    if body.endswith("?"):
        return Reply("ask", body, key)
    if state in ("BLOCKED", "FAILED"):
        return Reply("instruct", body, key)
    if state in ("AWAITING_APPROVAL", "RED_REVIEW"):
        return Reply("revise", body, key)
    return Reply("ask", body, key)


HELP = """Reply in this thread to talk to the work:
• a question (ending in `?`, or starting `ask:`) goes to the worker, which answers read-only
• for a *blocked* or *failed* task, anything else is an instruction: the task is reopened with it. A blocked task goes back to the worker; a failed one runs the step that failed again
• for a task *waiting for approval*: `approve` (or `approve: <decisions>`), or anything else to send it back
• `status` · `cancel` · `resume` (after a restart or cancel) · `retry` (retry failed and blocked tasks)
The worker can only be reached when it has stopped; while it is working, cancel it first.
I say how I took each reply; start it with `ask:` or `instruct:` when I get it wrong."""
