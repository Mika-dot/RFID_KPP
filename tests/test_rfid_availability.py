"""HA decisions for an isolated, retrying RFID reader and compound faults."""
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from guardian.controller import Controller
from guardian.degraded import rfid_only
from guardian.node import Node


def health(connected=False, propagated=True):
    required = {
        "RfidReader": "database rfid_reader rfid_tcp reader_loop local_spool delivery_writer business_flow",
        "Yolo": "database pipeline local_spool delivery_writer model camera_0 camera_1",
        "RusGuardSync": "source_database destination_database sync_loop",
        "Aggregator": "database pipeline rfid_reader yolo rusguard",
        "WebDashboard": "database web_port aggregator",
    }
    rows = {name: dict(ok=True, detail=dict(service="Perimeter."+name, status="ok", fatal=False,
            dependencies={k: dict(status="ok") for k in keys.split()})) for name, keys in required.items()}
    if not connected:
        for key in ("rfid_reader", "rfid_tcp"):
            fail(rows, "RfidReader", key, "connect_code_-7")
    if propagated:
        fail(rows, "Aggregator", "rfid_reader", "peer_not_ready")
        fail(rows, "WebDashboard", "aggregator", "peer_not_ready")
    return rows


def fail(rows, service, key, reason):
    rows[service]["ok"] = False
    rows[service]["detail"]["status"] = "degraded"
    rows[service]["detail"]["dependencies"][key].update(status="unavailable", detail=reason)


class ReaderAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.nodes = [dict(id=name, priority=i, url="http://"+name)
                      for i, name in enumerate(("a", "b", "c"), 1)]
        self.store = Mock()
        self.store.lease.return_value = dict(owner="b", valid=True, enabled=True, age=400, epoch=9)
        self.store.node_state.return_value = dict(faulted=False)
        self.node = node = Node.__new__(Node)
        node.cfg = dict(node_id="b", nodes=self.nodes)
        node.store, node.telemetry, node.stop = self.store, Mock(), threading.Event()
        node.lock, node.mutation = threading.RLock(), threading.RLock()
        node.processes = Mock(epoch=9, children={"worker": 1})
        node.processes.alive.return_value = True
        node.updates = Mock(state=dict(current=dict(sha="test"), pending=False))
        node.preflight_result, node.preflight_at = {"ok": True}, time.monotonic()
        node.maintenance = node.operator_maintenance = False
        node.healthy_since = None
        self.controller = Controller(dict(nodes=self.nodes, auto_failback=True, failback_stable_sec=0),
                                     self.store, Mock(), threading.Event())
        self.controller.poll = lambda n: (n["id"], node.snapshot() if n["id"] == "b" else dict(prepared=True))

    def observe(self, sample):
        with patch("guardian.node.services_health", return_value=sample):
            self.node.tick()
        return self.node.snapshot()

    def test_latched_reader_during_qualified_trial_keeps_owner_without_confirmation(self):
        from guardian.probation import BusinessProbation
        node = self.node
        node.updates.state.update(pending=True, trial_started=True, trial_started_at=time.time(),
                                  qualification=dict(status="passed", sha="test"))
        node.business_probation = BusinessProbation()
        node.bus_metrics_at = time.monotonic()
        node.bus_metrics = dict(rfid_pending=0, rfid_sent=38579, video_pending=0, video_sent=1552)
        sample = health(connected=True)
        fail(sample, "RfidReader", "business_flow", "rfid_business_flow_fault_latched")
        self.assertTrue(self.observe(sample)["rfid_only"])
        self.controller.tick()
        self.store.grant.assert_called_once_with("b")
        self.store.fault.assert_not_called()
        node.updates.confirm.assert_not_called()
        self.assertIsNone(node.healthy_since)
        node.bus_metrics_at -= 30
        self.assertFalse(self.observe(sample)["rfid_only"])
        node.bus_metrics_at = time.monotonic()
        node.bus_metrics["video_pending"] = 4
        node.business_probation.assess(node.bus_metrics, node.bus_metrics_at - 130)
        self.assertFalse(self.observe(sample)["rfid_only"])
        node.bus_metrics["video_pending"] = 0
        fail(sample, "Aggregator", "database", "timeout")
        self.assertFalse(self.observe(sample)["rfid_only"])

    def test_outage_and_recovery_keep_epoch_without_false_readiness_or_failback(self):
        self.controller.policy.auto_failback = False
        self.assertTrue(self.observe(health(True, False))["healthy"])
        self.controller.tick()
        self.controller.policy.auto_failback = True
        for sample in (health(propagated=False), health(), health(), health(connected=True)):
            status = self.observe(sample)
            self.assertTrue(status["rfid_only"])
            self.assertFalse(status["healthy"] or status["prepared"])
            self.controller.tick()
        self.controller.policy.auto_failback = False
        self.assertTrue(self.observe(health(True, False))["healthy"])
        self.controller.tick()
        self.assertEqual(self.store.grant.call_args_list, [call("b")]*6)
        self.store.fault.assert_not_called()
        self.node.processes.start.assert_not_called()
        self.node.processes.stop.assert_not_called()

    def test_only_known_flow_or_transport_faults(self):
        sample = health(connected=True)
        self.assertFalse(rfid_only(sample))
        fail(sample, "RfidReader", "business_flow", "rfid_business_flow_fault_latched")
        self.assertTrue(rfid_only(sample))
        for service, key in (("RfidReader", "database"), ("RfidReader", "delivery_writer"),
                             ("RfidReader", "reader_loop"), ("RfidReader", "local_spool"),
                             ("RfidReader", "business_flow"), ("RfidReader", "rfid_tcp"),
                             ("Yolo", "camera_1"), ("RusGuardSync", "sync_loop"),
                             ("Aggregator", "pipeline"), ("Aggregator", "rfid_reader"),
                             ("WebDashboard", "database"), ("WebDashboard", "web_port")):
            with self.subTest(service=service, key=key):
                sample = health()
                fail(sample, service, key, "stale")
                self.assertFalse(rfid_only(sample))
        for name in ("RfidReader", "Aggregator", "WebDashboard"):
            sample = health()
            sample[name]["detail"]["fatal"] = True
            self.assertFalse(rfid_only(sample))
        sample = health()
        del sample["RfidReader"]["detail"]["dependencies"]["local_spool"]
        self.assertFalse(rfid_only(sample))

    def test_stale_peer_warning_cannot_keep_lease_forever(self):
        self.observe(health())
        self.node.rfid_retry = (9, time.monotonic()-16)
        self.assertFalse(self.observe(health(True))["rfid_only"])

    def test_probation_preflight_exit_and_operator_remain_strict(self):
        self.node.updates.state["pending"] = True
        self.assertFalse(self.observe(health())["rfid_only"])
        self.node.updates.state["pending"] = False
        self.node.preflight_at -= 100
        self.assertFalse(self.observe(health())["rfid_only"])
        self.node.preflight_at += 100
        self.node.processes.alive.return_value = False
        self.assertFalse(self.observe(health())["rfid_only"])
        self.node.processes.alive.return_value = True
        self.assertTrue(self.observe(health())["rfid_only"])
        self.node.operator_maintenance = True
        self.assertFalse(self.node.snapshot()["rfid_only"])

    @patch("guardian.controller.get_json")
    def test_other_failure_or_foreign_epoch_still_fences_before_failover(self, _):
        for change in (dict(epoch=8), dict(sample_age=11), dict(active=False), dict(faulted=True),
                       dict(operator_maintenance=True), dict(rfid_only=False), dict(fencing_protocol=1)):
            with self.subTest(change=change):
                status = self.observe(health())
                status.update(change)
                self.controller.poll = lambda n: (n["id"], status if n["id"] == "b" else dict(prepared=True))
                self.store.reset_mock()
                self.controller.tick()
                self.store.fault.assert_called_once_with("b")
                self.assertEqual(self.store.grant.call_args_list, [call(None), call("a")])
