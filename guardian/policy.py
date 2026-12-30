from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Observation:
    prepared: bool = False
    healthy: bool = False
    faulted: bool = False
    reachable: bool = False
    rfid_only: bool = False


class Policy:
    """No LLM input is accepted by the election state machine."""

    def __init__(self, nodes, recovery_seconds=120, startup_seconds=120, auto_failback=False):
        self.nodes = sorted(nodes, key=lambda n: n["priority"])
        self.recovery_seconds = recovery_seconds
        self.startup_seconds = startup_seconds
        self.auto_failback = auto_failback
        self.stable = {}
        self.proven = set()
        self.lease_identity = None

    def choose(self, lease, observations, now):
        identity = (lease.get("owner"), lease.get("epoch")) if lease.get("valid") else None
        if identity != self.lease_identity:
            self.proven.clear()
            self.lease_identity = identity
        for n in self.nodes:
            nid = n["id"]
            obs = observations.get(nid, Observation())
            if obs.prepared and obs.reachable and not obs.faulted:
                self.stable.setdefault(nid, now)
            else:
                self.stable.pop(nid, None)
        current = lease.get("owner") if lease.get("valid") else None
        if current:
            obs = observations.get(current, Observation())
            if not obs.reachable or obs.faulted:
                current = None
            elif obs.rfid_only and not obs.healthy:
                # Renew this owner only. Do not mark it proven, admit a planned
                # handoff, or promote a peer just to retry the same peripheral.
                return current
            elif not obs.healthy and lease["age"] >= self.startup_seconds:
                current = None
            # All other degraded samples still fault a previously healthy stack.
            elif not obs.healthy and current in self.proven:
                current = None
            if obs.healthy:
                self.proven.add(lease["owner"])
        candidates = [n["id"] for n in self.nodes if n["id"] in self.stable]
        if current is None:
            # Do not immediately choose the failed owner again in this cycle.
            candidates = [n for n in candidates if n != lease.get("owner")]
            if not lease.get("valid"):
                candidates = [n["id"] for n in self.nodes if n["id"] in self.stable]
            return candidates[0] if candidates else None
        # Recovery makes a node eligible for the next failure, not a reason
        # to interrupt a healthy owner. Explicit operator handoffs stay separate.
        if not self.auto_failback:
            return current
        rank = {n["id"]: n["priority"] for n in self.nodes}
        for nid in candidates:
            if rank[nid] < rank[current] and now - self.stable[nid] >= self.recovery_seconds:
                self.proven.discard(nid)
                return nid
        return current
