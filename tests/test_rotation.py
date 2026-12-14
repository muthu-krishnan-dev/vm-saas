#!/usr/bin/env python3
"""Phase C rotation simulation tests (fakes only: no DB connections, no VMs)."""
import random
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fleet_monitor as fm  # noqa: E402
import infra as infra_cli  # noqa: E402
import rotation as rot  # noqa: E402

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
CFG = rot.RotationConfig()


def node(node_id="cand1", **over):
    base = {
        "nodeId": node_id, "lifecycleState": "REGISTERED", "enabled": True,
        "schedulingEligible": True, "maintenanceMode": False, "controllerEligible": True,
        "deletedAt": None,
        "capabilities": ["ANSIBLE_RUNNER", "CONTAINER_RUNTIME"],
        "connection": {"ansibleConnection": "ssh", "ansibleHost": "h.example",
                       "ansiblePort": 2222, "ansibleUser": "u",
                       "privateKeyRef": "secrets/ssh/automation_ed25519"},
        "metadata": {"availability": {"idle_pause_possible": True}},
    }
    base.update(over)
    return base


def latest(health="AVAILABLE", seconds_ago=10, **kw):
    row = {"health_state": health, "ssh_state": "ok" if health == "AVAILABLE" else "timeout",
           "provider_state": None, "observed_at": NOW - timedelta(seconds=seconds_ago),
           "last_success_at": NOW - timedelta(seconds=seconds_ago), "metrics": {}}
    row.update(kw)
    return row


def reasons(n, **kw):
    kw.setdefault("current_controller_id", "ctrl_a")
    kw.setdefault("now", NOW)
    return rot.candidate_exclusion_reasons(n, CFG, **kw)


class CandidateExclusionTests(unittest.TestCase):
    def test_clean_node_eligible(self):
        self.assertEqual(reasons(node()), [])

    def test_each_exclusion(self):
        cases = [
            (node("vm_lin"), "runner_b_forbidden"),
            (node("x", deletedAt="2026-01-01T00:00:00Z"), "deleted"),
            (node("ctrl_a"), "current_controller"),
            (node("x", enabled=False), "disabled"),
            (node("x", maintenanceMode=True), "maintenance_mode"),
            (node("x", lifecycleState="DISABLED"), "lifecycle_not_operational:DISABLED"),
            (node("x", lifecycleState="SLEEPING"), "lifecycle_not_operational:SLEEPING"),
            (node("x", schedulingEligible=False), "scheduling_ineligible"),
            (node("x", controllerEligible=False), "not_controller_eligible"),
            (node("x", capabilities=["CONTAINER_RUNTIME"]), "missing_capabilities:ANSIBLE_RUNNER"),
        ]
        for n, expected in cases:
            self.assertIn(expected, reasons(n), (n["nodeId"], reasons(n)))

    def test_local_node_excluded(self):
        n = node("x")
        n["connection"] = dict(n["connection"], ansibleConnection="local")
        self.assertIn("local_node", reasons(n))
        self.assertIn("connection_not_ssh", reasons(n))

    def test_incomplete_connection(self):
        n = node("x")
        n["connection"] = dict(n["connection"], privateKeyRef=None)
        self.assertIn("incomplete_connection:private_key_ref", reasons(n))

    def test_cooldown_active_and_expired(self):
        n = node("x")
        self.assertIn("candidate_cooldown", rot.candidate_exclusion_reasons(
            n, CFG, current_controller_id="ctrl_a", now=NOW,
            last_failed_candidate="x", last_failed_at=NOW - timedelta(minutes=5)))
        self.assertNotIn("candidate_cooldown", rot.candidate_exclusion_reasons(
            n, CFG, current_controller_id="ctrl_a", now=NOW,
            last_failed_candidate="x", last_failed_at=NOW - timedelta(hours=3)))


