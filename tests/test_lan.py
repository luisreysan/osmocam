"""Hardware-free regression tests for OsmoCam's LAN mode."""
import argparse
import asyncio
import contextlib
import io
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import osmocam


class CliTests(unittest.TestCase):
    """Validate command-line parsing without starting a camera session."""

    def invoke(self, *argv):
        """Run the real CLI parser with synthetic arguments and a mocked async runner.
        Return the parsed namespace without opening hardware or network connections.
        """
        with patch("sys.argv", ["osmocam.py", *argv]), patch(
            "osmocam.run", new_callable=AsyncMock
        ) as run, contextlib.redirect_stderr(io.StringIO()):
            osmocam.main()
            return run.await_args.args[0]

    def test_default_direct(self):
        """Verify that omitting network options preserves direct Wi-Fi as the default.
        This protects existing users from an unintended switch to LAN mode.
        """
        self.assertEqual(self.invoke().network_mode, "direct")

    def test_lan_ipv4(self):
        """Pass an explicit LAN IPv4 address through the real argument parser.
        Verify that the runner receives the address as a string suitable for sockets.
        """
        args = self.invoke("--network-mode", "lan", "--camera-ip", "192.168.1.50")
        self.assertEqual(args.camera_ip, "192.168.1.50")

    def test_invalid_arguments(self):
        """Reject missing LAN addresses, LAN-only options in direct mode and invalid IPs.
        Each subtest expects argparse to exit with status 2 before starting a session.
        """
        for argv in [
            ["--network-mode", "lan"],
            ["--camera-ip", "192.168.1.50"],
            ["--ssid", "router"],
            ["--password", "dummy"],
            ["--network-mode", "lan", "--camera-ip", "192.168.1.50", "--password", "dummy"],
            *[["--network-mode", "lan", "--camera-ip", ip]
              for ip in ("bad", "::1", "127.0.0.1", "0.0.0.0", "224.0.0.1")],
        ]:
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as exc:
                self.invoke(*argv)
            self.assertEqual(exc.exception.code, 2)


