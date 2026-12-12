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

import av

import osmocam
from camlink.lan_discovery import matching_ip
from camlink.studio_server import Studio, handler_for
from camlink.studio_profile import StudioProfile


class StudioTests(unittest.IsolatedAsyncioTestCase):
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
        release_cleanup = asyncio.Event()

        async def run(args, studio):
            outputs = osmocam.Outputs(not args.no_vcam, args.fps)
            studio.outputs = outputs
            outputs.on_frame(av.VideoFrame(160, 90, "yuv420p"))
            studio.report("hevc", 25, 4)
            try:
                await asyncio.Future()
            finally:
                await release_cleanup.wait()
                outputs.close()

        profile_dir = TemporaryDirectory()
        self.addCleanup(profile_dir.cleanup)
        profile = StudioProfile(Path(profile_dir.name) / "studio.json")
        studio = Studio(SimpleNamespace(build_parser=osmocam.build_parser, run=run), profile)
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
