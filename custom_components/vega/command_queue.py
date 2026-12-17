"""A direct command that waits for the tracker across reconnects.

Behind a mobile operator's whitelist the DPI lets through only the start of a
TCP session (the authorization and about one more frame), then stalls it, and
the tracker reconnects about every 30 s. A command sent into such a session
times out. Here a command is a plan of steps that outlives the session: each
step rides in the first packet of a new session, right behind the AUTH frame,
until the tracker answers it or the plan expires.
"""
from __future__ import annotations

import time

from . import protocol

QUEUE_TTL_SEC = 20 * 60
# Step request numbers live above the per-session counters (they start at 1000),
# so a number kept from an earlier session never meets a poll query.
REQ_BASE = 0x40000000
SEQ_WRAP = 0x3FFFFFF0
REMOTE = protocol.REMOTE_LEVEL_SETTING


def direct_steps(slot: int) -> list[list]:
    """1341 = 0, 1341 = 1, the script of the slot: the direct start of a climate script."""
    return [["set", REMOTE, 0, 0], ["set", REMOTE, 0, 1], ["script", slot]]


def setting_steps(setting_id: int, sub_id: int, val: int) -> list[list]:
    # The car reacts to a 0->1 edge of 1341, not a level: clear it first.
    pre = [["set", REMOTE, 0, 0]] if setting_id == REMOTE and val == 1 else []
    return pre + [["set", setting_id, sub_id, val]]


class QueuedCommand:
    """Steps, the one in progress, its request number and the deadline. Saved as JSON."""

    def __init__(self, action: str, title: str, steps: list[list], *,
                 now: float | None = None, seq: int | None = None) -> None:
        now = time.time() if now is None else now
        self.action = action
        self.title = title
        self.steps = [list(step) for step in steps]
        self.idx = 0
        # Numbers keep growing from one command to the next (8 per second of the clock),
        # so a new command never repeats a number the tracker has already executed.
        self.seq = (int(now) * 8) % SEQ_WRAP if seq is None else seq
        self.req: int | None = None
        self.request_id()  # saved with the plan before the step is ever sent
        self.deadline = now + QUEUE_TTL_SEC
        self.not_before = 0.0
        self.raised = False  # 1341 is up and the script of the plan has not run yet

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

    def request_id(self) -> int:
        """The same number on every attempt of a step.

        The step may have run while its answer was lost with the stalled
        session; with the same number the tracker does not run it twice.
        """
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

    def accepted(self, answer: dict) -> bool:
        if self.steps[self.idx][0] == "script":
            return answer.get("subcmd") == 0x01 and answer.get("result_code") == 0
        return answer.get("result_code") == 0

    def advance(self, now: float | None = None) -> None:
        """The tracker accepted the step: move on after the pause the car needs."""
        now = time.time() if now is None else now
        kind, *args = self.steps[self.idx]
        self.idx += 1
        self.req = None
        if not self.done:
            self.request_id()
        pause = 0.0
        if kind == "set" and args[0] == REMOTE:
            pause = 1.0 if args[2] == 0 else protocol.DIRECT_SCRIPT_PAUSE
            self.raised = args[2] == 1 and not self.done
        else:
            self.raised = False
        self.not_before = now + pause

    def give_up(self, now: float | None = None) -> "QueuedCommand | None":
        """What is left to send when the plan fails: lower 1341 if it was raised for a script."""
        if not self.raised:
            return None
        return QueuedCommand(self.action, f"{self.title}: откат 1341", [["set", REMOTE, 0, 0]],
                             now=now, seq=self.seq)
