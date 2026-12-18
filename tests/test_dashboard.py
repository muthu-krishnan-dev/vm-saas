#!/usr/bin/env python3
"""Dashboard tests (Phase F): pure helpers, service merges over a fake
read-only provider, HTTP auth/error behavior, secret stripping, and
frontend state wiring. No database, no VM contact."""
import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_server as dash  # noqa: E402

NOW = dt.datetime(2026, 12, 14, 4, 0, 0, tzinfo=dt.timezone.utc)
SECRET_USER = "ibssh_TOPSECRETUSER"
SECRET_CONN = "postgresql://user:hunter2@db.example.invalid/x"


def raw_node(node_id, name):
    return {
        "nodeId": node_id,
        "displayName": node_id,
        "metadata": {"instabox_name": name, "instabox_id": f"id-{node_id}"},
        "lifecycleState": "REGISTERED",
        "enabled": True,
        "schedulingEligible": True,
        "maintenanceMode": False,
        "controllerEligible": True,
        "runtime": "vm",
        "labels": {"compute": "true"},
        "resources": {"cpuCores": 4, "memoryMb": 8192},
        # must never reach the API:
        "connection": {"ansibleUser": SECRET_USER,
                       "ansibleHost": "ssh.instabox.sh",
                       "privateKeyRef": "secrets/ssh/automation_ed25519"},
    }


def latest_row(health="AVAILABLE", ssh="skipped", minutes_ago=5, **kw):
    row = {
        "health_state": health,
        "provider_state": "running",
        "ssh_state": ssh,
        "runtime_state": "skipped",
        "failure_category": None,
        "failure_detail": None,
        "consecutive_failures": 0,
        "observed_at": NOW - dt.timedelta(minutes=minutes_ago),
        "last_success_at": NOW - dt.timedelta(minutes=minutes_ago),
        "metrics": {"guest_evidence": "alive"},
    }
    row.update(kw)
    return row


class FakeProvider:
    """Read-only provider double. Records every call so tests can prove
    the service only ever reads (no write-shaped methods exist/called)."""

    READ_METHODS = {"nodes", "latest", "observations", "events", "leadership",
                    "rotation_state", "rotation_history", "recovery_counts",
                    "recovery_jobs", "tailscale_peers"}

    def __init__(self, nodes=None, latest=None, fail_with=None):
        self._nodes = nodes if nodes is not None else [
            raw_node("brave_galaxy", "instabox-brave-galaxy-1363"),
            raw_node("worker_mgmt", "linux-workspace"),
        ]
        self._latest = latest if latest is not None else {
            "brave_galaxy": latest_row(),
            "worker_mgmt": latest_row(ssh="not_applicable", metrics={}),
        }
        self.fail_with = fail_with
        self.calls: list[str] = []

    def _call(self, name):
        self.calls.append(name)
        if self.fail_with is not None:
            raise self.fail_with

    def nodes(self):
        self._call("nodes"); return list(self._nodes)

    def latest(self):
        self._call("latest"); return dict(self._latest)

    def observations(self, node_id, limit):
        self._call("observations")
        return [{
            "health_state": "AVAILABLE", "ssh_state": "ok", "runtime_state": "ok",
            "failure_category": None,
            "observed_at": NOW - dt.timedelta(hours=3),
            "metrics": {"memory_total_mb": 8000, "memory_used_mb": 4000,
                        "load1": 0.5, "root_use_pct": "42%"},
        }, {
            "health_state": "SLEEPING", "ssh_state": "skipped", "runtime_state": "skipped",
            "failure_category": None,
            "observed_at": NOW - dt.timedelta(hours=1),
            "metrics": {"guest_evidence": "offline"},
        }][:limit]

    def events(self, limit):
        self._call("events"); return []

    def leadership(self):
        self._call("leadership")
        return {"ok": True, "leader_active": True,
                "holder": "instabox-brave-galaxy-1363", "generation": 42,
                "expires_at": NOW + dt.timedelta(minutes=4),
                "lease": {"acquired_at": NOW - dt.timedelta(hours=2),
                          "renewed_at": NOW - dt.timedelta(seconds=20),
                          "effective_state": "active"}}

    def rotation_state(self):
        self._call("rotation_state")
        return {"state": "ACTIVE", "current_controller": "brave_galaxy",
                "next_candidate": None,
                "next_handover_at": NOW + dt.timedelta(hours=1),
                "leadership_generation": 42, "last_candidate": "brave_galaxy",
                "last_candidate_failed_at": None, "min_interval_seconds": 7200,
                "max_interval_seconds": 10800, "wake_policy": "NEXT_CANDIDATE",
                "updated_at": NOW - dt.timedelta(hours=2)}

    def rotation_history(self, limit, offset=0):
        self._call("rotation_history")
        rows = [{
            "id": 10, "occurred_at": NOW - dt.timedelta(hours=2),
            "from_controller": "worker_mgmt", "to_candidate": "brave_galaxy",
            "outcome": "succeeded", "leadership_generation_before": 41,
            "leadership_generation_after": 42, "wake_attempted": True,
            "detail": {"actual_controller": "brave_galaxy",
                       "new_holder": "instabox-brave-galaxy-1363"},
        }]
        return rows[offset:]

    def recovery_counts(self):
        self._call("recovery_counts"); return {}

    def recovery_jobs(self, limit):
        self._call("recovery_jobs"); return []

    def tailscale_peers(self):
        self._call("tailscale_peers")
        return {"instabox-brave-galaxy-1363": {"online": True,
                                               "ips": ["100.64.0.1"],
                                               "last_seen": None}}


