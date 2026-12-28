"""Safe Previewed Local File Organizer with Undo Manifest (0 vision tokens).

Microsoft UFO2 / Open Interpreter hybrid pattern tailored for Windows safety:
- Strictly scoped to standard user folders under `Path.home()`:
  Desktop, Downloads, Documents, Pictures, Music, Videos.
- Skips shortcuts (`.lnk`, `.url`), hidden/system files (`desktop.ini`),
  symlinks, subfolders, and executables/scripts (`.exe`, `.msi`, `.bat`, `.ps1`, `.cmd`).
- Never overwrites existing files (auto-suffixes `_1`, `_2`, ...).
- Always previews first and writes an undo manifest so moves are 100% reversible.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

UNDO_FILE = "last_file_organize.json"

STANDARD_FOLDERS: dict[str, str] = {
    "desktop": "Desktop",
    "डेस्कटॉप": "Desktop",
    "downloads": "Downloads",
    "डाउनलोड्स": "Downloads",
    "download": "Downloads",
    "documents": "Documents",
    "document": "Documents",
    "डॉक्यूमेंट्स": "Documents",
    "pictures": "Pictures",
    "photos": "Pictures",
    "music": "Music",
    "videos": "Videos",
}

CATEGORY_BY_EXT: dict[str, str] = {
    # Images
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".webp": "Images",
    ".gif": "Images",
    ".bmp": "Images",
    ".svg": "Images",
    ".heic": "Images",
    ".ico": "Images",
    # Videos
    ".mp4": "Videos",
    ".mkv": "Videos",
    ".mov": "Videos",
    ".avi": "Videos",
    ".webm": "Videos",
    ".wmv": "Videos",
    # Audio
    ".mp3": "Audio",
    ".wav": "Audio",
    ".flac": "Audio",
    ".m4a": "Audio",
    ".aac": "Audio",
    ".ogg": "Audio",
    # PDFs & Documents
    ".pdf": "PDFs",
    ".doc": "Documents",
    ".docx": "Documents",
    ".txt": "Documents",
    ".md": "Documents",
    ".rtf": "Documents",
    ".odt": "Documents",
    # Spreadsheets & Presentations
    ".xls": "Spreadsheets",
    ".xlsx": "Spreadsheets",
    ".csv": "Spreadsheets",
    ".ods": "Spreadsheets",
    ".ppt": "Presentations",
    ".pptx": "Presentations",
    ".odp": "Presentations",
    # Archives
    ".zip": "Archives",
    ".rar": "Archives",
    ".7z": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    # Code / Data
    ".py": "Code",
    ".js": "Code",
    ".ts": "Code",
    ".rs": "Code",
    ".html": "Code",
    ".css": "Code",
    ".json": "Code",
    ".xml": "Code",
    ".yaml": "Code",
    ".yml": "Code",
    ".sql": "Code",
}

# Never touch shortcuts, system configs, or runnable executables/scripts automatically.
SKIP_EXTS = frozenset({".lnk", ".url", ".ini", ".tmp", ".crdownload", ".part", ".exe", ".msi", ".bat", ".cmd", ".ps1", ".reg", ".sys", ".dll"})

_ORGANIZE_VERB = re.compile(
    r"\b(?:organi[sz]e|sort|tidy|clean\s*up|arrange|group)\b|"
    r"(?:ऑर्गनाइज़|ऑर्गेनाइज़|सॉर्ट|व्यवस्थित|अच्छे\s+से\s+रख|अलग\s+अलग\s+फोल्डर)",
    re.I,
)
_MOVE_INTO_FOLDERS = re.compile(
    r"\b(?:move|put|separate|split)\b.{0,80}\b(?:files?|images?|photos?|videos?|pdfs?|documents?|audio|music|archives?)\b.{0,60}\b(?:into|to|in)\b.{0,40}\bfolders?\b|"
    r"\bcreate\b.{0,60}\bfolders?\b.{0,80}\b(?:move|sort|put)\b.{0,60}\bfiles?\b",
    re.I,
)
_FILE_NOUN = re.compile(r"\b(?:files?|folders?|items?|stuff|desktop|downloads?|documents?)\b|(?:फाइल|फ़ाइल|डेस्कटॉप|डाउनलोड)", re.I)
_UNDO_ORG = re.compile(
    r"\b(?:undo\s+(?:file\s+)?organi[sz](?:e|ing|ation)|revert\s+(?:file\s+)?organi[sz]|restore\s+(?:desktop|downloads|organized)\s+files?)\b|"
    r"(?:फाइल\s+वापस|ऑर्गनाइज़\s+अंडू)",
    re.I,
)
_NEGATION = re.compile(r"\b(?:don'?t|do\s+not|never|mat|nahi|nahin|delete|remove|erase)\b|(?:मत|नहीं|डिलीट|हटाओ)", re.I)
_PRUNE_EMPTY_RE = re.compile(
    r"\b(?:delete|remove|clean\s*up|prune|clear|hata(?:o|\s+do))\b.{0,50}\b(?:empty|unused|unnecessary\s+or\s+empty)\s+(?:folders?|directories|dirs?)\b|"
    r"(?:खाली\s+फोल्डर\s*(?:डिलीट|हटा|साफ))",
    re.I,
)
_PRUNE_NEGATION = re.compile(r"\b(?:don'?t|do\s+not|never|mat|nahi|nahin)\b|(?:मत|नहीं)", re.I)


@dataclass(frozen=True)
class FileOpIntent:
    kind: str  # "organize" | "undo_organize" | "prune_empty"
    folders: tuple[str, ...] = ()


@dataclass(frozen=True)
class PruneEmptyPlan:
    folders: tuple[str, ...]
    dirs: tuple[Path, ...]

    def summary_text(self) -> str:
        folder_lbl = ", ".join(self.folders)
        if not self.dirs:
            return f"No empty folders found in {folder_lbl}."
        preview = ", ".join(d.name for d in self.dirs[:5])
        more = f" (+{len(self.dirs) - 5} more)" if len(self.dirs) > 5 else ""
        return f"Remove {len(self.dirs)} empty folder(s) in {folder_lbl} ({preview}{more}). Non-empty folders are untouched."


@dataclass(frozen=True)
class PlannedMove:
    src: Path
    dst: Path
    category: str


@dataclass(frozen=True)
class OrganizePlan:
    folders: tuple[str, ...]
    moves: tuple[PlannedMove, ...]
    skipped: int
    counts_by_category: dict[str, int]

    def summary_text(self, *, max_folders: int = 4) -> str:
        if not self.moves:
            return f"No movable files found in {', '.join(self.folders)} (skipped {self.skipped} shortcuts/system/exe files)."
        cats = ", ".join(f"{k}: {v}" for k, v in sorted(self.counts_by_category.items(), key=lambda kv: -kv[1]))
        folder_lbl = ", ".join(self.folders[:max_folders])
        return (
            f"Move {len(self.moves)} file(s) in {folder_lbl} into category subfolders "
            f"({cats}). Skipped {self.skipped} shortcut/system/exe file(s). Fully undoable."
        )


def match_file_op(text: str) -> FileOpIntent | None:
    """Match safe local file-organization or undo requests (0 LLM tokens)."""
    if not isinstance(text, str):
        return None
    clean = " ".join(text.strip().split())
    if not clean or len(clean) > 260:
        return None
    if _UNDO_ORG.search(clean):
        return FileOpIntent("undo_organize")
    if _PRUNE_EMPTY_RE.search(clean) and not _PRUNE_NEGATION.search(clean):
        low_p = re.sub(r"""['"][^'"]{1,40}['"]""", " ", clean.lower())
        matched_p: list[str] = []
        for key, canonical in STANDARD_FOLDERS.items():
            if re.search(rf"\b{re.escape(key)}\b", low_p) if key.isascii() else (key in low_p):
                if canonical not in matched_p:
                    matched_p.append(canonical)
        if matched_p:
            return FileOpIntent("prune_empty", tuple(matched_p))
    if _NEGATION.search(clean):
        return None
    if not ((_ORGANIZE_VERB.search(clean) and _FILE_NOUN.search(clean)) or _MOVE_INTO_FOLDERS.search(clean)):
        return None
    low = re.sub(r"""['"][^'"]{1,40}['"]""", " ", clean.lower())
    matched: list[str] = []
    for key, canonical in STANDARD_FOLDERS.items():
        if re.search(rf"\b{re.escape(key)}\b", low) if key.isascii() else (key in low):
            if canonical not in matched:
                matched.append(canonical)
    if not matched:
        return None
    if ("standard folder" in low or "standard folders" in low) and "Downloads" not in matched:
        matched.extend(f for f in ("Downloads", "Documents") if f not in matched)
    return FileOpIntent("organize", tuple(matched))


def _safe_folder_path(folder_name: str, home: Path) -> Path | None:
    if folder_name not in set(STANDARD_FOLDERS.values()):
        return None
    home_resolved = home.resolve()
    cand = (home / folder_name).resolve()
    if cand.parent != home_resolved or not cand.is_dir():
        return None
    return cand


def _unique_dst(dst: Path) -> Path:
    if not dst.exists():
        return dst
    stem = dst.stem
    suffix = dst.suffix
    parent = dst.parent
    for i in range(1, 1000):
        cand = parent / f"{stem}_{i}{suffix}"
        if not cand.exists():
            return cand
    raise RuntimeError(f"too many filename collisions for {dst.name}")


def build_organize_plan(folders: tuple[str, ...], *, home: Path | None = None) -> OrganizePlan:
    """Inspect allowed user folders and compute non-destructive moves (no changes made)."""
    root = home or Path.home()
    moves: list[PlannedMove] = []
    counts: dict[str, int] = {}
    skipped = 0
    seen_dirs: list[str] = []
    for fname in folders:
        folder = _safe_folder_path(fname, root)
        if folder is None:
            continue
        seen_dirs.append(fname)
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
            except OSError:
                continue
            name = entry.name
            ext = entry.suffix.lower()
            if name.startswith(".") or ext in SKIP_EXTS:
                skipped += 1
                continue
            category = CATEGORY_BY_EXT.get(ext, "Other")
            target_dir = folder / category
            dst = _unique_dst(target_dir / name)
            moves.append(PlannedMove(src=entry, dst=dst, category=category))
            counts[category] = counts.get(category, 0) + 1
    return OrganizePlan(
        folders=tuple(seen_dirs or folders),
        moves=tuple(moves),
        skipped=skipped,
        counts_by_category=counts,
    )


def build_prune_empty_plan(folders: tuple[str, ...], *, home: Path | None = None) -> PruneEmptyPlan:
    """Find strictly empty direct subfolders inside allowed user folders (no changes made)."""
    root = home or Path.home()
    empty_dirs: list[Path] = []
    seen_dirs: list[str] = []
    for fname in folders:
        folder = _safe_folder_path(fname, root)
        if folder is None:
            continue
        seen_dirs.append(fname)
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                    continue
                if next(entry.iterdir(), None) is None:
                    empty_dirs.append(entry)
            except OSError:
                continue
    return PruneEmptyPlan(folders=tuple(seen_dirs or folders), dirs=tuple(empty_dirs))


def execute_prune_empty_plan(plan: PruneEmptyPlan) -> tuple[int, list[str]]:
    """Remove only verified-empty directories via OS `rmdir()` (never deletes non-empty dirs)."""
    removed = 0
    errors: list[str] = []
    for d in plan.dirs:
        try:
            if d.is_symlink() or not d.is_dir():
                continue
            d.rmdir()  # OS-enforced: fails if anything is inside!
            removed += 1
        except OSError as exc:
            errors.append(f"{d.name}: {exc}")
    return removed, errors


def execute_organize_plan(plan: OrganizePlan, *, data_dir: Path | None = None) -> tuple[int, list[str]]:
    """Apply `plan` safely (never overwrites) and record an undo manifest."""
    done_pairs: list[list[str]] = []
    errors: list[str] = []
    for m in plan.moves:
        try:
            if not m.src.is_file() or m.src.is_symlink():
                continue
            m.dst.parent.mkdir(parents=True, exist_ok=True)
            final_dst = _unique_dst(m.dst)
            shutil.move(str(m.src), str(final_dst))
            done_pairs.append([str(m.src), str(final_dst)])
        except OSError as exc:
            errors.append(f"{m.src.name}: {exc}")
    if data_dir is not None and done_pairs:
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            manifest = {"ts": round(time.time(), 1), "moves": done_pairs}
            (data_dir / UNDO_FILE).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return len(done_pairs), errors


def peek_undo_count(data_dir: Path | None) -> int:
    if data_dir is None:
        return 0
    path = data_dir / UNDO_FILE
    if not path.is_file():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        moves = raw.get("moves")
        return len(moves) if isinstance(moves, list) else 0
    except (OSError, ValueError):
        return 0


def undo_last_organize(data_dir: Path | None, *, home: Path | None = None) -> tuple[int, list[str]]:
    """Revert the most recent organize operation strictly within allowed home folders."""
    if data_dir is None:
        return 0, ["no data directory"]
    manifest_path = data_dir / UNDO_FILE
    if not manifest_path.is_file():
        return 0, ["no previous organize action to undo"]
    root = (home or Path.home()).resolve()
    allowed_roots = [root / n for n in set(STANDARD_FOLDERS.values())]
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        pairs = raw.get("moves") or []
    except (OSError, ValueError):
        return 0, ["undo manifest unreadable"]
    reverted = 0
    errors: list[str] = []
    for pair in reversed(pairs):
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        orig, cur = Path(str(pair[0])), Path(str(pair[1]))
        try:
            orig_r, cur_r = orig.resolve(), cur.resolve()
            if not any(orig_r.is_relative_to(ar) and cur_r.is_relative_to(ar) for ar in allowed_roots):
                errors.append(f"skipped outside allowed folder: {cur.name}")
                continue
            if not cur_r.is_file() or cur_r.is_symlink():
                continue
            orig_r.parent.mkdir(parents=True, exist_ok=True)
            final_dst = _unique_dst(orig_r)
            shutil.move(str(cur_r), str(final_dst))
            reverted += 1
        except (OSError, ValueError) as exc:
            errors.append(f"{cur.name}: {exc}")
    if reverted and not errors:
        try:
            manifest_path.unlink(missing_ok=True)
        except OSError:
            pass
    return reverted, errors