class SelectionTests(unittest.TestCase):
    def test_avoids_immediate_repeat_and_least_used(self):
        nodes = [node("a"), node("b"), node("c")]
        chosen, _ = rot.select_candidate(
            nodes, CFG, current_controller_id="ctrl", now=NOW,
            last_candidate="a", history_counts={"a": 0, "b": 0, "c": 1},
            rng=random.Random(1))
        self.assertEqual(chosen["nodeId"], "b")  # not repeat, least handovers

    def test_deterministic_with_seed(self):
        nodes = [node("a"), node("b"), node("c")]
        first, _ = rot.select_candidate(nodes, CFG, current_controller_id="ctrl",
                                        now=NOW, rng=random.Random(42))
        second, _ = rot.select_candidate(nodes, CFG, current_controller_id="ctrl",
                                         now=NOW, rng=random.Random(42))
        self.assertEqual(first["nodeId"], second["nodeId"])

    def test_no_eligible(self):
        nodes = [node("vm_lin"), node("ctrl", lifecycleState="DISABLED")]
        chosen, excluded = rot.select_candidate(
            nodes, CFG, current_controller_id="ctrl", now=NOW, rng=random.Random(1))
        self.assertIsNone(chosen)
        self.assertIn("runner_b_forbidden", excluded["vm_lin"])

    def test_pinned_candidate_overrides_counts_and_repeat(self):
        cfg = rot.RotationConfig(pinned_candidate="sleepy")
        nodes = [node("brave"), node("sleepy"), node("warm")]
        chosen, _ = rot.select_candidate(
            nodes, cfg, current_controller_id="ctrl", now=NOW,
            last_candidate="sleepy", history_counts={"brave": 0, "sleepy": 3, "warm": 0},
            rng=random.Random(1))
        self.assertEqual(chosen["nodeId"], "sleepy")

    def test_pinned_ineligible_fails_closed_no_fallback(self):
        cfg = rot.RotationConfig(pinned_candidate="vm_lin")
        nodes = [node("vm_lin"), node("brave")]
        chosen, excluded = rot.select_candidate(
            nodes, cfg, current_controller_id="ctrl", now=NOW, rng=random.Random(1))
        self.assertIsNone(chosen)
        self.assertIn("runner_b_forbidden", excluded["vm_lin"])
        cfg_current = rot.RotationConfig(pinned_candidate="ctrl")
        chosen2, excluded2 = rot.select_candidate(
            [node("vm_lin"), node("brave"), node("ctrl")], cfg_current,
            current_controller_id="ctrl", now=NOW, rng=random.Random(1))
        self.assertIsNone(chosen2)
        self.assertIn("current_controller", excluded2["ctrl"])


class ScheduleTests(unittest.TestCase):
    def test_random_interval_bounds(self):
        rng = random.Random(7)
        for _ in range(200):
            self.assertTrue(7200 <= rot.random_interval(rng, CFG) <= 10800)

    def test_config_validation(self):
        with self.assertRaises(rot.RotationError):
            rot.RotationConfig(min_interval_seconds=100, max_interval_seconds=99).validate()
        with self.assertRaises(rot.RotationError):
            rot.RotationConfig(wake_policy="ALWAYS").validate()


class ReadinessTests(unittest.TestCase):
    def test_ready_fresh_available(self):
        self.assertEqual(rot.readiness(latest(), now=NOW, stale_after_seconds=900), (True, "ready"))

    def test_not_ready_cases(self):
        self.assertFalse(rot.readiness(None, now=NOW, stale_after_seconds=900)[0])
        self.assertFalse(rot.readiness(latest(seconds_ago=3600), now=NOW, stale_after_seconds=900)[0])
        self.assertFalse(rot.readiness(latest(provider_state="stopped"), now=NOW, stale_after_seconds=900)[0])
        self.assertFalse(rot.readiness(latest(health="SUSPECT"), now=NOW, stale_after_seconds=900)[0])

    def test_distinct_reasons(self):
        cases = [
            (latest(health="SLEEPING"), "sleeping_auto_paused"),
            (latest(health="AUTO_PAUSED"), "auto_paused_wake_in_progress"),
            (latest(health="SUSPECT", ssh_state="auth_failed"), "ssh_auth_or_config_failure"),
            (latest(ssh_state="provider_stopped"), "provider_stopped"),
            (latest(seconds_ago=3600), "stale_evidence"),
            (latest(ssh_state="skipped"), "tailscale_only_evidence"),
        ]
        for row, expected in cases:
            self.assertEqual(rot.readiness(row, now=NOW, stale_after_seconds=900),
                             (False, expected), (row, expected))


