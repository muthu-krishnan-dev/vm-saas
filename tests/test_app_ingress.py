import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_ingress_reconcile as ingress  # noqa: E402
import app_platform as platform  # noqa: E402


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.query = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.query = query
        self.params = params

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None


class FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.cursors = []

    def cursor(self):
        cur = FakeCursor(self.rows)
        self.cursors.append(cur)
        return cur


class IngressReconcileTests(unittest.TestCase):
    def test_explicit_target_host_wins(self):
        route = {"app_id": "a", "target_host": "10.0.0.2"}
        self.assertEqual(ingress.resolve_target_host(None, FakeConn([]), route, {}), "10.0.0.2")

    def test_resolves_placement_to_tailscale_ip(self):
        conn = FakeConn([
            ("node-1", "RUNNING"),
            ("node-1", "node one", {"tailscale_name": "instabox-node1"}),
        ])
        route = {"app_id": "app-1", "target_host": None, "target_node_id": None}
        ts = {"node1": ["172.31.0.4", "100.64.0.5"]}
        self.assertEqual(ingress.resolve_target_host(None, conn, route, ts), "100.64.0.5")

    def test_render_skips_unresolved_and_supports_path_prefix(self):
        config = platform.render_caddy_routes([
            {"hostname": "app.example.com", "target_host": "100.64.0.5", "target_port": 8080, "path_prefix": "/api", "enabled": True},
            {"hostname": "missing.example.com", "target_host": None, "target_port": 80, "enabled": True},
        ])
        routes = config["apps"]["http"]["servers"]["apps"]["routes"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["match"], [{"host": ["app.example.com"], "path": ["/api/*"]}])
        self.assertEqual(routes[0]["handle"][0]["upstreams"][0]["dial"], "100.64.0.5:8080")

    def test_render_uses_pure_platform_helper(self):
        self.assertEqual(ingress.render([]), platform.render_caddy_routes([]))

    def test_source_has_no_broken_runtime_imports_or_calls(self):
        source = (ROOT / "scripts" / "app_ingress_reconcile.py").read_text()
        self.assertNotIn("connect_control", source)
        self.assertNotIn("from db import", source)


if __name__ == "__main__":
    unittest.main()
