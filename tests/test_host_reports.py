"""Real host HTTP, disk generations and calculations with no external SQL."""
import base64
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import zipfile

from common.efficiency_report import MOSCOW
from common.efficiency_xlsx import generate_efficiency_xlsx
from common.report_reserve import (FORMAT, archived_efficiency, check_inputs, compact_inputs, encode,
                                   passages, reduce_reads)
from common.report_status import ReportFailure
from deploy.ha.install_resilience import ready, reports_ready
from gateway.reports import HostReports, Reserve
from gateway.server import Router, create_server, view_route, web_readable
from guardian import report_source
from guardian.net import json_request
from guardian.node import Node
from tests.test_rfid_availability import health
from web import efficiency_api

LAST = datetime.now(MOSCOW).date()
FIRST = LAST - timedelta(days=6)
START = datetime.combine(FIRST, datetime.min.time())
NODES = [dict(id=n, priority=i, url=f"http://{n}:18200", web_url=f"http://{n}:5050")
         for i, n in enumerate(("primary", "second", "third"), 1)]
TAG = "A"*24+"B"*24
OTHER = "C"*24+"D"*24
AUTH = ("test", "example")
TOKEN = "control-test-only"
PERIOD = dict(date_from=FIRST.isoformat(), date_to=LAST.isoformat())
QUERY = "?date_from="+str(FIRST)+"&date_to="+str(LAST)
API = "/api/efficiency-report"


def sample(first=FIRST, last=LAST):
    """Repeated receipt, historical 1C, missing instruction, an excluded MK
    and a transfer between the first and last of several physical reads."""
    def item(identity, series, tag, when):
        return dict(Id=identity, SeriesNumber=series, Tag=tag, Dt=when, Ids=str(identity))
    warehouse = [item(101, "R-001", TAG, START+timedelta(days=1, hours=12)),
                 item(102, "R-001", TAG, START+timedelta(days=2)),
                 item(103, "R-002", OTHER, START+timedelta(hours=12)),
                 item(104, "R-003", None, START+timedelta(days=2)),
                 item(105, "R-004МК", None, START+timedelta(days=2))]
    registry = [item(1, "R-001", TAG, START-timedelta(days=365)),
                item(2, "R-002", OTHER, START+timedelta(hours=10))]
    at = START+timedelta(hours=4)
    events = [dict(EventId=7, FirstSeen=at, LastSeen=at+timedelta(seconds=30),
                   Task1CId=1, SourceTag=TAG, IsReel=True, RfidReadCount=2, WarehouseId=101,
                   FinalDirection="OUT", SessionCloseReason="IDLE", VideoEventId=22)]
    raw = [(i, START+timedelta(hours=h), tag[:24], tag[24:], "1")
           for i, (h, tag) in enumerate(((4, TAG), (5, TAG), (8, OTHER), (10.5, OTHER),
                                         (11, OTHER), (35, TAG), (50, "UNRELATED")), 1)]
    data = compact_inputs(warehouse, registry, events, first, last)
    data.update(reduce_reads(raw, data, first, last))
    return json.loads(encode(data))


def envelope(kind="reserve", node="second", data=None, ago=5, first=FIRST, last=LAST):
    stamp = datetime.now(MOSCOW)-timedelta(seconds=ago)
    return dict(kind=kind, first=str(first), last=str(last), format=FORMAT, node=node,
                started=stamp.isoformat(), finished=stamp.isoformat(), data=data if data is not None else sample())


class Peers:
    def __init__(self):
        self.online = {"second"}
        self.active = None
        self.calls = []
        self.failure = None

    def __call__(self, url, token, body=None, **kw):
        assert token == TOKEN
        node = urlsplit(url).hostname
        self.calls.append((url, body))
        if node not in self.online:
            raise TimeoutError("private connection detail")
        if url.endswith("/status"):
            return 200, dict(node=node, active=node == self.active, healthy=False, faulted=False,
                             sample_age=1, epoch=9, services=health(), report_reads_enabled=True,
                             fencing_protocol=2, operator_maintenance=False)
        assert url.endswith("/reports/read")
        if self.failure:
            return 503, self.failure
        first, last = (datetime.fromisoformat(body[k]).date() for k in ("first", "last"))
        data = sample(first, last)
        if body["kind"] == "efficiency":
            data = archived_efficiency(data, first, last)
        elif body["kind"] == "passages":
            data = passages(data, first, last)
        return 200, json.loads(encode(envelope(body["kind"], node, data, first=first, last=last)))