def state_row(**over):
    base = {"state": "ACTIVE", "current_controller": "ctrl_a", "next_candidate": None,
            "next_handover_at": NOW + timedelta(hours=2), "leadership_generation": 1,
            "last_candidate": None, "last_candidate_failed_at": None}
    base.update(over)
    return base


class PlanTests(unittest.TestCase):
    def test_no_schedule_preview(self):
        plan = rot.plan_rotation(None, [node()], {}, now=NOW, config=CFG, rng=random.Random(3))
        self.assertEqual(plan["action"], "schedule_preview")
        self.assertFalse(plan["due"])

    def test_not_due_waits(self):
        plan = rot.plan_rotation(state_row(), [node()], {}, now=NOW, config=CFG)
        self.assertEqual(plan["action"], "wait")

    def test_due_ready_no_wake(self):
        plan = rot.plan_rotation(state_row(next_handover_at=NOW - timedelta(minutes=1)),
                                 [node("cand1")], {"cand1": latest()}, now=NOW, config=CFG)
        self.assertEqual(plan["action"], "prepare")
        self.assertEqual(plan["candidate_id"], "cand1")
        self.assertFalse(plan["wake_required"])
        self.assertEqual(plan["candidate_readiness"], "ready")

    def test_due_sleeping_policy_none_aborts(self):
        plan = rot.plan_rotation(state_row(next_handover_at=NOW - timedelta(minutes=1)),
                                 [node("cand1")], {"cand1": latest("SLEEPING")},
                                 now=NOW, config=CFG)
        self.assertEqual(plan["action"], "abort")
        self.assertFalse(plan["wake_permitted"])
        self.assertTrue(plan["wake_required"])
        self.assertEqual(plan["candidate_readiness"], "sleeping_auto_paused")

    def test_due_provider_stopped_aborts_even_with_wake_policy(self):
        cfg = rot.RotationConfig(wake_policy="NEXT_CANDIDATE")
        stopped = latest(health="UNAVAILABLE", ssh_state="provider_stopped",
                         provider_state="stopped")
        plan = rot.plan_rotation(state_row(next_handover_at=NOW - timedelta(minutes=1)),
                                 [node("cand1")], {"cand1": stopped},
                                 now=NOW, config=cfg)
        self.assertEqual(plan["action"], "abort")
        self.assertFalse(plan["wake_permitted"])
        self.assertFalse(plan["wake_required"])
        self.assertEqual(plan["candidate_readiness"], "provider_stopped")

    def test_due_sleeping_next_candidate_permits_one_wake(self):
        cfg = rot.RotationConfig(wake_policy="NEXT_CANDIDATE")
        plan = rot.plan_rotation(state_row(next_handover_at=NOW - timedelta(minutes=1)),
                                 [node("cand1")], {"cand1": latest("SLEEPING")},
                                 now=NOW, config=cfg)
        self.assertEqual(plan["action"], "prepare")
        self.assertTrue(plan["wake_permitted"])


class FakeStore:
    def __init__(self, state=None):
        self.state = state
        self.writes = []
        self.history = []

    def load_state(self):
        return self.state

    def save_state(self, fields):
        self.writes.append(("save", dict(fields)))
        self.state = {**(self.state or {"id": 1}), **fields}
        return self.state

    def ensure_schedule(self, now, rng, config, current_controller=None):
        self.writes.append(("ensure", {}))
        if self.state is not None:
            return self.state, False
        self.state = {"state": "ACTIVE", "current_controller": current_controller,
                      "next_candidate": None,
                      "next_handover_at": now + timedelta(seconds=rot.random_interval(rng, config)),
                      "leadership_generation": None, "last_candidate": None,
                      "last_candidate_failed_at": None}
        return self.state, True

    def append_history(self, **kw):
        self.writes.append(("history", kw))
        self.history.append(kw)
        return {"id": len(self.history), **kw}

    def counts_by_candidate(self):
        return {h["to_candidate"]: 1 for h in self.history
                if h.get("outcome") == "succeeded" and h.get("to_candidate")}


