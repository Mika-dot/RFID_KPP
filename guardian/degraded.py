"""Recognize a retrying RFID input without declaring the stack healthy."""
from __future__ import annotations

import re

from guardian.config import SERVICES


# The SDK is already retrying this single physical reader. An absent worker,
# a failed watchdog, SQL, a spool or any other dependency is NOT this case.
_READER = {"database", "rfid_reader", "rfid_tcp", "reader_loop",
           "delivery_writer", "local_spool", "business_flow"}
_FLOW_FAILURES = {
    "rfid_stale_while_video_active", "rfid_stale_while_video_and_warehouse_active",
    "rfid_business_flow_fault_latched",
}
_FLOW_WARNINGS = {
    "rfid_stale_with_partial_activity_evidence", "rfid_historical_activity_evidence_contradicted",
}


def _dependencies(services, name, required):
    item = services.get(name)
    if not isinstance(item, dict):
        return None
    detail = item.get("detail")
    if (not isinstance(detail, dict) or detail.get("service") != "Perimeter." + name
            or detail.get("fatal") is not False or type(item.get("ok")) is not bool
            or detail.get("status") != ("ok" if item["ok"] else "degraded")):
        return None
    deps = detail.get("dependencies")
    if (not isinstance(deps, dict) or not required.issubset(deps)
            or not all(isinstance(value, dict) for value in deps.values())):
        return None
    return deps


def _peer_only(services, name, required, peer):
    deps = _dependencies(services, name, required)
    if deps is None:
        return False
    missing = {key for key, value in deps.items() if value.get("status") != "ok"}
    if services[name]["ok"]:
        return not missing
    return (missing == {peer} and deps[peer].get("status") == "unavailable"
            and deps[peer].get("detail") == "peer_not_ready")


def rfid_only(services, *, recovering=False):
    """Match the actual readiness graph, including lagging peer heartbeats."""
    if not isinstance(services, dict) or set(services) != set(SERVICES):
        return False
    for name in ("Yolo", "RusGuardSync"):
        if not isinstance(services[name], dict) or services[name].get("ok") is not True:
            return False
    if not _peer_only(services, "Aggregator", {"database", "pipeline", "rusguard", "yolo", "rfid_reader"}, "rfid_reader"):
        return False
    if not _peer_only(services, "WebDashboard", {"database", "web_port", "aggregator"}, "aggregator"):
        return False
    deps = _dependencies(services, "RfidReader", _READER)
    if deps is None:
        return False
    evidence = False
    for key, value in deps.items():
        status, reason = value.get("status"), value.get("detail")
        if status == "ok":
            continue
        if key == "business_flow" and status == "degraded" and reason in _FLOW_WARNINGS:
            continue
        if status != "unavailable" or not isinstance(reason, str):
            return False
        if key in {"rfid_reader", "rfid_tcp"} and re.fullmatch(
                r"disconnected|(?:connect|receive|inventory)_code_-?\d+|controlled_session_recovery_\d+", reason):
            evidence = True
        elif key == "business_flow" and reason in _FLOW_FAILURES:
            evidence = True
        else:
            return False
    if services["RfidReader"]["ok"]:
        return recovering and not evidence and not (services["Aggregator"]["ok"] and services["WebDashboard"]["ok"])
    return evidence
