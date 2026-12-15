"""Loopback web interface that runs the same camera sessions as the CLI."""

from __future__ import annotations

import asyncio
import contextlib
import io
import ipaddress
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
import webbrowser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ble, wifi
from .lan_discovery import PRIVATE_LANS, find_camera
from .registry import CameraRegistry
from .studio_profile import StudioProfile
from .util import fine_timer, session_logger

ASSETS = Path(__file__).with_name("studio")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/studio.css": ("studio.css", "text/css; charset=utf-8"),
    "/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
}


def session_args(app, data):
    def field(name, default=""):
        value = data.get(name, default)
        if not isinstance(value, str) or len(value) > 160 or any(ord(char) < 32 for char in value):
            raise ValueError(f"Invalid value for {name}.")
        return value

    def address(name, label, default=""):
        try:
            ip = ipaddress.IPv4Address(field(name).strip() or default)
            if not any(ip in network for network in PRIVATE_LANS):
                raise ValueError
            return ip
        except ValueError:
            raise ValueError(f"Enter a valid private IPv4 address for {label}.") from None

    mode, network = field("mode", "liveview"), field("network", "direct")
    if mode not in {"liveview", "rtmp"} or network not in {"lan", "direct"}:
        raise ValueError("Invalid stream mode or network mode.")
    resolution = field("resolution", "1080p")
    bitrate = data.get("bitrate", 6000)
    if mode == "rtmp" and (resolution not in {"480p", "720p", "1080p"}
                           or type(bitrate) is not int or not 1 <= bitrate <= 65535):
        raise ValueError("Choose a valid RTMP format and a bitrate between 1 and 65,535 kbps.")
    virtual = data.get("virtual_camera", True)
    if type(virtual) is not bool:
        raise ValueError("Invalid virtual camera setting.")
    args = app.build_parser().parse_args([])
    args.stream_mode = mode
    args.network_mode = network
    args.address = field("address").strip() or None
    args.interface = field("interface").strip() or None
    args.preview_port = 0
    args.report = 2
    args.no_vcam = not virtual
    if network == "lan":
        args.camera_ip = str(address("camera_ip", "the camera")) if field("camera_ip").strip() else None
        args.ssid = field("ssid") or None
        if args.ssid is not None:
            args.password = field("password", os.environ.get("OSMOCAM_WIFI_PASSWORD", ""))
            if len(args.ssid.encode("utf-8")) > 32 or len(args.password.encode("utf-8")) > 63:
                raise ValueError("Wi-Fi names allow up to 32 bytes and passwords up to 63 bytes.")
    if mode == "rtmp":
        if network != "lan" or not args.ssid:
            raise ValueError("RTMP requires Local network mode and a Wi-Fi name.")
        requested_ip = field("rtmp_address").strip()
        automatic_ip = "" if requested_ip else wifi.local_ip_towards(args.camera_ip or "192.0.2.1")
        args.rtmp_address = address("rtmp_address", "this PC", automatic_ip)
        args.resolution = resolution
        args.bitrate = bitrate
        args.vcam_resolution = "1080p" if resolution == "1080p" else "720p"
        if not shutil.which("ffmpeg"):
            raise ValueError("FFmpeg is required to receive RTMP streams.")
    return args


def camera_summary(camera):
    return {key: camera.get(key) or "" for key in ("name", "address", "model")}


