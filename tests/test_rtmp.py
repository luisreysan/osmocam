"""Hardware-free tests for the documented Action 4 RTMP control sequence."""
import unittest
from unittest.mock import AsyncMock

from camlink import rtmp


class PayloadTests(unittest.TestCase):
    """Check protocol bytes and reject configurations without evidence."""

    def test_action4_golden_payload(self):
        """Encode a documented 1080p30, 6000 kbps binary destination."""
        url = 'rtmp://192.168.1.2:1935/live/camera'
        self.assertEqual(rtmp.configure_payload(url, '1080p', 30, 6000),
                         bytes.fromhex('002a000a7017020003000000') + len(url).to_bytes(2, 'little') + url.encode())

    def test_reject_unsupported_settings(self):
        """Do not send unsupported dimensions, rates, bitrates or oversized URLs."""
        for url, resolution, fps, bitrate in [('rtmp://x/a', '4k', 30, 6000), ('rtmp://x/a', '1080p', 60, 6000), ('rtmp://x/a', '1080p', 30, 0), ('rtmp://x/' + 'a' * 230, '1080p', 30, 6000)]:
            with self.subTest(resolution=resolution, fps=fps, bitrate=bitrate), self.assertRaises(ValueError):
                rtmp.configure_payload(url, resolution, fps, bitrate)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    """Check command ordering and failures without sending BLE traffic."""

    async def test_sequence_and_stop(self):
        """Prepare, join, configure and start with the correct targets, then stop."""
        link = AsyncMock()
        link.request.side_effect = [b'\x00', b'\x00', b'\x00\x00', b'\x00', b'\x00', b'\x00']
        control = rtmp.StreamControl(link)
        await control.start('router', 'secret', 'rtmp://192.168.1.2:1935/live/camera', '1080p', 30, 6000)
        await control.stop()
        calls = link.request.await_args_list
        self.assertEqual([(c.args[0], c.args[1], c.kwargs['receiver']) for c in calls], [(2, 0xe1, 8), (2, 0x8e, 8), (7, 0x47, 7), (8, 0x78, 8), (2, 0x8e, 8), (2, 0x8e, 8)])
        self.assertEqual(calls[-1].args[2], bytes.fromhex('01011a000102'))

    async def test_failure_does_not_start(self):
        """Abort before configuration when the camera refuses preparation."""
        link = AsyncMock()
        link.request.return_value = b'\x01'
        with self.assertRaises(RuntimeError):
            await rtmp.StreamControl(link).start('router', 'secret', 'rtmp://192.168.1.2/live/camera', '1080p', 30, 6000)
        self.assertEqual(link.request.await_count, 1)

class ReceiverTests(unittest.TestCase):
    """Exercise receiver process cleanup without a camera or network listener."""

    def test_stop_terminates_and_reaps_process(self):
        """Terminate a running FFmpeg and close its output pipe on shutdown."""
        from unittest.mock import MagicMock, patch
        process = MagicMock()
        process.poll.return_value = None
        with patch('camlink.rtmp.subprocess.Popen', return_value=process):
            receiver = rtmp.Receiver('192.168.1.2', 1935, lambda frame, timestamp: None)
            receiver.start()
            receiver.stop()
        process.terminate.assert_called_once()
        process.wait.assert_called()
        process.stdout.close.assert_called_once()

class RtmpCliTests(unittest.TestCase):
    """Validate opt-in RTMP arguments through the real command-line parser."""

    def parse(self, *args):
        """Return parsed options without connecting to any device."""
        import contextlib
        import io
        import osmocam
        from unittest.mock import patch, AsyncMock
        with patch('sys.argv', ['osmocam.py', *args]), patch('osmocam.run', new_callable=AsyncMock) as run, contextlib.redirect_stderr(io.StringIO()):
            osmocam.main()
            return run.await_args.args[0]

    def test_default_is_liveview(self):
        """Preserve proprietary Live View as the default transport."""
        self.assertEqual(self.parse().stream_mode, 'liveview')

    def test_rtmp_requires_private_interface_and_credentials(self):
        """Reject configurations that cannot safely bind a LAN-only receiver."""
        for args in [('--stream-mode', 'rtmp'), ('--stream-mode', 'rtmp', '--network-mode', 'lan', '--camera-ip', '192.168.1.4', '--ssid', 'home', '--rtmp-address', '0.0.0.0'), ('--stream-mode', 'rtmp', '--network-mode', 'lan', '--camera-ip', '192.168.1.4', '--ssid', 'home', '--rtmp-address', '8.8.8.8')]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.parse(*args)

    def test_explicit_lan_configuration(self):
        """Accept an Action 4 RTMP configuration bound to a private IPv4 address."""
        args = self.parse('--stream-mode', 'rtmp', '--network-mode', 'lan', '--camera-ip', '192.168.1.4', '--ssid', 'home', '--rtmp-address', '192.168.1.2')
        self.assertEqual(args.resolution, '1080p')

