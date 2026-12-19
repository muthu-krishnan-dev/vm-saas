#!/usr/bin/env python3
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import orchestration_scheduler as sched
from orchestration_validation import validate_application


def now():
    return datetime.now(timezone.utc)


def node(node_id, *, cpu=8.0, memory=8192, disk=200.0, labels=None,
         capabilities=None, eligible=True, lifecycle="REGISTERED"):
    return {
        "nodeId": node_id,
        "enabled": True,
        "schedulingEligible": eligible,
        "maintenanceMode": False,
        "lifecycleState": lifecycle,
        "resources": {"cpuCores": cpu, "memoryMb": memory,
                      "dataDiskGb": disk, "rootDiskGb": 50.0},
        "labels": labels or {},
        "capabilities": capabilities or [],
    }


def health(*, observed_at=None, state="AVAILABLE", ssh="ok", provider="running",
           metrics=None, failures=0):
    return {
        "health_state": state,
        "provider_state": provider,
        "ssh_state": ssh,
        "consecutive_failures": failures,
        "metrics": metrics or {},
        "observed_at": (observed_at or now()).isoformat(),
    }


def app(*, cpu=1.0, memory=512, disk=0, placement=None, stateful=False,
        max_workloads=None, separation=None):
    spec = {
        "resources": {"cpuCores": cpu, "memoryMb": memory, "diskMb": disk},
        "placement": placement or {"mode": "SPREAD"},
    }
    if max_workloads is not None:
        spec["placement"]["maxWorkloadCount"] = max_workloads
    if separation is not None:
        spec["placement"]["minWorkerSeparation"] = separation
    if stateful:
        spec["stateful"] = True
        spec["storage"] = {"portability": "worker-local", "persistent": True}
    data = {
        "appId": str(uuid.uuid4()),
        "name": "checkout-api",
        "appType": "STATEFUL" if stateful else "SERVICE",
        "image": "registry.example.com/team/checkout:1.4.2",
        "spec": spec,
    }
    return validate_application(data)


def placement(app_id, replica_index, node_id, *, state="RUNNING", owner=None,
              resources=None):
    return {
        "appId": str(app_id),
        "replicaIndex": replica_index,
        "nodeId": node_id,
        "actualState": state,
        "storageOwnerNodeId": owner or node_id,
        "portable": False,
        "resources": resources or {"cpuCores": 0.25, "memoryMb": 128},
    }