class FakeOps:
    def __init__(self, generation=1, takeover_ok=True, status_override=None):
        self.generation = generation
        self.owner_name = "host-a"
        self.released = False
        self.ensured = False
        self.reacquired = False
        self.takeover_ok = takeover_ok
        self.status_override = status_override

    def _status(self):
        if self.status_override is not None:
            return self.status_override
        if self.released:
            return {"leader_active": True, "holder": "host-b", "generation": 2}
        return {"leader_active": True, "holder": self.owner_name, "generation": self.generation}

    def ensure_current(self):
        self.ensured = True
        return {"ok": True, "generation": self.generation, "owner": self.owner_name}

    def release_current(self):
        self.released = True
        return {"ok": True}

    def wait_for_takeover(self, generation_before, timeout):
        if not self.takeover_ok:
            return {"ok": False, "reason": "timeout"}
        status = self._status()
        if status["generation"] > generation_before:
            return {"ok": True, "generation": status["generation"], "holder": status["holder"]}
        return {"ok": False, "reason": "timeout"}

    def reacquire_self(self):
        self.reacquired = True
        self.released = False
        self.generation = 3
        return {"ok": True, "generation": 3}

    def heartbeat_current(self):
        return {"ok": not self.released}


def due_state():
    return state_row(next_handover_at=NOW - timedelta(minutes=1))


