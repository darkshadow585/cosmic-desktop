"""Unit tests for Tier 1 Native OS, Window, Media, Clipboard, Excel, PDF & Image tools."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from freefall.local_tools import LOCAL_TOOL_NAMES, LocalToolRunner


def _run(coro):
    return asyncio.run(coro)


def test_tier1_tools_registered():
    for name in (
        "os.windows",
        "os.window",
        "os.media",
        "os.clipboard_read",
        "os.clipboard_write",
        "os.open_app",
        "doc.create_xlsx",
        "doc.create_pdf",
        "os.image_convert",
    ):
        assert name in LOCAL_TOOL_NAMES


def test_create_xlsx_round_trips_through_doc_extract(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    xlsx = tmp_path / "sales_report.xlsx"
    res = _run(
        runner.run(
            "doc.create_xlsx",
            {
                "path": str(xlsx),
                "sheet": "Sales Q4",
                "headers": ["Item", "Qty", "Revenue"],
                "rows": [["Widget A", 12, 240.5], ["Widget B", 5, 125]],
            },
        )
    )
    assert res.ok, res.summary
    assert xlsx.is_file() and xlsx.stat().st_size > 200
    ext = _run(runner.run("doc.extract_text", {"path": str(xlsx)}))
    assert ext.ok, ext.summary
    assert "Widget A" in ext.data["text"]
    assert "240.5" in ext.data["text"]


def test_create_pdf_generates_valid_multipage_pdf(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    pdf = tmp_path / "notes.pdf"
    lines = [f"Line {i}: Freefall Tier 1 automated PDF report line." for i in range(1, 62)]
    res = _run(
        runner.run(
            "doc.create_pdf",
            {"path": str(pdf), "title": "Freefall Report", "subtitle": "Generated Locally", "lines": lines},
        )
    )
    assert res.ok, res.summary
    assert res.data["pages"] == 2
    raw = pdf.read_bytes()
    assert raw.startswith(b"%PDF-1.4")
    assert b"Freefall Report" in raw
    assert b"%%EOF" in raw


def test_image_convert_resizes_and_converts_png_to_jpeg(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    src = tmp_path / "sample.png"
    dst = tmp_path / "sample_out.jpg"
    Image.new("RGBA", (800, 600), (56, 189, 248, 255)).save(src)
    res = _run(
        runner.run("os.image_convert", {"path": str(src), "output": str(dst), "max_width": 400, "quality": 82})
    )
    assert res.ok, res.summary
    assert res.data["new_size"] == "400x300"
    assert dst.is_file()
    with Image.open(dst) as im:
        assert im.size == (400, 300)
        assert im.format == "JPEG"


def test_clipboard_read_redacts_secrets(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    fake_secret = "token is sk-abc123456789012345678901234567890 and AIzaSyD123456789012345678901234567890"
    with (
        patch("win32clipboard.OpenClipboard"),
        patch("win32clipboard.CloseClipboard"),
        patch("win32clipboard.IsClipboardFormatAvailable", return_value=True),
        patch("win32clipboard.GetClipboardData", return_value=fake_secret),
    ):
        res = _run(runner.run("os.clipboard_read"))
    assert res.ok
    assert "sk-abc123456789" not in res.data["text"]
    assert "AIzaSyD123456789" not in res.data["text"]


def test_open_app_rejects_unapproved_executable(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    res = _run(runner.run("os.open_app", {"app": "C:\\temp\\malware.exe"}))
    assert not res.ok
    assert "allowlist" in res.summary.lower()


def test_window_and_media_safety_guards(tmp_path: Path):
    runner = LocalToolRunner(extra_roots=(tmp_path,))
    assert not _run(runner.run("os.window", {"title": "", "action": "close"})).ok
    assert not _run(runner.run("os.window", {"title": "chrome", "action": "explode"})).ok
    assert not _run(runner.run("os.media", {"action": "reboot_pc"})).ok

    with (
        patch("win32gui.EnumWindows", side_effect=lambda cb, _: cb(1234, None)),
        patch("win32gui.IsWindowVisible", return_value=True),
        patch("win32gui.GetWindowText", return_value="Taskbar"),
        patch("win32gui.GetClassName", return_value="Shell_TrayWnd"),
    ):
        shell_res = _run(runner.run("os.window", {"title": "Taskbar", "action": "close"}))
    assert not shell_res.ok
    assert "protected" in shell_res.summary.lower()
