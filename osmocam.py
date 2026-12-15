#!/usr/bin/env python3
"""OsmoCam: use a DJI Osmo camera as a webcam over Wi-Fi (unofficial).

    osmocam.bat / ./osmocam.sh             # the virtual camera + a preview page at http://127.0.0.1:8090
    osmocam.bat / ./osmocam.sh --no-vcam   # preview page only (no virtual camera needed)
    osmocam.bat / ./osmocam.sh --scan      # list the DJI Osmo cameras nearby and exit

The camera's live view (H.264, 1280x720 at 30 fps) arrives over the camera's own Wi-Fi access point and
is sent to a virtual camera, which Zoom, Teams, Meet and others can select: "OBS Virtual Camera" on
Windows and macOS (OBS Studio must be installed), a v4l2loopback device on Linux.

The first time, the camera asks to approve "OSMO" on its screen. While OsmoCam runs, the computer's Wi-Fi
is joined to the camera, so internet has to come from another adapter (Ethernet, USB tethering or a
second Wi-Fi adapter). Ctrl+C stops it and puts the Wi-Fi back on the previous network.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import getpass
import ipaddress
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import av
import numpy as np
from bleak.exc import BleakError

from camlink import ble, datalink, models, wifi, rtmp
from camlink.registry import DEFAULT_TRANSPORT, CameraRegistry, other_transport
from camlink.util import fine_timer, log
from camlink.video import VideoDecoder

# The OBS Virtual Camera on Windows and macOS; on Linux, a v4l2loopback device (see the README).
SYSTEM = "linux" if sys.platform.startswith("linux") else sys.platform
VCAM_BACKEND = "v4l2loopback" if SYSTEM == "linux" else "obs"
VCAM_HINTS = {
    "win32": "install OBS Studio (it does not need to be open)",
    "darwin": "install OBS Studio 30 or newer, click Start Virtual Camera in it once and allow its system "
              "extension (System Settings > Privacy & Security), then start OsmoCam again",
    "linux": "load v4l2loopback: sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label=OsmoCam",
}
LIVE_VIEW_SIZE = (1280, 720)        # the camera's live view; other sizes are scaled (and letterboxed) to it


class Latency:
    """Rolling latency, in ms, from the first packet of a frame to the frame leaving for the webcam."""

    def __init__(self) -> None:
        self._samples: list[float] = []
        self._lock = threading.Lock()

    def add(self, ms: float) -> None:
        with self._lock:
            self._samples.append(ms)

    def drain(self) -> tuple[float, float]:
        """(median, 95th percentile) of the samples since the last call."""
        with self._lock:
            samples, self._samples = sorted(self._samples), []
        if not samples:
            return 0.0, 0.0
        return samples[len(samples) // 2], samples[min(len(samples) - 1, int(len(samples) * 0.95))]


class Outputs:
    """Sends decoded frames to the virtual camera and keeps the latest one for the preview page."""

    def __init__(self, use_vcam: bool, fps: int, size: tuple[int, int] = LIVE_VIEW_SIZE) -> None:
        self.use_vcam = use_vcam
        self.fps = fps
        self.size = size
        self.cam = None
        self.latest: av.VideoFrame | None = None
        self.last_image = 0.0
        self.seq = 0
        self.cond = threading.Condition()
        self.latency = Latency()
        self._vcam_lock = threading.Lock()   # the decoder thread sends while the main thread may close
        self._closed = False
        self._native_format = None

    def on_frame(self, frame: av.VideoFrame, first_packet: float = 0.0) -> None:
        native_format = (frame.width, frame.height, frame.format.name)
        if native_format != self._native_format:
            self._native_format = native_format
            log(f"Decoded video: {frame.width}x{frame.height}, pixel format {frame.format.name}")
        if self.use_vcam:
            self._to_vcam(frame)
        if first_packet:
            self.latency.add((time.perf_counter() - first_packet) * 1000)
        with self.cond:
            self.latest = frame
            self.last_image = time.monotonic()
            self.seq += 1
            self.cond.notify_all()

    def open_vcam(self) -> None:
        """Open the virtual camera before connecting to the camera. Opening it can take several seconds,
        and fails when it is missing (macOS takes ~13 s to say so): done while video flows, that stalls the
        live view. Without it, OsmoCam carries on with the preview page only."""
        if not self.use_vcam:
            return
        import pyvirtualcam

        width, height = self.size
        log("Opening the virtual camera...")
        try:
            cam = pyvirtualcam.Camera(width, height, self.fps, fmt=pyvirtualcam.PixelFormat.I420, backend=VCAM_BACKEND)
        except Exception as error:  # noqa: BLE001 - missing driver or extension: keep the preview page
            self.use_vcam = False
            log(f"Virtual camera unavailable: {error}")
            log(f"Carrying on with the preview page only. To use the camera as a webcam, {VCAM_HINTS[SYSTEM]}.")
            return
        with self._vcam_lock:
            self.cam = cam
        log(f"Virtual camera ready: {cam.device} {width}x{height} @ {self.fps} fps")

    def _to_vcam(self, frame: av.VideoFrame) -> None:
        with self._vcam_lock:
            if self._closed or self.cam is None:
                return
            try:
                self.cam.send(fit_i420(frame, self.cam.width, self.cam.height))
            except Exception as error:  # noqa: BLE001 - the device went away: keep the preview page going
                log(f"Virtual camera stopped: {error}")
                self.use_vcam = False
                with contextlib.suppress(Exception):
                    self.cam.close()
                self.cam = None

    def close(self) -> None:
        with self._vcam_lock:
            self._closed = True
            if self.cam is not None:
                self.cam.close()
                self.cam = None


def fit_i420(frame: av.VideoFrame, width: int, height: int) -> np.ndarray:
    """The frame as I420 at the virtual camera's size: scaled to fit and, when its shape differs (a 4:3
    live view), centred between black bars instead of stretched."""
    if (frame.width, frame.height) == (width, height):
        return (frame if frame.format.name == "yuv420p" else frame.reformat(format="yuv420p")).to_ndarray()
    scale = min(width / frame.width, height / frame.height)
    w, h = max(2, int(frame.width * scale) & ~1), max(2, int(frame.height * scale) & ~1)
    planes = frame.reformat(width=w, height=h, format="yuv420p").to_ndarray().ravel()
    out = np.empty(width * height * 3 // 2, np.uint8)
    y, u, v = out[:width * height], out[width * height:width * height * 5 // 4], out[width * height * 5 // 4:]
    y[:], u[:], v[:] = 16, 128, 128                                   # black
    x0, y0 = (width - w) // 4 * 2, (height - h) // 4 * 2              # even offsets, centred
    y.reshape(height, width)[y0:y0 + h, x0:x0 + w] = planes[:w * h].reshape(h, w)
    for target, source in ((u, planes[w * h:w * h * 5 // 4]), (v, planes[w * h * 5 // 4:])):
        target.reshape(height // 2, width // 2)[y0 // 2:(y0 + h) // 2, x0 // 2:(x0 + w) // 2] = source.reshape(h // 2, w // 2)
    return out.reshape(height * 3 // 2, width)


def start_preview(outputs: Outputs, port: int, quality: int = 80) -> ThreadingHTTPServer:
    """A local page (127.0.0.1 only) with the live picture, to check framing without a video-call app."""
    page = (b"<!doctype html><title>OsmoCam</title><body style='margin:0;background:#111;display:grid;"
            b"place-items:center;height:100vh'><img src='/stream' style='max-width:100%;max-height:100vh'>")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(page)
                return
            if self.path not in ("/stream", "/snapshot.jpg"):
                self.send_error(404)
                return
            single = self.path == "/snapshot.jpg"
            if not single:
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
            last = -1
            while True:
                with outputs.cond:
                    outputs.cond.wait_for(lambda: outputs.seq != last, timeout=2)
                    frame, last = outputs.latest, outputs.seq
                if frame is None:
                    continue
                buffer = io.BytesIO()
                frame.to_image().save(buffer, "JPEG", quality=quality)
                jpeg = buffer.getvalue()
                try:
                    if single:
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(jpeg)))
                        self.end_headers()
                        self.wfile.write(jpeg)
                        return
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpeg) + jpeg + b"\r\n")
                except OSError:
                    return
                time.sleep(1 / 20)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="preview").start()
    log(f"Preview: http://127.0.0.1:{port}/")
    return server


async def scan(seconds: float) -> None:
    log(f"Listening for DJI Osmo cameras for {seconds:.0f} s...")
    found = await ble.scan(seconds)
    if not found:
        log("No DJI Osmo camera found. Is it on and close to the computer?")
    for cam in sorted(found.values(), key=lambda c: -c["rssi"]):
        notes = [cam["power"] or "", "tested" if cam["tested"] else "untested", cam["unsupported"] or ""]
        print(f"  {cam['address']}  {cam['name'] or '?':20} {cam['model']:18} {cam['rssi']} dBm  "
              + ", ".join(n for n in notes if n))


async def router_password(explicit: str | None) -> str:
    """Resolve router credentials: CLI, environment, then hidden interactive input."""
    if explicit is not None:
        return explicit
    if "OSMOCAM_WIFI_PASSWORD" in os.environ:
        return os.environ["OSMOCAM_WIFI_PASSWORD"]
    return await asyncio.to_thread(getpass.getpass, "Router Wi-Fi password: ")


async def finish_thread_call(function, *args):
    """Wait for an OS operation to finish before cancelling its caller."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await worker
        raise


