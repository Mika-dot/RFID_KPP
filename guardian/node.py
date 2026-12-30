from __future__ import annotations

import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from guardian.config import SERVICES, atomic_json, report_reads_enabled
from guardian.degraded import rfid_only
from guardian.probes import preflight, services_health
from guardian.processes import Processes
from guardian.repair import redact
from guardian.repair import ACTIONS
from guardian.sql import FENCING_PROTOCOL
from guardian.update import Updates


def advance_replica_cursor(cursors, peer_id, page):
    """Keep a peer's high-water cursor across empty replica pages.

    A peer may legitimately return an empty page at the current cursor. A
    cursor reset would rescan the journal from zero on every poll and can
    prevent recovery from reaching new records. Reject regressions while
    preserving the last known cursor when a stale/invalid response is seen.
    """
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise ValueError("InvalidReplicaPage")
    cursor = page.get("cursor")
    current = cursors.get(peer_id, 0)
    if type(cursor) is not int or cursor < current:
        raise ValueError("ReplicaCursorRegression")
    cursors[peer_id] = cursor


class Node:
    def __init__(self, cfg, store, telemetry, stop):
        self.cfg, self.store, self.telemetry, self.stop = cfg, store, telemetry, stop
        Path(cfg["state_dir"]).mkdir(parents=True, exist_ok=True)
        self.processes = Processes(cfg)
        self.processes.reap_orphans()
        self.updates = Updates(cfg, store, telemetry)
        self.mutation = threading.RLock()
        self.lock = threading.RLock()
        self.maintenance = False
        self.operator_path = Path(cfg["state_dir"]) / "operator-maintenance.json"
        self.operator_maintenance = (json.loads(self.operator_path.read_text()).get("enabled", False)
                                     if self.operator_path.exists() else False)
        self.restart_requested = False
        self.last_sample = 0
        self.controller_status = {"owner": None, "valid": False, "at": 0}
        self.resources = {}
        self.preflight_at = 0
        self.preflight_result = {"ok": False, "checks": {"starting": False}}
        self.verified_since = None
        self.healthy_since = None
        self.rfid_retry = None
        self.repair_path = Path(cfg["state_dir"]) / "repair-verification.json"
        self.repair_attempted = (json.loads(self.repair_path.read_text()).get("required", False)
                                 if self.repair_path.exists() else False)
        self.status = {"node": cfg["node_id"], "active": False, "healthy": False,
                       "prepared": False, "epoch": 0, "faulted": False}
        self.rate_path = Path(cfg["state_dir"]) / "repair-rate.json"
        self.replica = None
        self.fallback = None
        self.mirror = None
        self.mirror_status = {"enabled": False}
        self.last_mirror_sync = 0
        if cfg.get("fallback_enabled", False):
            from common.fallback_store import FallbackStore
            from common.metadata_mirror import MetadataMirror
            self.fallback = FallbackStore(Path(cfg["state_dir"]) / "fallback.sqlite",
                                          cfg.get("fallback_retention_days", 93))
            self.mirror = MetadataMirror(Path(cfg["state_dir"]) / "metadata.sqlite",
                                         cfg.get("fallback_retention_days", 93))
            self.mirror_status = {"enabled": True, **self.mirror.stats()}
        self.bus_metrics = {}
        self.bus_metrics_at = 0
        self.bus_sample_errors = {}
        from guardian.probation import BusinessProbation
        self.business_probation = BusinessProbation(cfg.get("probation_stall_sec", 120))
        if cfg.get("replication_enabled", False):
            from common.replicated_ingest import ReplicaJournal, validate_peers
            validate_peers(cfg["nodes"], cfg["node_id"])
            self.replica = ReplicaJournal(Path(cfg["state_dir"])/"replica.sqlite", cfg["node_id"])

    def snapshot(self):
        with self.lock:
            result = dict(self.status)
            result["sample_age"] = time.monotonic()-self.last_sample
            result["preflight_sample_age"] = time.monotonic()-getattr(self,"preflight_at",0)
            result["release_sha"] = self.updates.state["current"]["sha"]
            result["main_sha"] = self.updates.main_sha
            result["auto_update"] = self.cfg.get("auto_update") is True
            result["update"] = {"pending": self.updates.state.get("pending", False),
                "trial_started": self.updates.state.get("trial_started", False),
                "quarantined": len(self.updates.quarantined) if isinstance(getattr(self.updates, "quarantined", None), (set, list, tuple)) else 0,
                "qualification": self.updates.state.get("qualification", {}).get("status"),
                "operator_pinned": self.updates.operator_pinned()}
            result["resources"] = dict(getattr(self, "resources", {}))
            result["fencing_protocol"] = FENCING_PROTOCOL
            result["auto_failback"] = getattr(self, "cfg", {}).get("auto_failback", False)
            result["operator_maintenance"] = getattr(self, "operator_maintenance", False)
            verified_since = getattr(self, "verified_since", None)
            result["repair"] = {"verification_required": bool(getattr(self, "repair_attempted", False)),
                                "verified_sec": max(0, time.monotonic() - verified_since)
                                if verified_since is not None else 0}
            result["replication_enabled"] = getattr(self, "replica", None) is not None
            result["report_reads_enabled"] = report_reads_enabled(self.cfg)
            result["fallback_enabled"] = getattr(self, "fallback", None) is not None
            result["metadata_mirror"] = dict(getattr(self, "mirror_status", {"enabled": False}))
            result["controller"] = dict(getattr(self, "controller_status", {"owner": None, "valid": False, "at": 0}))
            observed = getattr(self, "observed_lease", None)
            result["observed_lease"] = dict(observed, age_sec=time.monotonic()-self.observed_lease_at) if observed else {}
            env = dict(os.environ, **getattr(self, "cfg", {}).get("env", {}))
            result["correlation"] = {"mode": env.get("KPP_ADAPTIVE_WINDOWS_MODE", "shadow")
                                     if env.get("KPP_ADAPTIVE_WINDOWS_ENABLED", "0") == "1" else "off"}
            result["bus_metrics"] = dict(getattr(self, "bus_metrics", {}))
            from common.bus_statistics import snapshot as runtime_statistics
            result["ha_runtime_metrics"] = runtime_statistics()
            launch_counts = getattr(getattr(self, "processes", None), "launch_counts", {})
            if isinstance(launch_counts, dict) and launch_counts:
                result["ha_runtime_metrics"]["worker_restarts"] = sum(max(0, count - 1) for count in launch_counts.values())
            result["bus_sample_age"] = time.monotonic()-getattr(self, "bus_metrics_at", 0)
            result["bus_sample_errors"] = dict(getattr(self, "bus_sample_errors", {}))
            counts=getattr(self.telemetry,"kind_counts",{})
            result["event_counts"] = dict(counts) if isinstance(counts,dict) else {}
            timing=getattr(getattr(self.telemetry,"recovery",None),"last",None)
            result["recovery_timing"] = dict(timing) if isinstance(timing,dict) else None
            if self.stop.is_set() or self.maintenance or result["operator_maintenance"]:
                result.update(prepared=False, healthy=False, rfid_only=False)
            return result

    def archive_replica(self, record, committed=False):
        """Keep peer metadata for 93 days without carrying images into the cache."""
        fallback = getattr(self, "fallback", None)
        if fallback is not None:
            saved = fallback.put(record["stream"], record["uuid"], record["payload"])
            if committed:
                fallback.mark_committed(record["stream"], record["uuid"], saved["digest"])

    def sync_mirror(self):
        mirror = getattr(self, "mirror", None)
        if mirror is None or time.monotonic() - getattr(self, "last_mirror_sync", 0) < 60:
            return
        self.last_mirror_sync = time.monotonic()
        try:
            status = self.store.controller_status()
            if isinstance(status, dict):
                with self.lock:
                    self.controller_status = {**status, "at": time.time()}
        except Exception:
            with self.lock:
                self.controller_status = {"owner": None, "valid": False, "at": time.time()}
        from observer.mirror import MirrorReadBlocked, sync_metadata
        error = None
        blocked = []
        try:
            sync_metadata(mirror, batch_size=self.cfg.get("mirror_batch_size", 500))
        except MirrorReadBlocked as exc:
            error = type(exc).__name__
            blocked = list(exc.streams)
            self.telemetry.event("mirror_sync_blocked", streams=blocked, native_code=1222)
        except Exception as exc:
            error = type(exc).__name__
            self.telemetry.event("mirror_sync_error", error=error)
        with self.lock:
            self.mirror_status = {"enabled": True, **mirror.stats(), "error": error,
                                  "blocked_streams": blocked}

    def recent_events(self):
        mirror = getattr(self, "mirror", None)
        if mirror is None:
            return {"configured": False, "source": "unconfigured", "stale": True, "events": []}
        stats = mirror.stats()
        info = stats["streams"].get("events", {})
        events = mirror.recent("events", 20)
        for event in events:
            warehouse = mirror.lookup("warehouse", event.get("WarehouseId")) if event.get("WarehouseId") else None
            if warehouse:
                event["SeriesNumber"] = warehouse.get("SeriesNumber")
        return {"configured": True, "source": "local_metadata_mirror", "node": self.cfg["node_id"],
                "at": info.get("synced_at"), "stale": (not info.get("caught_up") or
                    info.get("age_sec", 999999) > 130 or bool(self.mirror_status.get("error"))),
                "caught_up": info.get("caught_up", False), "events": events,
                "counts": mirror.counts_24h() if info.get("caught_up") else {}}

    def diagnostics(self):
        # A read-only endpoint must remain available on the active executor.
        # In particular, diagnosing it must not set maintenance or stop workers.
        with self.mutation:
            workers = {name: {"running": p.poll() is None, "exit_code": p.poll()}
                       for name, p in self.processes.children.items()}
        logs = {}
        for name in SERVICES:
            path = Path(self.cfg["state_dir"]) / "logs" / (name + ".log")
            try:
                with path.open("rb") as f:
                    f.seek(max(0, path.stat().st_size - 8192))
                    tail = f.read(8192).decode("utf-8", "replace")
                for key, value in os.environ.items():
                    if any(word in key.upper() for word in ("PASSWORD", "TOKEN", "CONNECTION", "CONN_STR")) and len(value) >= 4:
                        tail = tail.replace(value, "REDACTED")
                logs[name] = redact(tail)
            except FileNotFoundError:
                logs[name] = ""
        return {"status": self.snapshot(), "workers": workers, "logs": logs}

    def pull_replica_peer(self, peer, pending=False, request=None):
        from common.replicated_ingest import MAX_BODY
        from guardian.net import json_request
        request = request or json_request
        after = self.replica.peer_cursor(peer["id"], pending)
        path = "/replica/pending" if pending else "/replica/page"
        code, data = request(peer["url"].rstrip("/") + path + "?after=" + str(after),
                             os.environ["PERIMETER_HA_TOKEN"], timeout=2, max_bytes=MAX_BODY)
        if code != 200:
            return  # Legacy peers can lack the pending-first endpoint.
        cursors = {peer["id"]: after}
        advance_replica_cursor(cursors, peer["id"], data)
        position = after
        for item in data["items"]:
            seq = item.get("cursor")
            if (type(seq) is not int or not position < seq <= data["cursor"]
                    or item.get("state") not in {"PENDING", "SENT"}):
                raise ValueError("InvalidReplicaItem")
            self.replica.put(item["record"])
            self.archive_replica(item["record"], item["state"] == "SENT")
            if item["state"] == "SENT":
                record = item["record"]
                self.replica.sent(record["stream"], record["uuid"], record["digest"])
            position = seq
        if position != data["cursor"]:
            raise ValueError("ReplicaCursorSkippedRecords")
        # Each record/archive is already durable. A crash before this cursor
        # commit merely replays idempotent UUIDs, never skips an undelivered row.
        self.replica.save_peer_cursor(peer["id"], position, pending)

    def spool_paths(self):
        # Workers use cwd=root; the stable supervisor may use a different cwd.
        env = dict(os.environ, **self.cfg.get("env", {}))
        root = Path(self.cfg["root"])
        values = {"rfid": env.get("RFID_SPOOL_PATH", "rfid_spool_v4.sqlite"),
                  "video": env.get("RFID_VIDEO_SPOOL", "recordings/video_spool_v3.sqlite")}
        paths = {}
        for stream, value in values.items():
            path = Path(value)
            paths[stream] = (path if path.is_absolute() else root / path).resolve()
        return paths

    def sample_bus(self):
        """Read local queues independently of SQL mirrors and peer network I/O."""
        import sqlite3
        from datetime import datetime
        with self.mutation:
            identity = (self.cfg["root"], self.processes.epoch)
            paths = self.spool_paths()
        sampled_at = time.monotonic()
        metrics, errors = {}, {}
        for stream, source in paths.items():
            try:
                if not source.is_file():
                    errors[stream] = "SpoolMissing"
                    continue
                db = sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=1)
                try:
                    # A slow scan is unavailable evidence, never fresh success.
                    deadline = time.monotonic() + 2
                    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                    table = "reads" if stream == "rfid" else "events"
                    pending, oldest = db.execute("SELECT COUNT(*),MIN(created_at) FROM "+table+" WHERE state='PENDING'").fetchone()
                    sent = db.execute("SELECT COUNT(*) FROM "+table+" WHERE state='SENT'").fetchone()[0]
                finally:
                    db.close()
                metrics[stream+"_pending"] = pending
                metrics[stream+"_sent"] = sent
                metrics[stream+"_oldest_pending_sec"] = max(0, (datetime.now()-datetime.fromisoformat(oldest)).total_seconds()) if oldest else 0
            except Exception as exc:
                errors[stream] = type(exc).__name__
        fallback = getattr(self, "fallback", None)
        if fallback is not None:
            try:
                metrics.update({"fallback_" + key: value for key, value in fallback.stats().items()})
            except Exception as exc:
                errors["fallback"] = type(exc).__name__
        with self.mutation:
            if identity != (self.cfg["root"], self.processes.epoch):
                return  # A role/release change invalidates an in-flight sample.
            with self.lock:
                self.bus_metrics = metrics
                self.bus_metrics_at = sampled_at
                self.bus_sample_errors = errors

    def bus_loop(self):
        while not self.stop.is_set():
            self.sample_bus()
            self.stop.wait(5)

    def replication_loop(self):
        from common.replicated_ingest import MAX_BODY, replay_local
        from guardian.net import json_request
        while not self.stop.is_set():
            paths = self.spool_paths()
            fallback = getattr(self, "fallback", None)
            if fallback is not None:
                try:
                    fallback.maintenance()
                except Exception as exc:
                    self.telemetry.event("fallback_error", error=type(exc).__name__)
            self.sync_mirror()
            if self.replica is not None:
                try:
                    lease = self.store.lease()
                    owned = lease["valid"] and lease["owner"] == self.cfg["node_id"]
                    # Standbys stay caught up without starting business workers.
                    # Current pending inputs are fetched before retained SENT
                    # history so failover does not wait for a multi-day scan.
                    for peer in self.cfg["nodes"]:
                        if peer["id"] == self.cfg["node_id"]:
                            continue
                        for pending in (True, False):
                            try:
                                self.pull_replica_peer(peer, pending)
                            except Exception:
                                continue
                    if owned:
                        # SQL/role may have changed during peer I/O; recheck.
                        current = self.store.lease()
                        if current["valid"] and current["owner"] == self.cfg["node_id"] and current["epoch"] == lease["epoch"]:
                            replay_local(self.replica, paths)
                    self.replica.maintenance()
                except Exception as exc:
                    self.telemetry.event("replication_error", error=type(exc).__name__)
            self.stop.wait(5)

    def set_operator_maintenance(self, enabled, release):
        if not isinstance(enabled, bool) or release != self.updates.state["current"]["sha"]:
            raise ValueError("UnexpectedMaintenanceRelease")
        with self.mutation:
            lease = self.store.lease()
            if lease["valid"] and lease["owner"] == self.cfg["node_id"]:
                raise RuntimeError("ActiveNodeRepairForbidden")
            if enabled:
                self.store.begin_repair(self.cfg["node_id"])
                self.processes.stop()
            atomic_json(self.operator_path, {"enabled": enabled})
            self.operator_maintenance = enabled
            self.verified_since = None
            if not enabled:
                # Release is not a claim of recovery. The node must still pass
                # independent preflight continuously for verify_sec.
                self.repair_attempted = True
                atomic_json(self.repair_path, {"required": True})
            return {"operator_maintenance": enabled, "stopped": not bool(self.processes.children)}

    def check(self):
        with self.mutation:
            cfg = dict(self.cfg)
            active = bool(self.processes.children)
        result = preflight(cfg, self.store, active)
        with self.mutation:
            # A slow DLL probe must not certify a different release/interpreter
            # or overwrite readiness after a role change.
            if cfg != self.cfg or active != bool(self.processes.children):
                return {"ok":False, "checks":{"configuration_changed":False}}
            with self.lock:
                self.preflight_result = result
                self.preflight_at = time.monotonic()
        return result

    def probe_loop(self):
        while not self.stop.is_set():
            self.check()
            try:
                self.arm_passive_verification()
            except Exception as exc:
                self.telemetry.event("passive_verification_deferred", error=type(exc).__name__)
            # Also clean a timed-out passive DLL probe without stopping a live bridge.
            self.processes.reap_bridges(orphaned_only=True)
            self.stop.wait(30)

    def arm_passive_verification(self):
        """Verify an untried, qualified release transition without inference.

        This only arms the existing verification timer. It neither grants a
        lease nor clears the SQL fault. Failed probes, operator maintenance,
        a live owner and an actual failed candidate trial remain excluded.
        A stable runtime-faulted release needs a concrete repair action; a
        stopped DLL/preflight probe alone cannot prove its workload repaired.
        """
        with self.mutation:
            update = self.updates.state
            if (update.get("pending") is not True or update.get("trial_started") is not False
                    or not update.get("previous")
                    or update.get("current", {}).get("sha") == update.get("previous", {}).get("sha")
                    or update.get("qualification", {}).get("status") != "passed"
                    or update.get("qualification", {}).get("sha") != update.get("current", {}).get("sha")):
                return
            if (self.maintenance or getattr(self, "operator_maintenance", False)
                    or self.stop.is_set() or self.processes.children
                    or self.repair_attempted or not self.preflight_result["ok"]
                    or self.preflight_result.get("checks", {}).get("ports_free") is not True
                    or self.preflight_result.get("checks", {}).get("sdk_load") is not True
                    or time.monotonic()-self.preflight_at >= 90
                    or (self.updates.state.get("pending") and self.updates.state.get("trial_started"))):
                return
            lease = self.store.lease()
            if lease["valid"] and lease["owner"] == self.cfg["node_id"]:
                return
            if not self.store.node_state(self.cfg["node_id"])["faulted"]:
                return
            times = json.loads(self.rate_path.read_text()) if self.rate_path.exists() else []
            recent = [stamp for stamp in times if 0 <= time.time()-stamp < 600]
            if len(recent) >= 3 or any(time.time()-stamp < 300 for stamp in recent):
                return  # Durable cooldown also covers a Guardian restart.
            # The locked SQL check rejects a lease acquired since the sample.
            self.store.begin_repair(self.cfg["node_id"])
            atomic_json(self.rate_path, recent + [time.time()])
            atomic_json(self.repair_path, {"required": True})
            self.repair_attempted = True
            self.verified_since = None
            self.telemetry.event("passive_verification_armed")

    def tick(self):
        lease = self.store.lease()
        with self.lock:
            keys = ("owner", "epoch", "valid", "enabled", "remaining_sec")
            self.observed_lease = {key:lease[key] for key in keys} if all(key in lease for key in keys) else {}
            self.observed_lease_at = time.monotonic()
        state = self.store.node_state(self.cfg["node_id"])
        owned = lease["valid"] and lease["owner"] == self.cfg["node_id"]
        with self.mutation:
            if not owned or self.maintenance or getattr(self, "operator_maintenance", False):
                if self.processes.children:
                    self.processes.stop()
                    self.telemetry.event("demoted", epoch=lease["epoch"])
                trial_failed = self.updates.state.get("trial_started") and state["faulted"]
                preparation_failed = (not self.preflight_result["ok"] and
                    time.time()-self.updates.state.get("activated_at", time.time()) > 120)
                if (not getattr(self, "operator_maintenance", False)
                        and self.updates.state.get("pending") and (trial_failed or preparation_failed)
                        and not self.updates.operator_pinned()):
                    self.updates.rollback()
                    self.restart_requested = True
                    self.stop.set()
                elif not getattr(self, "operator_maintenance", False) and self.updates.activate():
                    self.restart_requested = True
                    self.stop.set()
            elif self.processes.epoch != lease["epoch"]:
                self.processes.start(lease["epoch"])
                self.updates.begin_trial()
                self.healthy_since = None
                if hasattr(self, "business_probation"):
                    self.business_probation.streams.clear()
                    self.bus_metrics = {}
                    self.bus_metrics_at = 0
                self.telemetry.event("promoted", epoch=lease["epoch"])
        health = services_health() if owned and self.processes.children else {}
        running = owned and self.processes.alive()
        healthy = running and len(health) == 5 and all(h["ok"] for h in health.values())
        now = time.monotonic()
        complete = True
        allow_retry = not self.updates.state.get("pending")
        if owned and self.processes.children and self.updates.state.get("pending") and self.updates.state.get("trial_started") and hasattr(self, "business_probation"):
            with self.lock:
                metrics = dict(self.bus_metrics)
                sample_age = now-getattr(self,"bus_metrics_at",0)
            fresh = 0 <= sample_age <= 15
            complete = (fresh and all(k in metrics for k in
                ("rfid_pending", "rfid_sent", "video_pending", "video_sent")))
            if not complete:
                self.business_probation.streams.clear()
            # Re-reading a cached sample must not advance the observed stall.
            problem = self.business_probation.assess(metrics, now-sample_age) if fresh else None
            if not complete and time.time()-self.updates.state.get("trial_started_at",time.time()) > 240:
                problem = "candidate_business_metrics_unavailable"
            # A qualified owner can retry the reader during probation, but
            # never conceal stale telemetry, stalled delivery or a different SHA.
            qualification = self.updates.state.get("qualification") or {}
            allow_retry = (complete and not problem and qualification.get("status") == "passed"
                           and bool(qualification.get("sha"))
                           and qualification["sha"] == self.updates.state["current"]["sha"])
            if problem:
                # Fence/demote via the ordinary unhealthy path. Rollback occurs
                # after ownership is removed, never by swapping an active tree.
                healthy = False
                self.telemetry.event("candidate_business_fault", reason=problem)
        if healthy:
            if self.healthy_since is None:
                self.healthy_since = now
            duration = max(self.cfg.get("verify_sec", 60), self.cfg.get("probation_sec", 180)) if self.updates.state.get("pending") else self.cfg.get("verify_sec", 60)
            if complete and now-self.healthy_since >= duration:
                self.updates.confirm()
        else:
            self.healthy_since = None
        with self.lock:
            local_ok = (self.preflight_result["ok"] and 0 <= now-self.preflight_at < 90
                        and not self.maintenance and not getattr(self, "operator_maintenance", False))
            prepared = local_ok and (healthy if owned else True)
            # Retention grants no readiness or trial credit.
            # Never mask a probation failure or make it a promotion candidate.
            retry = getattr(self, "rfid_retry", None)
            recovering = bool(retry and retry[0] == lease["epoch"] and 0 <= now-retry[1] <= 15)
            isolated = bool(running and local_ok and not healthy and not state["faulted"]
                            and allow_retry
                            and self.cfg.get("retain_on_rfid_outage", True) is True
                            and rfid_only(health, recovering=recovering))
            if not isolated:
                self.rfid_retry = None
            elif not health["RfidReader"]["ok"]:
                self.rfid_retry = (lease["epoch"], now)
        if isolated != bool(retry):
            self.telemetry.event("rfid_local_recovery" if isolated else "rfid_local_recovery_ended",
                                 epoch=lease["epoch"])
        if not owned and state["faulted"]:
            # A repair claim is ignored; independently observe post-repair preflight.
            if prepared and self.repair_attempted:
                if self.verified_since is None:
                    self.verified_since = now
                if now-self.verified_since >= self.cfg.get("verify_sec", 60):
                    self.store.recovered(self.cfg["node_id"])
                    self.repair_attempted = False
                    atomic_json(self.repair_path, {"required":False})
                    self.telemetry.event("repair_verified")
            else:
                self.verified_since = None
        with self.lock:
            self.status = {"node": self.cfg["node_id"], "active": bool(owned and self.processes.children),
                           "healthy": bool(healthy), "prepared": bool(prepared), "epoch": lease["epoch"],
                           "faulted": state["faulted"], "services": health, "rfid_only": isolated,
                           "preflight": self.preflight_result}
            self.last_sample = now

    def run(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as e:
                # SQL unavailable, identity mismatch or process startup error: fail closed.
                with self.mutation:
                    self.processes.stop()
                with self.lock:
                    self.status.update(active=False, healthy=False, prepared=False, rfid_only=False)
                    self.last_sample = time.monotonic()
                self.telemetry.event("node_error", error=type(e).__name__)
            self.stop.wait(2)
        with self.mutation:
            self.processes.stop()

    def repair(self, action, service):
        if action not in ACTIONS:
            raise ValueError("Unknown repair action")
        if service not in ["all"] + list(SERVICES):
            raise ValueError("Unknown service")
        with self.mutation:
            if getattr(self, "operator_maintenance", False):
                raise RuntimeError("OperatorMaintenance")
            lease = self.store.lease()
            if lease["valid"] and lease["owner"] == self.cfg["node_id"]:
                raise RuntimeError("ActiveNodeRepairForbidden")
            self.maintenance = True
            try:
                if action in {"restart_service", "rollback_release", "repair_dependencies", "restore_release"}:
                    times = json.loads(self.rate_path.read_text()) if self.rate_path.exists() else []
                    times = [t for t in times if time.time()-t < 600]
                    if len(times) >= 3:
                        raise RuntimeError("RepairRateLimited")
                    self.store.begin_repair(self.cfg["node_id"])
                    atomic_json(self.rate_path, times + [time.time()])
                    self.processes.stop()
                    self.verified_since = None
                    self.repair_attempted = True
                    atomic_json(self.repair_path, {"required":True})
                if action == "rollback_release":
                    self.updates.rollback()
                    self.restart_requested = True
                    self.stop.set()
                if action in {"repair_dependencies", "restore_release"}:
                    getattr(self.updates, action)()
                    self.restart_requested = True
                    self.stop.set()
                if action == "diagnose":
                    logs = {}
                    for name in SERVICES if service == "all" else [service]:
                        path = Path(self.cfg["state_dir"]) / "logs" / (name + ".log")
                        if path.exists():
                            with path.open("rb") as f:
                                f.seek(max(0, path.stat().st_size-8192))
                                tail = f.read().decode("utf-8", "replace")
                            for key, value in os.environ.items():
                                if any(word in key for word in ("PASSWORD", "TOKEN", "CONNECTION", "CONN_STR")) and len(value) >= 4:
                                    tail = tail.replace(value, "REDACTED")
                            logs[name] = redact(tail)
                    return {"status": self.snapshot(), "logs": logs}
                if action == "wait":
                    return {"waiting": True}
                result = self.check()
                return {"preflight": result, "verified": False}
            finally:
                self.maintenance = False

    def server(self):
        node = self
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(10)

            def send(self, code, data, content_type="application/json"):
                raw = (json.dumps(data, ensure_ascii=False,separators=(",",":")) if content_type == "application/json" else data).encode()
                self.send_raw(code, raw, content_type)

            def send_raw(self, code, raw, content_type="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def authenticated(self):
                return hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + os.environ["PERIMETER_HA_TOKEN"])

            def do_GET(self):
                if self.path == "/metrics":
                    return self.send(200, node.telemetry.metrics(node.snapshot()), "text/plain; version=0.0.4")
                if self.path in ("/health", "/health/ready"):
                    s = node.snapshot()
                    ready = s["healthy"] if s["active"] else s["prepared"] and not s["faulted"]
                    return self.send(200 if self.path == "/health" or ready else 503,
                                     {"status": "ok" if ready else "degraded",
                                      "release_sha": s.get("release_sha"), "sample_age": s.get("sample_age"),
                                      "rfid_only": s.get("rfid_only") is True,
                                      "report_reads_enabled": s.get("report_reads_enabled") is True,
                                      "pending": (s.get("update") or {}).get("pending") is True,
                                      "qualification": (s.get("update") or {}).get("qualification"),
                                      **{k:s[k] for k in ("node", "active", "healthy", "prepared", "faulted", "epoch")}})
                if not self.authenticated():
                    return self.send(401, {"error": "Unauthorized"})
                if self.path == "/status":
                    return self.send(200, node.snapshot())
                if self.path == "/diagnostics":
                    return self.send(200, node.diagnostics())
                if self.path == "/replica/stats" and getattr(node, "replica", None) is not None:
                    return self.send(200, node.replica.stats())
                if self.path == "/fallback/stats" and getattr(node, "fallback", None) is not None:
                    return self.send(200, node.fallback.stats())
                if self.path == "/events/recent":
                    return self.send(200, node.recent_events())
                if (self.path.startswith(("/replica/page?", "/replica/pending?"))
                        and getattr(node, "replica", None) is not None):
                    from urllib.parse import parse_qs, urlsplit
                    try:
                        query = parse_qs(urlsplit(self.path).query, strict_parsing=True)
                        if set(query) != {"after"} or len(query["after"]) != 1:
                            raise ValueError("InvalidReplicaPage")
                        return self.send(200, node.replica.page(int(query["after"][0]),
                            pending=self.path.startswith("/replica/pending?")))
                    except (ValueError, TypeError):
                        return self.send(400, {"error": "InvalidReplicaPage"})
                self.send(404, {"error": "NotFound"})

            def do_POST(self):
                if not self.authenticated():
                    return self.send(401, {"error": "Unauthorized"})
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    from common.replicated_ingest import MAX_BODY
                    replica_request = self.path in {"/replica/put", "/replica/commit"}
                    if not 0 < size <= (MAX_BODY if replica_request else 4096):
                        raise ValueError("InvalidBodySize")
                    data = json.loads(self.rfile.read(size))
                    if self.path == "/reports/read":
                        if not report_reads_enabled(node.cfg):
                            return self.send(404, {"error": "NotFound"})
                        if node.stop.is_set() or node.maintenance or node.operator_maintenance:
                            return self.send(503, {"error": "InMaintenance"})
                        from guardian.report_source import run
                        code, raw = run(node.cfg, data)
                        return self.send_raw(code, raw)
                    if replica_request and getattr(node, "replica", None) is not None:
                        if self.path == "/replica/put":
                            import shutil
                            if shutil.disk_usage(node.cfg["state_dir"]).free < node.cfg.get("replica_min_free_bytes", 128*1024*1024):
                                raise RuntimeError("ReplicaDiskFull")
                            receipt = node.replica.put(data)
                            node.archive_replica(data)
                            return self.send(200, receipt)
                        if set(data) != {"stream", "uuid", "digest"}:
                            raise ValueError("InvalidReplicaCommit")
                        record = node.replica.get(data["stream"], data["uuid"])
                        if record is None or record["digest"] != data["digest"]:
                            raise ValueError("InvalidReplicaCommit")
                        node.archive_replica(record, committed=True)
                        node.replica.sent(data["stream"], data["uuid"], data["digest"])
                        return self.send(200, {"committed": True})
                    if self.path == "/repair" and set(data) == {"action", "service"}:
                        return self.send(200, node.repair(data["action"], data["service"]))
                    if self.path == "/maintenance" and set(data) == {"enabled", "release"}:
                        return self.send(200, node.set_operator_maintenance(data["enabled"], data["release"]))
                    if self.path == "/demote" and data == {}:
                        with node.mutation:
                            lease = node.store.lease()
                            if lease["valid"] and lease["owner"] == node.cfg["node_id"]:
                                raise RuntimeError("LeaseStillOwned")
                            node.processes.stop()
                        return self.send(200, {"stopped": True})
                    raise ValueError("InvalidRequest")
                except Exception as e:
                    self.send(409, {"error": type(e).__name__})

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer((self.cfg.get("listen", "0.0.0.0"), self.cfg.get("port", 18200)), Handler)
        server.daemon_threads = True
        return server
