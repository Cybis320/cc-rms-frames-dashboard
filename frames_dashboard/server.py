"""Tiny stdlib HTTP server exposing each station's latest frame and status."""

from __future__ import annotations

import io
import json
import threading
from collections import OrderedDict
from datetime import timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .scanner import Frame, discover_stations, scan
from .status import StatusMonitor

STATIC_DIR = Path(__file__).parent / "static"
THUMB_WIDTH = 640
THUMB_QUALITY = 82
CACHE_SIZE = 24
CONTENT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def content_type_for(path: Path) -> str:
    return CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


class ThumbCache:
    """Thumbnails keyed by (path, mtime) so a new capture invalidates itself.

    Entries are (bytes, content_type): JPEG when Pillow renders the thumbnail,
    otherwise the untouched source image in whatever format it came in.
    """

    def __init__(self, maxsize: int = CACHE_SIZE) -> None:
        self._entries: OrderedDict[tuple[str, float], tuple[bytes, str]] = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = maxsize

    def get(self, path: Path) -> tuple[bytes, str]:
        key = (str(path), path.stat().st_mtime)
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None:
                self._entries.move_to_end(key)
                return hit

        data = self._render(path)

        with self._lock:
            self._entries[key] = data
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return data

    @staticmethod
    def _render(path: Path) -> tuple[bytes, str]:
        try:
            from PIL import Image
        except ImportError:
            # No Pillow: hand back the original and let the browser scale it.
            return path.read_bytes(), content_type_for(path)

        with Image.open(path) as img:
            img.draft("RGB", (THUMB_WIDTH, THUMB_WIDTH))  # fast JPEG downscale; no-op for PNG
            if img.mode.startswith("I"):
                # 16-bit grayscale (RMS PNGs): convert() clips instead of
                # scaling, turning everything above 255 white. Rescale to 8-bit.
                img = img.convert("I").point(lambda v: v * (1 / 256)).convert("L")
            if img.mode not in ("RGB", "L"):  # keep 8-bit grayscale PNGs single-channel
                img = img.convert("RGB")
            img.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 2), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=THUMB_QUALITY, optimize=True)
        return buf.getvalue(), "image/jpeg"


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "FramesDashboard/1.0"

    def __init__(self, *args, data_root: Path, stations: list[str], cache: ThumbCache,
                 monitor: StatusMonitor, **kw):
        self.monitor = monitor
        self.data_root = data_root
        self.stations = stations
        self.cache = cache
        super().__init__(*args, **kw)

    # --- routing ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        path = urlparse(self.path).path
        try:
            if path == "/":
                self._send_static("index.html", "text/html; charset=utf-8")
            elif path == "/api/latest":
                self._send_latest()
            elif path == "/api/status":
                self._send_json(self.monitor.snapshot())
            elif path.startswith("/api/status/"):
                detail = self.monitor.detail(path[len("/api/status/"):])
                if detail is None:
                    self._send_error(404, "unknown station")
                else:
                    self._send_json(detail)
            elif path.startswith("/thumb/"):
                self._send_image(path[len("/thumb/"):], full=False)
            elif path.startswith("/full/"):
                self._send_image(path[len("/full/"):], full=True)
            else:
                self._send_error(404, "not found")
        except BrokenPipeError:
            pass  # browser navigated away mid-transfer
        except Exception as exc:  # keep one bad frame from killing the server
            self._send_error(500, str(exc))

    # --- handlers --------------------------------------------------------

    def _frame_for(self, station: str) -> Frame | None:
        if station not in self.stations:
            return None
        return scan(self.data_root, [station])[station]

    def _send_latest(self) -> None:
        frames = scan(self.data_root, self.stations)
        payload = []
        for station in self.stations:
            frame = frames[station]
            if frame is None:
                payload.append({"station": station, "online": False})
                continue
            payload.append(
                {
                    "station": station,
                    "online": True,
                    "filename": frame.path.name,
                    "captured": frame.captured.astimezone(timezone.utc).isoformat(),
                    "age_seconds": round(frame.age_seconds, 1),
                    # Cache-buster so a fresh capture always beats the browser cache.
                    "version": frame.path.stat().st_mtime_ns,
                }
            )
        body = json.dumps({"stations": payload}).encode()
        self._respond(200, "application/json", body, cache=False)

    def _send_image(self, station: str, *, full: bool) -> None:
        frame = self._frame_for(station)
        if frame is None:
            self._send_error(404, f"no frames for {station!r}")
            return
        if full:
            data, content_type = frame.path.read_bytes(), content_type_for(frame.path)
        else:
            data, content_type = self.cache.get(frame.path)
        self._respond(200, content_type, data, cache=True)

    def _send_json(self, payload) -> None:
        self._respond(200, "application/json", json.dumps(payload).encode(), cache=False)

    def _send_static(self, name: str, content_type: str) -> None:
        target = STATIC_DIR / name
        if not target.is_file():
            self._send_error(404, "not found")
            return
        self._respond(200, content_type, target.read_bytes(), cache=False)

    # --- plumbing --------------------------------------------------------

    def _respond(self, status: int, content_type: str, body: bytes, *, cache: bool) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Images are versioned by query string; everything else must stay fresh.
        self.send_header(
            "Cache-Control", "public, max-age=3600" if cache else "no-store"
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, message: str) -> None:
        self._respond(status, "application/json", json.dumps({"error": message}).encode(), cache=False)

    def log_message(self, fmt: str, *args) -> None:
        pass  # quiet; the dashboard polls a few times a minute


def serve(data_root: Path, host: str, port: int, stations_csv: Path | None = None) -> None:
    stations = discover_stations(data_root, stations_csv)
    if not stations:
        raise SystemExit(f"no stations found under {data_root}")

    # Reads each station's log and the process table; changes nothing.
    monitor = StatusMonitor(data_root, stations)

    handler = partial(
        DashboardHandler,
        monitor=monitor,
        data_root=data_root,
        stations=stations,
        cache=ThumbCache(),
    )
    httpd = ThreadingHTTPServer((host, port), handler)
    monitor.start()  # only once the port is ours: a second copy must not read the logs
    shown = host if host not in ("0.0.0.0", "") else "localhost"
    print(f"RMS dashboard: http://{shown}:{port}")
    print(f"Watching {len(stations)} stations: {', '.join(stations)}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