async def run_rtmp(args: argparse.Namespace, monitor=None) -> None:
    """Run one experimental Action 4 RTMP session and clean up on every exit."""
    outputs = Outputs(not args.no_vcam, args.fps,
                      (1920, 1080) if args.vcam_resolution == "1080p" else LIVE_VIEW_SIZE)
    if monitor is not None:
        monitor.outputs = outputs
    receiver = rtmp.Receiver(str(args.rtmp_address), args.rtmp_port, outputs.on_frame)
    link = ble.BleLink()
    control = None
    reader = None
    preview = None
    started = time.monotonic()
    try:
        await finish_thread_call(outputs.open_vcam)
        if args.preview_port:
            preview = start_preview(outputs, args.preview_port, args.preview_quality)
        receiver.start()
        await asyncio.sleep(0.5)  # allow the listener to bind before the camera publishes
        if receiver.process.poll() is not None:
            raise RuntimeError("FFmpeg RTMP listener failed to start; check the address and port")
        reader = threading.Thread(target=receiver.run, daemon=True, name="rtmp-reader")
        reader.start()
        await link.connect(args.address or (CameraRegistry().last_used() or {}).get("address"), args.approve_timeout)
        if (link.advert or {}).get("model_id") != 0x14:
            raise RuntimeError("Experimental RTMP mode requires an identified Osmo Action 4")
        CameraRegistry().remember(link)
        control = rtmp.StreamControl(link)
        password = await router_password(args.password)
        log(f"Requesting Action 4 RTMP {args.resolution} at 30 fps, {args.bitrate} kbit/s; actual stream may differ")
        try:
            await control.start(args.ssid, password, receiver.url, args.resolution, 30, args.bitrate)
        finally:
            del password
        waiting_since = time.monotonic()
        report = (waiting_since, 0, 0)
        first_frame = False
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if receiver.last_frame and not first_frame:
                first_frame = True
                log(f"RTMP startup: {now - started:.1f} s from receiver launch to first decoded frame")
            if receiver.done.is_set() or receiver.process.poll() is not None:
                raise RuntimeError("RTMP receiver ended; check camera, firewall and FFmpeg compatibility")
            if link.disconnected.is_set():
                raise RuntimeError("Bluetooth disconnected during RTMP streaming")
            if not first_frame and now - waiting_since > args.rtmp_timeout:
                raise TimeoutError("RTMP stream did not produce a frame before the startup timeout")
            if first_frame and now - receiver.last_frame > args.stall:
                raise TimeoutError("RTMP stream stalled")
            if args.seconds and now - started >= args.seconds:
                break
            if now - report[0] >= args.report:
                span = now - report[0]
                if monitor is not None:
                    monitor.report(receiver.codec_name, (receiver.frames - report[1]) / span,
                                   (receiver.bytes - report[2]) * 8 / span / 1e6)
                log(f"RTMP decoded {(receiver.frames - report[1]) / span:.1f} fps, "
                    f"video packets {(receiver.bytes - report[2]) * 8 / span / 1e6:.1f} Mbit/s, "
                    f"decode_errors={receiver.errors}; dropped frames unknown; "
                    f"reconnect attempts=0; end-to-end latency unavailable")
                report = (now, receiver.frames, receiver.bytes)
    finally:
        if control is not None:
            try:
                await control.stop()
            except Exception:
                log("Camera did not confirm RTMP stop")
        await finish_thread_call(receiver.stop)
        if reader is not None:
            await asyncio.to_thread(reader.join, 3)
        outputs.close()
        if preview is not None:
            await asyncio.to_thread(preview.shutdown)
            preview.server_close()
        if control is not None and control.join_attempted:
            try:
                if not await link.use_own_wifi():
                    log("Camera did not confirm restoration of its access point")
            except Exception:
                log("Could not restore camera access point")
        with contextlib.suppress(Exception):
            await link.close()
        log(f"RTMP stopped. frames={receiver.frames} decode_errors={receiver.errors}")