class Studio(logging.Handler):
    def __init__(self, app, profile=None):
        super().__init__()
        self.app = app
        self.loop = asyncio.get_running_loop()
        self.lock = threading.RLock()
        self.logs = deque(maxlen=150)
        saved = CameraRegistry().last_used()
        self.cameras = [camera_summary(saved)] if saved else []
        self.profile = profile or StudioProfile()
        self.settings = self.profile.load()
        self.detected_ip = (saved or {}).get("host") or ""
        self.detected_camera = (saved or {}).get("address") or ""
        self.outputs = None
        self.telemetry = {}
        self.phase = "idle"
        self.message = ""
        self.task = None
        self.virtual_requested = False
        self.secret = ""
        self.closing = False
        self.close_requested = asyncio.Event()
        self.direct_available = True
        if sys.platform == "win32":
            try:
                self.direct_available = bool(wifi.adapter_name())
            except (OSError, RuntimeError):
                self.direct_available = False

    def emit(self, record):
        with self.lock:
            self.logs.append(self.redact(record.getMessage()))

    def redact(self, message):
        return message.replace(self.secret, "[redacted]") if self.secret else message

    def report(self, codec, fps, mbps):
        with self.lock:
            self.telemetry = {"codec": codec, "fps": round(fps, 1), "mbps": round(mbps, 1)}

    async def resolve_camera(self, link, local_ip=""):
        with self.lock:
            self.message = "Finding the camera on the local network."
        address = await asyncio.to_thread(
            find_camera, link.address, (link.advert or {}).get("model_id"), active=True, local_ip=local_ip,
        )
        if address:
            with self.lock:
                self.detected_ip = address
                self.detected_camera = link.address
                self.message = "Camera found. Waiting for video."
        return address

    def state(self):
        with self.lock:
            phase, message = self.phase, self.message
            telemetry = dict(self.telemetry)
            outputs = self.outputs
            preview = bool(phase == "starting" and outputs and outputs.last_image
                           and time.monotonic() - outputs.last_image < 3)
            virtual = "disabled"
            if phase == "starting":
                if self.virtual_requested:
                    virtual = ("active" if outputs and outputs.cam else
                               "unavailable" if outputs and not outputs.use_vcam else "pending")
                if preview:
                    phase, message = "live", "Receiving video."
                    frame = outputs.latest
                    telemetry.update(width=frame.width, height=frame.height)
                else:
                    telemetry = {}
                    if outputs and outputs.last_image:
                        message = "Video interrupted. Waiting for new frames."
            return {"phase": phase, "message": message, "preview": preview, "virtual_camera": virtual,
                    "direct_available": self.direct_available,
                    "automatic_discovery": sys.platform == "win32",
                    "settings": dict(self.settings), "detected_ip": self.detected_ip,
                    "detected_camera": self.detected_camera,
                    "telemetry": telemetry, "logs": list(self.logs), "cameras": list(self.cameras)}

    def command(self, name, data):
        """Runs on the asyncio main thread, including all task starts and cancellations."""
        with self.lock:
            if self.closing:
                raise RuntimeError("OsmoCam Studio is closing.")
            if name == "quit":
                self.closing = True
                return
            if name == "stop":
                if self.task and self.phase != "stopping":
                    self.phase, self.message = "stopping", "Stopping the session and restoring the network."
                    self.task.cancel()
                return
            if self.task:
                raise RuntimeError("Wait for the current operation to finish.")
            if name == "start":
                args = session_args(self.app, data)
                remember = data.get("remember_password", True)
                if type(remember) is not bool:
                    raise ValueError("Invalid password storage setting.")
                self.outputs = None
                self.telemetry = {}
                self.virtual_requested = not args.no_vcam
                self.secret = args.password or ""
                self.phase, self.message = "starting", "Connecting to the camera."
                self.detected_ip = ""
                self.task = self.loop.create_task(self.run_session(args, data, remember))
            else:
                self.phase, self.message = "scanning", "Scanning for Bluetooth cameras."
                self.task = self.loop.create_task(self.scan())
            self.task.add_done_callback(self.finished)

    async def dispatch(self, name, data):
        self.command(name, data)

    async def run_session(self, args, data, remember):
        # A stopped session must still publish the result of a vault write.
        preparation = asyncio.create_task(self.prepare_session(args, data, remember))
        try:
            await asyncio.shield(preparation)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await preparation
            raise
        await self.app.run(args, self)

    async def prepare_session(self, args, data, remember):
        previous = self.settings
        settings = {
            "mode": args.stream_mode, "network": args.network_mode, "address": args.address or "",
            "interface": args.interface or "", "camera_ip": args.camera_ip or "",
            "ssid": args.ssid or "", "rtmp_address": data.get("rtmp_address", "").strip()
            if args.stream_mode == "rtmp" else "", "resolution": args.resolution, "bitrate": args.bitrate,
            "virtual_camera": not args.no_vcam, "password_saved": False, "remember_password": remember,
        }
        if args.network_mode == "direct":
            for name in ("ssid", "camera_ip", "password_saved", "remember_password"):
                if name in previous:
                    settings[name] = previous[name]
        if args.stream_mode != "rtmp":
            for name in ("resolution", "bitrate", "rtmp_address"):
                if name in previous:
                    settings[name] = previous[name]
        if args.ssid:
            supplied = bool(args.password)
            saved_for_network = previous.get("password_saved") and previous.get("ssid") == args.ssid
            try:
                if remember and not supplied:
                    args.password = await asyncio.to_thread(self.profile.password, args.ssid) or ""
                    if not args.password and saved_for_network:
                        raise RuntimeError("The saved Wi-Fi password is unavailable.")
                with self.lock:
                    self.secret = args.password or ""
                if supplied or not remember:
                    await asyncio.to_thread(
                        self.profile.store_password, args.ssid, args.password if remember else None,
                    )
                settings["password_saved"] = bool(remember and args.password)
            except Exception:
                if not remember:
                    if saved_for_network:
                        raise RuntimeError(
                            "Could not remove the saved Wi-Fi password. Unlock the system password vault and retry."
                        ) from None
                    with self.lock:
                        self.logs.append("Could not verify removal of Wi-Fi credentials from the system password vault.")
                elif not args.password and saved_for_network:
                    raise RuntimeError("Unlock the system password vault or enter the Wi-Fi password.") from None
                else:
                    with self.lock:
                        self.logs.append("Could not access the system password vault. Wi-Fi credentials were not saved.")
        try:
            await asyncio.to_thread(self.profile.save, settings)
        except OSError:
            with self.lock:
                self.logs.append("Could not save Studio settings on this computer.")
        with self.lock:
            self.settings = settings

    async def scan(self):
        found = await ble.scan(6)
        nearby = sorted(found.values(), key=lambda entry: -entry["rssi"])
        default = CameraRegistry().last_used() or {}
        preferred = (found.get(self.settings.get("address") or default.get("address"))
                     or (nearby[0] if len(nearby) == 1 else None))
        detected = (await asyncio.to_thread(find_camera, preferred["address"], preferred.get("model_id"))
                    if preferred else None)
        with self.lock:
            self.detected_ip = detected or ""
            self.detected_camera = preferred["address"] if detected else ""
            cameras = {camera["address"]: camera for camera in self.cameras}
            for camera in nearby:
                cameras[camera["address"]] = camera_summary(camera)
            self.cameras = list(cameras.values())
            self.message = ("Camera scan complete." if found else
                            "No cameras found. Check Bluetooth and make sure the camera is on.")

    def finished(self, task):
        with self.lock:
            try:
                task.result()
            except asyncio.CancelledError:
                self.phase, self.message = "idle", "Session stopped."
            except Exception as error:
                self.message = self.redact(f"Operation interrupted. {error}")
                self.logs.append(self.message)
                self.phase = "error"
            else:
                self.phase = "idle"
                if self.outputs is not None:
                    self.message = "Session ended."
            self.task = self.outputs = None
            self.telemetry = {}
            self.secret = ""

    async def shutdown_session(self):
        with self.lock:
            self.closing = True
            task = self.task
            if task and self.phase != "stopping":
                self.phase = "stopping"
                task.cancel()
        if task:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task