class SyntheticReceiverTests(unittest.TestCase):
    """Verify RTMP receiving and decoding using a generated local video source."""

    def test_ffmpeg_stream_is_decoded(self):
        """Publish synthetic H.264 and observe the actual decoded frame size."""
        import shutil
        import socket
        import subprocess
        import threading
        import time
        if not shutil.which('ffmpeg'):
            self.skipTest('FFmpeg is not installed')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        frames = []
        receiver = rtmp.Receiver('127.0.0.1', port, lambda frame, _: frames.append((frame.width, frame.height)))
        receiver.start()
        worker = threading.Thread(target=receiver.run, daemon=True)
        worker.start()
        try:
            time.sleep(0.5)
            publisher = subprocess.Popen(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=30', '-t', '8', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-b:v', '1M', '-pix_fmt', 'yuv420p', '-f', 'flv', receiver.url], stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 6
                while not frames and publisher.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertIsNone(publisher.poll(), 'publisher exited before live decoding')
                self.assertIn((320, 240), frames)
                self.assertGreater(receiver.bytes, 0)
            finally:
                publisher.terminate()
                publisher.wait(timeout=5)
        finally:
            receiver.stop()
            worker.join(3)

class FailureCleanupTests(unittest.IsolatedAsyncioTestCase):
    """Verify uncertain startup results still trigger camera and process cleanup."""

    async def test_timeout_after_start_attempt_sends_stop(self):
        """A lost start reply must not leave the camera streaming indefinitely."""
        link = AsyncMock()
        link.request.side_effect = [b'\x00', b'\x00', b'\x00\x00', b'\x00', None, b'\x00']
        control = rtmp.StreamControl(link)
        with self.assertRaises(RuntimeError):
            await control.start('router', 'secret', 'rtmp://192.168.1.2/live/camera', '1080p', 30, 6000)
        await control.stop()
        self.assertEqual(link.request.await_args.args[2], bytes.fromhex('01011a000102'))

    async def test_error_does_not_include_credentials(self):
        """An unsuccessful Wi-Fi join reports a step without disclosing its password."""
        link = AsyncMock()
        link.request.side_effect = [b'\x00', b'\x00', b'\x01']
        with self.assertRaises(RuntimeError) as caught:
            await rtmp.StreamControl(link).start('router', 'sensitive-password', 'rtmp://192.168.1.2/live/camera', '1080p', 30, 6000)
        self.assertNotIn('sensitive-password', str(caught.exception))

class SessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    """Check orchestration cleanup when camera initialization fails."""

    async def test_cli_registers_sigterm_before_rtmp_but_studio_owns_its_handler(self):
        import asyncio
        import signal
        from types import SimpleNamespace
        from unittest.mock import patch
        import osmocam

        async def run_rtmp(args, monitor):
            if monitor is None:
                register.assert_called_once_with(signal.SIGTERM, asyncio.current_task().cancel)
            else:
                register.assert_not_called()

        with (patch.object(asyncio.get_running_loop(), "add_signal_handler") as register,
              patch.object(osmocam.sys, "platform", "linux"),
              patch.object(osmocam, "run_rtmp", run_rtmp)):
            args = SimpleNamespace(stream_mode="rtmp")
            await osmocam.run(args)
            register.reset_mock()
            await osmocam.run(args, monitor=object())

    async def test_failed_configuration_releases_receiver_and_restores_camera(self):
        """A join failure stops the receiver, restores the camera AP and closes BLE."""
        import argparse
        import contextlib
        import threading
        from unittest.mock import patch, MagicMock, AsyncMock
        import osmocam
        args = argparse.Namespace(no_vcam=True, fps=30, vcam_resolution='1080p', rtmp_address='192.168.1.2', rtmp_port=1935, preview_port=0, preview_quality=80, address='AA', approve_timeout=1, password='secret', ssid='router', resolution='1080p', bitrate=6000)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch('osmocam.asyncio.sleep', new_callable=AsyncMock))
            outputs = stack.enter_context(patch('osmocam.Outputs')).return_value
            receiver = stack.enter_context(patch('osmocam.rtmp.Receiver')).return_value
            receiver.process.poll.return_value = None
            receiver.frames = receiver.errors = 0
            stop_threads = []
            receiver.stop.side_effect = lambda: stop_threads.append(threading.current_thread())
            link = stack.enter_context(patch('osmocam.ble.BleLink')).return_value
            link.advert = {'model_id': 0x14}
            link.connect = AsyncMock()
            link.close = AsyncMock()
            link.use_own_wifi = AsyncMock(return_value=True)
            stack.enter_context(patch('osmocam.CameraRegistry'))
            control = stack.enter_context(patch('osmocam.rtmp.StreamControl')).return_value
            control.start = AsyncMock(side_effect=RuntimeError('join failed'))
            control.stop = AsyncMock()
            control.join_attempted = True
            with self.assertRaisesRegex(RuntimeError, 'join failed'):
                await osmocam.run_rtmp(args)
            receiver.stop.assert_called_once()
            self.assertIsNot(stop_threads[0], threading.current_thread())
            outputs.close.assert_called_once()
            control.stop.assert_awaited_once()
            link.use_own_wifi.assert_awaited_once()
            link.close.assert_awaited_once()

class VirtualCameraTests(unittest.TestCase):
    """Verify requested virtual camera output is independent of decoded input."""

    def test_selected_output_dimensions(self):
        """Open a 1080p output only when it is explicitly selected."""
        import osmocam
        from unittest.mock import patch
        output = osmocam.Outputs(True, 30, (1920, 1080))
        with patch('pyvirtualcam.Camera') as camera:
            output.open_vcam()
            self.assertEqual(camera.call_args.args[:3], (1920, 1080, 30))
            output.close()
