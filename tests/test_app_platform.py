#!/usr/bin/env python3
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import app_platform as p


class PlatformPureTests(unittest.TestCase):
    def test_normalize_hostname(self):
        self.assertEqual(p.normalize_hostname("App.Example.COM."), "app.example.com")
        with self.assertRaises(p.PlatformError):
            p.normalize_hostname("bad host")
        with self.assertRaises(p.PlatformError):
            p.normalize_hostname("-bad.example.com")

    def test_generate_subdomain_deterministic(self):
        a = p.generate_subdomain("Checkout API", "platform.example.com", "production")
        b = p.generate_subdomain("Checkout API", "platform.example.com", "prod")
        self.assertEqual(a, "checkout-api.platform.example.com")
        self.assertEqual(b, "checkout-api.platform.example.com")
        stg = p.generate_subdomain("Checkout API", "platform.example.com", "staging")
        self.assertEqual(stg, "checkout-api-staging.platform.example.com")

    def test_generate_subdomain_collision_safe_slug(self):
        name = "My App!!!"
        host = p.generate_subdomain(name, "example.com")
        self.assertTrue(host.endswith(".example.com"))

    def test_github_signature(self):
        body = b'{"ok":true}'
        secret = "topsecret"
        import hmac, hashlib
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        self.assertTrue(p.verify_github_signature(body, sig, secret))
        self.assertFalse(p.verify_github_signature(body, "sha256=bad", secret))
        self.assertFalse(p.verify_github_signature(body, None, secret))

    def test_deployment_transitions(self):
        p.validate_deployment_transition("PENDING", "CLAIMED")
        p.validate_deployment_transition("CLAIMED", "DEPLOYING")
        p.validate_deployment_transition("DEPLOYING", "STARTING")
        p.validate_deployment_transition("STARTING", "HEALTH_CHECKING")
        p.validate_deployment_transition("HEALTH_CHECKING", "SUCCESS")
        p.validate_deployment_transition("SUCCESS", "ROLLING_BACK")
        with self.assertRaises(p.PlatformError):
            p.validate_deployment_transition("SUCCESS", "DEPLOYING")
        with self.assertRaises(p.PlatformError):
            p.validate_deployment_transition("CANCELLED", "PENDING")

    def test_idempotency_key(self):
        k1 = p.deployment_idempotency_key("app1", "prod", "abc123", "webhook")
        k2 = p.deployment_idempotency_key("app1", "prod", "abc123", "webhook")
        k3 = p.deployment_idempotency_key("app1", "prod", "def456", "webhook")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_render_caddy_routes(self):
        routes = [
            {"hostname": "a.example.com", "target_host": "100.64.0.1", "target_port": 8080, "enabled": True},
            {"hostname": "b.example.com", "target_host": "100.64.0.2", "target_port": 3000, "enabled": False},
            {"hostname": "c.example.com", "target_host": None, "target_port": 80, "enabled": True},
        ]
        cfg = p.render_caddy_routes(routes)
        routes_out = cfg["apps"]["http"]["servers"]["apps"]["routes"]
        self.assertEqual(len(routes_out), 1)
        self.assertEqual(routes_out[0]["match"][0]["host"], ["a.example.com"])
        self.assertEqual(routes_out[0]["handle"][0]["upstreams"][0]["dial"], "100.64.0.1:8080")


if __name__ == "__main__":
    unittest.main()