class SchedulerTests(unittest.TestCase):
    def test_ready_node_wins_over_more_capacity_sleeping_node(self):
        application = app(cpu=2, memory=2048)
        nodes = [node("vm_small", cpu=4, memory=4096),
                 node("vm_large", cpu=64, memory=65536)]
        health_by_node = {
            "vm_small": health(),
            "vm_large": health(state="SLEEPING", provider="paused"),
        }
        decision = sched.schedule(
            application, 0, nodes, health_by_node=health_by_node,
            config=sched.SchedulerConfig(allow_wake=True))
        self.assertEqual(decision["selectedNodeId"], "vm_small")
        self.assertFalse(decision["wakeRequired"])

    def test_stale_and_unverified_health_rejected(self):
        application = app()
        nodes = [node("vm_stale"), node("vm_unverified")]
        health_by_node = {
            "vm_stale": health(observed_at=now() - timedelta(seconds=1800)),
            "vm_unverified": health(ssh="skipped"),
        }
        decision = sched.schedule(application, 0, nodes,
                                  health_by_node=health_by_node)
        self.assertIsNone(decision["selectedNodeId"])
        self.assertIn("stale_health", decision["blockingConstraints"])
        self.assertIn("ssh_unverified", decision["blockingConstraints"])

    def test_reservations_and_allocations_enforce_capacity(self):
        application = app(cpu=1, memory=4096)
        small = node("vm_small", cpu=2, memory=4096)
        large = node("vm_large", cpu=16, memory=16384)
        existing = placement("other-app", 0, "vm_large",
                             resources={"cpuCores": 1, "memoryMb": 2048})
        decision = sched.schedule(
            application, 0, [small, large],
            health_by_node={"vm_small": health(), "vm_large": health()},
            placements=[existing],
            workload_specs={("other-app", 0): {"resources": {"cpuCores": 1, "memoryMb": 2048}}})
        self.assertEqual(decision["selectedNodeId"], "vm_large")
        small_candidate = next(c for c in decision["candidates"]
                               if c["nodeId"] == "vm_small")
        self.assertIn("insufficient_memory", small_candidate["reasons"])

    def test_required_labels_capabilities_and_exclusions(self):
        application = app(placement={
            "mode": "PREFER",
            "requiredLabels": {"role": "worker"},
            "requiredCapabilities": ["docker"],
            "excludedNodeIds": ["vm_bad"],
        })
        nodes = [node("vm_bad", labels={"role": "worker"}, capabilities=["docker"]),
                 node("vm_missing", labels={"role": "control"}, capabilities=["docker"]),
                 node("vm_ok", labels={"role": "worker"}, capabilities=["docker"])]
        decision = sched.schedule(
            application, 0, nodes,
            health_by_node={n["nodeId"]: health() for n in nodes})
        self.assertEqual(decision["selectedNodeId"], "vm_ok")
        bad = next(c for c in decision["candidates"] if c["nodeId"] == "vm_bad")
        missing = next(c for c in decision["candidates"] if c["nodeId"] == "vm_missing")
        self.assertIn("excluded_node", bad["reasons"])
        self.assertIn("missing_label:role=worker", missing["reasons"])

    def test_spread_avoids_second_replica_on_same_worker(self):
        application = app(placement={"mode": "SPREAD", "minWorkerSeparation": 2})
        nodes = [node("vm_a"), node("vm_b")]
        existing = placement(application["appId"], 0, "vm_a")
        decision = sched.schedule(
            application, 1, nodes,
            health_by_node={"vm_a": health(), "vm_b": health()},
            placements=[existing])
        self.assertEqual(decision["selectedNodeId"], "vm_b")
        first = next(c for c in decision["candidates"] if c["nodeId"] == "vm_a")
        self.assertIn("spread_separation", first["reasons"])

    def test_stateful_local_storage_owner_respected(self):
        application = app(stateful=True)
        nodes = [node("vm_a"), node("vm_b")]
        existing = placement(application["appId"], 0, "vm_b", state="STOPPED",
                             owner="vm_b")
        decision = sched.schedule(
            application, 0, nodes,
            health_by_node={"vm_a": health(), "vm_b": health()},
            placements=[existing])
        self.assertEqual(decision["selectedNodeId"], "vm_b")
        moved = next(c for c in decision["candidates"] if c["nodeId"] == "vm_a")
        self.assertIn("unsafe_local_storage_move", moved["reasons"])

    def test_wake_required_only_when_explicitly_allowed(self):
        application = app()
        nodes = [node("vm_sleeping", lifecycle="SLEEPING")]
        health_by_node = {"vm_sleeping": health(state="SLEEPING", provider="paused",
                                                 ssh="skipped")}
        blocked = sched.schedule(application, 0, nodes,
                                 health_by_node=health_by_node)
        self.assertIsNone(blocked["selectedNodeId"])
        self.assertIn("wake_disabled", blocked["blockingConstraints"])
        allowed = sched.schedule(
            application, 0, nodes, health_by_node=health_by_node,
            config=sched.SchedulerConfig(allow_wake=True))
        self.assertEqual(allowed["selectedNodeId"], "vm_sleeping")
        self.assertTrue(allowed["wakeRequired"])

    def test_required_node_never_falls_back_when_unavailable(self):
        application = app(placement={"mode": "PIN", "requiredNodeId": "vm_a"})
        nodes = [node("vm_a"), node("vm_b")]
        health_by_node = {
            "vm_a": health(observed_at=now() - timedelta(seconds=1800)),
            "vm_b": health(),
        }
        decision = sched.schedule(application, 0, nodes,
                                  health_by_node=health_by_node)
        self.assertIsNone(decision["selectedNodeId"])
        self.assertIn("stale_health", decision["blockingConstraints"])

    def test_workload_count_limit_enforced(self):
        application = app(max_workloads=1)
        nodes = [node("vm_a")]
        existing = placement("other-app", 0, "vm_a")
        decision = sched.schedule(
            application, 0, nodes, health_by_node={"vm_a": health()},
            placements=[existing],
            workload_specs={("other-app", 0): {"resources": {"cpuCores": 0.25, "memoryMb": 128}}})
        self.assertIsNone(decision["selectedNodeId"])
        self.assertIn("workload_limit", decision["blockingConstraints"])


if __name__ == "__main__":
    unittest.main()