def make_service(provider):
    return dash.DashboardService(provider, now_fn=lambda: NOW)


class PureHelperTests(unittest.TestCase):
    def test_clamp_limit(self):
        self.assertEqual(dash.clamp_limit(None), 50)
        self.assertEqual(dash.clamp_limit("99999"), 200)
        self.assertEqual(dash.clamp_limit("0"), 1)
        self.assertEqual(dash.clamp_limit("junk"), 50)
        self.assertEqual(dash.parse_offset("-5"), 0)
        self.assertEqual(dash.parse_offset("7"), 7)

    def test_freshness_boundary(self):
        fresh_row = latest_row(minutes_ago=14)   # 840s < 900s
        stale_row = latest_row(minutes_ago=16)   # 960s > 900s
        self.assertTrue(dash.freshness(fresh_row, NOW)[0])
        self.assertFalse(dash.freshness(stale_row, NOW)[0])
        self.assertFalse(dash.freshness(None, NOW)[0])

    def test_evidence_kinds(self):
        self.assertEqual(dash.evidence_kind(latest_row(ssh="ok")), "verified-ssh")
        self.assertEqual(dash.evidence_kind(latest_row(ssh="skipped")), "inferred-tailscale")
        self.assertEqual(dash.evidence_kind(latest_row(ssh="not_applicable")), "local")
        self.assertEqual(dash.evidence_kind(None), "none")

    def test_summarize_distinguishes_verified_inferred_stale(self):
        views = [
            {"health_state": "AVAILABLE", "evidence": "verified-ssh", "stale": False},
            {"health_state": "AVAILABLE", "evidence": "inferred-tailscale", "stale": False},
            {"health_state": "AVAILABLE", "evidence": "verified-ssh", "stale": True},
            {"health_state": "SLEEPING", "evidence": "inferred-tailscale", "stale": False},
            {"health_state": "DISABLED", "evidence": "inferred-tailscale", "stale": False},
            {"health_state": "UNAVAILABLE", "evidence": "probe-timeout", "stale": False},
        ]
        counts = dash.summarize(views)
        self.assertEqual(counts["total"], 6)
        self.assertEqual(counts["available"], 3)
        self.assertEqual(counts["awake_verified"], 1)   # stale excluded
        self.assertEqual(counts["awake_inferred"], 1)
        self.assertEqual(counts["sleeping_unknown"], 1)
        self.assertEqual(counts["disabled"], 1)
        self.assertEqual(counts["unavailable"], 1)
        self.assertEqual(counts["stale"], 1)

    def test_public_node_strips_connection_secrets(self):
        view = dash.public_node(raw_node("n1", "instabox-n1"))
        dumped = json.dumps(view)
        self.assertNotIn(SECRET_USER, dumped)
        self.assertNotIn("connection", view)
        self.assertNotIn("ansibleUser", dumped)
        self.assertEqual(view["instabox_name"], "instabox-n1")

    def test_holder_mapping_prefix_insensitive(self):
        nodes = [raw_node("worker_mgmt", "linux-workspace"),
                 raw_node("brave_galaxy", "instabox-brave-galaxy-1363")]
        self.assertEqual(
            dash.holder_to_node_id("instabox-linux-workspace", nodes), "worker_mgmt")
        self.assertEqual(
            dash.holder_to_node_id("instabox-brave-galaxy-1363", nodes), "brave_galaxy")
        self.assertIsNone(dash.holder_to_node_id("unknown-host", nodes))
        self.assertIsNone(dash.holder_to_node_id(None, nodes))

    def test_metric_series_only_stored_keys(self):
        obs = [  # newest first, as list_observations returns
            {"observed_at": NOW, "metrics": {"guest_evidence": "alive"}},
            {"observed_at": NOW - dt.timedelta(hours=1),
             "metrics": {"memory_total_mb": 8000, "memory_used_mb": 2000,
                         "load1": 1.25, "root_use_pct": "42%"}},
        ]
        series = dash.metric_series(obs)
        self.assertEqual(len(series["memory_used_pct"]), 1)  # no invented points
        self.assertEqual(series["memory_used_pct"][0]["v"], 25.0)
        self.assertEqual(series["load1"][0]["v"], 1.25)
        self.assertEqual(series["root_use_pct"][0]["v"], 42.0)

    def test_detect_gaps(self):
        obs = [{"observed_at": NOW - dt.timedelta(hours=10)},
               {"observed_at": NOW - dt.timedelta(hours=9)},
               {"observed_at": NOW}]
        gaps = dash.detect_gaps(obs, threshold_seconds=7200)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["gap_seconds"], 9 * 3600)

    def test_timeline_uses_actual_controller(self):
        history = [{"occurred_at": NOW - dt.timedelta(hours=2), "outcome": "succeeded",
                    "to_candidate": "cand_x", "leadership_generation_after": 42,
                    "detail": {"actual_controller": "brave_galaxy"}}]
        timeline = dash.leadership_timeline(history, "brave_galaxy",
                                            dash.iso(NOW - dt.timedelta(hours=2)), NOW)
        self.assertEqual(timeline[-1]["node_id"], "brave_galaxy")
        self.assertTrue(timeline[-1]["current"])


