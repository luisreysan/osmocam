"""Experimental Action 4 RTMP control, based on documented hardware observations.

Protocol: https://github.com/KonradIT/osmosis/blob/0de3bfc763360c8d03ad202e32fc66f85f108ec5/MEDIA_PROTOCOL.md#L1310-L1388
"""
from __future__ import annotations

import struct
import subprocess
import threading
import time

import av

from .util import log

RESOLUTIONS = {'480p': 0x47, '720p': 0x04, '1080p': 0x0a}


class _PipeReader:
    """Expose a non-seekable subprocess pipe to PyAV."""

    def __init__(self, pipe):
        self.pipe = pipe

    def read(self, size):
        return self.pipe.read(size)


def configure_payload(url: str, resolution: str, fps: int, bitrate: int) -> bytes:
    """Build the Action 4 binary stream configuration without logging its URL."""
    raw = url.encode('utf-8')
    if resolution not in RESOLUTIONS or fps != 30 or not 1 <= bitrate <= 65535:
        raise ValueError('unsupported RTMP video configuration')
    if not url.startswith('rtmp://') or len(raw) > 228:
        raise ValueError('invalid RTMP destination')
    return (bytes((0, 0x2a, 0, RESOLUTIONS[resolution])) + struct.pack('<H', bitrate)
            + bytes((2, 0, 3, 0, 0, 0)) + struct.pack('<H', len(raw)) + raw)


class StreamControl:
    """Run the documented sequence on an already paired BLE link."""

    def __init__(self, link):
        self.link = link
        self.start_attempted = False
        self.join_attempted = False

    async def _request(self, cmd_set, cmd_id, payload, receiver, timeout=8):
        reply = await self.link.request(cmd_set, cmd_id, payload, receiver=receiver, timeout=timeout)
        if reply is None or not reply or reply[0] != 0:
            raise RuntimeError(f'Camera did not accept RTMP step {cmd_set:02x}/{cmd_id:02x}')
        return reply

    async def start(self, ssid, password, url, resolution, fps, bitrate):
        """Prepare, join the requested network, configure and request stream start."""
        config = configure_payload(url, resolution, fps, bitrate)
        name, secret = ssid.encode('utf-8'), password.encode('utf-8')
        if not name or len(name) > 32 or len(secret) > 63:
            raise ValueError('network name up to 32 bytes and password up to 63')
        await self._request(2, 0xe1, b'\x1a', 8)
        await self._request(2, 0x8e, bytes.fromhex('00011c00'), 8)
        self.join_attempted = True
        await self._request(7, 0x47, bytes((len(name),)) + name + bytes((len(secret),)) + secret, 7, 45)
        await self._request(8, 0x78, config, 8)
        self.start_attempted = True  # a lost reply does not mean the camera failed to start
        await self._request(2, 0x8e, bytes.fromhex('01011a000101'), 8)

    async def stop(self):
        """Attempt to stop after any start request, including a timed-out request."""
        if self.start_attempted:
            self.start_attempted = False
            await self._request(2, 0x8e, bytes.fromhex('01011a000102'), 8)


class Receiver:
    """Use FFmpeg's single-publisher RTMP listener and decode its video with PyAV."""

    def __init__(self, address, port, on_frame):
        self.url = f'rtmp://{address}:{port}/live/camera'
        self.on_frame = on_frame
        self.process = None
        self.frames = self.bytes = self.errors = 0
        self.last_frame = 0.0
        self.done = threading.Event()
        self.codec_name = None

    def start(self):
        """Start the listener, binding only the explicitly selected interface."""
        self.process = subprocess.Popen(
            ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-probesize', '32768', '-analyzeduration', '0', '-listen', '1', '-i', self.url,
             '-map', '0:v:0', '-c:v', 'copy', '-flush_packets', '1', '-muxdelay', '0', '-f', 'mpegts', 'pipe:1'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    def run(self):
        """Decode the remuxed stream; a stopped process unblocks the pipe."""
        try:
            with av.open(_PipeReader(self.process.stdout), format='mpegts', buffer_size=4096,
                         options={'probesize': '32768', 'analyzeduration': '0'}) as container:
                stream = container.streams.video[0]
                self.codec_name = stream.codec_context.name
                log(f'RTMP incoming codec: {self.codec_name}')
                for packet in container.demux(stream):
                    self.bytes += packet.size
                    try:
                        frames = packet.decode()
                    except av.error.FFmpegError:
                        self.errors += 1
                        continue
                    for frame in frames:
                        self.frames += 1
                        self.last_frame = time.monotonic()
                        self.on_frame(frame, 0.0)
        except (av.error.FFmpegError, OSError, IndexError, ValueError):
            if self.process.poll() is None:
                log('RTMP video input ended or could not be decoded')
        finally:
            self.done.set()

    def stop(self):
        """Terminate and reap FFmpeg, releasing its listener and pipe."""
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()