class ExecuteTests(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        store = FakeStore(due_state())
        result = rot.execute_rotation(store, nodes=[node("cand1")],
                                      latest_by_id={"cand1": latest()}, now=NOW,
                                      config=CFG, current_controller_id="ctrl_a", dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(store.writes, [])

    def test_successful_handover_increments_generation_and_fences_old(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        result = rot.execute_rotation(store, nodes=[node("cand1")],
                                      latest_by_id={"cand1": latest()}, now=NOW,
                                      config=CFG, current_controller_id="ctrl_a",
                                      leadership_ops=ops, dry_run=False, rng=random.Random(2))
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["generation_before"], result["generation_after"]), (1, 2))
        self.assertFalse(result["wake_attempted"])
        self.assertEqual(store.history[-1]["outcome"], "succeeded")
        self.assertEqual(store.state["current_controller"], "cand1")
        self.assertEqual(store.state["state"], "ACTIVE")
        self.assertGreater(store.state["next_handover_at"], NOW)
        # old leader (this ops identity) is fenced after takeover
        self.assertFalse(ops.heartbeat_current()["ok"])

    def test_actual_holder_wins_takeover_is_persisted_as_current(self):
        # Another host's standby wins the released lease: persisted current
        # must be the actual holder, not the selected candidate.
        other = node("cand2")
        other["metadata"] = {"instabox_name": "host-c",
                             "availability": {"idle_pause_possible": True}}
        store = FakeStore(due_state())
        ops = FakeOps(status_override={"leader_active": True, "holder": "host-c",
                                       "generation": 2})
        result = rot.execute_rotation(
            store, nodes=[node("cand1"), other],
            latest_by_id={"cand1": latest(), "cand2": latest()}, now=NOW,
            config=rot.RotationConfig(pinned_candidate="cand1"),
            current_controller_id="ctrl_a", leadership_ops=ops, dry_run=False,
            rng=random.Random(2))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["candidate_id"], "cand1")
        self.assertEqual(store.state["current_controller"], "cand2")
        self.assertEqual(store.state["last_candidate"], "cand1")
        self.assertEqual(store.history[-1]["detail"]["actual_controller"], "cand2")

    def test_actual_holder_matches_stripped_instabox_hostname(self):
        # Runner A: hostname instabox-linux-workspace, registry
        # instabox_name linux-workspace — prefix-insensitive match required.
        other = node("worker_mgmt")
        other["metadata"] = {"instabox_name": "linux-workspace",
                             "availability": {"idle_pause_possible": True}}
        store = FakeStore(due_state())
        ops = FakeOps(status_override={
            "leader_active": True, "holder": "instabox-linux-workspace",
            "generation": 2})
        result = rot.execute_rotation(
            store, nodes=[node("cand1"), other],
            latest_by_id={"cand1": latest(), "worker_mgmt": latest()},
            now=NOW, config=rot.RotationConfig(pinned_candidate="cand1"),
            current_controller_id="ctrl_a", leadership_ops=ops, dry_run=False,
            rng=random.Random(2))
        self.assertTrue(result["ok"], result)
        self.assertEqual(store.state["current_controller"], "worker_mgmt")
        self.assertEqual(store.history[-1]["detail"]["actual_controller"],
                         "worker_mgmt")

    def test_not_ready_none_never_wakes_and_preserves_leader(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        calls = []
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": latest("SLEEPING")},
            now=NOW, config=CFG, current_controller_id="ctrl_a", leadership_ops=ops,
            wake_fn=lambda c, p: calls.append(c) or latest(), dry_run=False,
            rng=random.Random(2))
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "failed_not_ready")
        self.assertEqual(calls, [])
        self.assertFalse(ops.released)
        self.assertEqual(store.history[-1]["outcome"], "failed_not_ready")

    def test_next_candidate_wakes_exactly_once(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        calls = []
        mutex_events = []

        class Mutex:
            def acquire(self):
                mutex_events.append("acquire")
                return {"ok": True}
            def release(self):
                mutex_events.append("release")
                return {"ok": True}

        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": latest("SLEEPING")},
            now=NOW, config=rot.RotationConfig(wake_policy="NEXT_CANDIDATE"),
            current_controller_id="ctrl_a", leadership_ops=ops, wake_mutex=Mutex(),
            wake_fn=lambda c, p: calls.append(c["nodeId"]) or latest(),
            dry_run=False, rng=random.Random(2))
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, ["cand1"])
        self.assertEqual(mutex_events, ["acquire", "release"])
        self.assertTrue(result["wake_attempted"])

    def test_wake_mutex_held_aborts_without_wake(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        calls = []

        class Mutex:
            def acquire(self):
                return {"ok": False, "reason": "lease_held"}
            def release(self):
                return {"ok": True}

        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": latest("SLEEPING")},
            now=NOW, config=rot.RotationConfig(wake_policy="NEXT_CANDIDATE"),
            current_controller_id="ctrl_a", leadership_ops=ops, wake_mutex=Mutex(),
            wake_fn=lambda c, p: calls.append(c) or latest(),
            dry_run=False, rng=random.Random(2))
        self.assertEqual(result["outcome"], "failed_wake")
        self.assertEqual(calls, [])
        self.assertFalse(ops.released)

    def test_wake_still_unready_preserves_leader(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": latest("SLEEPING")},
            now=NOW, config=rot.RotationConfig(wake_policy="NEXT_CANDIDATE"),
            current_controller_id="ctrl_a", leadership_ops=ops,
            wake_fn=lambda c, p: latest("SLEEPING"), dry_run=False, rng=random.Random(2))
        self.assertEqual(result["outcome"], "failed_wake")
        self.assertFalse(ops.released)
        self.assertEqual(store.state["last_candidate"], "cand1")

    def test_no_candidate_aborts(self):
        store = FakeStore(due_state())
        result = rot.execute_rotation(
            store, nodes=[node("vm_lin"), node("ctrl_a")], latest_by_id={},
            now=NOW, config=CFG, current_controller_id="ctrl_a",
            leadership_ops=FakeOps(), dry_run=False, rng=random.Random(2))
        self.assertEqual(result["outcome"], "failed_no_candidate")

    def test_db_unavailable_propagates_and_leader_untouched(self):
        class BrokenStore(FakeStore):
            def load_state(self):
                raise RuntimeError("connection refused")
        ops = FakeOps()
        with self.assertRaises(RuntimeError):
            rot.execute_rotation(BrokenStore(due_state()), nodes=[node("cand1")],
                                 latest_by_id={"cand1": latest()}, now=NOW, config=CFG,
                                 current_controller_id="ctrl_a", leadership_ops=ops,
                                 dry_run=False)
        self.assertFalse(ops.ensured)
        self.assertFalse(ops.released)

    def test_wait_when_not_due(self):
        store = FakeStore(state_row())
        result = rot.execute_rotation(store, nodes=[node("cand1")], latest_by_id={},
                                      now=NOW, config=CFG, current_controller_id="ctrl_a",
                                      leadership_ops=FakeOps(), dry_run=False)
        self.assertEqual(result["outcome"], "wait")
        self.assertEqual(store.writes, [])


    def test_provider_stopped_never_wakes(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        calls = []
        stopped = latest(health="UNAVAILABLE", ssh_state="provider_stopped",
                         provider_state="stopped")
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": stopped},
            now=NOW, config=rot.RotationConfig(wake_policy="NEXT_CANDIDATE"),
            current_controller_id="ctrl_a", leadership_ops=ops,
            wake_fn=lambda c, p: calls.append(c) or latest(),
            dry_run=False, rng=random.Random(2))
        self.assertEqual(result["outcome"], "failed_not_ready")
        self.assertEqual(result["detail"]["reason"], "provider_stopped")
        self.assertEqual(calls, [])
        self.assertFalse(ops.released)

    def test_takeover_timeout_restores_leadership(self):
        store = FakeStore(due_state())
        ops = FakeOps(takeover_ok=False)
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={"cand1": latest()},
            now=NOW, config=CFG, current_controller_id="ctrl_a",
            leadership_ops=ops, dry_run=False, rng=random.Random(2))
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "failed_leadership")
        self.assertTrue(ops.reacquired)
        self.assertEqual(store.state["state"], "ACTIVE")
        self.assertEqual(store.history[-1]["outcome"], "failed_leadership")

    def test_interrupted_handover_recovered_as_succeeded(self):
        # Old controller crashed mid-transfer; candidate already leads at gen 2.
        state = state_row(state="LEADERSHIP_TRANSFER", next_candidate="cand1",
                          leadership_generation=1,
                          next_handover_at=NOW - timedelta(minutes=5))
        store = FakeStore(state)
        ops = FakeOps(status_override={"leader_active": True, "holder": "host-b",
                                       "generation": 2})
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={}, now=NOW, config=CFG,
            current_controller_id="ctrl_a", leadership_ops=ops, dry_run=False,
            rng=random.Random(2))
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["recovered"])
        self.assertEqual(store.state["current_controller"], "cand1")
        self.assertEqual(store.history[-1]["outcome"], "succeeded")

    def test_interrupted_handover_recovered_by_restoring_old_leader(self):
        # Crash during preparation: original leader still holds gen 1.
        state = state_row(state="CANDIDATE_PREPARING", next_candidate="cand1",
                          leadership_generation=1,
                          next_handover_at=NOW - timedelta(minutes=5))
        store = FakeStore(state)
        ops = FakeOps(status_override={"leader_active": True, "holder": "host-a",
                                       "generation": 1})
        result = rot.execute_rotation(
            store, nodes=[node("cand1")], latest_by_id={}, now=NOW, config=CFG,
            current_controller_id="ctrl_a", leadership_ops=ops, dry_run=False,
            rng=random.Random(2))
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "aborted_interrupted")
        self.assertTrue(ops.reacquired)
        self.assertEqual(store.state["state"], "ACTIVE")

    def test_at_most_one_wake_across_fleet(self):
        store = FakeStore(due_state())
        ops = FakeOps()
        calls = []
        nodes = [node(f"cand{i}") for i in (1, 2, 3, 4)]
        latest_map = {n["nodeId"]: latest("SLEEPING") for n in nodes}
        result = rot.execute_rotation(
            store, nodes=nodes, latest_by_id=latest_map, now=NOW,
            config=rot.RotationConfig(wake_policy="NEXT_CANDIDATE"),
            current_controller_id="ctrl_a", leadership_ops=ops,
            wake_fn=lambda c, p: calls.append(c["nodeId"]) or latest("SLEEPING"),
            dry_run=False, rng=random.Random(2))
        self.assertEqual(result["outcome"], "failed_wake")
        self.assertEqual(len(calls), 1)  # exactly the selected candidate, nobody else

    def test_rotation_never_touches_recovery_subsystem(self):
        source = (ROOT / "scripts" / "rotation.py").read_text()
        self.assertNotIn("recovery_jobs", source)
        self.assertNotIn("recovery_executor", source)
        self.assertNotIn("recovery_policy", source)