class ServiceTests(unittest.TestCase):
    def test_overview_and_nodes_merge(self):
        service = make_service(FakeProvider())
        overview = service.overview()
        self.assertEqual(overview["leader"]["node_id"], "brave_galaxy")
        self.assertEqual(overview["leader"]["generation"], 42)
        self.assertEqual(overview["counts"]["total"], 2)
        # brave: inferred (skipped), worker: local verified
        self.assertEqual(overview["counts"]["awake_inferred"], 1)
        self.assertEqual(overview["counts"]["awake_verified"], 1)
        nodes = service.nodes()["nodes"]
        brave = [n for n in nodes if n["node_id"] == "brave_galaxy"][0]
        self.assertEqual(brave["role"], "controller")
        self.assertEqual(brave["tailscale_ip"], "100.64.0.1")
        self.assertEqual(brave["evidence"], "inferred-tailscale")
        self.assertNotIn(SECRET_USER, json.dumps(nodes))

    def test_stale_evidence_marked(self):
        provider = FakeProvider(latest={
            "brave_galaxy": latest_row(minutes_ago=120),
            "worker_mgmt": latest_row(ssh="not_applicable", metrics={}),
        })
        nodes = make_service(provider).nodes()["nodes"]
        brave = [n for n in nodes if n["node_id"] == "brave_galaxy"][0]
        self.assertTrue(brave["stale"])
        self.assertGreater(brave["evidence_age_seconds"], 900)

    def test_empty_fleet(self):
        service = make_service(FakeProvider(nodes=[], latest={}))
        overview = service.overview()
        self.assertEqual(overview["counts"]["total"], 0)
        self.assertIsNone(overview["last_successful_cycle_at"])
        self.assertEqual(service.nodes()["nodes"], [])

    def test_empty_recovery_queue(self):
        recovery = make_service(FakeProvider()).recovery(50)
        self.assertEqual(recovery["jobs"], [])
        self.assertEqual(recovery["counts"]["PENDING"], 0)
        self.assertTrue(recovery["read_only"])

    def test_provider_failure_wrapped_unavailable(self):
        provider = FakeProvider(fail_with=RuntimeError(f"boom {SECRET_CONN}"))
        service = dash.wrap_provider(provider)
        with self.assertRaises(dash.DashboardUnavailable):
            service.overview()

    def test_service_only_calls_read_methods(self):
        provider = FakeProvider()
        service = make_service(provider)
        service.overview(); service.nodes(); service.leadership()
        service.rotation(10, 0); service.monitoring(10, None); service.recovery(10)
        self.assertTrue(provider.calls)
        self.assertLessEqual(set(provider.calls), FakeProvider.READ_METHODS)


