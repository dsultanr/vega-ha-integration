"""A climate start that waits for the tracker across reconnects (the "Command queue" option).

Behind a mobile operator's whitelist the DPI lets through only the start of a
TCP session (the authorization and about one more frame), then stalls it, and
the tracker reconnects about every 30 s. A command sent into such a session
times out. Here the direct start (1341 = 0, 1341 = 1, the script) is a plan
that outlives the session: each step rides in the first packet of a new
session, right behind the AUTH frame, until the tracker answers it or the plan
expires.

The tracker does not remember request numbers (rc41.56 only copies the number
into the answer), so a step that may have run is never sent blind again:
- a write of 1341 sets a level, and writing the same level again changes
  nothing, so it is repeated until answered;
- a script that may have started is never sent again. A step counts as sent
  once it is written to the socket: the tracker reads AUTH and the command in
  order, so a script behind AUTH may run even when the AUTH answer is lost.
  With no answer the plan fails, and 1341 is lowered.
"""
from __future__ import annotations

import time

from . import protocol

QUEUE_TTL_SEC = 5 * 60
# A rollback (1341 = 0) waits longer than a command, but not for long: the later it goes out,
# the likelier 1341 was raised since by someone else (the vehicle app, another server).
ROLLBACK_TTL_SEC = 30 * 60
# Step request numbers live above the per-session counters (they start at 1000),
# so a number kept from an earlier session never meets a poll query.
REQ_BASE = 0x40000000
SEQ_WRAP = 0x3FFFFFF0
REMOTE = protocol.REMOTE_LEVEL_SETTING


def direct_steps(slot: int) -> list[list]:
    """1341 = 0, 1341 = 1, the script of the slot: the direct start of a climate script."""
    return [["set", REMOTE, 0, 0], ["set", REMOTE, 0, 1], ["script", slot]]


def remote_steps(val: int) -> list[list]:
    # The car reacts to a 0->1 edge of 1341, not a level: clear it first.
    return [["set", REMOTE, 0, 0]] + ([["set", REMOTE, 0, 1]] if val == 1 else [])


class QueuedCommand:
    """Steps, the one in progress, its request number and the deadline. Saved as JSON."""

    def __init__(self, action: str, title: str, steps: list[list], *,
                 now: float | None = None, after: int | None = None, rollback: bool = False) -> None:
        now = time.time() if now is None else now
        self.action = action
        self.title = title
        self.steps = [list(step) for step in steps]
        self.idx = 0
        # Numbers grow from one command to the next: the millisecond clock, and never below
        # the number of the plan this one replaces.
        self.seq = int(now * 1000) % SEQ_WRAP
        if after is not None:
            self.seq = max(self.seq, after % SEQ_WRAP)
        self.req: int | None = None
        self.request_id()
        self.rollback = rollback
        self.deadline = now + (ROLLBACK_TTL_SEC if rollback else QUEUE_TTL_SEC)
        self.not_before = 0.0
        self.raised = False  # 1341 = 1 may have been written and the script has not run
        self.sent = False    # the current step was written to a socket: it may have run

    def to_dict(self) -> dict:
        return dict(vars(self))

    @classmethod
    def from_dict(cls, data: dict) -> "QueuedCommand":
        plan = cls(data["action"], data["title"], data["steps"])
        for key, value in data.items():
            setattr(plan, key, value)
        return plan

    @property
    def done(self) -> bool:
        return self.idx >= len(self.steps)

    @property
    def is_script(self) -> bool:
        return not self.done and self.steps[self.idx][0] == "script"

    @property
    def unknown(self) -> bool:
        """A script that may have started and gave no answer: it must not be sent again."""
        return self.is_script and self.sent

    def request_id(self) -> int:
        if self.req is None:
            self.seq = (self.seq + 1) % SEQ_WRAP
            self.req = REQ_BASE + self.seq
        return self.req

    def frame(self) -> bytes:
        kind, *args = self.steps[self.idx]
        if kind == "script":
            return protocol.build_run_can_script_frame(self.request_id(), args[0])
        setting_id, sub_id, val = args
        return protocol.build_set_setting_frame(self.request_id(), setting_id, sub_id, bytes([val]))

    def mark_sent(self) -> None:
        """The step was written to the socket: it may have run, even if the AUTH answer is lost."""
        self.sent = True
        if self.steps[self.idx] == ["set", REMOTE, 0, 1]:
            self.raised = True

    @staticmethod
    def accepted(answer: dict) -> bool:
        # Success is 01 00 for a write and for a script; a refused write answers 04 00.
        return answer.get("subcmd") == 0x01 and answer.get("result_code") == 0

    def advance(self, now: float | None = None) -> None:
        """The tracker accepted the step: move on after the pause the car needs."""
        now = time.time() if now is None else now
        kind, *args = self.steps[self.idx]
        self.idx += 1
        self.req = None
        self.sent = False
        if not self.done:
            self.request_id()
        pause = 0.0
        if kind == "set" and args[0] == REMOTE:
            pause = 1.0 if args[2] == 0 else protocol.DIRECT_SCRIPT_PAUSE
        if kind == "set" and args[0] == REMOTE:
            self.raised = args[2] == 1
        elif kind == "script":
            self.raised = False
        self.not_before = now + pause

    def give_up(self, now: float | None = None) -> "QueuedCommand | None":
        """What is left to send when the plan fails: lower 1341 if it may be up."""
        if not self.raised:
            return None
        return QueuedCommand(self.action, f"{self.title}: откат 1341", [["set", REMOTE, 0, 0]],
                             now=now, after=self.seq, rollback=True)
