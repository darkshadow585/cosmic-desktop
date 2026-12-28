"""Cache-safe per-model prompt profiles and 1-turn stuck-turn escalation tracker.

Ported from BUADive's `model_profile.rs`:
- Keeps the shared `SYSTEM_PROMPT` prefix 100% byte-identical so provider KV /
  prompt caches stay hot, while appending at most a short model-specific addendum.
- Escalates for EXACTLY ONE recovery turn when stuck twice in a row, then
  automatically drops straight back to the fast lane on the next turn.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPromptProfile:
    family: str
    label: str
    prefer_set_of_mark: bool
    addendum: str

    @classmethod
    def for_model(cls, model_name: str) -> ModelPromptProfile:
        m = (model_name or "").strip().lower()
        if not m:
            return cls("standard", "Standard", False, "")
        if "flash-lite" in m or "flash_lite" in m or ("3.5" in m and "flash" in m):
            return cls(
                "gemini_flash_lite",
                "Gemini 3.5 Flash Lite",
                True,
                "\n[PROFILE: GEMINI 3.5 FLASH LITE]\n"
                "- Output command lines ONLY (zero prose, zero markdown fences).\n"
                "- Prefer UIA/Set-of-Mark `#N` (`press #N`, `type #N \"...\"`) over pixel coordinate guesses.\n"
                "- Read `(in open menu/popover/sheet/dialog)` elements FIRST before touching controls behind them.\n"
                "- Never repeat a failed click ID or coordinate; pivot to a shortcut, URL, or `see`.",
            )
        if "helium" in m:
            return cls(
                "gemini_helium",
                "Gemini Helium",
                True,
                "\n[PROFILE: GEMINI HELIUM]\n"
                "- Output strict command lines only (no commentary, no markdown fences).\n"
                "- Prefer compact short batches with `#N` element IDs or Set-of-Mark badges instead of guessing pixels.\n"
                "- Always respect `(in open dialog/sheet/menu)` overlay elements first.",
            )
        if "deepseek" in m:
            return cls(
                "deepseek",
                "DeepSeek",
                True,
                "\n[PROFILE: DEEPSEEK]\n"
                "- Emit ultra-crisp command lines only (no explanations).\n"
                "- Prefer `#N` element IDs and Set-of-Mark badges over raw X Y pixel guesses.\n"
                "- Wait to see the result before writing `done` on UI actions.",
            )
        if "luna" in m or ("gpt" in m and ("mini" in m or "nano" in m)):
            return cls(
                "gpt_luna",
                "GPT-6 Luna / Mini",
                True,
                "\n[PROFILE: GPT-6 LUNA]\n"
                "- Always emit the actual tool/UI command lines first — never answer from mental math or claim done early.\n"
                "- Prefer numbered Set-of-Mark badges / `#N` element IDs over pixel coordinates.",
            )
        if "haiku" in m:
            return cls(
                "claude_haiku",
                "Claude Haiku",
                True,
                "\n[PROFILE: CLAUDE HAIKU]\n"
                "- Keep plans crisp and batched; rely on `#N` element IDs and Set-of-Mark badges.\n"
                "- Stop and report truthfully if a control is missing or protected.",
            )
        if any(k in m for k in ("qwen", "llava", "internvl", "ollama", "local")):
            return cls(
                "local_vlm",
                "Local VLM",
                True,
                "\n[PROFILE: LOCAL VLM]\n"
                "- Emit ONE short command line per turn. Prefer `#N` element IDs over raw X Y guesses.",
            )
        return cls("standard", "Standard", False, "")

    def build_system_prompt(self, base_prompt: str) -> str:
        """Append profile addendum strictly AFTER `base_prompt` so cache prefix stays byte-identical."""
        return base_prompt + self.addendum if self.addendum else base_prompt


class EscalationTracker:
    """Triggers a single deep-model recovery turn after 2 consecutive stuck turns,
    then automatically restores the fast lane on the very next turn."""

    def __init__(self, max_escalations_per_run: int = 2) -> None:
        self.max_escalations_per_run = max(0, int(max_escalations_per_run))
        self.consecutive_stuck = 0
        self.escalated_turns_used = 0
        self._escalate_next = False
        self._in_escalated_turn = False

    def record_stuck(self) -> bool:
        """Record a no-progress / stale_target / refused turn. Returns True when escalation is armed."""
        self.consecutive_stuck += 1
        if (
            self.consecutive_stuck >= 2
            and self.escalated_turns_used < self.max_escalations_per_run
            and not self._in_escalated_turn
        ):
            self._escalate_next = True
            return True
        return False

    def record_progress(self) -> None:
        """Reset stuck streak after verified forward progress."""
        self.consecutive_stuck = 0
        self._escalate_next = False

    def consume_turn(self) -> tuple[bool, bool]:
        """Return `(should_escalate_deep, should_restore_fast)` for the upcoming turn."""
        if self._in_escalated_turn:
            self._in_escalated_turn = False
            if self._escalate_next:
                self._escalate_next = False
                self.consecutive_stuck = 0
                self.escalated_turns_used += 1
                self._in_escalated_turn = True
                return True, False
            return False, True
        if self._escalate_next:
            self._escalate_next = False
            self.consecutive_stuck = 0
            self.escalated_turns_used += 1
            self._in_escalated_turn = True
            return True, False
        return False, False