class HttpTests(unittest.TestCase):
    TOKEN = "test-token-123"

    @classmethod
    def setUpClass(cls):
        cls.provider = FakeProvider()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), dash.DashboardHandler)
        cls.port = cls.server.server_address[1]
        dash.DashboardHandler.service = dash.wrap_provider(cls.provider)
        dash.DashboardHandler.token = cls.TOKEN
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        dash.DashboardHandler.token = None

    def _request(self, path, token=None, method="GET"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method)
        if token:
            req.add_header("X-Dashboard-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_healthz_no_auth(self):
        status, body = self._request("/api/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_unauthorized_without_token(self):
        status, body = self._request("/api/overview")
        self.assertEqual(status, 401)
        self.assertNotIn("brave_galaxy", body)

    def test_authorized_overview(self):
        status, body = self._request("/api/overview", token=self.TOKEN)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["leader"]["generation"], 42)
        self.assertNotIn(SECRET_USER, body)
        self.assertNotIn(SECRET_CONN, body)

    def test_wrong_token_rejected(self):
        status, _ = self._request("/api/nodes", token="wrong")
        self.assertEqual(status, 401)

    def test_writes_rejected_405(self):
        for method in ("POST", "PUT", "DELETE"):
            status, _ = self._request("/api/overview", token=self.TOKEN, method=method)
            self.assertEqual(status, 405, method)

    def test_unknown_api_404(self):
        status, _ = self._request("/api/nope", token=self.TOKEN)
        self.assertEqual(status, 404)

    def test_db_failure_generic_503(self):
        original = dash.DashboardHandler.service.provider if hasattr(
            dash.DashboardHandler.service, "provider") else None
        failing = FakeProvider(fail_with=RuntimeError(f"db down {SECRET_CONN}"))
        dash.DashboardHandler.service = dash.wrap_provider(failing)
        try:
            status, body = self._request("/api/overview", token=self.TOKEN)
        finally:
            dash.DashboardHandler.service = dash.wrap_provider(self.provider)
        self.assertEqual(status, 503)
        self.assertIn("database unavailable", body)
        self.assertNotIn(SECRET_CONN, body)
        self.assertNotIn("hunter2", body)

    def test_static_index_served(self):
        status, body = self._request("/")
        self.assertEqual(status, 200)
        self.assertIn("Fleet Management", body)
        self.assertIn("app.js", body)

    def test_static_login_alias_served(self):
        status, body = self._request("/login")
        self.assertEqual(status, 200)
        self.assertIn("Sign in to access", body)

    def test_static_traversal_rejected(self):
        status, _ = self._request("/../secrets/neon-lease.env")
        self.assertEqual(status, 404)

    def test_next_export_static_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "overview").mkdir()
            (root / "overview" / "index.html").write_text("Next Overview", encoding="utf-8")
            (root / "_next" / "static" / "chunks").mkdir(parents=True)
            (root / "_next" / "static" / "chunks" / "app.js").write_text(
                "console.log(1)", encoding="utf-8")
            old = dash.DashboardHandler.static_dir
            dash.DashboardHandler.static_dir = root
            try:
                for path in ("/overview", "/overview/"):
                    status, body = self._request(path)
                    self.assertEqual(status, 200, path)
                    self.assertIn("Next Overview", body)
                status, body = self._request("/_next/static/chunks/app.js")
                self.assertEqual(status, 200)
                self.assertEqual(body, "console.log(1)")
            finally:
                dash.DashboardHandler.static_dir = old


