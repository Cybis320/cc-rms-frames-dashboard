"""What each RMS instance is doing, read from the outside.

RMS is not modified and not asked anything. Three things are watched:

* the station's log file (tailed; every stage of RMS announces itself there),
* the process tree (is RMS running, is the timelapse encoder alive),
* the host (load, memory, disk).

The stage of a station is recognised from the wording of RMS's log lines, so a
reworded line can go unrecognised. All the wordings are in the tables below
(STAGE_MARKS and the handful of patterns after it), and the page always shows
the station's latest notable log line with the stage (beside it, or as its
tooltip), so a stale pattern shows as a stage that no longer matches its line.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .scanner import discover_stations

POLL_SECONDS = 5.0
STARTUP_LOG_FILES = 2        # the newest logs read in full at startup, for history
HISTORY_SECONDS = 36 * 3600  # how far back the timeline and the alerts reach
NOTABLE_LINES = 400          # per station, shown in the detail panel
ALERT_ACTIVE_SECONDS = 3600  # a warning or error colours the card for this long
STOP_ALERT_SECONDS = 6 * 3600

# --- the pipeline -------------------------------------------------------------

# (key, label) in the order RMS runs them after a night.
STAGES = [
    ("detect",   "Finish detection"),
    ("ml",       "ML filter"),
    ("recal",    "Recalibration"),
    ("reports",  "Reports"),
    ("flux",     "Flux"),
    ("products", "Field sums, flat"),
    ("summary",  "Summary"),
    ("archive",  "Archive, FF timelapse"),
    ("frames",   "Frames timelapse"),
]
STAGE_LABEL = dict(STAGES)
STAGE_LABEL.update({
    "startup": "Starting",
    "disk": "Freeing disk space",
    "waiting": "Waiting for the capture start",
    "reboot": "Rebooting",
    "stopped": "Stopped",
})
PIPELINE_KEYS = {k for k, _ in STAGES}

# (module, text the message starts with or contains, stage). First match wins.
STAGE_MARKS = [
    ("StartCapture", "Program start", "startup"),
    ("StartCapture", "Freeing up disk space", "disk"),
    ("StartCapture", "Finishing up the detection", "detect"),
    ("StartCapture", "No detection queued", "detect"),
    ("StartCapture", "Waiting for the detection to finish", "detect"),
    ("StartCapture", "Found partially-processed data", "detect"),
    ("Reprocess", "Filtering out detections using machine learning", "ml"),
    ("Reprocess", "Recalibrating astrometry", "recal"),
    ("Reprocess", "Converting RMS format to UFOOrbit", "reports"),
    ("Reprocess", "Generating a calibration report", "reports"),
    ("Reprocess", "Performing single station shower association", "reports"),
    ("Reprocess", "Generating a FOV KML", "reports"),
    ("Reprocess", "Preparing flux files", "flux"),
    ("Reprocess", "Plotting field sums", "products"),
    ("Reprocess", "Archiving new frame time", "products"),
    ("Reprocess", "Making a flat", "products"),
    ("Reprocess", "Plotting timestamp intervals", "products"),
    ("Reprocess", "Calling finalize observation summary", "summary"),
    ("Reprocess", "Archiving detections to", "archive"),
    ("StartCapture", "Processing frame files...", "frames"),
    ("Reprocess", "Generating timelapse(s) from saved frames", "frames"),
    ("StartCapture", "Waiting ", "waiting"),
    ("StartCapture", "Rebooting now", "reboot"),
    ("StartCapture", "Ctrl + C pressed, exiting", "stopped"),
]
# The pipeline is over and RMS is back to only capturing.
IDLE_MARKS = [
    ("StartCapture", "Capturing in daytime mode"),
    ("StartCapture", "Capturing in nighttime mode"),
    ("StartCapture", "Processing frame files done"),
]

# Modules whose INFO lines are routine and stay out of the notable lines.
ROUTINE_MODULES = {
    "RawFrameSave", "Compression", "DetectionTools", "VideoExtraction",
    "FrameInterface", "ExtractStars", "ApplyRecalibrate", "CheckFit",
    "NNalign", "DeleteOldObservations", "LogArchiver", "StackFFs",
}

RE_BUFFER = re.compile(r"Buffer fill: ([\d.]+)%\. Dropped frames: (\d+) \(last 10 min\), (\d+) this session")
RE_SAVER_MODE = re.compile(r"\((day|night) mode\)")
RE_SWITCHED = re.compile(r"Successfully switched camera mode to (day|night)")
RE_NEXT_EVENT = re.compile(r"Next event is a (sunrise|sunset) \(([\d-]+ [\d:]+)")
RE_DETECT_FF = re.compile(r"Running detection on file: FF_\w+?_(\d{8})_(\d{6})_")
RE_STARS = re.compile(r"Detected stars: (\d+)")
RE_QUEUE = re.compile(r"Finishing up the detection, (\d+) files")
RE_ML = re.compile(r"(\d+)/(\d+) detections classified as real meteors")
RE_TL_NAME = re.compile(r"Generating timelapse for (\S+) \((\d+) frames\)")
RE_TL_FF = re.compile(r"one pass over (\d+) FF files")
RE_TL_DONE = re.compile(r"\(([\d.]+ MB)\)")
RE_VERSION = re.compile(r"Program version: (\S+), (\w{8})")
RE_NUMBERS = re.compile(r"\d+(?:\.\d+)?")
RE_PATHS = re.compile(r"/\S+")


def parse_ts(stamp: str) -> float:
    """'2026/12/02 18:10:40' (UTC, as RMS logs it) -> epoch seconds."""
    return datetime(
        int(stamp[0:4]), int(stamp[5:7]), int(stamp[8:10]),
        int(stamp[11:13]), int(stamp[14:16]), int(stamp[17:19]),
        tzinfo=timezone.utc,
    ).timestamp()


class StationState:
    """A station's state, advanced one log line at a time."""

    def __init__(self, station: str) -> None:
        self.station = station
        self._stamp = ""
        self._ts = 0.0
        self.last_line_ts = 0.0

        # capture
        self.mode: str | None = None
        self.modes: list[list] = []            # [mode, since]
        self.next_event: tuple[str, float] | None = None
        self.last_block_ts = 0.0
        self.capturing = False
        self.buffer_fill: float | None = None
        self.dropped_10min: int | None = None
        self.dropped_session: int | None = None
        self.detect_ff_ts = 0.0
        self.detect_at_ts = 0.0
        self.stars: int | None = None
        self.night_result: dict | None = None  # {meteors, candidates, ts}

        # pipeline
        self.stage: str | None = None          # None = only capturing
        self.stage_since = 0.0
        self.detail = ""
        self.encoding_since = 0.0              # an ffmpeg child is expected since
        self.run: dict | None = None           # the pipeline run in progress
        self.runs: list[dict] = []             # finished runs, oldest first

        # the rest
        self.started_ts = 0.0
        self.version = ""
        self.stop_requested_ts = 0.0
        self.alerts: dict[str, dict] = {}
        self.notable: deque = deque(maxlen=NOTABLE_LINES)
        self.last_notable = ""
        self._in_traceback = False

    # --- feeding ---------------------------------------------------------------

    def feed(self, line: str) -> None:
        # 2026/12/02 18:10:40-INFO-Module-line:123 - message
        if len(line) < 24 or line[4] != "/" or line[19] != "-" or line[13] != ":":
            if line.startswith("Traceback (most recent call last)") and self._ts:
                self._in_traceback = True
                self._alert("ERROR", "Python", "Traceback in the log")
            if self._in_traceback and line.strip():
                self.notable.append([self._ts, "ERROR", "", line.rstrip(), None, 1])
            return
        self._in_traceback = False
        head, sep, msg = line[20:].partition(" - ")
        if not sep:
            return
        parts = head.split("-", 2)
        if len(parts) < 2:
            return
        level, module = parts[0], parts[1]
        stamp = line[:19]
        if stamp != self._stamp:
            try:
                self._ts = parse_ts(stamp)
            except ValueError:
                return
            self._stamp = stamp
        ts = self._ts
        self.last_line_ts = ts
        if level == "DEBUG":
            return
        msg = msg.rstrip()

        if level in ("WARNING", "ERROR", "CRITICAL"):
            key = self._alert(level, module, msg)
            last = self.notable[-1] if self.notable else None
            if last and last[4] == key:  # a repeat: one line with a count, not a flood
                last[0], last[3], last[5] = ts, msg, last[5] + 1
            else:
                self.notable.append([ts, level, module, msg, key, 1])
            # A warning can also be a stage mark; fall through.

        handler = getattr(self, "_on_" + module, None)
        routine = handler(ts, msg) if handler else False
        if level == "INFO" and not routine and module not in ROUTINE_MODULES and msg.strip():
            self.notable.append([ts, level, module, msg, None, 1])
            self.last_notable = msg

        for mod, text, stage in STAGE_MARKS:
            if module == mod and text in msg:
                self._enter(stage, ts)
                return
        for mod, text in IDLE_MARKS:
            if module == mod and text in msg:
                self._enter(None, ts)
                return

    # Per-module readers. Return True when the line is routine (not notable).

    def _on_BufferedCapture(self, ts: float, msg: str) -> bool:
        if msg.startswith("Grabbing a new block"):
            self.last_block_ts = ts
            self.capturing = True
            return True
        m = RE_BUFFER.search(msg)
        if m:
            self.buffer_fill = float(m[1])
            self.dropped_10min = int(m[2])
            self.dropped_session = int(m[3])
            return True
        return False

    def _on_RawFrameSave(self, ts: float, msg: str) -> bool:
        m = RE_SAVER_MODE.search(msg)
        if m:
            self._set_mode(m[1], ts)
        return True

    def _on_CaptureModeSwitcher(self, ts: float, msg: str) -> bool:
        m = RE_SWITCHED.search(msg)
        if m:
            self._set_mode(m[1], ts)
        m = RE_NEXT_EVENT.search(msg)
        if m:
            try:
                when = datetime.strptime(m[2], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                self.next_event = (m[1], when.timestamp())
            except ValueError:
                pass
        return False

    def _on_DetectStarsAndMeteors(self, ts: float, msg: str) -> bool:
        m = RE_DETECT_FF.search(msg)
        if m:
            try:
                self.detect_ff_ts = parse_ts(
                    f"{m[1][:4]}/{m[1][4:6]}/{m[1][6:]} {m[2][:2]}:{m[2][2:4]}:{m[2][4:]}")
                self.detect_at_ts = ts
            except ValueError:
                pass
            return True
        m = RE_STARS.search(msg)
        if m:
            self.stars = int(m[1])
            return True
        return not msg.startswith("TOTAL")

    def _on_MLFilter(self, ts: float, msg: str) -> bool:
        m = RE_ML.search(msg)
        if m:
            self.night_result = {"meteors": int(m[1]), "candidates": int(m[2]), "ts": ts}
            return False
        return " - Score:" in msg

    def _on_StartCapture(self, ts: float, msg: str) -> bool:
        if msg.startswith("Program start"):
            self.started_ts = ts
            self.capturing = False
            self.stop_requested_ts = 0.0
            self._event("start", ts)
        elif msg.startswith("SIGINT received"):
            self.stop_requested_ts = ts
            self._event("stop", ts)
        elif msg.startswith(("WATCHDOG: Monitoring", "Press Ctrl+C")):
            return True
        elif msg.startswith("Capturing in nighttime mode"):
            self._set_mode("night", ts)
        elif msg.startswith("Capturing in daytime mode"):
            self._set_mode("day", ts)
        elif msg.startswith(("Ending capture", "Ctrl + C pressed")):
            self.capturing = False
        else:
            m = RE_VERSION.search(msg)
            if m:
                self.version = f"{m[2]} ({m[1]})"
            m = RE_QUEUE.search(msg)
            if m:
                self.detail = f"{m[1]} files queued"
        return False

    def _on_GenerateTimelapse(self, ts: float, msg: str) -> bool:
        m = RE_TL_NAME.search(msg)
        if m:
            self._tl_frames = m[2]
            self.detail = f"{m[2]} frames: preparing"
            self.encoding_since = 0.0
        elif msg.startswith("Starting ffmpeg process") or msg.startswith("Creating timelapse using"):
            self.encoding_since = ts
            if self.stage == "frames":
                self.detail = f"{getattr(self, '_tl_frames', '?')} frames: encoding"
        elif msg.startswith("Video mode:") and self.stage == "frames":
            kind = "colour" if "Color" in msg else "grayscale"
            self.detail = f"{getattr(self, '_tl_frames', '?')} {kind} frames: encoding"
        elif msg.startswith(("Finalizing video", "Timelapse frames written")):
            self.encoding_since = 0.0
        elif msg.startswith(("Video created successfully", "Timelapse saved to")):
            self.encoding_since = 0.0
            m = RE_TL_DONE.search(msg)
            self.detail = "timelapse written" + (f" ({m[1]})" if m else "")
        return msg.startswith(("ffmpeg ", "Timestamp data saved", "Frame metadata"))

    def _on_ArchiveDetections(self, ts: float, msg: str) -> bool:
        m = RE_TL_FF.search(msg)
        if m:
            self.detail = f"thumbnails, stack and timelapse of {m[1]} FF files"
        elif msg.startswith("Generating detected thumbnails"):
            self.detail = "detected thumbnails and stack"
        elif msg.startswith("Archiving ") and self.stage == "frames":
            self.detail = "archiving the timelapse"
            self.encoding_since = 0.0
        return False

    def _on_Reprocess(self, ts: float, msg: str) -> bool:
        if msg.startswith("Archiving frame timelapses"):
            self.detail = "archiving the timelapse"
            self.encoding_since = 0.0
        return not msg.strip()

    def _on_Logger(self, ts: float, msg: str) -> bool:
        return msg.startswith("rtspsrc ")  # GStreamer chatter relayed by RMS

    def _on_QueuedPool(self, ts: float, msg: str) -> bool:
        return True

    def _on_ObservationSummary(self, ts: float, msg: str) -> bool:
        return True

    # --- transitions -----------------------------------------------------------

    def _set_mode(self, mode: str, ts: float) -> None:
        if mode != self.mode:
            self.mode = mode
            self.modes.append([mode, ts])

    def _event(self, kind: str, ts: float) -> None:
        self.modes.append(["@" + kind, ts])

    def _enter(self, stage: str | None, ts: float) -> None:
        if stage == self.stage:
            return
        if self.run and self.run["stages"]:
            self.run["stages"][-1]["end"] = ts
        if stage in PIPELINE_KEYS:
            if self.run is None:
                self.run = {"start": ts, "end": None, "stages": []}
            self.run["stages"].append({"key": stage, "start": ts, "end": None})
        elif self.run is not None:
            self.run["end"] = ts
            self.run["complete"] = stage is None
            self.runs.append(self.run)
            del self.runs[:-4]
            self.run = None
        self.stage = stage
        self.stage_since = ts
        self.encoding_since = 0.0
        if stage != "detect":
            self.detail = ""

    def _alert(self, level: str, module: str, msg: str) -> str:
        key = module + ":" + RE_NUMBERS.sub("#", RE_PATHS.sub("<path>", msg))[:160]
        a = self.alerts.get(key)
        if a is None:
            if len(self.alerts) > 200:  # drop the stalest
                del self.alerts[min(self.alerts, key=lambda k: self.alerts[k]["last"])]
            a = self.alerts[key] = {"level": level, "module": module, "count": 0, "first": self._ts}
        a["count"] += 1
        a["last"] = self._ts
        a["text"] = msg[:400]
        return key

    # --- reporting -------------------------------------------------------------

    def last_duration(self, stage: str) -> float | None:
        """How long this stage took in the last run that finished before the
        one shown (the run in progress, else the latest)."""
        for run in reversed(self.runs if self.run else self.runs[:-1]):
            total = sum(s["end"] - s["start"] for s in run["stages"]
                        if s["key"] == stage and s["end"])
            if total and run.get("complete"):
                return total
        return None

    def snapshot(self, now: float, procs: dict | None) -> dict:
        horizon = now - HISTORY_SECONDS
        for key in [k for k, a in self.alerts.items() if a["last"] < horizon]:
            del self.alerts[key]

        problems: list[dict] = []   # what the card shows, worst first

        def problem(level: str, text: str, since: float | None = None, count: int = 1) -> None:
            problems.append({"level": level, "text": text, "since": since, "count": count})

        running = bool(procs)
        if procs is not None and not running:
            problem("bad", "RMS is not running")
        if running and self.stop_requested_ts and now - self.stop_requested_ts < STOP_ALERT_SECONDS:
            problem("bad", "Stop requested (SIGINT, Ctrl+C) and RMS is still running",
                    self.stop_requested_ts)
        if running and self.capturing and self.last_block_ts and now - self.last_block_ts > 60:
            problem("bad", f"Capture stalled: no new block for {int(now - self.last_block_ts)} s",
                    self.last_block_ts)
        if (running and self.encoding_since and now - self.encoding_since > 30
                and not procs.get("ffmpeg")):
            problem("bad", "The log says a timelapse is encoding, but no ffmpeg is running",
                    self.encoding_since)
        if self.buffer_fill is not None and self.buffer_fill >= 50:
            problem("bad" if self.buffer_fill >= 90 else "warn",
                    f"Capture buffer {self.buffer_fill:.0f}% full")
        if self.dropped_10min:
            problem("warn", f"{self.dropped_10min} dropped frames in the last 10 min")
        for a in sorted(self.alerts.values(), key=lambda a: -a["last"]):
            if now - a["last"] < ALERT_ACTIVE_SECONDS:
                problem("bad" if a["level"] != "WARNING" else "warn",
                        f"{a['module']}: {a['text']}", a["last"], a["count"])
        problems.sort(key=lambda p: p["level"] != "bad")

        stage = self.stage
        out = {
            "station": self.station,
            "running": running if procs is not None else None,
            "mode": self.mode,
            "capturing": self.capturing,
            "next_event": ({"kind": self.next_event[0], "ts": self.next_event[1]}
                           if self.next_event and self.next_event[1] > now else None),
            "last_block_age": round(now - self.last_block_ts, 1) if self.last_block_ts else None,
            "log_age": round(now - self.last_line_ts, 1) if self.last_line_ts else None,
            "buffer_fill": self.buffer_fill,
            "dropped_10min": self.dropped_10min,
            "dropped_session": self.dropped_session,
            "stage": stage,
            "stage_label": STAGE_LABEL.get(stage, "Capturing") if stage else "Capturing",
            "stage_since": self.stage_since or None,
            "stage_last_duration": self.last_duration(stage) if stage else None,
            "detail": self.detail,
            "latest_line": self.last_notable[:240],
            "problems": problems[:6],
            "level": "bad" if any(p["level"] == "bad" for p in problems)
                     else "warn" if problems else "ok",
            "night_result": self.night_result,
            "started": self.started_ts or None,
            "version": self.version,
            "procs": procs or {},
        }
        if self.mode == "night" and self.detect_at_ts and now - self.detect_at_ts < 300:
            out["detection"] = {"lag": round(self.detect_at_ts - self.detect_ff_ts, 1),
                                "stars": self.stars}
        # Pipeline strip: the run in progress, else the last finished one.
        run = self.run or (self.runs[-1] if self.runs else None)
        if run:
            done = {}
            for s in run["stages"]:
                done[s["key"]] = done.get(s["key"], 0.0) + ((s["end"] or now) - s["start"])
            out["run"] = {
                "start": run["start"], "end": run["end"], "active": self.run is not None,
                "complete": run.get("complete", False),
                "stages": [{"key": k, "label": lbl, "seconds": round(done[k]) if k in done else None,
                            "last": self.last_duration(k)} for k, lbl in STAGES],
            }
        # Timeline: capture mode and pipeline stages over the last hours.
        out["timeline"] = {
            "from": horizon, "to": now,
            "modes": [m for i, m in enumerate(self.modes)
                      if m[1] >= horizon or i == len(self.modes) - 1
                      or self.modes[i + 1][1] >= horizon],
            "stages": [[s["key"], s["start"], s["end"] or now]
                       for r in self.runs + ([self.run] if self.run else [])
                       for s in r["stages"] if (s["end"] or now) >= horizon],
            "alerts": [[a["last"], a["level"]] for a in self.alerts.values()
                       if a["level"] != "WARNING"],
        }
        return out

    def detail_snapshot(self, now: float) -> dict:
        return {
            "station": self.station,
            "lines": [{"ts": t, "level": lv, "module": mod, "text": text[:600], "count": n}
                      for t, lv, mod, text, _key, n in self.notable],
            "alerts": sorted(
                ({"level": a["level"], "module": a["module"], "text": a["text"],
                  "count": a["count"], "first": a["first"], "last": a["last"]}
                 for a in self.alerts.values()), key=lambda a: -a["last"]),
            "runs": [{"start": r["start"], "end": r["end"], "complete": r.get("complete", False),
                      "stages": [{"key": s["key"], "label": STAGE_LABEL.get(s["key"], s["key"]),
                                  "start": s["start"], "end": s["end"]} for s in r["stages"]]}
                     for r in self.runs + ([self.run] if self.run else [])],
        }


# --- log tailing ----------------------------------------------------------------

class LogTailer:
    """Follows a station's newest log file, across RMS's daily rollover."""

    def __init__(self, log_dir: Path, state: StationState) -> None:
        self.log_dir = log_dir
        self.state = state
        self.path: Path | None = None
        self.offset = 0
        self._partial = b""

    def _logs(self) -> list[Path]:
        try:
            # log_<station>_<YYYYMMDD>_<HHMMSS>_<nnn>.log sorts by time.
            return sorted(p for p in self.log_dir.iterdir()
                          if p.name.startswith("log_") and p.name.endswith(".log"))
        except OSError:
            return []

    def _read(self, path: Path, gentle: bool = False) -> None:
        try:
            with path.open("rb") as fh:
                fh.seek(self.offset)
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    self.offset += len(chunk)
                    data = self._partial + chunk
                    lines = data.split(b"\n")
                    self._partial = lines.pop()
                    began = time.monotonic()
                    for raw in lines:
                        self.state.feed(raw.decode("utf-8", "replace"))
                    if gentle:
                        # Startup reads tens of MB: work a third of the time, so
                        # the capture processes never wait on this one.
                        time.sleep(2 * (time.monotonic() - began))
        except OSError:
            pass

    def _switch(self, path: Path) -> None:
        self.path, self.offset, self._partial = path, 0, b""

    def catch_up(self) -> None:
        """Read the newest logs in full, so the state and the history are right."""
        for path in self._logs()[-STARTUP_LOG_FILES:]:
            self._switch(path)
            self._read(path, gentle=True)

    def poll(self) -> None:
        logs = self._logs()
        if not logs:
            return
        if self.path is not None:
            try:
                if self.path.stat().st_size < self.offset:  # truncated
                    self._switch(self.path)
            except OSError:
                pass
            self._read(self.path)
        if logs[-1] != self.path:
            later = [p for p in logs if self.path is None or p.name > self.path.name]
            for path in later or logs[-1:]:
                self._switch(path)
                self._read(path)


# --- processes and host -----------------------------------------------------------

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def scan_processes(stations: list[str]) -> dict[str, dict] | None:
    """RMS process trees by station, from /proc. None where /proc is missing."""
    proc = Path("/proc")
    if not (proc / "uptime").is_file():
        return None
    try:
        uptime = float((proc / "uptime").read_text().split()[0])
    except (OSError, ValueError):
        return None
    info: dict[int, tuple[int, float, float, str]] = {}  # pid -> ppid, cpu s, start s, name
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            stat = (proc / entry / "stat").read_text()
        except OSError:
            continue
        rp = stat.rfind(")")
        f = stat[rp + 2:].split()
        try:
            info[int(entry)] = (int(f[1]), (int(f[11]) + int(f[12])) / CLK_TCK,
                                int(f[19]) / CLK_TCK, stat[stat.find("(") + 1:rp])
        except (IndexError, ValueError):
            continue

    roots: dict[str, list[int]] = {s: [] for s in stations}
    for pid, (_, _, _, name) in info.items():
        if not name.startswith("python"):
            continue
        try:
            argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        args = [a.decode("utf-8", "replace") for a in argv]
        if "RMS.StartCapture" not in args and not any(a.endswith("StartCapture.py") for a in args):
            continue
        for station in stations:
            # The station is the folder of the config RMS was started with.
            if any(station in Path(a).parts or a == station for a in args):
                roots[station].append(pid)
                break

    children: dict[int, list[int]] = {}
    for pid, (ppid, *_rest) in info.items():
        children.setdefault(ppid, []).append(pid)

    out: dict[str, dict] = {}
    for station, pids in roots.items():
        if not pids:
            out[station] = {}
            continue
        tree, todo = set(), list(pids)
        while todo:
            pid = todo.pop()
            if pid in tree:
                continue
            tree.add(pid)
            todo.extend(children.get(pid, ()))
        root = min(pids, key=lambda p: info[p][2])
        out[station] = {
            "pid": root,
            "uptime": round(uptime - info[root][2]),
            "count": len(tree),
            "cpu_seconds": sum(info[p][1] for p in tree),
            "ffmpeg": sorted(p for p in tree if info[p][3] == "ffmpeg"),
            "pids": sorted(tree),
        }
    return out


def host_snapshot(data_root: Path) -> dict:
    out: dict = {}
    try:
        out["load"] = [round(v, 2) for v in os.getloadavg()]
        out["cpus"] = os.cpu_count()
    except OSError:
        pass
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            mem[k] = int(v.split()[0]) * 1024
        out["mem_total"] = mem["MemTotal"]
        out["mem_available"] = mem["MemAvailable"]
        out["swap_total"] = mem.get("SwapTotal", 0)
        out["swap_used"] = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
    except (OSError, KeyError, ValueError):
        pass
    try:
        st = os.statvfs(data_root)
        out["disk_total"] = st.f_blocks * st.f_frsize
        out["disk_free"] = st.f_bavail * st.f_frsize
    except OSError:
        pass
    return out


# --- the monitor ------------------------------------------------------------------

class StatusMonitor:
    """Background thread keeping a fresh snapshot of every station."""

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root
        self.stations: list[str] = []  # follows the folders of the data root
        self.states: dict[str, StationState] = {}
        self.tailers: dict[str, LogTailer] = {}
        self._lock = threading.Lock()
        self._snapshot: dict = {"loading": True, "stations": [], "host": {}}
        self._cpu: dict[str, tuple[float, float]] = {}
        self._thread = threading.Thread(target=self._run, name="status-monitor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:  # Linux: a thread has its own nice value. Capture comes first.
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (AttributeError, OSError):
            pass
        while True:
            started = time.monotonic()
            try:
                self._poll()
            except Exception as exc:
                print(f"status: poll failed: {exc!r}")
            time.sleep(max(1.0, POLL_SECONDS - (time.monotonic() - started)))

    def _sync_stations(self) -> None:
        """Take in the stations added to the data root; drop the deleted ones."""
        found = discover_stations(self.data_root)
        for station in found:
            if station in self.states:
                continue
            state = StationState(station)
            tailer = LogTailer(self.data_root / station / "logs", state)
            try:
                tailer.catch_up()
            except Exception as exc:  # one unreadable log must not blind the rest
                print(f"status: {station}: {exc!r}")
            with self._lock:
                self.states[station], self.tailers[station] = state, tailer
        with self._lock:
            for station in set(self.states) - set(found):
                del self.states[station], self.tailers[station]
                self._cpu.pop(station, None)
            self.stations = found

    def _poll(self) -> None:
        self._sync_stations()
        procs = scan_processes(self.stations)
        mono = time.monotonic()
        with self._lock:
            for station in self.stations:
                self.tailers[station].poll()
            now = time.time()
            payload = []
            for station in self.stations:
                p = None if procs is None else procs.get(station, {})
                if p:
                    prev = self._cpu.get(station)
                    cpu = p.pop("cpu_seconds")
                    self._cpu[station] = (mono, cpu)
                    if prev and mono > prev[0] and cpu >= prev[1]:
                        p["cpu_percent"] = round(100 * (cpu - prev[1]) / (mono - prev[0]))
                payload.append(self.states[station].snapshot(now, p))
            self._snapshot = {"loading": False, "now": now, "stations": payload,
                              "host": host_snapshot(self.data_root)}

    def snapshot(self) -> dict:
        return self._snapshot

    def detail(self, station: str) -> dict | None:
        state = self.states.get(station)
        if state is None:
            return None
        with self._lock:
            return state.detail_snapshot(time.time())