class ProjectionTests(unittest.TestCase):
    def test_exact_eligibility_and_one_cohort_for_the_entire_period(self):
        data = sample()
        check_inputs(data, FIRST, LAST)
        report = archived_efficiency(data, FIRST, LAST)
        self.assertEqual(report["totals"]["total"], 3)
        self.assertEqual(report["totals"]["detected"], 2)
        self.assertEqual(report["duplicate_warehouse_rows"], 1)
        self.assertEqual(report["excluded_mk"], 1)
        self.assertEqual(report["raw_source"]["raw_reads"], 7)
        self.assertEqual(report["raw_stats"]["matched_reads"], 6)
        self.assertEqual(report["processing_coverage"]["received"], 2)
        self.assertEqual(report["processing_coverage"]["recognized"], 1)
        self.assertEqual(report["accountability"]["no_instruction"], 1)
        late = next(d for d in report["details"] if d["series"] == "R-002")
        self.assertEqual(late["control"]["first_eligible_read"], (START+timedelta(hours=10.5)).isoformat())
        self.assertFalse(report["case_sources"]["raw_checked"])
        self.assertFalse(report["communications"]["checked"])
        self.assertFalse(report["delivery"]["checked"])
        self.assertTrue(zipfile.is_zipfile(BytesIO(generate_efficiency_xlsx(report, True))))

    def test_new_range_without_requery_keeps_links_and_recomputes_denominator(self):
        data = sample()
        day = FIRST + timedelta(days=1)
        report = archived_efficiency(data, day, day)
        self.assertEqual(report["totals"]["total"], 1)
        self.assertEqual(report["processing_coverage"]["received"], 1)
        self.assertEqual(report["processing_coverage"]["recognized"], 0)
        self.assertEqual(report["raw_source"]["raw_reads"], 1)
        records = passages(data, day, day)
        self.assertEqual([r["EventId"] for r in records], [7])  # persisted >24h link
        self.assertEqual(records[0]["Task1CSeriesNumber"], "R-001")
        self.assertEqual(len(passages(data, FIRST, LAST)), 5)

    def test_ambiguity_outside_cohort_is_not_filtered_and_no_tag_prefix_matches(self):
        data = sample()
        data["registry"].append(dict(data["registry"][0], Id=300, SeriesNumber="NOT-IN-WAREHOUSE"))
        inputs = compact_inputs(data["warehouse"], data["registry"], data["events"], FIRST, LAST)
        self.assertEqual(len(inputs["registry"]), 3)
        data.update(inputs)
        r = archived_efficiency(data, FIRST, LAST)
        self.assertEqual(r["totals"]["detected"], 1)
        reduced = reduce_reads([(1, START, TAG[:24], "F"*24, 1)], data, FIRST, LAST)
        self.assertEqual(reduced["reads"], [])
        self.assertEqual(reduced["daily"][str(FIRST)]["total"], 1)

    def test_explicit_zero_day_is_distinct_from_missing_input(self):
        self.assertEqual(archived_efficiency(sample(), LAST, LAST)["raw_source"]["raw_reads"], 0)
        for key in ("events", "registry", "warehouse", "activity", "daily", "reads"):
            data = sample()
            del data[key]
            with self.assertRaises(ReportFailure):
                check_inputs(data, FIRST, LAST)
        data = sample()
        del data["daily"][str(LAST)]
        with self.assertRaises(ReportFailure):
            check_inputs(data, FIRST, LAST)

    def test_corruption_interruption_source_regression_and_atomic_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            reserve = Reserve(tmp, ["second"])
            good = envelope(ago=30)
            reserve.commit(good)
            with patch("gateway.reports.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    reserve.commit(envelope())
            self.assertEqual(Reserve(tmp, ["second"]).current, good)
            for change in ("node", "old", "missing", "inconsistent", "empty"):
                bad = envelope()
                if change == "node":
                    bad["node"] = "alien"
                elif change == "old":
                    bad = envelope(ago=100)
                elif change == "missing":
                    del bad["data"]["daily"][str(FIRST)]
                elif change == "inconsistent":
                    bad["data"]["daily"][str(FIRST)]["total"] += 1
                else:
                    bad["data"].update(reduce_reads([], bad["data"], FIRST, LAST))
                with self.subTest(change=change), self.assertRaises(ReportFailure):
                    reserve.commit(bad)
                self.assertEqual(reserve.current, good)
            reserve.commit(envelope())
            if os.name == "posix":
                self.assertTrue(all(path.stat().st_mode & 0o077 == 0 for path in reserve.paths))
            reserve.paths[reserve.slot].write_bytes(b"truncated")
            self.assertEqual(Reserve(tmp, ["second"]).current, good)

    def test_report_child_has_no_controller_identity_or_arbitrary_query(self):
        cfg = dict(node_id="second", state_dir="/unused")
        with patch.dict(os.environ, {"PERIMETER_HA_TOKEN":"test", "PERIMETER_HA_SQL":"control",
                                     "KPP_WEB_DB_CONNECTION":"web", "PERIMETER_REPORT_SQL":"readonly",
                                     "PERIMETER_HA_EPOCH":"22", "RFID_READER_IP":"device"}, clear=True):
            env = report_source.child_environment(cfg)
        self.assertEqual(env["KPP_WEB_DB_CONNECTION"], "readonly")
        for key in ("PERIMETER_HA_TOKEN", "PERIMETER_HA_SQL", "PERIMETER_HA_EPOCH", "RFID_READER_IP"):
            self.assertNotIn(key, env)
        for invalid in (dict(kind="sql"), dict(kind="reserve", first=str(FIRST), last=str(LAST), query="x"),
                        dict(kind="reserve", first=str(FIRST-timedelta(days=100)), last=str(LAST))):
            with patch("guardian.report_source.subprocess.run") as run:
                self.assertEqual(report_source.run(cfg, invalid)[0], 400)
                run.assert_not_called()

    def test_lock_retry_discards_partial_rows_and_other_errors_not_retried(self):
        first, second = Mock(), Mock()
        first.description = second.description = [("Id",)]
        first.fetchmany.side_effect = [[(111,)], RuntimeError("42000", "(1222)")]
        second.fetchmany.side_effect = [[(2,)], []]
        conn = Mock()
        conn.cursor.side_effect = [first, second]
        with patch.object(efficiency_api.time, "sleep"):
            self.assertEqual(efficiency_api.read_rows(conn, "SELECT Id", (), 10), [dict(Id=2)])
        first.close.assert_called_once()
        second.close.assert_called_once()
        conn = Mock()
        conn.cursor.return_value.execute.side_effect = RuntimeError("42S22", "private")
        with self.assertRaises(RuntimeError):
            efficiency_api.read_rows(conn, "SELECT Id", (), 10)
        self.assertEqual(conn.cursor.call_count, 1)


def start(test, server):
    thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.02), daemon=True)
    thread.start()
    test.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(2)))
    return "http://127.0.0.1:"+str(server.server_port)


class HostHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.peers = Peers()
        self.store = Mock()
        self.store.lease.side_effect = TimeoutError("no quorum")
        self.router = Router(NODES, self.store, TOKEN, self.peers)
        self.restart()

    def restart(self):
        self.reports = HostReports(NODES, TOKEN, self.directory, days=7, request=self.peers)
        self.url = start(self, create_server(self.router, "127.0.0.1", 0, AUTH, release="a"*40, reports=self.reports))

    def fetch(self, path, body=None, *, auth=True, method=None, extra=None):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Basic "+base64.b64encode(":".join(AUTH).encode()).decode()
        headers.update(extra or {})
        req = Request(self.url+path, data=encode(body) if body is not None else None,
                      headers=headers, method=method)
        try:
            response = urlopen(req, timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            self.assertNotIn(TOKEN.encode(), raw)
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))
            return response.status, raw, response.headers

    def get_json(self, path, body=None, code=200, **kw):
        status, raw, _ = self.fetch(path, body, **kw)
        self.assertEqual(status, code, raw[:220])
        return json.loads(raw)

    def report(self, **kw):
        token = self.get_json(API, dict(PERIOD, **kw), 202)["job_id"]
        path = API+"/"+token
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            response = self.get_json(path)
            if response["status"] != "pending":
                return path, response
            time.sleep(.01)
        self.fail("job timed out")

    def verify_xlsx(self, path, marker):
        status, raw, headers = self.fetch(path)
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn(marker, archive.read("xl/worksheets/sheet1.xml").decode())
        return raw

    def test_independent_health_for_installation_and_stale_copy(self):
        port = urlsplit(self.url).port
        self.assertFalse(reports_ready(port, "a"*40))
        self.assertFalse(ready(port))
        self.assertEqual(self.fetch("/health/reports", auth=False)[0], 503)
        self.reports.reserve.commit(envelope())
        self.peers.online.clear()
        self.assertFalse(self.reports.refresh())
        self.assertTrue(reports_ready(port, "a"*40))
        self.assertFalse(reports_ready(port, "b"*40))
        self.assertFalse(ready(port))
        status = self.get_json("/health/reports", auth=False)
        self.assertTrue(status["stale"])
        self.assertEqual(set(status), {"status", "configured", "stale", "release_sha"})

    def test_only_one_degraded_standby_no_lease_can_serve_reports(self):
        self.assertEqual(self.fetch("/health/live")[0], 200)
        self.assertEqual(self.fetch("/health/ready")[0], 503)
        self.store.lease.reset_mock()
        body = self.fetch("/reports")[1].decode()
        self.assertIn("Отчёт эффективности", body)
        self.assertIn("Отчёт проходов", body)
        self.assertNotIn("http-equiv='refresh'", body)
        path, report = self.report(include_details=True)
        self.assertEqual(report["status"], "ready", report.get("error"))
        self.assertEqual(report["source"]["mode"], "live")
        self.assertEqual(report["source"]["node"], "second")
        self.assertEqual(report["totals"]["total"], 3)
        self.assertIn("Данные из БД", report["email"]["text"])
        self.assertEqual(self.get_json(path)["download_url"], path+"/download")
        passage = self.get_json("/api/report/preview"+QUERY)
        self.assertEqual(passage["total_rows"], 5)
        self.peers.online.clear()  # even the last provider disappears after preview
        self.verify_xlsx(report["download_url"], "Данные из БД")
        self.verify_xlsx(passage["download_url"], "Данные из БД")
        self.store.lease.assert_not_called()
        self.assertFalse(any("demote" in url for url, _ in self.peers.calls))

    def test_all_nodes_lost_reboot_host_and_build_both_reports_for_new_period(self):
        self.assertTrue(self.reports.refresh())
        self.peers.online.clear()
        self.assertFalse(self.reports.refresh())
        self.restart()
        root = self.fetch("/")[1].decode()
        self.assertIn("Основной экран временно недоступен", root)
        self.assertIn(TAG, root)
        self.assertIn("Копия на шлюзе", root)
        self.assertTrue(self.get_json("/reports/status")["available"])
        _, report = self.report()
        self.assertEqual(report["status"], "ready", report.get("error"))
        self.assertEqual(report["source"]["mode"], "reserve")
        self.assertEqual(report["source"]["failure"]["reason"], "offline")
        for text in (report["html"], report["email"]["text"], report["email"]["html"], report["methodology"]):
            self.assertIn("Резервная копия", text)
            self.assertIn("МСК", text)
        self.assertIn("резервная копия", report["email"]["subject"])
        self.verify_xlsx(report["download_url"], "Резервная копия")
        calls = len(self.peers.calls)
        _, sub = self.report(date_from=str(FIRST+timedelta(days=1)), date_to=str(FIRST+timedelta(days=1)),
                             archive_only=True, include_details=False)
        self.assertEqual(sub["totals"]["total"], 1)
        self.assertEqual(sub["software_kpi"]["recognized"], 0)
        passage = self.get_json("/api/report/preview"+QUERY+"&archive_only=1")
        self.assertIn("Резервная копия", passage["html"])
        self.assertNotIn("/api/image/", passage["html"])
        self.verify_xlsx(passage["download_url"], "Резервная копия")
        self.assertEqual(len(self.peers.calls), calls)

    def test_outage_and_partial_coverage_do_not_manufacture_zeroes(self):
        self.peers.online.clear()
        _, error = self.report()
        self.assertIn("копии", error["error"])
        self.reports.reserve.commit(envelope())
        path, error = self.report(date_from=str(FIRST-timedelta(days=1)))
        self.assertIn("доступен период", error["error"])
        self.assertEqual(error["status"], "error")
        self.assertNotIn("totals", error)
        self.assertEqual(self.fetch(path+"/download")[0], 409)
        self.assertEqual(self.fetch("/api/report/preview"+QUERY.replace(str(FIRST), "2001-01-01"))[0], 400)

    def test_sql_failure_shows_stage_without_private_details(self):
        self.peers.failure = dict(stage="raw", reason="lock", private="SECRET")
        _, error = self.report()
        self.assertIn("Чтения RFID", error["error"])
        self.assertIn("блокировки", error["error"])
        self.assertNotIn("SECRET", str(error))
        self.reports.reserve.commit(envelope())
        _, result = self.report()
        self.assertEqual(result["source"]["failure"], dict(stage="raw", reason="lock"))
        self.assertIn("Чтения RFID", result["html"])
        self.assertNotIn("SECRET", str(result))

    def test_authentication_covers_all_routes_and_jobs(self):
        with self.assertRaises(ValueError):
            create_server(self.router, port=0, reports=self.reports)
        for path, body in (("/", None), ("/reports", None), ("/reports/status", None), (API, PERIOD),
                           (API+"/token/download", None), ("/api/report/preview"+QUERY, None),
                           ("/api/report/download"+QUERY, None)):
            with self.subTest(path=path):
                code, raw, headers = self.fetch(path, body, auth=False)
                self.assertEqual((401, b""), (code, raw))
                self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertFalse(self.peers.calls)
        self.assertEqual(self.fetch(API, PERIOD, extra={"Sec-Fetch-Site":"cross-site"})[0], 415)
        self.assertEqual(self.fetch(API, dict(PERIOD, archive_only="true"))[0], 400)
        self.assertEqual(self.fetch(API, dict(PERIOD, include_details=None))[0], 400)
        self.assertEqual(self.fetch("/api/report/preview"+QUERY+"&date_to="+str(LAST))[0], 400)
        self.assertFalse(self.peers.calls)

    def test_explicit_reserve_still_works_while_live_job_is_blocked(self):
        self.reports.reserve.commit(envelope())
        entered, release = threading.Event(), threading.Event()
        def blocked(*args):
            entered.set()
            release.wait(3)
            raise TimeoutError()
        self.reports.jobs.loader = blocked
        self.get_json(API, PERIOD, 202)
        try:
            self.assertTrue(entered.wait(.5))
            self.get_json(API, PERIOD, 429)
            _, cached = self.report(archive_only=True)
            self.assertEqual(cached["status"], "ready")
        finally:
            release.set()

    def test_degraded_owner_read_route_requires_live_web_database_and_epoch(self):
        self.peers.active = "second"
        self.store.lease.side_effect = None
        self.store.lease.return_value = dict(owner="second", epoch=9, enabled=True, valid=True)
        with self.assertRaises(RuntimeError):
            self.router.resolve()
        view = {}
        self.assertEqual(self.router.resolve(view=view)[1], ("second", 9))
        self.assertTrue(view["degraded"])
        for method, path in (("GET", "/"), ("GET", "/api/events"), ("GET", "/api/event/34"),
                             ("POST", API), ("GET", "/api/image/42")):
            self.assertTrue(view_route(method, path))
        for method, path in (("GET", "/health/ready"), ("POST", "/api/assistant"),
                             ("POST", "/api/events"), ("GET", "/api/other")):
            self.assertFalse(view_route(method, path))
        for key in ("database", "web_port"):
            sample = health()
            sample["WebDashboard"]["detail"]["dependencies"][key].update(status="unavailable")
            self.assertFalse(web_readable(dict(healthy=False, faulted=False, services=sample)))
        self.store.lease.return_value["epoch"] += 1
        with self.assertRaises(RuntimeError):
            self.router.resolve(view={})


