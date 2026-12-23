"""
test_web_gui.py - Comprehensive Unit & Integration Tests for Web UI and HTTP Server.
Supports both unittest and pytest without external test dependencies.
"""

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

from fnf_fast_converter.src.gui_config import AppConfig, ConfigManager
from fnf_fast_converter.src.gui_queue import QueueItem, QueueItemState, QueueModel
from fnf_fast_converter.src.gui_web import (
    WebAppController,
    create_web_handler,
    _find_free_port,
    WEB_DIR,
)


class TestWebAppController(unittest.TestCase):
    """Tests for WebAppController state management."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_controller_initialization(self):
        cfg_path = self.temp_dir / "config.json"
        ctrl = WebAppController(custom_config_path=cfg_path)
        try:
            self.assertIsNotNone(ctrl.config)
            self.assertEqual(len(ctrl.queue_model), 0)
            self.assertIsNotNone(ctrl.stats_tracker)
            self.assertFalse(ctrl.worker_pool.is_running())
        finally:
            ctrl.stop()

    def test_controller_add_files_and_remove(self):
        f1 = self.temp_dir / "song1.con"
        f2 = self.temp_dir / "song2.con"
        f1.touch()
        f2.touch()

        ctrl = WebAppController(custom_config_path=self.temp_dir / "config.json")
        try:
            added = ctrl.add_files([f1, f2])
            self.assertEqual(added, 2)
            self.assertEqual(len(ctrl.queue_model), 2)
            items_dict = ctrl.get_queue_items_dict()
            self.assertEqual(len(items_dict), 2)
            self.assertTrue(all(it["selected"] for it in items_dict))

            # Remove first item
            first_id = items_dict[0]["id"]
            ctrl.remove_items([first_id])
            self.assertEqual(len(ctrl.queue_model), 1)
            self.assertNotEqual(ctrl.queue_model.get_items()[0].id, first_id)

            # Clear queue
            ctrl.clear_queue()
            self.assertEqual(len(ctrl.queue_model), 0)
        finally:
            ctrl.stop()

    def test_controller_logging_buffer(self):
        ctrl = WebAppController(custom_config_path=self.temp_dir / "config.json")
        try:
            ctrl.add_log("Test message 1", "info")
            ctrl.add_log("Test warning", "warning")
            logs = ctrl.pop_logs()
            self.assertEqual(len(logs), 2)
            self.assertEqual(logs[0]["message"], "Test message 1")
            self.assertEqual(logs[1]["level"], "warning")
            # Second pop should be empty
            self.assertEqual(len(ctrl.pop_logs()), 0)
        finally:
            ctrl.stop()


class TestWebServerEndpoints(unittest.TestCase):
    """Integration tests for HTTP server JSON API endpoints."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        cfg_path = self.temp_dir / "config.json"
        self.ctrl = WebAppController(custom_config_path=cfg_path)
        self.port = _find_free_port(9876)
        handler_cls = create_web_handler(self.ctrl)
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), handler_cls)

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.ctrl.stop()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_get_index_html(self):
        req = urllib.request.Request(f"{self.base_url}/")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            content = resp.read().decode("utf-8")
            self.assertIn("FNF Fast Converter", content)
            self.assertIn('table id="queueTable"', content)
            self.assertIn('id="btnQuitApp"', content)

    def test_api_init(self):
        req = urllib.request.Request(f"{self.base_url}/api/init")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("config", data)
            self.assertIn("queue", data)
            self.assertIn("is_converting", data)
            self.assertIn("progress", data)
            self.assertIn("elapsed", data["progress"])
            self.assertIn("eta", data["progress"])
            self.assertIsInstance(data["queue"], list)

    def test_api_config_update(self):
        payload = json.dumps({
            "output_dir": "C:/TestOutput",
            "overwrite": True,
            "worker_threads": 8,
            "charter": "CustomCharter",
        }).encode("utf-8")

        req = urllib.request.Request(
            f"{self.base_url}/api/config",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])
            self.assertEqual(self.ctrl.config.output_dir, "C:/TestOutput")
            self.assertTrue(self.ctrl.config.overwrite)
            self.assertEqual(self.ctrl.config.worker_threads, 8)
            self.assertEqual(self.ctrl.config.charter, "CustomCharter")

    def test_api_queue_add_remove_clear(self):
        f1 = self.temp_dir / "song1.con"
        f2 = self.temp_dir / "song2.con"
        f1.touch()
        f2.touch()

        # Add files
        payload = json.dumps({"files": [str(f1), str(f2)]}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/queue/add_files",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])
            self.assertEqual(data["added_count"], 2)
            self.assertEqual(len(data["queue"]), 2)

        # Check status
        req = urllib.request.Request(f"{self.base_url}/api/status")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(data["is_converting"])
            self.assertEqual(len(data["queue"]), 2)

        # Remove 1 file
        item_id = data["queue"][0]["id"]
        payload = json.dumps({"ids": [item_id]}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/queue/remove",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(data["queue"]), 1)

        # Clear queue
        req = urllib.request.Request(f"{self.base_url}/api/queue/clear", data=b"{}", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(data["queue"]), 0)

    def test_api_convert_start_and_cancel(self):
        f1 = self.temp_dir / "song1.con"
        f1.touch()

        payload = json.dumps({"files": [str(f1)]}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/queue/add_files",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            item_id = data["queue"][0]["id"]

        # Configure output directory
        self.ctrl.config.output_dir = str(self.temp_dir / "output")

        # Start conversion
        payload = json.dumps({"item_ids": [item_id]}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/convert/start",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])

        # Cancel conversion
        req = urllib.request.Request(
            f"{self.base_url}/api/convert/cancel",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])

    def test_api_library_repair(self):
        # Create a mock song folder with missing icon in song.ini
        mock_chart_dir = self.temp_dir / "charts"
        mock_song = mock_chart_dir / "Artist - Song"
        mock_song.mkdir(parents=True, exist_ok=True)

        ini_path = mock_song / "song.ini"
        ini_path.write_text("[song]\nname = Song\nartist = Artist\n", encoding="utf-8")

        # Create an album image with white dot noise
        from PIL import Image
        import numpy as np
        img_arr = np.full((32, 32, 3), 80, dtype=np.uint8)
        img_arr[10, 10] = [255, 255, 255] # isolated dot
        Image.fromarray(img_arr).save(mock_song / "album.png")

        payload = json.dumps({
            "target_dir": str(mock_chart_dir),
            "fix_art": True,
            "fix_icons": True,
            "icon": "fnf",
        }).encode("utf-8")

        req = urllib.request.Request(
            f"{self.base_url}/api/library/repair",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])
            self.assertEqual(data["stats"]["total_songs"], 1)
            self.assertEqual(data["stats"]["inis_updated"], 1)
            self.assertEqual(data["stats"]["images_repaired"], 1)
            self.assertEqual(data["stats"]["pixels_fixed"], 1)

        # Verify on-disk changes
        ini_text = ini_path.read_text(encoding="utf-8")
        self.assertIn("icon = fnf", ini_text)
        with Image.open(mock_song / "album.png") as reloaded:
            arr_after = np.array(reloaded)
            self.assertTrue(np.all(arr_after[10, 10] == [80, 80, 80]))

    def test_index_html_contains_github_source_controls(self):
        req = urllib.request.Request(f"{self.base_url}/")
        with urllib.request.urlopen(req) as resp:
            content = resp.read().decode("utf-8")
            self.assertIn('id="chkUseGithubSource"', content)
            self.assertIn('id="githubRepoUrl"', content)
            self.assertIn('id="btnScanGithub"', content)
            self.assertIn("https://github.com/FEStoRB/FNFestivaltoRB/tree/main", content)

    def test_api_config_preserves_github_fields_on_partial_update(self):
        payload1 = json.dumps({
            "use_github_source": True,
            "github_repo_url": "https://github.com/custom/charts/tree/main",
        }).encode("utf-8")
        req1 = urllib.request.Request(
            f"{self.base_url}/api/config",
            data=payload1,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req1) as resp1:
            data1 = json.loads(resp1.read().decode("utf-8"))
            self.assertTrue(data1["config"]["use_github_source"])
            self.assertEqual(
                data1["config"]["github_repo_url"],
                "https://github.com/custom/charts/tree/main",
            )

        # Partial update should not wipe GitHub fields
        payload2 = json.dumps({"overwrite": True}).encode("utf-8")
        req2 = urllib.request.Request(
            f"{self.base_url}/api/config",
            data=payload2,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req2) as resp2:
            data2 = json.loads(resp2.read().decode("utf-8"))
            self.assertTrue(data2["config"]["overwrite"])
            self.assertTrue(data2["config"]["use_github_source"])
            self.assertEqual(
                data2["config"]["github_repo_url"],
                "https://github.com/custom/charts/tree/main",
            )

    def test_api_github_scan_and_end_to_end_convert_missing_only(self):
        import io
        from unittest.mock import patch
        from fnf_fast_converter.src.pipeline import is_valid_converted_song
        from fnf_fast_converter.tests.e2e.harness_helpers import (
            build_complete_test_con,
            build_synthetic_midi,
        )

        out_dir = self.temp_dir / "charts_out"
        existing_song = out_dir / "Aqua - Barbie Girl"
        existing_song.mkdir(parents=True, exist_ok=True)
        (existing_song / "song.ini").write_text(
            "[song]\nicon = fnf\nname = Barbie Girl\nartist = Aqua\n",
            encoding="utf-8",
        )
        (existing_song / "notes.mid").write_bytes(build_synthetic_midi())
        (existing_song / "song.ogg").write_bytes(b"OggS" + b"\x00" * 64)

        missing_con = build_complete_test_con(
            song_id="sandstorm",
            title="Sandstorm",
            artist="Darude",
        )

        tree_payload = json.dumps({
            "truncated": False,
            "tree": [
                {"path": "README.md", "type": "blob", "size": 8500, "sha": "r"},
                {
                    "path": "fest_full_conversions/Aqua - Barbie Girl",
                    "type": "blob",
                    "size": 20000000,
                    "sha": "a1",
                },
                {
                    "path": "fest_full_conversions/Darude - Sandstorm",
                    "type": "blob",
                    "size": len(missing_con),
                    "sha": "d1",
                },
            ],
        }).encode("utf-8")

        downloaded_urls = []

        class _FakeResp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.status = 200
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()
                return False

        orig_urlopen = urllib.request.urlopen

        def fake_urlopen(req, timeout=30.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.startswith(self.base_url):
                return orig_urlopen(req, timeout=timeout)
            if "api.github.com/" in url:
                return _FakeResp(tree_payload)
            downloaded_urls.append(url)
            if "Sandstorm" in url:
                return _FakeResp(missing_con)
            raise AssertionError(f"Should not download non-missing song: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # 1. Scan with overwrite=False -> only missing song queued
            scan_payload = json.dumps({
                "repo_url": "https://github.com/FEStoRB/FNFestivaltoRB/tree/main",
                "output_dir": str(out_dir),
                "overwrite": False,
            }).encode("utf-8")
            req_scan = urllib.request.Request(
                f"{self.base_url}/api/github/scan",
                data=scan_payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_scan) as resp:
                self.assertEqual(resp.status, 200)
                scan_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(scan_data["success"])
                self.assertEqual(scan_data["summary"]["total_repo_songs"], 2)
                self.assertEqual(scan_data["summary"]["already_present_count"], 1)
                self.assertEqual(scan_data["summary"]["missing_count"], 1)
                self.assertEqual(scan_data["summary"]["queued_count"], 1)
                self.assertEqual(len(scan_data["queue"]), 1)
                self.assertEqual(scan_data["queue"][0]["source_type"], "github")
                self.assertEqual(scan_data["queue"][0]["title"], "Sandstorm")
                item_id = scan_data["queue"][0]["id"]

            self.assertEqual(downloaded_urls, [])

            # 2. Convert queued missing song end-to-end
            start_payload = json.dumps({"item_ids": [item_id]}).encode("utf-8")
            req_start = urllib.request.Request(
                f"{self.base_url}/api/convert/start",
                data=start_payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_start) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["success"])

            deadline = time.time() + 15.0
            final_status = None
            while time.time() < deadline:
                with urllib.request.urlopen(f"{self.base_url}/api/status") as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    if not st["is_converting"] and st["queue"][0]["state"] in ("done", "error"):
                        final_status = st
                        break
                time.sleep(0.05)

            self.assertIsNotNone(final_status)
            self.assertEqual(final_status["queue"][0]["state"], "done")
            self.assertEqual(len(downloaded_urls), 1)
            self.assertIn("Darude%20-%20Sandstorm", downloaded_urls[0])
            self.assertTrue(is_valid_converted_song(out_dir / "Darude - Sandstorm"))

            # 3. Scan with overwrite=True -> all repo songs queued
            scan_force_payload = json.dumps({
                "repo_url": "https://github.com/FEStoRB/FNFestivaltoRB/tree/main",
                "output_dir": str(out_dir),
                "overwrite": True,
            }).encode("utf-8")
            req_force = urllib.request.Request(
                f"{self.base_url}/api/github/scan",
                data=scan_force_payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_force) as resp:
                force_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(force_data["success"])
                self.assertEqual(force_data["summary"]["queued_count"], 2)

    def test_api_shutdown_stops_server(self):
        req = urllib.request.Request(
            f"{self.base_url}/api/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])

        self.server_thread.join(timeout=3.0)
        self.assertFalse(self.server_thread.is_alive(), "Server thread should stop after /api/shutdown")


if __name__ == "__main__":
    unittest.main()
