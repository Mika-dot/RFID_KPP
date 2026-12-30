"""Authenticated report routes served by the host, independent of HA election."""
from __future__ import annotations

from datetime import datetime
import json
import os
import re
from urllib.parse import parse_qs

from common.efficiency_report import MOSCOW, local_time
from common.passage_export import generate_report_xlsx, report_groups, report_preview_html
from common.report_reserve import MAX_BYTES, encode
from common.report_status import ReportFailure, checking
from web.efficiency_api import job_payload, parse_request

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
API = "/api/efficiency-report"
JOB = re.compile(r"/api/efficiency-report/([lr])([a-zA-Z0-9_-]{32})(/download)?")


def is_report(path):
    return path in {"/reports", "/reports/", "/reports/status", API, "/api/report/preview",
                    "/api/report/download"} or path.startswith(API+"/")


def parse_dates(payload):
    first, last, details = parse_request(payload)
    if last > datetime.now(MOSCOW).date():
        raise ValueError("FutureReportDay")
    return first, last, details


def serve(handler, service, target):
    """The parent Handler checks Basic authentication before dispatch."""
    def reply(data, code=200):
        handler.send_local(encode(data), code=code)

    def error(text, code=400):
        reply(dict(error=text), code)

    def download(name, content):
        if len(content) > MAX_BYTES:
            raise ReportFailure("excel", "limit")
        handler.send_local(content, XLSX, disposition=f'attachment; filename="{name}"')

    path = target.path
    get = handler.command in {"GET", "HEAD"}
    try:
        if path in {"/reports", "/reports/"} and get:
            from gateway.report_ui import page
            return handler.send_local(page(service.status()), "text/html; charset=utf-8")
        if path == "/reports/status" and get:
            return reply(service.status())
        if path == API and handler.command == "POST":
            if (handler.headers.get_content_type() != "application/json"
                    or handler.headers.get("Sec-Fetch-Site") == "cross-site"):
                return error("Нужен запрос из формы отчёта.", 415)
            size = int(handler.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                return error("Некорректный размер запроса.")
            raw = handler.rfile.read(size)
            if len(raw) != size:
                return error("Запрос прерван.")
            payload = json.loads(raw)
            first, last, details = parse_dates(payload)
            local = payload.get("archive_only", False)
            if type(local) is not bool:
                return error("Укажите источник отчёта.")
            jobs = service.local_jobs if local else service.jobs
            token = jobs.start(first, last, details, archive_only=local)
            if token is None:
                return error("Отчёт уже формируется. Дождитесь окончания.", 429)
            return reply(dict(job_id=("r" if local else "l")+token, status="pending"), 202)
        match = JOB.fullmatch(path)
        if get and match:
            mode, token, file = match.groups()
            job = (service.local_jobs if mode == "r" else service.jobs).get(token)
            if job is None:
                return error("Срок хранения отчёта истёк. Сформируйте его заново.", 404)
            if not file:
                return reply(job_payload(job, mode+token))
            if job["status"] != "ready":
                return error(job.get("error", "Отчёт ещё формируется."), 409)
            report = job["report"]
            prefix = "Perimeter_KPI_Reserve" if report["source"]["mode"] == "reserve" else "Perimeter_KPI"
            return download(f'{prefix}_{report["date_from"]}_{report["date_to"]}.xlsx', job["xlsx"])
        if not get or path not in {"/api/report/preview", "/api/report/download"}:
            return error("Неизвестный запрос отчёта.", 404)
        query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
        if any(len(values) != 1 for values in query.values()):
            return error("Проверьте параметры запроса.")
        if path.endswith("/download") and set(query) == {"id"}:
            item = service.passage_file(query["id"][0])
            if not item:
                return error("Сформируйте отчёт проходов заново.", 404)
            return download(*item)
        if set(query)-{"date_from", "date_to", "archive_only"} or query.get("archive_only", ["0"])[0] not in {"0", "1"}:
            return error("Проверьте параметры запроса.")
        first, last, _ = parse_dates({key: value[0] for key, value in query.items()})
        local = query.get("archive_only") == ["1"]
        slot = service.passage_slots[local]
        if not slot.acquire(blocking=False):
            return error("Отчёт проходов уже формируется.", 429)
        try:
            records, source = service.read("passages", first, last, local)
            cached = source["mode"] == "reserve"
            place = os.getenv("KPP_REPORT_PLACE", "ЗМК Южные ворота")
            with checking("preview"):
                for record in records:
                    for key in ("WarehouseDt", "FirstSeen"):
                        if record.get(key):
                            record[key] = local_time(record[key])
                html = report_preview_html(records, first, last, place=place, notice=source["notice"],
                                           images=not cached)
            with checking("excel"):
                xlsx = generate_report_xlsx(records, first, last, place=place, notice=source["notice"])
            if len(xlsx) > MAX_BYTES:
                raise ReportFailure("excel", "limit")
            name = f'RFID_KPP_{"Reserve_" if cached else ""}{first:%Y%m%d}_{last:%Y%m%d}.xlsx'
            if path.endswith("/download"):
                return download(name, xlsx)
            token = service.save_passage(name, xlsx)
            return reply(dict(date_from=first.strftime("%d.%m.%Y"), date_to=last.strftime("%d.%m.%Y"),
                              total_rows=len(records), total_series=len(report_groups(records)),
                              source=source, html=html, download_url="/api/report/download?id="+token))
        finally:
            slot.release()
    except ReportFailure as exc:
        return error(str(exc), 503)
    except (ValueError, TypeError, RecursionError):
        return error("Проверьте параметры и даты. Допустимо до 366 дней по сегодняшний день включительно.")