class PasswordTests(unittest.IsolatedAsyncioTestCase):
    """Check credential source precedence without exposing real credentials."""

    async def test_cli_precedes_environment(self):
        """An explicit CLI password overrides the environment without prompting."""
        with patch.dict(os.environ, {"OSMOCAM_WIFI_PASSWORD": "env"}), patch("osmocam.getpass.getpass") as prompt:
            self.assertEqual(await osmocam.router_password("cli"), "cli")
            prompt.assert_not_called()

    async def test_environment_precedes_prompt(self):
        """Use the environment password when no CLI password was supplied."""
        with patch.dict(os.environ, {"OSMOCAM_WIFI_PASSWORD": "env"}), patch("osmocam.getpass.getpass") as prompt:
            self.assertEqual(await osmocam.router_password(None), "env")
            prompt.assert_not_called()

    async def test_interactive_fallback(self):
        """Preserve hidden interactive input when neither override is present."""
        with patch.dict(os.environ, {}, clear=True), patch("osmocam.getpass.getpass", return_value="typed") as prompt:
            self.assertEqual(await osmocam.router_password(None), "typed")
            prompt.assert_called_once_with("Router Wi-Fi password: ")

    async def test_explicit_empty_password(self):
        """An empty explicit password must not fall back to another source."""
        with patch.dict(os.environ, {"OSMOCAM_WIFI_PASSWORD": "env"}), patch("osmocam.getpass.getpass") as prompt:
            self.assertEqual(await osmocam.router_password(""), "")
            prompt.assert_not_called()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    """Verify transport selection and lifecycle orchestration with mocked I/O."""

    async def exercise(self, mode="lan", ssid=None, join_error=None):
        """Exercise one real run() lifecycle with mocked hardware and network boundaries.

        Simulate Windows, a paired camera and one video session. Optionally request
        station provisioning or inject a provisioning failure. Verify host routing,
        Wi-Fi adapter usage, BLE cleanup and output cleanup without real devices.
        The simulated session sets the stop event to prevent an endless retry loop.
        """
        args = argparse.Namespace(
            network_mode=mode, camera_ip="192.168.1.50", ssid=ssid, password=None,
            no_vcam=True, fps=30, preview_port=0, address="AA",
            home=None, interface=None, seconds=0, approve_timeout=1,
            join_timeout=1, stall=3, report=10,
        )
        with contextlib.ExitStack() as stack:
            def mock(name, **kwargs):
                """Patch an OsmoCam dependency and restore it when the scenario exits.
                """
                return stack.enter_context(patch("osmocam." + name, **kwargs))

            stack.enter_context(patch.dict(os.environ, {}, clear=True))
            mock("sys.platform", new="win32")
            outputs = mock("Outputs").return_value
            decoder = mock("VideoDecoder").return_value
            decoder.frames = decoder.errors = 0
            registry = mock("CameraRegistry").return_value
            registry.get.return_value = {"ssid": "camera", "password": "camera-pass"}
            link = mock("ble.BleLink").return_value
            link.address = "AA"
            link.disconnected.is_set.return_value = False
            link.connect = AsyncMock()
            link.close = AsyncMock()
            link.join_network = AsyncMock(side_effect=join_error, return_value=True)
            link.use_own_wifi = AsyncMock(return_value=True)
            current = mock("wifi.current_network", return_value="home")
            join = mock("wifi.join")
            restore = mock("wifi.restore")
            poke = mock("datalink.poke")
            factory = mock("datalink.Datalink")
            session = factory.return_value
            session.last_video = 0
            # End after one session, without a real socket or video decoder.
            decoder_factory = osmocam.VideoDecoder
            session.run.side_effect = lambda: decoder_factory.call_args.args[1].set()
            password = mock("getpass.getpass", return_value="router-pass")
            if join_error:
                with self.assertRaises(RuntimeError):
                    await osmocam.run(args)
                factory.assert_not_called()
            else:
                await asyncio.wait_for(osmocam.run(args), timeout=5)
                host = args.camera_ip if mode == "lan" else osmocam.datalink.CAMERA_HOST
                poke.assert_called_once_with(host)
                self.assertEqual(factory.call_args.kwargs["host"], host)
            if mode == "lan":
                current.assert_not_called()
                join.assert_not_called()
                restore.assert_not_called()
            else:
                current.assert_called_once_with(None)
                join.assert_called_once_with("camera", "camera-pass", 1, None)
                restore.assert_called_once_with("home", None)
            if ssid:
                password.assert_called_once()
                link.join_network.assert_awaited_once_with(ssid, "router-pass")
                link.use_own_wifi.assert_awaited_once()
            else:
                password.assert_not_called()
                link.join_network.assert_not_awaited()
                link.use_own_wifi.assert_not_awaited()
            link.close.assert_awaited_once()
            outputs.close.assert_called_once()

    async def test_lan_without_wifi_adapter(self):
        """Simulate a camera already connected to the router and a Windows LAN host.
        Verify that TCP poke and datalink use the supplied IP and that no host
        Wi-Fi discovery, join or restore operation is attempted.
        """
        await self.exercise()

    async def test_lan_provisioning_and_restore(self):
        """Supply a router SSID and simulate successful BLE station provisioning.
        Verify password prompting, credential forwarding and an attempt to restore
        the camera access point on shutdown, without touching host Wi-Fi.
        """
        await self.exercise(ssid="router")

    async def test_provisioning_failure_restores_camera(self):
        """Inject a RuntimeError during BLE station provisioning.
        Verify that the error propagates, no datalink is created, and cleanup
        still attempts AP restoration and closes BLE and video outputs.
        """
        await self.exercise(ssid="router", join_error=RuntimeError("refused"))

    async def test_direct_mode_regression(self):
        """Exercise the original direct Wi-Fi path with simulated camera credentials.
        Verify host Wi-Fi discovery, join and restoration, the default camera IP,
        and the absence of router provisioning or camera AP restoration.
        """
        await self.exercise(mode="direct")


if __name__ == "__main__":
    unittest.main()