class LoginHttpTests(unittest.TestCase):
    USER = "admin"
    PASSWORD = "s3cret-dashboard-pass"

    @classmethod
    def setUpClass(cls):
        cls.old_user = os.environ.get("DASHBOARD_USER")
        cls.old_hash = os.environ.get("DASHBOARD_PASS_HASH")
        os.environ["DASHBOARD_USER"] = cls.USER
        os.environ["DASHBOARD_PASS_HASH"] = hashlib.sha256(cls.PASSWORD.encode()).hexdigest()
        cls.provider = FakeProvider()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), dash.DashboardHandler)
        cls.port = cls.server.server_address[1]
        dash.DashboardHandler.service = dash.wrap_provider(cls.provider)
        dash.DashboardHandler.token = None
        dash.DashboardHandler.login_enabled = True
        cls.jar = CookieJar()
        cls.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cls.jar))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        if cls.old_user is not None:
            os.environ["DASHBOARD_USER"] = cls.old_user
        else:
            os.environ.pop("DASHBOARD_USER", None)
        if cls.old_hash is not None:
            os.environ["DASHBOARD_PASS_HASH"] = cls.old_hash
        else:
            os.environ.pop("DASHBOARD_PASS_HASH", None)
        dash.DashboardHandler.token = None
        dash.DashboardHandler.login_enabled = False

    def _request(self, path, method="GET", data=None, opener=None):
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with (opener or self.opener).open(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def _login(self, username=USER, password=PASSWORD, opener=None):
        return self._request("/api/login", method="POST",
                             data={"username": username, "password": password},
                             opener=opener)

    def test_auth_status_requires_session(self):
        opener = urllib.request.build_opener()
        status, _ = self._request("/api/auth/status", opener=opener)
        self.assertEqual(status, 401)

    def test_bad_credentials_rejected(self):
        jar = CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        status, body = self._login(password="wrong", opener=opener)
        self.assertEqual(status, 401)
        self.assertIn("invalid credentials", body)
        self.assertEqual(list(jar), [])

    def test_login_sets_httponly_cookie_and_grants_reads(self):
        status, body = self._login()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["username"], self.USER)
        cookies = [c for c in self.jar if c.name == dash.SESSION_COOKIE]
        self.assertEqual(len(cookies), 1)
        self.assertTrue(cookies[0].has_nonstandard_attr("HttpOnly"))
        status, body = self._request("/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["authenticated"])
        status, body = self._request("/api/overview")
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET_USER, body)

    def test_logout_clears_session(self):
        status, _ = self._login()
        self.assertEqual(status, 200)
        status, _ = self._request("/api/logout", method="POST", data={})
        self.assertEqual(status, 200)
        status, _ = self._request("/api/overview")
        self.assertEqual(status, 401)


class FrontendWiringTests(unittest.TestCase):
    def test_frontend_has_loading_error_empty_states(self):
        js = (ROOT / "dashboard" / "app.js").read_text(encoding="utf-8")
        html = (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIn("loading", html)
        self.assertIn('classList.remove("loading")', js)
        self.assertIn("error-banner", html)
        self.assertIn("Retry", html)
        self.assertIn("error-detail", js)
        self.assertIn("401", js)
        self.assertIn("dashToken", js)
        self.assertIn("/login.html", js)
        self.assertNotIn("prompt(", js)
        for marker in ("fleet-empty", "history-empty", "obs-empty",
                       "recovery-empty", "failures-empty", "gaps-empty"):
            self.assertIn(marker, html, marker)
        self.assertNotIn('method: "POST"', js)
        self.assertNotIn("method: 'POST'", js)

    def test_dist_uses_cookie_login(self):
        js = (ROOT / "dashboard" / "dist" / "app.js").read_text(encoding="utf-8")
        html = (ROOT / "dashboard" / "dist" / "index.html").read_text(encoding="utf-8")
        login = (ROOT / "dashboard" / "dist" / "login.html").read_text(encoding="utf-8")
        self.assertIn("/api/healthz", js)
        self.assertIn("/api/login", js)
        self.assertIn('credentials: "include"', js)
        self.assertIn('data-action="logout"', html)
        self.assertIn("Sign out", html)
        self.assertIn("/api/healthz", login)
        self.assertIn("/api/login", login)
        self.assertNotIn("/api/auth/status", login)
        self.assertIn('$$("#stale-threshold, #default-limit, #chart-points").forEach', js)

    def test_js_syntax(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available for JS syntax check")
        for rel in ("dashboard/app.js", "dashboard/dist/app.js"):
            proc = subprocess.run([node, "--check", str(ROOT / rel)],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
