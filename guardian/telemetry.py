from __future__ import annotations

import json
import logging
import queue
import threading
import time
from pathlib import Path

from guardian.resources import EXHAUSTED_ERRNOS


class Telemetry:
    def __init__(self, cfg):
        self.cfg = cfg
        self.queue = queue.Queue(maxsize=1000)
        self.events = 0
        self.kind_counts = {}
        self.dropped = 0
        self.resource_exhausted = threading.Event()
        from guardian.recovery import RecoveryTimings
        try:
            self.recovery = RecoveryTimings(Path(cfg["state_dir"])/"recovery-timings.json")
        except (ValueError, OSError):
            self.recovery = RecoveryTimings()
        threading.Thread(target=self._writer, daemon=True).start()

    def event(self, kind, **fields):
        record = dict(time=time.time(), node=self.cfg["node_id"], kind=kind, **fields)
        self.events += 1
        self.kind_counts[kind] = self.kind_counts.get(kind,0)+1
        logging.info("HA %s %s", kind, json.dumps(fields, ensure_ascii=False))
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1

    def _writer(self):
        sentry = False
        try:
            from common.observability import init_sentry
            sentry = init_sentry("Perimeter.Aggregator", "perimeter-ha-1.0")
        except Exception:
            pass
        path = Path(self.cfg["state_dir"]) / "audit.jsonl"
        while True:
            record = self.queue.get()
            try:
                if record["kind"].startswith("handoff_"):
                    self.recovery.record(record)
                if path.exists() and path.stat().st_size > 10*1024*1024:
                    path.replace(path.with_suffix(".previous.jsonl"))
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                if sentry and record["kind"] in ("failover", "repair_failed", "controller_error", "update_rejected", "update_candidate_rejected", "agent_resource_exhausted"):
                    import sentry_sdk
                    with sentry_sdk.push_scope() as scope:
                        scope.set_tag("ha_node", self.cfg["node_id"])
                        scope.set_context("ha_event", record)
                        sentry_sdk.capture_message("Perimeter HA: " + record["kind"], level="warning")
            except Exception as e:
                if isinstance(e, OSError) and e.errno in EXHAUSTED_ERRNOS:
                    self.resource_exhausted.set()
                logging.error("Audit writer: %s errno=%s", type(e).__name__, getattr(e, "errno", None))
            finally:
                self.queue.task_done()

    def metrics(self, status):
        node = json.dumps(self.cfg["node_id"])
        rows = {
            "perimeter_ha_active": int(status.get("active", False)),
            "perimeter_ha_ready": int(status.get("healthy", False)),
            "perimeter_ha_rfid_local_recovery": int(status.get("rfid_only") is True),
            "perimeter_ha_prepared": int(status.get("prepared", False)),
            "perimeter_ha_faulted": int(status.get("faulted", False)),
            "perimeter_ha_epoch": status.get("epoch", 0),
            "perimeter_ha_events_total": self.events,
            "perimeter_ha_audit_dropped_total": self.dropped,
        }
        recovery = getattr(self, "recovery", None)
        if recovery is not None and recovery.last:
            rows["perimeter_ha_last_readiness_rto_seconds"] = self.recovery.last["readiness_rto_sec"]
        rows["perimeter_ha_handoff_incomplete"] = int(recovery is not None and recovery.pending is not None)
        resources = status.get("resources", {})
        for key in ("open_fds", "fd_limit", "open_handles"):
            if resources.get(key) is not None:
                rows["perimeter_ha_" + key] = resources[key]
        rows["perimeter_ha_resource_restart_required"] = int(resources.get("restart_required", False))
        return "\n".join('%s{node=%s} %s' % (key,node,value) for key,value in rows.items()) + "\n"