def handler_for(studio):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(4)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                             "base-uri 'none'; form-action 'none'")
            super().end_headers()

        def respond(self, code, content, mime="application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def json(self, code, payload):
            self.respond(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        @property
        def host(self):
            return f"127.0.0.1:{self.server.server_port}"

        def local(self):
            if self.headers.get("Host") == self.host:
                return True
            self.json(HTTPStatus.FORBIDDEN, {"error": "Invalid host."})
            return False

        def do_GET(self):
            if not self.local():
                return
            path = self.path.partition("?")[0]
            if path in STATIC:
                filename, mime = STATIC[path]
                self.respond(HTTPStatus.OK, (ASSETS / filename).read_bytes(), mime)
            elif path == "/api/state":
                self.json(HTTPStatus.OK, studio.state())
            elif path == "/preview.mjpg":
                self.stream()
            else:
                self.json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

        def do_POST(self):
            if not self.local():
                return
            if (self.headers.get("X-OsmoCam") != "studio"
                    or self.headers.get("Origin") not in {None, f"http://{self.host}"}
                    or self.headers.get_content_type() != "application/json"):
                self.json(HTTPStatus.FORBIDDEN, {"error": "Request not authorized."})
                return
            if self.path not in {"/api/start", "/api/stop", "/api/scan", "/api/quit"}:
                self.json(HTTPStatus.NOT_FOUND, {"error": "Unknown action."})
                return
            future = None
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 4096:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Expected a JSON object.")
                future = asyncio.run_coroutine_threadsafe(studio.dispatch(self.path[5:], data), studio.loop)
                future.result(timeout=3)
            except (ValueError, UnicodeError) as error:
                self.json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except TimeoutError:
                if future is not None:
                    future.cancel()
                self.json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Studio is not responding. Check the session status."})
                return
            except RuntimeError as error:
                self.json(HTTPStatus.CONFLICT, {"error": str(error)})
                return
            try:
                self.json(HTTPStatus.ACCEPTED, {"ok": True})
            finally:
                if self.path == "/api/quit":
                    studio.loop.call_soon_threadsafe(studio.close_requested.set)

        def stream(self):
            with studio.lock:
                outputs = studio.outputs
            if outputs is None or not studio.state()["preview"]:
                self.json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "No video stream."})
                return
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                last = -1
                while True:
                    with studio.lock:
                        if studio.outputs is not outputs or studio.phase != "starting":
                            return
                    with outputs.cond:
                        changed = outputs.cond.wait_for(lambda: outputs.seq != last, timeout=1)
                        if not changed:
                            if time.monotonic() - outputs.last_image >= 3:
                                return
                            continue
                        frame, last = outputs.latest, outputs.seq
                    if frame is None:
                        continue
                    buffer = io.BytesIO()
                    frame.to_image().save(buffer, "JPEG", quality=83)
                    jpeg = buffer.getvalue()
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpeg) + jpeg + b"\r\n")
                    time.sleep(1 / 20)
            except OSError:
                pass

    return Handler


async def serve(app, port):
    studio = Studio(app)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler_for(studio))
    if os.name != "nt":
        studio.loop.add_signal_handler(signal.SIGTERM, studio.close_requested.set)
    session_logger.addHandler(studio)
    session_logger.setLevel(logging.INFO)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="studio-http")
    server_thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"OsmoCam Studio  {url}", flush=True)
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True, name="studio-browser").start()
    try:
        await studio.close_requested.wait()
    finally:
        try:
            await studio.shutdown_session()
        finally:
            session_logger.removeHandler(studio)
            studio.close()
            server.shutdown()
            server.server_close()


def launch(app, port):
    with fine_timer(), contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(app, port))
