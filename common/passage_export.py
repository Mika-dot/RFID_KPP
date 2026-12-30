"""The shared passage preview and Excel export require no Web or SQL drivers."""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime
from html import escape as html_escape
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape


def safe_int(value: Any, default: int, minimum: int = 0, maximum: Optional[int] = None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    result = max(minimum, result)
    return min(result, maximum) if maximum is not None else result


RU_MONTHS = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

REPORT_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="4"><font><name val="Arial"/><sz val="8"/></font><font><name val="Arial"/><sz val="8"/></font><font><name val="Arial"/><b val="false"/><color rgb="FFFFFF"/><sz val="10"/></font><font><name val="Arial"/><b val="true"/><color rgb="003366"/><sz val="8"/></font></fonts>
  <fills count="6"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="4574A0"/><bgColor auto="true"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="C6E2FF"/><bgColor auto="true"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="DCF1FF"/><bgColor auto="true"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="F0FFFF"/><bgColor auto="true"/></patternFill></fill></fills>
  <borders count="6"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="BDC7EB"/></left><right style="thin"><color rgb="BDC7EB"/></right><top style="thin"><color rgb="BDC7EB"/></top><bottom style="thin"><color rgb="BDC7EB"/></bottom><diagonal/></border><border><left style="thin"><color rgb="BDC7EB"/></left><right style="thin"><color rgb="BDC7EB"/></right><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="BDC7EB"/></left><right style="thin"><color rgb="BDC7EB"/></right><top/><bottom style="thin"><color rgb="BDC7EB"/></bottom><diagonal/></border><border><left style="thin"><color rgb="BDC7EB"/></left><right style="thin"><color rgb="BDC7EB"/></right><top style="thin"><color rgb="BDC7EB"/></top><bottom/><diagonal/></border><border><left style="thin"><color rgb="7D8AB9"/></left><right style="thin"><color rgb="7D8AB9"/></right><top style="thin"><color rgb="7D8AB9"/></top><bottom style="thin"><color rgb="7D8AB9"/></bottom><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="15"><xf numFmtId="0" fontId="0"/><xf numFmtId="0" fontId="0" applyAlignment="true"><alignment horizontal="left"/></xf><xf numFmtId="0" fontId="0" applyAlignment="true"><alignment horizontal="left" vertical="top"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="1" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="2" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="3" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="4" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="3" fillId="3" borderId="5" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="3" fillId="3" borderId="5" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top"/></xf><xf numFmtId="0" fontId="3" fillId="4" borderId="5" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1" indent="2"/></xf><xf numFmtId="0" fontId="3" fillId="4" borderId="5" applyFont="true" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top"/></xf><xf numFmtId="0" fontId="0" fillId="5" borderId="5" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1" indent="4"/></xf><xf numFmtId="0" fontId="0" fillId="5" borderId="5" applyFill="true" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="0" borderId="5" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1" indent="6"/></xf><xf numFmtId="0" fontId="0" borderId="5" applyBorder="true" applyAlignment="true"><alignment horizontal="left" vertical="top" wrapText="1"/></xf></cellXfs>
  <cellStyles count="1"><cellStyle name="Обычный" xfId="0" builtinId="0"/></cellStyles><dxfs count="0"/><tableStyles count="0" defaultTableStyle="TableStyleMedium9" defaultPivotStyle="PivotStyleLight16"/>
</styleSheet>"""


def ru_date(dt: Any) -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", ""))
        except Exception:
            return dt
    return f"{dt.day:02d} {RU_MONTHS.get(dt.month, '')} {dt.year}"


def time_text(dt: Any) -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", ""))
        except Exception:
            return dt
    return f"{dt.hour}:{dt.minute:02d}:{dt.second:02d}"


def report_groups(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[tuple, Dict[str, Any]] = {}
    for r in records:
        series = r.get("WarehouseSeriesNumber") or r.get("Task1CSeriesNumber") or "—"
        report_dt = r.get("WarehouseDt") or r.get("FirstSeen")
        dt_key = report_dt.date().isoformat() if isinstance(report_dt, datetime) else str(report_dt or "")
        key = (series, dt_key)
        if key not in grouped:
            grouped[key] = {"series": series, "date": report_dt, "items": []}
        grouped[key]["items"].append(r)
    return list(grouped.values())


def report_preview_html(records: List[Dict[str, Any]], date_from: date, date_to: date, *, place: str, notice="", images=True) -> str:
    groups = report_groups(records)
    h = ['<p class="report-source">'+html_escape(notice)+'</p>'] if notice else []
    h.append('<table class="rfid-report-table">')
    h.append(f'<tr class="preamble"><td>Параметры:</td><td></td><td colspan="4">Период: {date_from.strftime("%d.%m.%Y")} - {date_to.strftime("%d.%m.%Y")}</td></tr>')
    h.append('<tr><td colspan="6" style="border-color:transparent;background:#fff;height:10px"></td></tr>')
    h.append('<tr><td class="hdr" colspan="4">Место</td><td class="hdr">Возвращено в цех</td><td class="hdr">На складе</td></tr>')
    h.append('<tr><td class="hdr" colspan="4">Серия</td><td class="hdr" rowspan="3">Дата события</td><td class="hdr" rowspan="3">Дата события</td></tr>')
    h.append('<tr><td class="hdr" colspan="4">Период</td></tr>')
    h.append('<tr><td class="hdr" colspan="4">Метка</td></tr>')
    h.append(f'<tr><td class="place" colspan="4">{html_escape(place)}</td><td class="place"></td><td class="place"></td></tr>')
    if not groups:
        h.append('<tr><td colspan="6" class="date-row">Нет подтвержденных событий за выбранный период</td></tr>')
    for g in groups:
        h.append(f'<tr><td class="series" colspan="4">{html_escape(str(g["series"]))}</td><td class="series"></td><td class="series"></td></tr>')
        first = True
        for r in g["items"]:
            event_time = time_text(r.get("FirstSeen")) if r.get("FinalDirection") == "IN" else ""
            wh_time = time_text(r.get("WarehouseDt"))
            if first:
                h.append(f'<tr><td class="date-row" colspan="4">{html_escape(ru_date(g["date"]))}</td><td class="date-row">{html_escape(event_time)}</td><td class="date-row">{html_escape(wh_time)}</td></tr>')
                first = False
            video_id = safe_int(r.get("VideoEventId"), 0)
            snapshot = (
                f'<a class="snapshot-thumb" href="/api/image/{video_id}" target="_blank" rel="noopener">'
                f'<img src="/api/image/{video_id}" alt="Снимок видео №{video_id}" loading="lazy" decoding="async" '
                'onerror="this.parentElement.textContent=\'Снимок недоступен\'" /></a>'
                if images and video_id else ""
            )
            warning = (
                '<div>Расхождение направления со складом</div>'
                if r.get("WarehouseDirectionConflict") else ""
            )
            h.append(f'<tr><td class="tag-row" colspan="4">{html_escape(str(r.get("SourceTag") or ""))}{warning}{snapshot}</td><td>{html_escape(event_time)}</td><td>{html_escape(wh_time)}</td></tr>')
    h.append('</table>')
    return "".join(h)


def xlsx_col(n: int) -> str:
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def xlsx_cell(row: int, col: int, value: Any, style: int = 0) -> str:
    ref = f"{xlsx_col(col)}{row}"
    s = f' s="{style}"' if style is not None else ""
    if value is None or value == "":
        return f'<c r="{ref}"{s}/>'
    return f'<c r="{ref}"{s} t="inlineStr"><is><t>{xml_escape(str(value))}</t></is></c>'


def generate_report_xlsx(records: List[Dict[str, Any]], date_from: date, date_to: date, *, place: str, notice="") -> bytes:
    groups = report_groups(records)
    rows: List[Dict[str, Any]] = []
    rows.append({"h": 30, "cells": [(1, notice, 2)]} if notice else {"h": 10, "cells": []})
    rows.append({"h": 11, "cells": [(1, "Параметры:", 2), (3, f"Период: {date_from.strftime('%d.%m.%Y')} - {date_to.strftime('%d.%m.%Y')}", 2)]})
    rows.append({"h": 10, "cells": []})
    rows.append({"h": 13, "cells": [(1, "Место", 3), (2, "", 3), (3, "", 3), (4, "", 3), (5, "Возвращено в цех", 3), (6, "На складе", 3)]})
    rows.append({"h": 13, "cells": [(1, "Серия", 3), (2, "", 3), (3, "", 3), (4, "", 3), (5, "Дата события", 6), (6, "Дата события", 6)]})
    rows.append({"h": 13, "cells": [(1, "Период", 3), (2, "", 3), (3, "", 3), (4, "", 3), (5, "", 4), (6, "", 4)]})
    rows.append({"h": 13, "cells": [(1, "Метка", 3), (2, "", 3), (3, "", 3), (4, "", 3), (5, "", 5), (6, "", 5)]})
    rows.append({"h": 11, "cells": [(1, place, 7), (2, "", 7), (3, "", 7), (4, "", 7), (5, "", 8), (6, "", 8)]})
    if not groups:
        rows.append({"h": 11, "cells": [(1, "Нет подтвержденных событий за выбранный период", 11), (2, "", 11), (3, "", 11), (4, "", 11), (5, "", 12), (6, "", 12)]})
    for g in groups:
        rows.append({"h": 11, "cells": [(1, g["series"], 9), (2, "", 9), (3, "", 9), (4, "", 9), (5, "", 10), (6, "", 10)]})
        first = True
        for r in g["items"]:
            event_time = time_text(r.get("FirstSeen")) if r.get("FinalDirection") == "IN" else ""
            wh_time = time_text(r.get("WarehouseDt"))
            if first:
                rows.append({"h": 11, "cells": [(1, ru_date(g["date"]), 11), (2, "", 11), (3, "", 11), (4, "", 11), (5, event_time, 12), (6, wh_time, 12)]})
                first = False
            rows.append({"h": 11, "cells": [(1, r.get("SourceTag") or "", 13), (2, "", 13), (3, "", 13), (4, "", 13), (5, event_time, 14), (6, wh_time, 14)]})
    last_row = len(rows)
    sheet_rows = []
    merges = ["A4:D4", "A5:D5", "E5:E7", "F5:F7", "A6:D6", "A7:D7", "A8:D8"]
    if notice:
        merges.append("A1:F1")
    for idx, row in enumerate(rows, start=1):
        sheet_rows.append(f'<row r="{idx}" ht="{row["h"]}" customHeight="true">')
        for col, value, style in row["cells"]:
            sheet_rows.append(xlsx_cell(idx, col, value, style))
        sheet_rows.append("</row>")
        if idx >= 9:
            merges.append(f"A{idx}:D{idx}")
    merge_xml = f'<mergeCells count="{len(merges)}">' + "".join(f'<mergeCell ref="{m}"/>' for m in merges) + "</mergeCells>"
    sheet_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetPr><outlinePr summaryBelow="false" summaryRight="false"/><pageSetUpPr autoPageBreaks="false"/></sheetPr>
  <dimension ref="A1:F{last_row}"/>
  <sheetViews><sheetView tabSelected="true" workbookViewId="0"/></sheetViews>
  <sheetFormatPr defaultColWidth="10.5" customHeight="true" defaultRowHeight="11.429"/>
  <cols>
    <col min="1" max="1" width="10.5" style="1" customWidth="true"/>
    <col min="2" max="2" width="2.66796875" style="1" customWidth="true"/>
    <col min="3" max="3" width="29.66796875" style="1" customWidth="true"/>
    <col min="4" max="4" width="22.66796875" style="1" customWidth="true"/>
    <col min="5" max="5" width="23" style="1" customWidth="true"/>
    <col min="6" max="6" width="14" style="1" customWidth="true"/>
  </cols>
  <sheetData>{''.join(sheet_rows)}</sheetData>
  {merge_xml}
  <pageMargins left="0.75" right="0.75" top="1" bottom="1" header="0.5" footer="0.5"/>
</worksheet>"""
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="TDSheet" sheetId="1" r:id="rId1"/></sheets></workbook>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"""
    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>"""
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/styles.xml", REPORT_STYLES_XML)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return bio.getvalue()
