"""Fixed read-only report operations for the authenticated independent gateway.

Run SQL in a bounded child of the agent, never inside its lease, preflight or
mirror loops. There is no executor identity, writer entry point or query input.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from types import SimpleNamespace

from common.efficiency_report import MOSCOW, validate_period
from common.report_reserve import (FORMAT, MAX_BYTES, MAX_DAYS, bounds, compact_inputs, encode,
                                   passages, reduce_reads)
from common.report_status import ReportFailure, checking

_SLOT = threading.BoundedSemaphore(1)
log = logging.getLogger("perimeter.report-source")


def parse(payload):
    if (not isinstance(payload, dict) or set(payload) != {"kind", "first", "last"}
            or payload["kind"] not in ("efficiency", "passages", "reserve")
            or not all(isinstance(payload[k], str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", payload[k])
                       for k in ("first", "last"))):
        raise ValueError("InvalidReportRequest")
    first, last = date.fromisoformat(payload["first"]), date.fromisoformat(payload["last"])
    validate_period(first, last)
    if payload["kind"] == "reserve" and (last-first).days >= MAX_DAYS:
        raise ValueError("ReportRangeTooLarge")
    return payload["kind"], first, last


def archive_reads(base, inputs, first, last):
    from web.efficiency_api import report_connection, sql_table
    start, end = bounds(first, last)
    table = sql_table(os.getenv("KPP_RFID_TABLE", "dbo.RFID_Tags"))
    destination = os.getenv("RFID_DB_CONNECTION") or base.Config.DB_CONN_STR
    with closing(report_connection(base, destination)) as conn, closing(conn.cursor()) as cursor:
        # One indexed range read including the 25 hourly context buckets.
        cursor.execute(f"SELECT Id,RecordTime,EPC,TID,Antenna FROM {table} "
                       "WHERE RecordTime>=? AND RecordTime<?", start-timedelta(hours=12), end+timedelta(hours=12))
        def rows():
            while True:
                batch = cursor.fetchmany(1000)
                if not batch:
                    return
                yield from batch
        return reduce_reads(rows(), inputs, first, last)


def collect(base, node_id, payload):
    from web.efficiency_api import fetch_efficiency_report, read_inputs
    kind, first, last = parse(payload)
    started = datetime.now(MOSCOW)
    if last > started.date():
        raise ReportFailure("source", "validation")
    if kind == "efficiency":
        result = fetch_efficiency_report(base, first, last)
    else:
        warehouse, registry, events, _ = read_inputs(base, first, last, passages=True)
        with checking("calculation"):
            data = compact_inputs(warehouse, registry, events, first, last)
        if kind == "passages":
            with checking("calculation"):
                result = passages(data, first, last)
        else:
            with checking("raw"):
                data.update(archive_reads(base, data, first, last))
            result = data
    return dict(payload, format=FORMAT, node=node_id, started=started.isoformat(),
                finished=datetime.now(MOSCOW).isoformat(), data=result)


def child():
    import pyodbc
    pyodbc.pooling = False
    payload = json.loads(sys.stdin.buffer.read(4097))
    config = SimpleNamespace(DB_CONN_STR=os.getenv("KPP_WEB_DB_CONNECTION") or os.getenv("RFID_DB_CONNECTION"),
                             TASK_TABLE=os.getenv("KPP_TASK_TABLE", "dbo.RfidTags"))
    status = 0
    try:
        body = encode(collect(SimpleNamespace(Config=config, pyodbc=pyodbc), os.environ["REPORT_NODE"], payload))
    except ReportFailure as exc:
        status = 2
        body = encode(dict(stage=exc.stage, reason=exc.reason))
    except Exception:
        status = 2
        body = encode(dict(stage="source", reason="failed"))
    sys.stdout.buffer.write(body)
    return status


def child_environment(cfg):
    # The child has no HA token, controller SQL, epoch, SDK address or cameras.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
               "LANG", "LC_ALL", "TZ", "LD_LIBRARY_PATH", "ODBCINI", "ODBCSYSINI", "ODBCINSTINI",
               "KPP_WAREHOUSE_TABLE", "KPP_TASK_TABLE", "KPP_EVENT_TABLE", "KPP_STATE_TABLE",
               "KPP_RFID_TABLE", "KPP_REPORT_RFID_LOG_DIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(REPORT_NODE=cfg["node_id"], PYTHONUTF8="1", PERIMETER_HA_STATE_DIR=cfg["state_dir"])
    for destination, dedicated in (("KPP_WEB_DB_CONNECTION", "PERIMETER_REPORT_SQL"),
                                   ("KPP_TASK_CONN_STR", "PERIMETER_REPORT_TASK_SQL"),
                                   ("RFID_DB_CONNECTION", "PERIMETER_REPORT_RAW_SQL")):
        value = os.getenv(dedicated) or os.getenv(destination)
        if value:
            env[destination] = value
    return env


def run(cfg, payload):
    """Called only after control authentication and explicit local enablement."""
    try:
        kind, first, last = parse(payload)
    except (TypeError, ValueError):
        return 400, encode(dict(stage="source", reason="validation"))
    if not _SLOT.acquire(blocking=False):
        return 429, encode(dict(stage="source", reason="busy"))
    try:
        proc = subprocess.run([sys.executable, "-B", "-m", "guardian.report_source"],
                              cwd=Path(__file__).resolve().parents[1], env=child_environment(cfg),
                              input=encode(payload), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=90 if kind == "reserve" else 45, check=False)
        if proc.returncode == 2 and 0 < len(proc.stdout) <= 256:
            failure = json.loads(proc.stdout)
            raise ReportFailure(failure.get("stage"), failure.get("reason"))
        proc.check_returncode()
        if not proc.stdout or len(proc.stdout) > MAX_BYTES:
            raise ReportFailure("source", "limit")
        return 200, proc.stdout
    except Exception as exc:
        error = exc if isinstance(exc, ReportFailure) else ReportFailure(
            "source", "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "failed")
        log.warning("report_read_failed kind=%s first=%s last=%s stage=%s reason=%s",
                    kind, first, last, error.stage, error.reason)
        return 503, encode(dict(stage=error.stage, reason=error.reason))
    finally:
        _SLOT.release()


if __name__ == "__main__":
    raise SystemExit(child())
