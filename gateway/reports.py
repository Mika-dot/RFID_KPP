"""Independent gateway report service. Only credentials on this host are
the existing Guardian bearer and browser authentication. No SQL driver."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import gzip
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import secrets
import time

from common.efficiency_report import MOSCOW, VERSION
from common.report_reserve import (FORMAT, MAX_BYTES, MAX_DAYS, archived_efficiency, check_inputs,
                                   encode, passages)
from common.report_status import ReportFailure, checking
from guardian.net import json_request
from web.efficiency_api import ReportJobs

log = logging.getLogger("perimeter.gateway.reports")


def validate(reply, node, request, *, stored=False):
    if (not isinstance(reply, dict) or reply.get("node") != node or reply.get("format") != FORMAT
            or not all(reply.get(k) == v for k, v in request.items())):
        raise ReportFailure("source", "validation")
    start, end = (datetime.fromisoformat(reply[k]) for k in ("started", "finished"))
    now = datetime.now(MOSCOW)
    if (not start.tzinfo or not end.tzinfo or end < start or end > now+timedelta(minutes=2)
            or (not stored and start < now-timedelta(minutes=5))):
        raise ReportFailure("source", "validation")
    first, last = date.fromisoformat(reply["first"]), date.fromisoformat(reply["last"])
    data = reply["data"]
    if reply["kind"] == "reserve":
        if not 0 <= (last-first).days < MAX_DAYS or last > start.astimezone(MOSCOW).date():
            raise ReportFailure("reserve", "validation")
        check_inputs(data, first, last)
    elif reply["kind"] == "efficiency":
        if (not isinstance(data, dict) or data.get("date_from") != reply["first"]
                or data.get("date_to") != reply["last"] or data.get("version") != VERSION
                or data.get("raw_checked") is not True or data.get("events_checked") is not True
                or not isinstance(data.get("raw_source"), dict) or not isinstance(data.get("totals"), dict)):
            raise ReportFailure("source", "validation")
    elif not isinstance(data, list) or not all(isinstance(row, dict) and "FirstSeen" in row for row in data):
        raise ReportFailure("source", "validation")


def source_info(reply, failure=None):
    cached = reply["kind"] == "reserve"
    at = datetime.fromisoformat(reply["started"]).astimezone(MOSCOW)
    origin = "Резервная копия на шлюзе" if cached else "Данные из БД"
    notice = f"{origin} · {reply['node']} · начало чтения {at:%d.%m.%Y %H:%M:%S} МСК."
    if failure:
        notice = str(failure) + " " + notice
    if cached:
        notice += " Изменения после среза не учтены. Журналы и история вне копии не проверены."
    return dict(mode="reserve" if cached else "live", node=reply["node"], as_of=reply["started"],
                finished=reply["finished"], notice=notice,
                failure=dict(stage=failure.stage, reason=failure.reason) if failure else None)


class Reserve:
    """Two private, atomic generations. An interrupted update never appends
    to a published file or removes the most recent validated generation."""
    def __init__(self, path, node_ids):
        self.path = Path(path)
        self.node_ids = set(node_ids)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (self.path.is_symlink() or not self.path.is_dir()
                or (os.name == "posix" and (self.path.stat().st_mode & 0o077
                                            or self.path.stat().st_uid != os.getuid()))):
            raise ValueError("PrivateReportDirectoryRequired")
        self.paths = [self.path / f"reports-{i}.json.gz" for i in range(2)]
        self.lock = threading.Lock()
        self.current = None
        self.slot = None
        for slot, location in enumerate(self.paths):
            if not location.exists():
                continue
            try:
                if location.is_symlink() or (os.name == "posix" and location.stat().st_mode & 0o077):
                    raise ValueError("PrivateReportFileRequired")
                with gzip.open(location, "rb") as f:
                    raw = f.read(MAX_BYTES+1)
                if len(raw) > MAX_BYTES:
                    raise ValueError("OversizedReserve")
                reply = json.loads(raw)
                self.verify(reply)
                if not self.current or self.newer(reply):
                    self.current, self.slot = reply, slot
            except Exception as exc:
                log.warning("report_generation_unusable slot=%d error_class=%s", slot, type(exc).__name__)

    def newer(self, reply):
        return datetime.fromisoformat(reply["started"]) > datetime.fromisoformat(self.current["started"])

    def verify(self, reply):
        if reply.get("node") not in self.node_ids:
            raise ReportFailure("reserve", "validation")
        validate(reply, reply["node"], dict(kind="reserve"), stored=True)
        first, last = date.fromisoformat(reply["first"]), date.fromisoformat(reply["last"])
        # Exercise both projections before replacing the previous known-good copy.
        archived_efficiency(reply["data"], first, last)
        passages(reply["data"], first, last)

    def commit(self, reply):
        with self.lock:
            self.verify(reply)
            if self.current:
                if not self.newer(reply):
                    raise ReportFailure("reserve", "validation")
                # The Reader journal is append-only. A missing overlap is not
                # evidence of a zero day (e.g. a restored or wrong database).
                previous = self.current["data"]["daily"]
                if any(day in previous and row["total"] < previous[day]["total"]
                       for day, row in reply["data"]["daily"].items()):
                    raise ReportFailure("raw", "validation")
            slot = 1 if self.slot == 0 else 0
            blob = gzip.compress(encode(reply), compresslevel=3)
            fd, tmp = tempfile.mkstemp(prefix=".reports-", dir=self.path)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(blob)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(tmp, self.paths[slot])
                if os.name == "posix":
                    directory = os.open(self.path, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                self.current, self.slot = reply, slot
            finally:
                Path(tmp).unlink(missing_ok=True)

    def get(self, first, last, failure):
        current = self.current
        if not current:
            raise ReserveUnavailable(failure, None)
        if not (current["first"] <= first.isoformat() <= last.isoformat() <= current["last"]):
            raise ReserveUnavailable(failure, current)
        return current


class ReserveUnavailable(ReportFailure):
    def __init__(self, failure, current):
        super().__init__(failure.stage if failure else "reserve", failure.reason if failure else "validation")
        if current:
            start, end = (date.fromisoformat(current[key]) for key in ("first", "last"))
            message = f"В копии доступен период {start:%d.%m.%Y} – {end:%d.%m.%Y}. Выберите даты внутри него."
        else:
            message = "Первой проверенной копии на шлюзе ещё нет."
        self.args = ((str(failure)+" " if failure else "")+message,)


class HostReports:
    def __init__(self, nodes, token, directory, *, days=31, refresh_sec=900, request=json_request):
        if (type(days) is not int or not 1 <= days <= MAX_DAYS or type(refresh_sec) is not int
                or not 300 <= refresh_sec <= 86400):
            raise ValueError("InvalidReportReserveSchedule")
        self.nodes, self.token, self.request = nodes, token, request
        self.reserve = Reserve(directory, (n["id"] for n in nodes))
        self.days, self.refresh_sec = days, refresh_sec
        self.stop = threading.Event()
        self.last_error = None
        self.jobs = ReportJobs(self.efficiency, max_jobs=4)
        # A slow live job must never block the explicitly requested local copy.
        self.local_jobs = ReportJobs(self.efficiency, max_jobs=4)
        self.passage_slots = {mode: threading.BoundedSemaphore(1) for mode in (False, True)}
        self.files = {}
        self.files_lock = threading.Lock()

    def save_passage(self, name, xlsx):
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.files_lock:
            self.files = {k: v for k, v in self.files.items() if v[0] > now}
            while len(self.files) >= 4:
                del self.files[next(iter(self.files))]
            self.files[token] = (now+900, name, xlsx)
        return token

    def passage_file(self, token):
        with self.files_lock:
            item = self.files.get(token)
            if item and item[0] > time.monotonic():
                return item[1:]
            self.files.pop(token, None)
        return None

    def providers(self, background):
        def probe(node):
            try:
                code, status = self.request(node["url"].rstrip("/")+"/status", self.token, timeout=1.5)
                if (code == 200 and status.get("node") == node["id"] and status.get("fencing_protocol") == 2
                        and status.get("report_reads_enabled") is True
                        and status.get("operator_maintenance") is False):
                    return status.get("active") is True, node
            except Exception:
                pass
            return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            available = [r for r in pool.map(probe, self.nodes) if r]
        # An operational reader log is most useful on the active node.
        # Scheduled snapshots prefer a standby to limit work on that machine.
        return [r[1] for r in sorted(available, key=lambda r: r[0] == background)]

    def fetch(self, kind, first, last):
        payload = dict(kind=kind, first=first.isoformat(), last=last.isoformat())
        failure = ReportFailure("source", "offline")
        for node in self.providers(kind == "reserve"):
            try:
                code, reply = self.request(node["url"].rstrip("/")+"/reports/read", self.token,
                                           body=payload, timeout=95 if kind == "reserve" else 50,
                                           max_bytes=MAX_BYTES)
                if code != 200:
                    raise ReportFailure(reply.get("stage"), reply.get("reason"))
                validate(reply, node["id"], payload)
                return reply
            except Exception as exc:
                error = exc if isinstance(exc, ReportFailure) else ReportFailure(
                    "source", "timeout" if isinstance(exc, TimeoutError) else "failed")
                if failure.stage == "source" or error.stage != "source":
                    failure = error
                log.warning("report_provider_failed node=%s stage=%s reason=%s", node["id"], error.stage, error.reason)
        raise failure

    def refresh(self):
        today = datetime.now(MOSCOW).date()
        try:
            self.reserve.commit(self.fetch("reserve", today-timedelta(days=self.days-1), today))
            self.last_error = None
            return True
        except Exception as exc:
            # Do not keep a traceback (it may retain large result sets and configuration).
            self.last_error = (ReportFailure(exc.stage, exc.reason) if isinstance(exc, ReportFailure)
                               else ReportFailure("reserve", "storage" if isinstance(exc, OSError) else "validation"))
            log.warning("report_refresh_failed stage=%s reason=%s", self.last_error.stage, self.last_error.reason)
            return False

    def run(self):
        while not self.stop.is_set():
            success = self.refresh()
            self.stop.wait(self.refresh_sec if success else min(300, self.refresh_sec))

    def status(self):
        current = self.reserve.current
        age = max(0, int((datetime.now(MOSCOW)-datetime.fromisoformat(current["started"])).total_seconds())) if current else None
        return dict(available=current is not None, age_sec=age,
                    stale=age is None or age > 2*self.refresh_sec or bool(self.last_error), refresh_error=str(self.last_error) if self.last_error else None,
                    first=current["first"] if current else None, last=current["last"] if current else None,
                    as_of=current["started"] if current else None)

    def read(self, kind, first, last, archive_only=False):
        failure = None
        if not archive_only:
            try:
                reply = self.fetch(kind, first, last)
                return reply["data"], source_info(reply)
            except ReportFailure as exc:
                failure = exc
        reply = self.reserve.get(first, last, failure)
        with checking("calculation"):
            project = archived_efficiency if kind == "efficiency" else passages
            return project(reply["data"], first, last), source_info(reply, failure)

    def efficiency(self, first, last, *, archive_only=False):
        report, source = self.read("efficiency", first, last, archive_only)
        return dict(report, source=source)
