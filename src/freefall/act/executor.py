"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}


def type_refusal(n: int, limit: int) -> str | None:
    """Why a type line of `n` characters is refused where one line types at
    most `limit`, else None."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None


class Executor:
    def __init__(self, backend, clock: SessionClock, killswitch: KillSwitch | None = None, live: bool = False):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            el = cmd.args.get("element")
            if isinstance(el, dict) and all(k in el for k in ("x", "y", "w", "h")) and frame is not None:
                cx = int(el["x"]) + max(1, int(el["w"])) // 2
                cy = int(el["y"]) + max(1, int(el["h"])) // 2
                if cmd.verb in ("el_press", "el_focus"):
                    cmd = Command("click", {"x": cx, "y": cy, "button": "left"}, cmd.raw)
                elif cmd.verb == "el_type":
                    click_cmd = Command("click", {"x": cx, "y": cy, "button": "left"}, f"click {cx} {cy}")
                    text_val = str(cmd.args.get("text", ""))
                    type_cmd = Command("type", {"text": text_val}, cmd.raw)
                    mapping = Mapping.for_frame(frame)
                    paste_fn = getattr(self.backend, "paste_text", None)
                    body_val = text_val.rstrip("\r\n")
                    trail_enters = len(text_val) - len(body_val)
                    use_paste = (
                        self.live
                        and not self.held.keys
                        and callable(paste_fn)
                        and bool(body_val)
                        and (len(body_val) >= 24 or "\n" in body_val)
                    )
                    try:
                        evs = plan_events(click_cmd, mapping, deepcopy(self.held))
                        evs.append(OSEvent("sleep", ms=45))
                        if not use_paste:
                            evs.extend(plan_events(type_cmd, mapping, deepcopy(self.held)))
                        res.events = evs
                    except Exception as exc:
                        res.error = str(exc)
                        return res
                    try:
                        await self._post_events(res)
                        if use_paste and res.error is None and not self.killswitch.stopped:
                            if paste_fn(body_val):
                                if trail_enters > 0:
                                    enter_cmd = Command("press", {"keys": ["return"]}, "press return")
                                    for _ in range(min(trail_enters, 2)):
                                        res.events = plan_events(enter_cmd, mapping, deepcopy(self.held))
                                        await self._post_events(res)
                            else:
                                res.events = plan_events(type_cmd, mapping, deepcopy(self.held))
                                await self._post_events(res)
                    except BaseException:
                        self.release_all()
                        raise
                    if res.error:
                        self.release_all()
                    res.posted_t = self.clock.now()
                    res.injected = self.live and res.error is None
                    return res
            else:
                # Only a client that sent the element table can act on its ids.
                res.error = "element commands need a client with an element table"
                return res
        if cmd.verb == "open" and self.live:
            # Opening apps and folders is done by the Freefall app client.
            res.error = "open needs the Freefall app client"
            return res
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the Freefall app client"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "type" and limit is not None:
            # A backend that types one character at a time (Windows, public
            # #1260) takes at most `limit` per line, as the Windows client.
            # The brain refuses such a line first (Brain.refuses) and goes on;
            # this is the backstop for any other caller.
            res.error = type_refusal(len(cmd.args.get("text", "")), limit)
            if res.error:
                return res
        if cmd.verb == "type" and self.live and not self.held.keys:
            text_val = str(cmd.args.get("text", ""))
            body_val = text_val.rstrip("\r\n")
            trail_enters = len(text_val) - len(body_val)
            paste_fn = getattr(self.backend, "paste_text", None)
            if callable(paste_fn) and body_val and (len(body_val) >= 24 or "\n" in body_val):
                if not self.killswitch.stopped and paste_fn(body_val):
                    res.events = [OSEvent("unicode", text=body_val)]
                    if trail_enters > 0:
                        enter_cmd = Command("press", {"keys": ["return"]}, "press return")
                        mapping = Mapping.for_frame(frame) if frame is not None else None
                        for _ in range(min(trail_enters, 2)):
                            res.events = plan_events(enter_cmd, mapping, deepcopy(self.held))
                            await self._post_events(res)
                    res.posted_t = self.clock.now()
                    res.injected = res.error is None
                    return res
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                ms = min(ev.ms, 400) if (self.live and res.command.verb == "wait") else ev.ms
                await asyncio.sleep(ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs
