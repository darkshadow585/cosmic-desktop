"""Gated zero-token replay for compiled SQLite skills with planner handoff."""

from __future__ import annotations

import asyncio

from ..brain.loop import RunResult
from ..clock import ActionTiming
from ..commands import Command, parse_line
from ..live.resolve import match_ax
from ..tasks.skills import Skill, SkillStep, SkillStore
from .dispatch import recoverable


def heal_step_against_screen(
    step: SkillStep,
    table,
    dom_items: list[dict] | None = None,
) -> SkillStep | None:
    """Phase 5 Self-Healing Skills: recover a stale UIA/CDP step target against live UI."""
    if step.kind not in ("click_text", "wait_for", "cdp_click", "cdp_type") or not step.target:
        return None
    # 1. Try CDP DOM fuzzy match for browser steps
    if step.kind in ("cdp_click", "cdp_type") and dom_items:
        target_toks = {t for t in step.target.lower().replace("#", " ").replace(".", " ").split() if len(t) >= 2}
        best_sel, best_score = "", 0.0
        for item in dom_items:
            text = f"{item.get('text', '')} {item.get('selector', '')} {item.get('role', '')}".lower()
            if not text.strip():
                continue
            hits = sum(1 for tok in target_toks if tok in text)
            score = hits / max(1, len(target_toks))
            if score > best_score and score >= 0.55:
                cand = str(item.get("selector") or item.get("text") or "").strip()
                if cand and cand != step.target:
                    best_sel, best_score = cand, score
        if best_sel:
            return SkillStep(kind=step.kind, target=best_sel, value=step.value, role=step.role)
    # 2. Try UIA accessibility tree fuzzy match
    elements = list(table.elements.values()) if table is not None and getattr(table, "elements", None) else []
    if elements:
        found = match_ax(step.target, elements, threshold=0.55)
        if found is not None:
            el, _score = found
            healed_label = next(
                (str(el[k]).strip() for k in ("title", "label", "placeholder", "id") if str(el.get(k) or "").strip()),
                "",
            )
            if healed_label and healed_label.lower() != step.target.lower():
                new_kind = "click_text" if step.kind in ("click_text", "cdp_click") else step.kind
                return SkillStep(kind=new_kind, target=healed_label, value=step.value, role=str(el.get("role") or step.role))
    return None


def _halted(session, brain) -> bool:
    if session is None:
        return brain.killswitch.stopped
    return session.guard_tripped() or session.stopping or brain.killswitch.stopped


def _stopped(session, brain) -> bool:
    return _halted(session, brain) or brain.interrupted.is_set()


async def replay(brain, skill: Skill, params: dict[str, str], store: SkillStore) -> RunResult | None:
    """Replay `skill` through SafetyGate. Return None to hand off to the planner."""
    session = getattr(brain.executor, "s", None)
    with brain.acting():
        result = await _replay(brain, skill, params, store)
    if _halted(session, brain) and (result is None or result.status != "stopped"):
        return RunResult("stopped")
    return result


