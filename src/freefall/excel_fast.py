"""UFO2-style zero-dependency native Excel (.xlsx) fast-path (<25 ms on CPU).

Builds a valid OpenXML `.xlsx` workbook using only Python stdlib (`zipfile` + XML
escaping), complete with bold styled header row, auto-sized columns, numeric cell
typing, and instant launch — eliminating slow GUI typing and Office Activation
Wizard popups when creating spreadsheets or reports.
"""

from __future__ import annotations

import csv
import io
import os
import re
import subprocess
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape


def _col_letter(idx: int) -> str:
    """0-indexed column number -> Excel column letters (0 -> A, 25 -> Z, 26 -> AA)."""
    out = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _parse_table_spec(spec: str) -> tuple[str, list[list[str]]]:
    """Parse free-form title + CSV/pipe/tab rows into (title, rows)."""
    lines = [ln.strip() for ln in (spec or "").replace("\\n", "\n").splitlines() if ln.strip()]
    if not lines:
        return "Cosmic Sheet", [["Item", "Value"]]

    def _split_row(line: str) -> list[str]:
        if "|" in line:
            parts = [p.strip() for p in line.strip("|").split("|")]
            return [p for p in parts if p != "" or len(parts) > 1]
        if "\t" in line:
            return [p.strip() for p in line.split("\t")]
        return [p.strip() for p in next(csv.reader(io.StringIO(line)))]

    title = "Cosmic Report"
    start_idx = 0
    first_cells = _split_row(lines[0])
    # If line 1 has only 1 cell and there are more lines with multiple columns, treat line 1 as title.
    if len(first_cells) == 1 and len(lines) >= 2 and len(_split_row(lines[1])) >= 2:
        title = re.sub(r"[^A-Za-z0-9 _\-]+", "", first_cells[0]).strip() or "Cosmic Report"
        start_idx = 1

    rows: list[list[str]] = []
    for ln in lines[start_idx:]:
        # Skip markdown table separator rows like | --- | --- |
        if re.fullmatch(r"[\s|\-:]+", ln):
            continue
        cells = _split_row(ln)
        if cells:
            rows.append(cells)
    if not rows:
        rows = [["Note"], [lines[0]]]
    return title[:48], rows


def _is_number(val: str) -> bool:
    s = val.strip().replace(",", "")
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def build_xlsx_bytes(rows: list[list[str]], *, sheet_name: str = "Sheet1") -> bytes:
    """Create a valid, styled OpenXML `.xlsx` archive in memory (zero third-party deps)."""
    clean_sheet = re.sub(r"[\[\]:*?/\\]", "", sheet_name).strip()[:31] or "Sheet1"
    max_cols = max((len(r) for r in rows), default=1)
    col_widths = [10] * max_cols
    for r in rows:
        for ci, cell in enumerate(r):
            col_widths[ci] = max(col_widths[ci], min(42, len(str(cell)) + 4))

    cols_xml = "".join(
        f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(col_widths)
    )
    row_xml_parts: list[str] = []
    for ri, row in enumerate(rows, 1):
        cells_xml: list[str] = []
        style_attr = ' s="1"' if ri == 1 else ""
        for ci, raw_val in enumerate(row):
            ref = f"{_col_letter(ci)}{ri}"
            val = str(raw_val).strip()
            if ri > 1 and _is_number(val):
                num = val.replace(",", "")
                cells_xml.append(f'<c r="{ref}"{style_attr}><v>{escape(num)}</v></c>')
            else:
                cells_xml.append(
                    f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{escape(val)}</t></is></c>'
                )
        row_xml_parts.append(f'<row r="{ri}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        "</worksheet>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(clean_sheet)}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def create_xlsx_fast(
    spec: str,
    *,
    out_dir: Path | None = None,
    open_file: bool = True,
) -> dict:
    """Generate a real `.xlsx` workbook in ~/Documents/CosmicSheets and optionally open it."""
    t0 = time.perf_counter()
    title, rows = _parse_table_spec(spec)
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower() or "sheet"
    target_dir = out_dir or (Path.home() / "Documents" / "CosmicSheets")
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = target_dir / f"{slug}-{stamp}.xlsx"
    data = build_xlsx_bytes(rows, sheet_name=title)
    path.write_bytes(data)
    opened = False
    if open_file:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore[attr-defined]
                opened = True
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)], close_fds=True)
                opened = True
        except Exception:
            opened = False
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "path": str(path),
        "filename": path.name,
        "rows": len(rows),
        "cols": max((len(r) for r in rows), default=0),
        "opened": opened,
        "ms": ms,
        "note": f"fast-path: created {path.name} ({len(rows)} rows) in {ms} ms",
    }
