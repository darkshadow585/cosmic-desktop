"""Clock-ignored UI settle checks, quick-click pipelining, and mid-batch popup guards.

Ported from BUADive's `settle.rs` and `plan_guard.rs`:
- Ignores ticking clocks and media timestamps (`12:34`, `04:19 / 12:00`) so
  settle/replan detectors never waste turns on periodic background ticks.
- Halts multi-step batches immediately if a dialog, sheet, dropdown menu, or
  browser Downloads flyout popup appears mid-batch.
- Identifies safe consecutive element clicks eligible for quick-click pipelining.
"""

from __future__ import annotations

from .commands import Command, element_name, element_role
from .elements import PASSIVE_ROLES, ElementTable
from .instant import is_browser

_DOWNLOAD_POPUP_PHRASES = frozenset(
    {
        "recent download history",
        "downloads hub",
        "open file",
        "show in folder",
        "see more downloads",
        "keep",
        "keep file",
    }
)
_TRIGGER_KEYWORDS = (
    "download",
    "baixar",
    "export",
    "pdf",
    "save",
    "salvar",
    "dropdown",
    "select",
    "menu",
    "combo",
)


def is_clock_like_text(text: str) -> bool:
    """True when `text` is purely a ticking clock or media timestamp (e.g. `12:34`, `04:19 / 12:00`)."""
    t = (text or "").strip()
    if not t or len(t) > 24:
        return False
    stripped = t.lower().replace("am", "").replace("pm", "").replace("/", " ").replace("-", " ")
    parts = stripped.split()
    if not parts:
        return False
    saw_colon = False
    for part in parts:
        if ":" not in part:
            return False
        saw_colon = True
        segs = part.split(":")
        if len(segs) not in (2, 3):
            return False
        if any(not seg or len(seg) > 2 or not seg.isdigit() for seg in segs):
            return False
    return saw_colon


def _element_signature(el: dict) -> tuple[str, str, str, bool, str] | None:
    role = str(el.get("role") or "")
    name = (element_name(el) or "").strip()
    val = str(el.get("value") or "").strip()
    if role in PASSIVE_ROLES and is_clock_like_text(name) and (not val or is_clock_like_text(val)):
        return None
    filtered_val = "" if is_clock_like_text(val) else val
    return (
        role,
        name,
        filtered_val,
        bool(el.get("enabled", True)),
        str(el.get("layer") or ""),
    )


def has_meaningful_ui_change(prev: ElementTable | None, curr: ElementTable | None) -> bool:
    """True when `curr` differs meaningfully from `prev` (ignoring pure ticking clocks)."""
    if prev is None or curr is None:
        return True
    prev_sigs = [s for s in (_element_signature(el) for el in prev.elements.values()) if s is not None]
    curr_sigs = [s for s in (_element_signature(el) for el in curr.elements.values()) if s is not None]
    return prev_sigs != curr_sigs


def has_browser_downloads_popup(table: ElementTable | None, app: str | None = None) -> bool:
    """Detect newly appeared Edge/Chrome/Brave/Dia Downloads flyouts covering page icons."""
    if table is None or not table.elements:
        return False
    browser_known = is_browser(app) if app else False
    for el in table.elements.values():
        low = (element_name(el) or "").strip().lower()
        if not low:
            continue
        is_popup_phrase = (
            low in _DOWNLOAD_POPUP_PHRASES
            or (low.startswith("open ") and low.endswith(".pdf"))
            or "downloads popup" in low
            or "recent downloads" in low
        )
        layer = str(el.get("layer") or "").lower()
        role = element_role(el).lower()
        is_overlay = low == "downloads" and (
            layer in {"dialog", "sheet", "menu"} or role in {"window", "pane", "group", "dialog"}
        )
        if browser_known and (is_popup_phrase or is_overlay):
            return True
        if not app and is_popup_phrase and low in {"recent download history", "downloads hub", "see more downloads"}:
            return True
    return False


def is_download_or_popup_trigger(cmd: Command, table: ElementTable | None = None, app: str | None = None) -> bool:
    """True when `cmd` can open a download flyout, dropdown, or popup that shifts targets."""
    if cmd.verb not in ("click", "double", "el_press", "click_text"):
        return False
    if is_browser(app) and cmd.verb in ("click", "double"):
        return True
    texts: list[str] = []
    if cmd.verb == "click_text":
        texts.append(str(cmd.args.get("text") or ""))
    el = cmd.args.get("element") if cmd.verb == "el_press" else None
    if el is None and cmd.verb == "el_press" and table is not None:
        n = cmd.args.get("n")
        if isinstance(n, int):
            el = table.get(n)
    if isinstance(el, dict):
        role = element_role(el).lower()
        if role in {"combo", "combobox", "axcombobox", "menu", "axmenubutton", "axpopupbutton", "popup"}:
            return True
        texts.append(element_name(el) or "")
        texts.append(str(el.get("help") or ""))
    for t in texts:
        low = t.lower()
        if any(kw in low for kw in _TRIGGER_KEYWORDS):
            return True
    return False


def _has_layer(table: ElementTable | None, layers: set[str]) -> bool:
    if table is None:
        return False
    return any(str(el.get("layer") or "").lower() in layers for el in table.elements.values())


def detect_mid_batch_surprise(
    before: ElementTable | None,
    after: ElementTable | None,
    cmd: Command,
    app: str | None = None,
) -> str | None:
    """Return a halt reason when an unexpected overlay/dialog/Downloads popup appeared mid-batch."""
    if after is None:
        return None
    if not _has_layer(before, {"dialog", "sheet"}) and _has_layer(after, {"dialog", "sheet"}):
        return "unexpected dialog or sheet appeared mid-batch"
    if not has_browser_downloads_popup(before, app) and has_browser_downloads_popup(after, app):
        return (
            "browser Downloads popup appeared over the page — press Escape to dismiss it and "
            "re-inspect live positions before clicking remaining icons"
        )
    if (
        cmd.verb in ("click", "double", "el_press", "click_text")
        and not _has_layer(before, {"menu", "popover"})
        and _has_layer(after, {"menu", "popover"})
    ):
        return "dropdown or menu popup opened mid-batch — inspect its visible options before continuing"
    return None


def is_quick_click_pair(
    prev_cmd: Command | None,
    next_cmd: Command,
    table: ElementTable | None = None,
    app: str | None = None,
) -> bool:
    """True for consecutive safe element clicks eligible for fast quick-click pipelining."""
    if prev_cmd is None:
        return False
    if prev_cmd.verb != "el_press" or next_cmd.verb != "el_press":
        return False
    if is_download_or_popup_trigger(prev_cmd, table, app):
        return False
    if is_download_or_popup_trigger(next_cmd, table, app):
        return False
    return True