async def _replay(brain, skill: Skill, params: dict[str, str], store: SkillStore) -> RunResult | None:
    session = getattr(brain.executor, "s", None)
    mode = getattr(session, "mode", "drive" if not brain.cfg.dry_run else "dry-run")
    brain.task = skill.raw_request
    if not await brain.ring.wait_first():
        return RunResult("error", error="No screen frame for this skill")
    for index, step in enumerate(skill.steps, 1):
        if _stopped(session, brain):
            return RunResult("stopped")
        why = await brain._wait_frames()
        if _stopped(session, brain):
            return RunResult("stopped")
        if why is not None:
            return RunResult("error", error=f"the app stopped sending the screen: {why}")
        frame = brain.ring.newest()
        if frame is None:
            return None
        table = await brain.elements.wait_for(frame.seq, frame.width, frame.height) if brain.elements else None
        if _stopped(session, brain):
            return RunResult("stopped")
        try:
            rendered = step.render(params)
        except ValueError:
            store.record_outcome(skill.id, ok=False)
            return None
        cmd = parse_line(rendered, width=frame.width, height=frame.height, elements=table)
        if not isinstance(cmd, Command):
            store.record_outcome(skill.id, ok=False)
            return None
        brain.table = table
        now = brain.clock.now()
        timing = ActionTiming(1, index, cmd.raw, frame.t, now, now, now, now)
        await brain._dispatch(cmd, timing, frame)
        error = timing.extra.get("error")
        if timing.extra.get("skipped"):
            return RunResult("stopped")
        if brain.killswitch.stopped or timing.extra.get("verdict") not in ("allow", "confirm"):
            return RunResult("stopped", "skill action refused")
        if error and _halted(session, brain):
            return RunResult("stopped")
        if not error and _stopped(session, brain):
            return RunResult("stopped")
        if error:
            # Cold-launch UIA settle retry on step 1 (e.g. ms-settings search box populating after open)
            if (
                index == 1
                and step.kind == "click_text"
                and (error == "stale_target" or error.startswith("stale_target:"))
                and not _stopped(session, brain)
            ):
                await asyncio.sleep(0.35)
                fresh_f = brain.ring.newest() or frame
                fresh_t = (
                    await brain.elements.wait_for(fresh_f.seq, fresh_f.width, fresh_f.height, timeout=0.3)
                    if brain.elements
                    else table
                )
                if fresh_t is not None:
                    brain.table = fresh_t
                    table = fresh_t
                now_r = brain.clock.now()
                t_r = ActionTiming(1, index, cmd.raw, fresh_f.t, now_r, now_r, now_r, now_r)
                await brain._dispatch(cmd, t_r, fresh_f)
                err_r = t_r.extra.get("error")
                if not err_r and t_r.extra.get("verdict") in ("allow", "confirm") and not _stopped(session, brain):
                    error = None
            # Phase 5 Self-Healing: before failing a stale target, fuzzy-heal against live UIA/DOM once
            if (
                error == "stale_target"
                or error.startswith(("stale_target:", "cdp_unavailable:", "cdp_not_found:"))
            ):
                dom_items = getattr(brain, "_last_dom_items", None)
                healed = heal_step_against_screen(step, table, dom_items)
                if healed is not None:
                    try:
                        healed_line = healed.render(params)
                        healed_cmd = parse_line(healed_line, width=frame.width, height=frame.height, elements=table)
                    except ValueError:
                        healed_cmd = None
                    if isinstance(healed_cmd, Command):
                        now2 = brain.clock.now()
                        t2 = ActionTiming(1, index, healed_cmd.raw, frame.t, now2, now2, now2, now2)
                        await brain._dispatch(healed_cmd, t2, frame)
                        err2 = t2.extra.get("error")
                        if not err2 and t2.extra.get("verdict") in ("allow", "confirm") and not _stopped(session, brain):
                            store.heal_step(skill.id, index - 1, healed)
                            brain._log(
                                "skill_healed",
                                skill_id=skill.id,
                                step=index,
                                old_target=step.target,
                                new_target=healed.target,
                            )
                            error = None
            if error:
                store.record_outcome(skill.id, ok=False)
                if (
                    error == "stale_target"
                    or error.startswith(("stale_target:", "cdp_unavailable:", "cdp_not_found:"))
                    or recoverable(error, mode)
                ):
                    return None
                return RunResult("stopped", "skill action failed")
        next_step = skill.steps[index] if index < len(skill.steps) else None
        if (
            next_step is not None
            and not brain.cfg.dry_run
            and not step.kind.startswith("cdp_")
            and step.kind not in ("wait", "wait_for")
            and next_step.kind not in ("wait", "wait_for")
        ):
            await brain.ring.wait_for(lambda f, seq=frame.seq: f.seq > seq, min(brain.cfg.app_response_timeout_s, 0.8))
    if _stopped(session, brain):
        return RunResult("stopped")
    store.record_outcome(skill.id, ok=True)
    result = RunResult(
        "done",
        "Replayed cached skill (0 tokens)",
        commands=len(skill.steps),
        timings=brain.timings,
    )
    brain._log(
        "skill_replay",
        skill_id=skill.id,
        status=result.status,
        turns=0,
        commands=result.commands,
    )
    return result


def handoff(brain, skill: Skill) -> str:
    completed = sum(not t.extra.get("error") for t in brain.timings)
    next_info = ""
    if completed < len(skill.steps):
        nxt = skill.steps[completed]
        if nxt.target:
            next_info = f" Next step was {nxt.kind} {nxt.target!r}."
    return (
        f"Cached skill #{skill.id}: {completed} of {len(skill.steps)} steps already ran. "
        "Inspect the current screen and finish the request without repeating completed steps." + next_info
    )