class CliParserTests(unittest.TestCase):
    def test_rotation_parsers_carry_all_connection_args(self):
        parser = infra_cli.build_parser()
        for argv in (["rotation", "status"], ["rotation", "plan"], ["rotation", "run"],
                     ["rotation", "history"], ["rotation", "candidate"]):
            args = parser.parse_args(argv)
            for attr in ("schema", "db_url_env", "monitor_schema", "monitor_db_url_env",
                         "control_schema", "control_db_url_env"):
                self.assertTrue(hasattr(args, attr), (argv, attr))

    def test_rotation_pin_and_monitor_standby_args(self):
        parser = infra_cli.build_parser()
        args = parser.parse_args(["rotation", "run", "--candidate", "sleepy_crane"])
        self.assertEqual(args.pinned_candidate, "sleepy_crane")
        cfg = infra_cli._rotation_config(args)
        self.assertEqual(cfg.pinned_candidate, "sleepy_crane")
        margs = parser.parse_args(
            ["monitor", "run", "--leadership", "--leadership-wait", "--node", "sleepy_crane"])
        self.assertTrue(margs.leadership_wait)
        self.assertEqual(margs.node, "sleepy_crane")


class WakePolicyTests(unittest.TestCase):
    def test_resolve_matrix(self):
        self.assertTrue(fm.resolve_wake_enabled("episode"))
        self.assertTrue(fm.resolve_wake_enabled("episode", one_shot=True))
        self.assertFalse(fm.resolve_wake_enabled("none"))
        self.assertFalse(fm.resolve_wake_enabled("none", one_shot=True))
        self.assertFalse(fm.resolve_wake_enabled("manual"))
        self.assertTrue(fm.resolve_wake_enabled("manual", one_shot=True))
        self.assertFalse(fm.resolve_wake_enabled("next_candidate"))
        self.assertFalse(fm.resolve_wake_enabled("next_candidate", one_shot=True))
        with self.assertRaises(fm.MonitorError):
            fm.resolve_wake_enabled("bogus")

    def _args(self, **over):
        base = types.SimpleNamespace(monitor_schema="infra_monitoring", wake_policy="episode",
                                     no_wake=False)
        for k, v in over.items():
            setattr(base, k, v)
        return base

    def test_cli_config_mapping(self):
        self.assertTrue(infra_cli._monitor_config(self._args()).wake_enabled)
        self.assertFalse(infra_cli._monitor_config(self._args()).wake_enabled is False)
        self.assertFalse(infra_cli._monitor_config(
            self._args(wake_policy="manual")).wake_enabled)
        self.assertTrue(infra_cli._monitor_config(
            self._args(wake_policy="manual"), one_shot=True).wake_enabled)
        self.assertFalse(infra_cli._monitor_config(
            self._args(wake_policy="next_candidate"), one_shot=True).wake_enabled)
        self.assertFalse(infra_cli._monitor_config(
            self._args(no_wake=True), one_shot=True).wake_enabled)


if __name__ == "__main__":
    unittest.main()
