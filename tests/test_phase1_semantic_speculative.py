"""Tests for Phase 1 of the Semantic-First Zero-Vision Stack:
- Parsing `see`, `wait_for "Label" [MS]`, and `click_text "Label"`
- SafetyGate checking and risky-target floor for `click_text`
- Vision-Last mode: image sent on Turn 1, omitted on Turn 2 when >= 8 elements,
  forced back on by `see`, `< 8` elements, or failure/denial
"""

from __future__ import annotations

import asyncio

import brain_host

from freefall.commands import Command, Rejected, parse_line
from freefall.decide.base import Answer
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from test_brain import _live


def _elements(count: int, *, role: str = "button") -> list[dict]:
    return [
        {
            "n": i + 1,
            "role": role,
            "title": f"Control {i + 1}",
            "x": 10 + (i % 10) * 20,
            "y": 20 + (i // 10) * 30,
            "w": 60,
            "h": 24,
            "enabled": True,
        }
        for i in range(count)
    ]


class _LowRiskDecider:
    name = "fake-low"

    async def decide(self, questions, *, text="", images=()):
        return [Answer(name=q.name, kind=q.kind, score=0.05) for q in questions]


def test_parse_see_wait_for_and_click_text():
    see = parse_line("see")
    assert isinstance(see, Command) and see.verb == "see" and see.args == {}
    assert isinstance(parse_line("see extra"), Rejected)

    ct = parse_line('click_text "Skip Ad"')
    assert isinstance(ct, Command) and ct.verb == "click_text" and ct.args == {"label": "Skip Ad"}
    assert isinstance(parse_line('click_text ""'), Rejected)
    assert isinstance(parse_line('click_text "Skip Ad" extra'), Rejected)
    assert isinstance(parse_line('click_text "a\\nb"'), Rejected)

    wf_default = parse_line('wait_for "Skip Ad"')
    assert isinstance(wf_default, Command) and wf_default.verb == "wait_for"
    assert wf_default.args == {"label": "Skip Ad", "ms": 4000}

    wf = parse_line('wait_for "Skip \\"Ad\\"" 2500')
    assert isinstance(wf, Command) and wf.verb == "wait_for"
    assert wf.args == {"label": 'Skip "Ad"', "ms": 2500}

    assert isinstance(parse_line('wait_for "Skip" 50'), Rejected)
    assert isinstance(parse_line('wait_for "Skip" 15000'), Rejected)
    assert isinstance(parse_line('wait_for "Skip" 500 600'), Rejected)


def test_safety_gate_checks_click_text_and_floors_risky_labels(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    gate = SafetyGate(decider=_LowRiskDecider(), platform="windows")
    risky_cmd = parse_line('click_text "Delete account"')
    assert isinstance(risky_cmd, Command)
    assert gate.needs_risk_check(risky_cmd) is True
    assert gate.fast_allow(risky_cmd) is None
    verdict = asyncio.run(gate.assess(risky_cmd, frame=None, context="clean up"))
    assert verdict.action == "confirm"
    assert "Delete account" in verdict.reason


def test_vision_last_skips_turn2_image_and_see_forces_fresh_image():
    brain, _, _, _ = _live("wait 10\n", max_turns=4)
    brain.cfg.vision_last = True
    brain.cfg.vision_last_min_elements = 8
    frame = brain.ring.newest()
    assert frame is not None
    store = ElementStore()
    store.receive(
        {
            "table": "t1",
            "frame_seq": frame.seq,
            "frame": [frame.width, frame.height],
            "elements": _elements(10),
            "truncated": False,
        }
    )
    brain.elements = store
    brain.provider = FakeProvider(
        script=[
            'wait 10\n',
            'wait 10\n',
            'see\n',
            'done "ok"\n',
        ]
    )
    logged = []
    orig_log = brain._log
    brain._log = lambda kind, **kw: (logged.append((kind, kw)), orig_log(kind, **kw))

    asyncio.run(brain.run("inspect controls"))

    calls = brain.provider.calls
    assert len(calls) == 4
    assert calls[0]["images"] == 1, "Turn 1 must send screenshot"
    assert calls[1]["images"] == 0, "Turn 2 with >= 8 elements must omit screenshot"
    assert calls[2]["images"] == 0, "Turn 3 before `see` takes effect still omits screenshot"
    assert calls[3]["images"] == 1, "Turn 4 after `see` must send fresh screenshot"
    turn_events = [kw for kind, kw in logged if kind == "turn"]
    assert [e["vision_skipped"] for e in turn_events] == [False, True, True, False]
    assert not any("Vision-Last:" in h for h in brain.hints), "must not mutate persistent hints"


def test_vision_last_keeps_image_when_too_few_elements():
    brain, _, _, _ = _live("wait 10\n", max_turns=2)
    brain.cfg.vision_last = True
    brain.cfg.vision_last_min_elements = 8
    frame = brain.ring.newest()
    assert frame is not None
    store = ElementStore()
    store.receive(
        {
            "table": "t1",
            "frame_seq": frame.seq,
            "frame": [frame.width, frame.height],
            "elements": _elements(3),
            "truncated": False,
        }
    )
    brain.elements = store
    brain.provider = FakeProvider(
        script=[
            'wait 10\n',
            'done "ok"\n',
        ]
    )
    asyncio.run(brain.run("click sparse control"))
    assert len(brain.provider.calls) == 2
    assert brain.provider.calls[0]["images"] == 1
    assert brain.provider.calls[1]["images"] == 1


def test_vision_last_forces_image_after_denied_command():
    brain, _, _, _ = _live("wait 10\n", max_turns=3)
    brain.cfg.vision_last = True
    brain.cfg.vision_last_min_elements = 8
    brain.stops_on_refused_line = False
    frame = brain.ring.newest()
    assert frame is not None
    store = ElementStore()
    store.receive(
        {
            "table": "t1",
            "frame_seq": frame.seq,
            "frame": [frame.width, frame.height],
            "elements": _elements(10),
            "truncated": False,
        }
    )
    brain.elements = store
    brain.provider = FakeProvider(
        script=[
            'type "rm -rf /"\n',
            'wait 10\n',
            'done "ok"\n',
        ]
    )
    asyncio.run(brain.run("test deny forces vision"))
    assert len(brain.provider.calls) >= 2
    assert brain.provider.calls[0]["images"] == 1
    assert brain.provider.calls[1]["images"] == 1, "denied line must force fresh screenshot next turn"
