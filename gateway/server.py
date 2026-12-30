from __future__ import annotations

import argparse
import base64
import hmac
import html
import http.client
import json
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor

from guardian.net import json_request
from common.replicated_ingest import validate_peers

MAX_RESPONSE = 32 * 1024 * 1024
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade"}
REQUEST_HEADERS = {"authorization", "cookie", "content-type", "accept", "accept-language", "user-agent", "if-none-match", "if-modified-since", "range"}


def view_route(method, path):
    if method == "POST":
        return path == "/api/efficiency-report"
    return method in {"GET", "HEAD"} and (
        path in {"/", "/api/runtime", "/api/summary", "/api/charts", "/api/warnings",
                 "/api/events", "/api/report/preview", "/api/report/download", "/favicon.ico"}
        or re.fullmatch(r"/api/(?:image|event)/[0-9]+|/api/efficiency-report/[a-zA-Z0-9_-]+(?:/download)?", path)
        is not None)


def web_readable(status):
    """A red upstream peer need not prevent this owner's own read-only UI."""
    web = (status.get("services") or {}).get("WebDashboard") or {}
    detail = web.get("detail") or {}
    deps = detail.get("dependencies") or {}
    if (status.get("healthy") is not False or status.get("faulted") is not False
            or detail.get("service") != "Perimeter.WebDashboard" or detail.get("fatal") is not False
            or not {"database", "web_port", "aggregator"} <= deps.keys()):
        return False
    bad = {name for name, value in deps.items() if value.get("status") != "ok"}
    if not bad:
        return web.get("ok") is True and detail.get("status") == "ok"
    return (bad == {"aggregator"} and deps["aggregator"].get("status") == "unavailable"
            and deps["aggregator"].get("detail") == "peer_not_ready" and web.get("ok") is False
            and detail.get("status") == "degraded")


class Router:
    def __init__(self, nodes, store, token, request=json_request):
        validate_peers(nodes)
        self.nodes, self.store, self.token, self.request = {n["id"]: n for n in nodes}, store, token, request
        for node in nodes:
            url = urlsplit(node["web_url"])
            if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
                    or url.path not in {"", "/"} or url.query or url.fragment):
                raise ValueError("InvalidWebBackend")

    def resolve(self, *, view=None):
        lease = self.store.lease()
        if not lease.get("enabled") or not lease.get("valid") or lease.get("owner") not in self.nodes:
            raise RuntimeError("NoValidWebOwner")
        node = self.nodes[lease["owner"]]
        code, status = self.request(node["url"].rstrip("/")+"/status", self.token, timeout=2)
        if (code != 200 or status.get("node") != node["id"] or status.get("epoch") != lease["epoch"]
                or status.get("active") is not True
                or status.get("fencing_protocol") != 2 or status.get("operator_maintenance") is not False
                or type(status.get("sample_age")) not in (int, float) or not 0 <= status["sample_age"] <= 10):
            raise RuntimeError("WebOwnerNotReady")
        if status.get("healthy") is not True:
            if view is None or not web_readable(status):
                raise RuntimeError("WebOwnerNotReady")
            view["degraded"] = True
        return node["web_url"], (lease["owner"], lease["epoch"])

    def unchanged(self, identity):
        lease = self.store.lease()
        return lease.get("enabled") and lease.get("valid") and (lease.get("owner"), lease.get("epoch")) == identity

    def cached_events(self):
        def fetch(node):
            try:
                code, result = self.request(node["url"].rstrip("/") + "/events/recent", self.token, timeout=2)
                if (code == 200 and result.get("configured") is True and result.get("node") == node["id"]
                        and type(result.get("at")) in (int, float) and isinstance(result.get("events"), list)):
                    return result
            except Exception:
                pass
            return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            available = [value for value in pool.map(fetch, self.nodes.values()) if value is not None]
        if not available:
            return {"source": "unavailable", "stale": True, "events": []}
        return max(available, key=lambda value: (value.get("stale") is False,
                                                value.get("caught_up") is True, value["at"]))


def validate_public_url(cfg):
    value = cfg.get("public_url")
    if not value:
        return
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("InvalidPublicWebAddress")
    executor_hosts = {urlsplit(node["url"]).hostname for node in cfg["nodes"]}
    if parsed.hostname in executor_hosts:
        raise ValueError("IndependentPublicWebAddressRequired")


def event_rows(data):
    lines = []
    for row in data.get("events", [])[:20]:
        if not isinstance(row, dict):
            continue
        cells = (row.get("FirstSeen"), row.get("SourceTag"), row.get("FinalDirection"),
                 "RFID" if row.get("RfidReadCount", 0) else "Склад", row.get("WarehouseDt"))
        lines.append("<tr>" + "".join("<td>" + html.escape(str(value or "—")) + "</td>" for value in cells) + "</tr>")
    return "".join(lines)