async def run(args: argparse.Namespace, monitor=None) -> None:
    if sys.platform != "win32" and monitor is None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    if getattr(args, "stream_mode", "liveview") == "rtmp":
        await run_rtmp(args, monitor)
        return
    stop = threading.Event()
    outputs = Outputs(not args.no_vcam, args.fps)
    if monitor is not None:
        monitor.outputs = outputs
    decoder = VideoDecoder(outputs.on_frame, stop)
    preview = None
    registry = CameraRegistry()
    address = args.address or (registry.last_used() or {}).get("address")
    lan = args.network_mode == "lan"
    home = "" if lan else (args.home or wifi.current_network(args.interface))
    if home.lower().startswith(models.NAME_PREFIXES):
        home = ""                    # started while still on a camera's network: nothing to return to
    deadline = time.monotonic() + args.seconds if args.seconds else None
    link: ble.BleLink | None = None
    session: datalink.Datalink | None = None
    task: asyncio.Future | None = None
    joined = False
    station_attempted = False

    def time_up() -> bool:
        return stop.is_set() or (deadline is not None and time.monotonic() > deadline)

    async def pair() -> ble.BleLink:
        new = ble.BleLink()
        try:
            await new.connect(address, args.approve_timeout)
        except (Exception, asyncio.CancelledError):
            with contextlib.suppress(Exception):
                await new.close()
            raise
        registry.remember(new)
        return new

    decoder.start()
    try:
        await finish_thread_call(outputs.open_vcam)
        if args.preview_port:
            preview = start_preview(outputs, args.preview_port, args.preview_quality)
        link = await pair()
        address = link.address
        if lan and args.ssid:
            password = await router_password(args.password)
            station_attempted = True
            await link.join_network(args.ssid, password)
            del password
        if lan and not args.camera_ip and monitor is not None:
            args.camera_ip = await monitor.resolve_camera(link)
            if not args.camera_ip:
                raise RuntimeError("The camera could not be located on this LAN. Enter its IP address under Network.")
            registry.set_host(link.address, args.camera_ip)
        sessions = 0
        while not time_up():
            sessions += 1
            if link is None or link.disconnected.is_set():
                log("Bluetooth link is down, waking the camera again")
                try:
                    link = await pair()
                except Exception as error:  # noqa: BLE001 - keep trying: the Wi-Fi may still be up
                    log(f"Could not wake the camera: {error}")
                    link = None
            camera = registry.get(address) or {}
            ssid, password = camera.get("ssid"), camera.get("password")
            if not lan:
                joined = True
                await finish_thread_call(wifi.join, ssid, password, args.join_timeout, args.interface)
            host = args.camera_ip if lan else datalink.CAMERA_HOST
            transport = camera.get("transport") or dict(DEFAULT_TRANSPORT)
            if transport.get("poke", True):
                await asyncio.to_thread(datalink.poke, host)
            session = datalink.Datalink(host=host, port=transport.get("port", datalink.DATALINK_PORT), on_video=decoder.feed,
                                        liveview=models.liveview_mode(camera.get("model_id")))
            decoder.reset()
            task = asyncio.ensure_future(asyncio.to_thread(session.run))
            started = time.monotonic()
            report = (started, 0, 0)
            while not task.done():
                await asyncio.sleep(0.5)
                now = time.monotonic()
                stalled = now - (session.last_video or started)
                if time_up():
                    session.stop()
                elif stalled > args.stall and not session.stopped.is_set():
                    log(f"No video for {stalled:.1f} s, restarting the live view ({session.summary()})")
                    session.stop()
                if now - report[0] >= args.report:
                    frames, video_bytes = decoder.frames, session.stats["video_bytes"]
                    span = now - report[0]
                    median, p95 = outputs.latency.drain()
                    if monitor is not None:
                        monitor.report(decoder.codec_name, (frames - report[1]) / span,
                                       (video_bytes - report[2]) * 8 / span / 1e6)
                    log(f"decoded {(frames - report[1]) / span:5.1f} fps  incoming {(video_bytes - report[2]) * 8 / span / 1e6:4.1f} Mbit/s  "
                        f"first-packet-to-output latency {median:3.0f}/{p95:3.0f} ms (median/p95)  queue_dropped={decoder.dropped} "
                        f"errors={decoder.errors} session={sessions}")
                    report = (now, frames, video_bytes)
            try:
                await task
            except RuntimeError as error:
                if "handshake" in str(error):
                    other = other_transport(transport)
                    log(f"{error}; trying UDP {other['port']} next")
                    registry.set_transport(address, other)
            except Exception as error:  # noqa: BLE001 - a failed session is retried
                log(f"Live view session ended: {error}")
            if not time_up():
                await asyncio.sleep(1)
    except asyncio.CancelledError:
        log("Stopping...")
        raise
    finally:
        # Shut down in order: end the live view session (its thread would otherwise keep Python from
        # exiting), stop the decoder before closing the virtual camera it writes to, then give the Wi-Fi
        # back and release the camera.
        if session is not None:
            session.stop()
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=2)
        stop.set()
        decoder.join(timeout=2)
        outputs.close()
        if preview is not None:
            await asyncio.to_thread(preview.shutdown)
            preview.server_close()
        if joined:
            await asyncio.to_thread(wifi.restore, home, args.interface)
        if link is not None:
            if station_attempted:
                try:
                    if not await link.use_own_wifi():
                        log("Camera did not confirm restoration of its access point")
                except Exception as error:
                    log(f"Could not restore camera access point: {error}")
            with contextlib.suppress(Exception):
                await link.close()
        log(f"Stopped. frames={decoder.frames} decode_errors={decoder.errors}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-vcam", action="store_true", help="don't send the picture to the virtual camera")
    parser.add_argument("--preview-port", type=int, default=8090, help="port of the preview page (0 = off)")
    parser.add_argument("--preview-quality", type=int, default=80, help="preview JPEG quality (1-100; default: 80)")
    parser.add_argument("--fps", type=int, default=30, help="frame rate announced to the virtual camera")
    parser.add_argument("--stream-mode", choices=("liveview", "rtmp"), default="liveview", help="video transport (RTMP is experimental, Action 4 only)")
    parser.add_argument("--resolution", choices=("480p", "720p", "1080p"), default="1080p", help="requested RTMP camera resolution")
    parser.add_argument("--bitrate", type=int, default=6000, help="requested RTMP video bitrate in kbit/s")
    parser.add_argument("--rtmp-address", type=ipaddress.IPv4Address, help="private IPv4 address of this computer for the RTMP listener")
    parser.add_argument("--rtmp-port", type=int, default=1935, help="RTMP listener port")
    parser.add_argument("--rtmp-timeout", type=float, default=30, help="seconds to wait for the first decoded RTMP frame")
    parser.add_argument("--vcam-resolution", choices=("720p", "1080p"), default="720p", help="RTMP virtual camera output resolution")
    parser.add_argument("--scan", action="store_true", help="list the DJI Osmo cameras nearby and exit")
    parser.add_argument("--address", help="Bluetooth address of the camera, as --scan lists it (default: the one "
                                          "used last, else the first DJI Osmo found)")
    parser.add_argument("--interface", help="Wi-Fi adapter to use: 'Wi-Fi 2' on Windows, en0 on macOS, wlan0 "
                                            "on Linux (default: the first one)")
    parser.add_argument("--home", help="Wi-Fi network to return to (default: the current one)")
    parser.add_argument("--seconds", type=float, default=0, help="stop after N seconds (0 = run until Ctrl+C)")
    parser.add_argument("--stall", type=float, default=3.0, help="restart the live view after N s without video")
    parser.add_argument("--report", type=float, default=10.0, help="seconds between stats lines")
    parser.add_argument("--join-timeout", type=float, default=45)
    parser.add_argument("--approve-timeout", type=float, default=90)
    parser.add_argument("--network-mode", choices=("direct", "lan"), default="direct")
    parser.add_argument("--camera-ip", type=ipaddress.IPv4Address, help="Camera IPv4 address on the LAN")
    parser.add_argument("--ssid", help="Router Wi-Fi name; omit if camera is already on the LAN")
    parser.add_argument("--password", help="Router Wi-Fi password (may be visible in process arguments; prefer OSMOCAM_WIFI_PASSWORD)")
    parser.add_argument("--studio", action="store_true", help="open the local OsmoCam Studio interface")
    parser.add_argument("--studio-port", type=int, default=8765, help="local Studio port (0 selects an available port)")
    return parser


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    if args.studio:
        if not 0 <= args.studio_port <= 65535:
            parser.error("--studio-port must be between 0 and 65535")
        from camlink.studio_server import launch
        try:
            launch(sys.modules[__name__], args.studio_port)
        except OSError as error:
            parser.exit(1, f"OsmoCam Studio: {error}\n")
        return
    if not 1 <= args.preview_quality <= 100:
        parser.error("--preview-quality must be between 1 and 100")
    if args.fps <= 0 or args.report <= 0 or args.stall <= 0:
        parser.error("--fps, --report and --stall must be positive")
    if args.stream_mode == "rtmp":
        private_nets = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        if args.scan or args.network_mode != "lan" or not args.ssid or args.rtmp_address is None:
            parser.error("RTMP requires LAN mode, --ssid and --rtmp-address")
        if not any(args.rtmp_address in n for n in private_nets):
            parser.error("--rtmp-address must be a private LAN IPv4 address")
        if not 1 <= args.rtmp_port <= 65535 or not 1 <= args.bitrate <= 65535 or args.rtmp_timeout <= 0:
            parser.error("invalid RTMP port, bitrate or startup timeout")
    if args.password is not None and (args.network_mode != "lan" or not args.ssid or args.scan):
        parser.error("--password requires LAN mode with --ssid and no --scan")
    if args.network_mode == "lan" and not args.scan:
        if args.camera_ip is None:
            parser.error("LAN mode requires --camera-ip")
        if args.camera_ip.is_unspecified or args.camera_ip.is_multicast or args.camera_ip.is_loopback:
            parser.error("Provide a unicast camera IPv4 address")
        args.camera_ip = str(args.camera_ip)
    elif args.camera_ip is not None or args.ssid is not None:
        parser.error("--camera-ip and --ssid require LAN mode")
    try:
        with fine_timer():
            asyncio.run(scan(8) if args.scan else run(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except BleakError as error:
        log(f"Bluetooth is not available: {error} ({ble.UNAVAILABLE_HINT})")
        sys.exit(1)
    except wifi.WifiError as error:
        log(f"Could not connect over Wi-Fi: {error}")
        sys.exit(1)
    except (RuntimeError, TimeoutError, OSError) as error:
        log(f"Session failed: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
