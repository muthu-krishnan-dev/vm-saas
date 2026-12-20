#!/usr/bin/env python3
import json
import os
import sys
import unittest
import hashlib, hmac
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import app_platform as p

class WebhookSignatureTests(unittest.TestCase):
    def test_github_push_signature_accepted(self):
        payload = b'{"ref":"refs/heads/main","after":"abc","repository":{"clone_url":"https://github.com/a/b"}}'
        secret = "shhh"
        sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        self.assertTrue(p.verify_github_signature(payload, sig, secret))

if __name__ == "__main__":
    unittest.main()
