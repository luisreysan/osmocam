import asyncio
import http.client
import ipaddress
import json
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import av

import osmocam
from camlink.lan_discovery import matching_ip
from camlink.studio_server import Studio, handler_for
from camlink.studio_profile import StudioProfile


class StudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_stopping_waits_for_profile_write_before_another_start(self):
        writing = threading.Event()
        release_write = threading.Event()
        profile = Mock()
        profile.load.return_value = {}

        def save(settings):
            if settings["address"] == "first":
                writing.set()
                if not release_write.wait(timeout=5):
                    raise TimeoutError("Test did not release first profile write")

        profile.save.side_effect = save
        app = SimpleNamespace(build_parser=osmocam.build_parser, run=AsyncMock())
        studio = Studio(app, profile)
        try:
            studio.command("start", {"address": "first"})
            first = studio.task
            self.assertTrue(await asyncio.to_thread(writing.wait, 2))
            studio.command("stop", {})
            try:
                await asyncio.wait_for(asyncio.shield(first), timeout=0.1)
            except asyncio.TimeoutError:
                pass
            self.assertEqual(studio.state()["phase"], "stopping")
            with self.assertRaisesRegex(RuntimeError, "current operation"):
                studio.command("start", {"address": "second"})
            release_write.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(first, timeout=2)
            studio.command("start", {"address": "second"})
            await asyncio.wait_for(studio.task, timeout=2)
            self.assertEqual([call.args[0]["address"] for call in profile.save.call_args_list],
                             ["first", "second"])
        finally:
            release_write.set()
            await studio.shutdown_session()
            studio.close()

    async def test_failed_password_removal_preserves_saved_profile(self):
        profile = Mock()
        profile.load.return_value = {"ssid": "Demo", "password_saved": True}
        profile.store_password.side_effect = RuntimeError("vault locked")
        app = SimpleNamespace(build_parser=osmocam.build_parser, run=AsyncMock())
        studio = Studio(app, profile)
        self.addCleanup(studio.close)
        studio.command("start", {"network": "lan", "ssid": "Demo", "remember_password": False})
        with self.assertRaisesRegex(RuntimeError, "Could not remove the saved Wi-Fi password"):
            await asyncio.wait_for(studio.task, timeout=2)
        profile.store_password.assert_called_once_with("Demo", None)
        profile.save.assert_not_called()
        app.run.assert_not_awaited()
        self.assertTrue(studio.state()["settings"]["password_saved"])
        self.assertEqual(studio.state()["phase"], "error")
        profile.store_password.side_effect = None
        studio.command("start", {"network": "lan", "ssid": "Demo", "remember_password": False})
        await asyncio.wait_for(studio.task, timeout=2)
        profile.save.assert_called_once()
        app.run.assert_awaited_once()
        self.assertFalse(studio.state()["settings"]["password_saved"])

    async def test_stopping_during_password_removal_updates_profile_without_connecting(self):
        removing = threading.Event()
        release_removal = threading.Event()
        profile = Mock()
        profile.load.return_value = {"ssid": "Demo", "password_saved": True}

        def remove_password(ssid, password):
            removing.set()
            if not release_removal.wait(timeout=5):
                raise TimeoutError("Test did not release password removal")

        profile.store_password.side_effect = remove_password
        app = SimpleNamespace(build_parser=osmocam.build_parser, run=AsyncMock())
        studio = Studio(app, profile)
        try:
            studio.command("start", {"network": "lan", "ssid": "Demo", "remember_password": False})
            session = studio.task
            self.assertTrue(await asyncio.to_thread(removing.wait, 2))
            studio.command("stop", {})
            release_removal.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(session, timeout=2)
            profile.store_password.assert_called_once_with("Demo", None)
            profile.save.assert_called_once()
            self.assertFalse(profile.save.call_args.args[0]["password_saved"])
            self.assertFalse(studio.state()["settings"]["password_saved"])
            app.run.assert_not_awaited()
        finally:
            release_removal.set()
            await studio.shutdown_session()
            studio.close()

    def test_profile_only_persists_preferences(self):
        with TemporaryDirectory() as folder:
            profile = StudioProfile(Path(folder) / "studio.json")
            profile.save({"ssid": "Camera Studio", "password": "do-not-store", "password_saved": True})
            self.assertEqual(profile.load(), {"ssid": "Camera Studio", "password_saved": True})
            self.assertNotIn("do-not-store", profile.path.read_text(encoding="utf-8"))

    def test_action4_neighbor_match_requires_same_lan_and_unique_identity(self):
        lan = ipaddress.IPv4Network("192.168.1.0/24")
        address = "8C:58:23:DC:48:57"
        neighbor = {"IPAddress": "192.168.1.115", "LinkLayerAddress": "8C-58-23-DC-48-56", "State": "Reachable"}
        self.assertEqual(matching_ip([neighbor], address, 0x14, lan, True), "192.168.1.115")
        self.assertIsNone(matching_ip([neighbor], address, None, lan, True))
        self.assertIsNone(matching_ip([neighbor, dict(neighbor, IPAddress="192.168.1.40")], address, 0x14, lan, True))
        self.assertIsNone(matching_ip([dict(neighbor, IPAddress="192.168.2.115")], address, 0x14, lan, True))

    async def test_http_session_lifecycle_and_preview(self):
        frame_ready = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def run(args, studio):
            outputs = osmocam.Outputs(not args.no_vcam, args.fps)
            studio.outputs = outputs
            outputs.on_frame(av.VideoFrame(160, 90, "yuv420p"))
            studio.report("hevc", 25, 4)
            frame_ready.set()
            try:
                await asyncio.Future()
            finally:
                await release_cleanup.wait()
                outputs.close()

        profile_dir = TemporaryDirectory()
        self.addCleanup(profile_dir.cleanup)
        profile = StudioProfile(Path(profile_dir.name) / "studio.json")
        app = SimpleNamespace(build_parser=osmocam.build_parser, run=run)
        studio = Studio(app, profile)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(studio))
        worker = threading.Thread(target=server.serve_forever)
        worker.start()

        def request(path, data=None, headers=None, raw=False):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as connection:
                if data is None:
                    connection.request("GET", path, headers=headers or {})
                else:
                    connection.request("POST", path, json.dumps(data), headers or {})
                response = connection.getresponse()
                if raw:
                    return response.status, response.read(64)
                return response.status, json.loads(response.read())

        async def call(*args, **kwargs):
            return await asyncio.to_thread(request, *args, **kwargs)

        headers = {"Content-Type": "application/json", "X-OsmoCam": "studio"}
        try:
            self.assertEqual((await call("/api/start", {}))[0], 403)
            self.assertEqual((await call("/api/state", headers={"Host": "example.org"}))[0], 403)
            self.assertEqual((await call("/api/start", {"network": "lan", "camera_ip": "bad"}, headers))[0], 400)
            self.assertEqual((await call("/api/start", {"virtual_camera": False}, headers))[0], 202)
            await asyncio.wait_for(frame_ready.wait(), timeout=2)
            _, state = await call("/api/state")
            self.assertEqual(state["phase"], "live")
            self.assertEqual(state["telemetry"]["width"], 160)
            self.assertEqual(state["virtual_camera"], "disabled")
            status, first_chunk = await call("/preview.mjpg", raw=True)
            self.assertEqual(status, 200)
            self.assertTrue(first_chunk.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n"))
            self.assertEqual((await call("/api/stop", {}, headers))[0], 202)
            self.assertEqual((await call("/api/state"))[1]["phase"], "stopping")
            self.assertEqual((await call("/api/start", {}, headers))[0], 409)
            release_cleanup.set()
            with self.assertRaises(asyncio.CancelledError):
                await studio.task
            self.assertEqual((await call("/api/state"))[1]["phase"], "idle")
            self.assertEqual((await call("/api/quit", {}, headers))[0], 202)
            await asyncio.wait_for(studio.close_requested.wait(), timeout=1)
        finally:
            release_cleanup.set()
            await studio.shutdown_session()
            studio.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join()
