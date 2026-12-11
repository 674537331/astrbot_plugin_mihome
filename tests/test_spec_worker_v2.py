"""Offline worker tests; never contact a real Xiaomi account or cloud."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    spec = importlib.util.spec_from_file_location("miot_v2_worker_test", ROOT / "_spec_worker_v2.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

URN = "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp4:1"
DOCUMENT = {"type": URN, "description": "Light", "services": []}


class MiotV2WorkerTests(unittest.TestCase):
    def test_safe_path_workers_load_siblings_without_network(self):
        with tempfile.TemporaryDirectory() as cwd:
            for script, status, message in (
                ("_spec_worker_v2.py", 2, "invalid argument count"),
                ("_login_worker.py", 1, "未指定 auth.json 路径"),
            ):
                with self.subTest(script=script):
                    result = subprocess.run(
                        [sys.executable, str(ROOT / script)], cwd=cwd,
                        env={**os.environ, "PYTHONSAFEPATH": "1", "PYTHONPATH": ""},
                        capture_output=True, text=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn(message, result.stdout)

    def test_fixed_host_and_exact_query(self):
        def handler(request):
            self.assertEqual(request.url.host, "miot-spec.org")
            self.assertEqual(request.url.path, "/miot-spec-v2/instance")
            self.assertEqual(request.url.params["type"], URN)
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, json=DOCUMENT)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = worker.fetch_spec(URN, client=client)
        self.assertEqual(result["spec_type"], URN)

    def test_redirect_not_followed(self):
        calls = []
        def handler(request):
            calls.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://example.com/"})
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                worker.fetch_spec(URN, client=client)
        self.assertEqual(calls, ["miot-spec.org"])

    def test_size_limit(self):
        with patch.object(worker, "MAX_SPEC_BYTES", 8):
            with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=b"x" * 9)
            )) as client:
                with self.assertRaisesRegex(ValueError, "size limit"):
                    worker.fetch_spec(URN, client=client)

    def test_exclusive_write_and_identity(self):
        result = worker.normalize_spec(URN, DOCUMENT)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            target = worker.write_spec(URN, directory, result)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), result)
            with self.assertRaises(FileExistsError):
                worker.write_spec(URN, directory, result)
            with self.assertRaises(ValueError):
                worker.write_spec(URN, directory, {**result, "spec_type": "other"})

    def test_symlink_target_not_overwritten(self):
        result = worker.normalize_spec(URN, DOCUMENT)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            protected = directory / "protected.json"
            protected.write_text("original", encoding="utf-8")
            target = directory / worker.cache_filename(URN)
            try:
                target.symlink_to(protected)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaises(OSError):
                worker.write_spec(URN, directory, result)
            self.assertEqual(protected.read_text(encoding="utf-8"), "original")