class GuardianReportTests(unittest.TestCase):
    def setUp(self):
        node = Node.__new__(Node)
        self.node = node
        node.cfg = dict(node_id="second", state_dir="/unused", listen="127.0.0.1", port=0)
        node.stop = threading.Event()
        node.maintenance = node.operator_maintenance = False
        self.payload = dict(kind="efficiency", first=str(FIRST), last=str(LAST))
        self.url = start(self, node.server()) + "/reports/read"

    @patch.dict(os.environ, {"PERIMETER_HA_TOKEN":TOKEN})
    def test_control_endpoint_is_opt_in_authorized_and_honors_maintenance(self):
        with patch.object(report_source, "run", return_value=(200, b'{"ok":true}')) as run:
            self.assertEqual(json_request(self.url, None, self.payload)[0], 401)
            self.assertEqual(json_request(self.url, TOKEN, self.payload)[0], 404)
            self.node.cfg["fallback_enabled"] = True
            self.node.cfg["report_reads_enabled"] = False
            self.assertEqual(json_request(self.url, TOKEN, self.payload)[0], 404)
            del self.node.cfg["report_reads_enabled"]
            self.node.operator_maintenance = True
            self.assertEqual(json_request(self.url, TOKEN, self.payload)[0], 503)
            run.assert_not_called()
            self.node.operator_maintenance = False
            self.assertEqual(json_request(self.url, TOKEN, self.payload), (200, {"ok":True}))
            run.assert_called_once_with(self.node.cfg, self.payload)

    def test_child_without_any_connection_cannot_report_success_or_expose_env(self):
        private = {k:v for k,v in os.environ.items()
                   if k.upper() in {"PATH", "WINDIR", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE"}}
        with patch.dict(os.environ, {**private, "PERIMETER_HA_TOKEN":TOKEN}, clear=True):
            code, raw = report_source.run(self.node.cfg, self.payload)
        self.assertEqual(code, 503)
        self.assertNotIn(TOKEN.encode(), raw)
        self.assertEqual(set(json.loads(raw)), {"stage", "reason"})

    def test_sql_child_selects_only_required_tables_and_passages_need_no_reader(self):
        data = sample()
        rows = [(1, START+timedelta(hours=1), TAG[:24], TAG[24:], "1")]
        connections = []
        class Cursor:
            def __init__(self, destination):
                self.destination = destination
                self.batch = []
            def execute(self, query, *params):
                if query.startswith("SET "):
                    return
                assert query.lstrip().startswith("SELECT ")
                assert query.count("?") == len(params)
                if self.destination == "raw":
                    assert "dbo.RFID_Tags" in query
                    self.batch = rows
                    return
                if self.destination == "events":
                    assert "dbo.KPP_ReelEvents" in query
                    batch = data["events"]
                else:
                    assert self.destination == "tasks"
                    batch = data["warehouse" if "dbo.Warehouse" in query else "registry"]
                self.description = [(key,) for key in batch[0]]
                self.batch = [tuple(row[k[0]] for k in self.description) for row in batch]
            def fetchmany(self, size):
                batch, self.batch = self.batch[:size], self.batch[size:]
                return batch
            def close(self):
                pass
        def connect(destination, **kwargs):
            self.assertEqual(kwargs, dict(timeout=5, autocommit=True, readonly=True))
            conn = SimpleNamespace(cursor=lambda: Cursor(destination), close=Mock())
            connections.append((destination, conn))
            return conn
        base = SimpleNamespace(Config=SimpleNamespace(TASK_TABLE="dbo.RfidTags", DB_CONN_STR="events"),
                               pyodbc=SimpleNamespace(connect=connect))
        with patch.dict(os.environ, {"KPP_TASK_CONN_STR":"tasks", "RFID_DB_CONNECTION":"raw"}, clear=True):
            got = report_source.collect(base, "second", dict(self.payload, kind="passages"))
            self.assertEqual(len(got["data"]), 5)
            self.assertEqual([dest for dest, _ in connections], ["tasks", "events"])
            saved = report_source.collect(base, "second", dict(self.payload, kind="reserve"))
            self.assertEqual([dest for dest, _ in connections[2:]], ["tasks", "events", "raw"])
            for _, conn in connections:
                conn.close.assert_called_once()
            check_inputs(json.loads(encode(saved))["data"], FIRST, LAST)
            self.assertEqual(saved["data"]["reads"][0]["ReadCount"], 1)

    def test_sql_exception_does_not_leak_into_error_or_log(self):
        for state, native, reason in (("42000", "(1222)", "lock"), ("42S22", "", "schema"),
                                      ("HYT00", "", "timeout"), ("08001", "", "connection")):
            base = SimpleNamespace(Config=SimpleNamespace(TASK_TABLE="dbo.RfidTags", DB_CONN_STR="events"),
                                   pyodbc=SimpleNamespace(connect=Mock(side_effect=RuntimeError(
                                       state, "UID=SECRET;PWD=SECRET "+native))))
            with self.subTest(state=state), self.assertLogs("perimeter.efficiency-report", "WARNING") as logs:
                with self.assertRaises(ReportFailure) as error:
                    report_source.collect(base, "second", self.payload)
                self.assertEqual(error.exception.stage, "warehouse")
                self.assertEqual(error.exception.reason, reason)
                self.assertNotIn("SECRET", str(error.exception)+str(logs.output))
