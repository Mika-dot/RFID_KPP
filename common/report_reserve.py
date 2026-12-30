"""Portable input set for both host reports. No Flask, ODBC or writer imports.

The host keeps one complete generation, never a mixture of peer mirrors, and
re-runs the original business projections for any covered date range. Reader
input is reduced per day and exact tag *after* comparing each read with 1C.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import json
from uuid import UUID

from common.efficiency_cases import attach_case_analysis
from common.efficiency_diagnostics import reconcile
from common.efficiency_report import (MOSCOW, build_efficiency_report, local_time, series_key,
                                      tag_key, validate_period)
from common.report_status import ReportFailure
from common.warehouse_report import build_report_records

FORMAT = 1
MAX_BYTES = 32 * 1024 * 1024
MAX_DAYS = 93
MAX_READS = 2_000_000


def json_value(value):
    if isinstance(value, datetime):
        return local_time(value).isoformat()
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    raise TypeError("UnsupportedReportValue")


def encode(value):
    raw = json.dumps(value, default=json_value, separators=(",", ":"), ensure_ascii=False,
                     allow_nan=False).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ReportFailure("source", "limit")
    return raw


def bounds(first, last):
    validate_period(first, last)
    return (datetime.combine(first, datetime.min.time()),
            datetime.combine(last + timedelta(days=1), datetime.min.time()))


def dates(first, last):
    return [(first + timedelta(days=i)).isoformat() for i in range((last-first).days+1)]


def compact_inputs(warehouse, registry, events, first, last):
    """Keep 1C history for all warehouse series and all owners of their tags.

    Also keep the passage matching window and named task IDs. In particular
    this is NOT the recent task cache and has no age cutoff for KPI ownership.
    """
    start, end = bounds(first, last)
    series = {series_key(r["SeriesNumber"]) for r in warehouse}
    tags = {tag_key(r["Tag"]) for r in registry if series_key(r["SeriesNumber"]) in series}
    tags.discard("")
    linked = {r["Task1CId"] for r in events if r.get("Task1CId") is not None}
    before, after = start-timedelta(days=1), end+timedelta(days=1)
    tasks = [r for r in registry if r["Id"] in linked or tag_key(r["Tag"]) in tags
             or series_key(r["SeriesNumber"]) in series or (r["Dt"] and before <= local_time(r["Dt"]) < after)]
    return dict(warehouse=warehouse, registry=tasks, events=events)


def reduce_reads(rows, inputs, first, last):
    """Single bounded scan. Do not retain unrelated tags or individual reads."""
    available = {}
    series = {series_key(r["SeriesNumber"]) for r in inputs["warehouse"]}
    for row in inputs["registry"]:
        tag = tag_key(row["Tag"])
        if tag and series_key(row["SeriesNumber"]) in series:
            at = local_time(row["Dt"])
            available[tag] = min(available.get(tag, at), at)
    daily = {day: dict(total=0, first=None, last=None) for day in dates(first, last)}
    evidence, hours = {}, Counter()
    start, end = bounds(first, last)
    for count, (identity, stamp, epc, tid, antenna) in enumerate(rows, 1):
        if count > MAX_READS:
            raise ReportFailure("raw", "limit")
        at = local_time(stamp)
        hours[(at.replace(minute=0, second=0, microsecond=0).isoformat(), str(antenna))] += 1
        if not start <= at < end:
            continue  # The 12h shoulders are activity context only.
        day = at.date().isoformat()
        stats = daily[day]
        stats["total"] += 1
        stats["first"] = min(stats["first"] or at, at)
        stats["last"] = max(stats["last"] or at, at)
        tag = tag_key(epc)+tag_key(tid)
        if tag not in available:
            continue
        key = (day, tag)
        if key not in evidence:
            evidence[key] = dict(Tag=tag, ReadCount=0, FirstRead=at, LastRead=at,
                                 FirstRawId=int(identity), LastRawId=int(identity), FirstEligibleRead=None)
        r = evidence[key]
        r["ReadCount"] += 1
        r["FirstRead"], r["LastRead"] = min(r["FirstRead"], at), max(r["LastRead"], at)
        r["FirstRawId"], r["LastRawId"] = min(r["FirstRawId"], int(identity)), max(r["LastRawId"], int(identity))
        if at >= available[tag]:
            r["FirstEligibleRead"] = min(r["FirstEligibleRead"] or at, at)
    return dict(daily=daily, reads=list(evidence.values()),
                activity=[dict(Hour=h, Antenna=a, ReadCount=n) for (h, a), n in hours.items()])


def check_inputs(data, first, last):
    """Require every day including explicit zero days. No inferred empty streams."""
    if not isinstance(data, dict) or set(data) != {"warehouse", "registry", "events", "reads", "daily", "activity"}:
        raise ReportFailure("reserve", "validation")
    if not isinstance(data["daily"], dict) or set(data["daily"]) != set(dates(first, last)):
        raise ReportFailure("reserve", "validation")
    for key, fields in (
        ("warehouse", {"Id", "Dt", "Tag", "Ids", "SeriesNumber"}),
        ("registry", {"Id", "Dt", "Tag", "Ids", "SeriesNumber"}),
        ("events", {"EventId", "FirstSeen", "LastSeen", "SourceTag", "IsReel", "RfidReadCount", "WarehouseId"}),
        ("reads", {"Tag", "ReadCount", "FirstRead", "LastRead", "FirstRawId", "LastRawId", "FirstEligibleRead"}),
        ("activity", {"Hour", "Antenna", "ReadCount"}),
    ):
        if not isinstance(data[key], list) or not all(isinstance(r, dict) and fields <= r.keys() for r in data[key]):
            raise ReportFailure("reserve", "validation")
    observed = Counter()
    for r in data["activity"]:
        observed[local_time(r["Hour"]).date().isoformat()] += int(r["ReadCount"])
    matched = Counter()
    seen = set()
    for r in data["reads"]:
        a, b = local_time(r["FirstRead"]), local_time(r["LastRead"])
        day = a.date().isoformat()
        key = day, r["Tag"]
        if (key in seen or day not in data["daily"] or a > b or a.date() != b.date()
                or not r["Tag"] or type(r["ReadCount"]) is not int or r["ReadCount"] <= 0):
            raise ReportFailure("reserve", "validation")
        seen.add(key)
        matched[day] += r["ReadCount"]
    for day, stats in data["daily"].items():
        n = stats["total"]
        if (type(n) is not int or not 0 <= matched[day] <= n or n != observed[day]
                or (n == 0 and (stats["first"] is not None or stats["last"] is not None))
                or (n and not (day == local_time(stats["first"]).date().isoformat()
                                == local_time(stats["last"]).date().isoformat()
                                and local_time(stats["first"]) <= local_time(stats["last"])))):
            raise ReportFailure("reserve", "validation")


def archived_efficiency(data, first, last):
    """Compute one cohort over the requested period, never sum daily KPIs."""
    selected = set(dates(first, last))
    stats = [data["daily"][day] for day in selected]
    # Merge tag evidence across days to match the live grouped SQL query.
    rows = {}
    for item in data["reads"]:
        if local_time(item["FirstRead"]).date().isoformat() not in selected:
            continue
        if item["Tag"] not in rows:
            rows[item["Tag"]] = dict(item)
            continue
        row = rows[item["Tag"]]
        row["ReadCount"] += item["ReadCount"]
        for field in ("FirstRead", "FirstRawId", "FirstEligibleRead"):
            if item[field] is not None:
                row[field] = min(row[field] if row[field] is not None else item[field], item[field])
        for field in ("LastRead", "LastRawId"):
            row[field] = max(row[field], item[field])
    report = build_efficiency_report(data["warehouse"], data["registry"], data["events"],
                                     first, last, raw_rows=rows.values())
    report["raw_source"] = dict(raw_reads=sum(s["total"] for s in stats),
                                first_read=min((s["first"] for s in stats if s["total"]), default=None),
                                last_read=max((s["last"] for s in stats if s["total"]), default=None))
    report["events_checked"] = True
    # The reserve does not contain all-time Reader history, delivery traces
    # or machine logs. Do not turn unavailable diagnostics into zeroes.
    report["delivery"] = dict(checked=False)
    report["communications"] = dict(checked=False, complete=False, events=[], intervals=[],
                                    reason="Локальные журналы узлов не входят в резервную копию.")
    start, end = bounds(first, last)
    activity = [r for r in data["activity"]
                if start-timedelta(hours=12) <= local_time(r["Hour"]) < end+timedelta(hours=12)]
    return attach_case_analysis(reconcile(report), activity=activity)


def passages(data, first, last):
    start, end = bounds(first, last)
    before, after = start-timedelta(days=1), end+timedelta(days=1)
    warehouse = [dict(WarehouseId=w["Id"], WarehouseDt=local_time(w["Dt"]), WarehouseTag=w["Tag"],
                      WarehouseDocIds=w["Ids"], WarehouseSeriesNumber=w["SeriesNumber"])
                 for w in data["warehouse"] if start <= local_time(w["Dt"]) < end
                 and w.get("Ids") is not None and str(w.get("SeriesNumber") or "").strip()]
    ids = {w["WarehouseId"] for w in warehouse}
    task_series = {r["Id"]: r["SeriesNumber"] for r in data["registry"]}
    tasks = [dict(t, Dt=local_time(t["Dt"])) for t in data["registry"]
             if t.get("Dt") and before <= local_time(t["Dt"]) < after and tag_key(t.get("Tag"))]
    events = []
    for row in data["events"]:
        if (str(row["IsReel"]).lower() not in {"1", "true"} or int(row["RfidReadCount"] or 0) <= 0
                or row.get("SessionCloseReason") in {"WAREHOUSE_ONLY", "SUPERSEDED_BY_KPP"}):
            continue
        if not (before <= local_time(row["FirstSeen"]) < after or row.get("WarehouseId") in ids):
            continue
        event = dict(row, Task1CSeriesNumber=task_series.get(row.get("Task1CId")))
        for key in ("FirstSeen", "LastSeen", "WarehouseDt", "Task1CDt"):
            if event.get(key):
                event[key] = local_time(event[key])
        events.append(event)
    return build_report_records(warehouse, tasks, events, start, end)