def cached_page(data):
    lines = event_rows(data)
    status = "Устаревшие данные" if data.get("stale", True) else "Локальная копия"
    return ("<!doctype html><html lang='ru'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            "<meta http-equiv='refresh' content='15'><title>Периметр • резервный просмотр</title>"
            "<style>body{background:#101822;color:#e6eef6;font:17px system-ui;padding:4vw}"
            "h1{font-size:28px}table{width:100%;border-collapse:collapse}td,th{padding:12px;text-align:left;border-bottom:1px solid #304454}"
            ".state{color:#f5bf58}td:nth-child(2){font:13px monospace;overflow-wrap:anywhere}</style>"
            "<h1>Периметр</h1><p class='state'>Основная БД или исполнитель недоступны • " + status + "</p>"
            "<p>Резервный просмотр. Данные не подтверждают текущую работу считывателя.</p>"
            "<table><thead><tr><th>Время</th><th>Метка</th><th>Направление</th><th>Источник</th><th>Склад</th></tr></thead><tbody>"
            + (lines or "<tr><td colspan='5'>Локальная копия пока недоступна</td></tr>")
            + "</tbody></table></html>").encode("utf-8")


def create_server(router, host="127.0.0.1", port=5051, fallback_auth=None, release=None, *, reports=None):
    if reports is not None and (not fallback_auth or not all(fallback_auth)):
        raise ValueError("HostReportsRequireBrowserCredentials")
    from gateway.report_http import is_report, serve
    report_slots = threading.BoundedSemaphore(8)
    slots = threading.BoundedSemaphore(16)
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def unavailable(self, code=503):
            raw = b'{"error":"WebTemporarilyUnavailable"}'
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", "3")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def send_local(self, raw, mime="application/json", code=200, *, disposition=None):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def authenticated(self):
            expected = "Basic " + base64.b64encode((fallback_auth[0] + ":" + fallback_auth[1]).encode()).decode()
            presented = self.headers.get("Authorization", "")
            if not presented.isascii() or not hmac.compare_digest(presented, expected):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="RFID KPP"')
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return False
            return True

        def fallback(self):
            path = urlsplit(self.path).path
            if self.command not in {"GET", "HEAD"} or path not in {"/", "/fallback/events"} or not fallback_auth:
                return self.unavailable()
            if not self.authenticated():
                return
            if reports is not None and path == "/":
                from gateway.report_ui import page
                # Never depend on another network round-trip to render the form.
                current = reports.reserve.current
                recent = ""
                if current is not None:
                    entries = sorted(current["data"]["events"], key=lambda r: r["FirstSeen"], reverse=True)[:20]
                    recent = ("<details><summary>Последние события RFID в копии</summary>"
                              "<div class='scroll'><table><thead><tr><th>Время</th><th>Метка</th>"
                              "<th>Направление</th><th>Источник</th><th>Склад</th></tr></thead><tbody>"
                              + event_rows(dict(events=entries)) + "</tbody></table></div></details>")
                return self.send_local(page(reports.status(), fallback=True, recent=recent), "text/html; charset=utf-8")
            data = router.cached_events()
            if path == "/fallback/events":
                return self.send_local(json.dumps(dict(data, read_only=True), ensure_ascii=False).encode())
            return self.send_local(cached_page(data), "text/html; charset=utf-8")

        def handle_proxy(self):
            # Never accept an absolute-form URL or Host-controlled upstream.
            if not self.path.startswith("/") or self.path.startswith("//") or "\r" in self.path or "\n" in self.path:
                return self.unavailable(400)
            if self.path in {"/health", "/health/live"} and self.command in {"GET", "HEAD"}:
                return self.send_local(json.dumps(dict(status="live",**({"release_sha":release} if release else {}))).encode())
            if self.path == "/health/reports" and self.command in {"GET", "HEAD"}:
                # A verified host generation can serve reports without an owner.
                # Never use this signal as a write or cluster readiness check.
                ready = reports is not None and reports.reserve.current is not None
                data = {"status": "available" if ready else "unavailable",
                        "configured": reports is not None, "stale": not ready or reports.status()["stale"]}
                if release:
                    data["release_sha"] = release
                return self.send_local(json.dumps(data).encode(), code=200 if ready else 503)
            try:
                target_path = urlsplit(self.path)
            except ValueError:
                return self.unavailable(400)
            if (self.headers.get("Transfer-Encoding") is not None
                    or len(self.headers.get_all("Content-Length", [])) > 1):
                return self.unavailable(400)
            if reports is not None and is_report(target_path.path):
                if not self.authenticated():
                    return
                if not report_slots.acquire(blocking=False):
                    return self.unavailable(429)
                try:
                    return serve(self, reports, target_path)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception:
                    return self.unavailable()
                finally:
                    report_slots.release()
            if not slots.acquire(blocking=False):
                return self.fallback() if reports and target_path.path == "/" else self.unavailable()
            conn = None
            try:
                try:
                    view = {} if view_route(self.command, target_path.path) else None
                    backend, identity = router.resolve(view=view) if view is not None else router.resolve()
                except Exception:
                    return self.fallback()
                if self.path in {"/health", "/health/ready"}:
                    raw = json.dumps(dict(status="ok",**({"release_sha":release} if release else {}))).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(raw)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= 1024*1024:
                    return self.unavailable(413)
                body = self.rfile.read(size) if size else None
                if size and len(body) != size:
                    return self.unavailable(400)
                target = urlsplit(backend)
                cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
                conn = cls(target.hostname, target.port, timeout=10)
                headers = {k: v for k, v in self.headers.items() if k.lower() in REQUEST_HEADERS}
                # Browser authentication passes only to this configured Web backend;
                # the HA bearer token is used solely in Router.resolve().
                try:
                    conn.request(self.command, self.path, body=body, headers=headers)
                    response = conn.getresponse()
                    raw = response.read(MAX_RESPONSE+1)
                except (OSError, http.client.HTTPException):
                    failed, conn = conn, None
                    try:
                        failed.close()
                    except OSError:
                        pass
                    return self.fallback()
                try:
                    current = len(raw) <= MAX_RESPONSE and router.unchanged(identity)
                except Exception:
                    current = False
                if not current or (response.status >= 500 and target_path.path == "/" and reports is not None):
                    return self.fallback()
                modified = False
                if (target_path.path == "/" and response.status == 200 and not response.getheader("Content-Encoding")
                        and "text/html" in (response.getheader("Content-Type") or "") and b"<body>" in raw):
                    if reports is not None:
                        marker = b'<div class="report-actions">'
                        link = '<a class="btn-light" href="/reports">Отчёты на шлюзе</a>'.encode()
                        raw = raw.replace(marker, marker+link, 1)
                        modified = True
                    if view and view.get("degraded"):
                        message = ('<div role="status" style="padding:12px 24px;background:#fff2d6;color:#674112">'
                                   'Часть служб КПП недоступна. Показаны данные из БД. '
                                   'Новые события могут поступать с задержкой.</div>')
                        raw = raw.replace(b"<body>", b"<body>"+message.encode(), 1)
                        modified = True
                self.send_response(response.status)
                if view and view.get("degraded"):
                    self.send_header("X-Perimeter-Mode", "degraded-read")

                connection_tokens = {x.strip().lower() for x in (response.getheader("Connection") or "").split(",")}
                for key, value in response.getheaders():
                    if modified and key.lower() in {"etag", "last-modified", "content-md5"}:
                        continue
                    if key.lower() not in HOP_HEADERS | connection_tokens | {"content-length", "server", "date"}:
                        if key.lower() == "location" and value.startswith(backend.rstrip("/")+"/"):
                            value = value[len(backend.rstrip("/")):]
                        self.send_header(key, value)
                length = response.getheader("Content-Length", "0") if self.command == "HEAD" else str(len(raw))
                self.send_header("Content-Length", length)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
            except Exception:
                self.unavailable()
            finally:
                if conn:
                    conn.close()
                slots.release()

        do_GET = do_POST = do_HEAD = handle_proxy

        def log_message(self, *args):
            pass
    return ThreadingHTTPServer((host, port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
    validate_public_url(cfg)
    from guardian.sql import SqlStore
    if cfg.get("lease_source", "sql") == "guardians":
        from gateway.observed_lease import ObservedLease
        store = ObservedLease(cfg["nodes"], os.environ["PERIMETER_HA_TOKEN"])
    elif cfg.get("lease_source", "sql") == "sql":
        store = SqlStore()
    else:
        raise ValueError("UnknownGatewayLeaseSource")
    credentials = (os.getenv("KPP_WEB_AUTH_USER"), os.getenv("KPP_WEB_AUTH_PASSWORD"))
    release = os.getenv("PERIMETER_RELEASE_SHA")
    if release and not re.fullmatch(r"[0-9a-f]{40}",release):
        raise ValueError("InvalidInstalledReleaseMetadata")
    reports = None
    if cfg.get("report_reserve") is not None:
        from gateway.reports import HostReports
        options = cfg["report_reserve"]
        try:
            if (not isinstance(options, dict) or set(options)-{"directory", "days", "refresh_sec"}
                    or not isinstance(options.get("directory"), str)
                    or not Path(options["directory"]).is_absolute() or not all(credentials)):
                raise ValueError("InvalidReportReserveConfiguration")
            reports = HostReports(cfg["nodes"], os.environ["PERIMETER_HA_TOKEN"], **options)
        except (OSError, ValueError) as exc:
            # A local permission/configuration error must not take down the
            # original authenticated live proxy, or expose unprotected reports.
            logging.error("host_reports_disabled error_class=%s", type(exc).__name__)
    server = create_server(Router(cfg["nodes"], store, os.environ["PERIMETER_HA_TOKEN"]),
                           cfg.get("listen", "0.0.0.0"), cfg.get("port", 5051),
                           fallback_auth=credentials if all(credentials) else None, release=release, reports=reports)
    try:
        if reports is not None:
            threading.Thread(target=reports.run, name="host-report-reserve", daemon=True).start()
        server.serve_forever()
    finally:
        if reports is not None:
            reports.stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
