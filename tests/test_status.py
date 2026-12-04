"""The status reader, fed log lines in RMS's format."""

from frames_dashboard.status import LogTailer, StationState, parse_ts


def line(clock, module, msg, level="INFO", day="2026/12/02"):
    return f"{day} {clock}-{level}-{module}-line:1 - {msg}"


NIGHT_END = [
    line("13:30:00", "RawFrameSave", "Saved 6 raw frames in 30 s (night mode): 0.44 s per frame"),
    line("13:30:48", "BufferedCapture", "Buffer fill: 4.1%. Dropped frames: 2 (last 10 min), 584 this session"),
    line("13:30:48", "BufferedCapture", "Grabbing a new block of 256 frames..."),
    line("13:31:11", "CaptureModeSwitcher", "Next event is a sunset (2026-12-03 01:03:46.797651), switching to daytime mode"),
    line("13:31:13", "StartCapture", "Finishing up the detection, 3 files to process..."),
    line("13:31:15", "Reprocess", "Filtering out detections using machine learning..."),
    line("13:31:18", "MLFilter", "FTPdetectinfo filtered, 3/10 detections classified as real meteors"),
    line("13:31:19", "Reprocess", "Recalibrating astrometry on FF files with detections..."),
    line("13:31:30", "Reprocess", "Preparing flux files..."),
    line("13:31:33", "CaptureModeSwitcher", "Successfully switched camera mode to day"),
    line("14:16:38", "Reprocess", "Archiving detections to /data/ArchivedFiles/X"),
    line("14:16:38", "GenerateTimelapse", "Creating timelapse using..."),
]


def feed(lines, state=None):
    state = state or StationState("XX0001")
    for text in lines:
        state.feed(text)
    return state


def test_stage_mode_and_numbers():
    s = feed(NIGHT_END)
    assert s.stage == "archive"
    assert s.mode == "day"
    assert (s.buffer_fill, s.dropped_10min, s.dropped_session) == (4.1, 2, 584)
    assert s.night_result["meteors"] == 3 and s.night_result["candidates"] == 10
    assert s.next_event[0] == "sunset"
    assert s.encoding_since == parse_ts("2026/12/02 14:16:38")
    assert [x["key"] for x in s.run["stages"]] == ["detect", "ml", "recal", "flux", "archive"]


def test_run_ends_when_capture_only_resumes():
    s = feed(NIGHT_END + [
        line("14:58:45", "StartCapture", "Processing frame files..."),
        line("16:53:44", "StartCapture", "Processing frame files done."),
        line("16:53:44", "StartCapture", "Capturing in daytime mode..."),
    ])
    assert s.stage is None and s.run is None
    run = s.runs[-1]
    assert run["complete"] and run["end"] - run["start"] == 3 * 3600 + 22 * 60 + 31
    snap = s.snapshot(parse_ts("2026/12/02 17:00:00"), {"pid": 1, "ffmpeg": []})
    assert snap["stage_label"] == "Capturing"
    frames = [x for x in snap["run"]["stages"] if x["key"] == "frames"][0]
    assert frames["seconds"] == 6899


def test_problems():
    s = feed(NIGHT_END + [
        line("14:20:00", "GenerateTimelapse", "Error processing image /a/b_1.png: [Errno 32] Broken pipe", "ERROR"),
        line("14:20:01", "GenerateTimelapse", "Error processing image /a/b_2.png: [Errno 32] Broken pipe", "ERROR"),
        line("14:20:02", "StartCapture", "SIGINT received. Setting STOP_CAPTURE to True"),
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in <module>',
    ])
    now = parse_ts("2026/12/02 14:21:00")
    texts = [p["text"] for p in s.snapshot(now, {"pid": 1, "ffmpeg": []})["problems"]]
    assert any("Stop requested" in t for t in texts)
    assert any("no ffmpeg" in t for t in texts)
    assert any("Traceback" in t for t in texts)
    broken = [p for p in s.snapshot(now, {"pid": 1, "ffmpeg": []})["problems"] if "Broken pipe" in p["text"]]
    assert len(broken) == 1 and broken[0]["count"] == 2      # repeats are one problem
    assert sum("Broken pipe" in l[3] for l in s.notable) == 1  # and one log line
    # With the encoder alive that check is quiet; with no RMS, that is the problem.
    alive = [p["text"] for p in s.snapshot(now, {"pid": 1, "ffmpeg": [7]})["problems"]]
    assert not any("no ffmpeg" in t for t in alive)
    assert s.snapshot(now, {})["problems"][0]["text"] == "RMS is not running"


def test_stalled_capture():
    s = feed(NIGHT_END[:3])
    quiet = s.snapshot(parse_ts("2026/12/02 13:31:00"), {"pid": 1})
    stalled = s.snapshot(parse_ts("2026/12/02 13:40:00"), {"pid": 1})
    assert not any("stalled" in p["text"] for p in quiet["problems"])
    assert any("stalled" in p["text"] for p in stalled["problems"])


def test_tailer_follows_growth_and_rollover(tmp_path):
    first = tmp_path / "log_XX0001_20261201_222418_001.log"
    first.write_text("\n".join(NIGHT_END[:5]) + "\n" + NIGHT_END[5][:30])  # last line half written
    state = StationState("XX0001")
    tailer = LogTailer(tmp_path, state)
    tailer.catch_up()
    assert state.stage == "detect"
    with first.open("a") as fh:
        fh.write(NIGHT_END[5][30:] + "\n")
    tailer.poll()
    assert state.stage == "ml"
    second = tmp_path / "log_XX0001_20261202_222418_002.log"
    second.write_text(line("22:24:20", "Reprocess", "Preparing flux files...") + "\n")
    tailer.poll()
    assert state.stage == "flux" and tailer.path == second


def test_stations_follow_the_data_directory(tmp_path):
    import shutil
    from frames_dashboard.scanner import discover_stations
    from frames_dashboard.status import StatusMonitor

    (tmp_path / "XX0001" / "logs").mkdir(parents=True)
    (tmp_path / "XX0001" / "logs" / "log_XX0001_20261202_000000_001.log").write_text(
        line("13:31:15", "Reprocess", "Preparing flux files...") + "\n")
    (tmp_path / "notes").mkdir()            # not a station: nothing of RMS in it
    (tmp_path / "stray.txt").write_text("")
    assert discover_stations(tmp_path) == ["XX0001"]
    assert discover_stations(tmp_path / "missing") == []

    monitor = StatusMonitor(tmp_path)       # not started: polled by hand
    monitor._poll()
    assert [s["station"] for s in monitor.snapshot()["stations"]] == ["XX0001"]
    assert monitor.snapshot()["stations"][0]["stage"] == "flux"

    (tmp_path / "XX0002" / "FramesFiles").mkdir(parents=True)
    monitor._poll()
    assert [s["station"] for s in monitor.snapshot()["stations"]] == ["XX0001", "XX0002"]

    shutil.rmtree(tmp_path / "XX0001")
    monitor._poll()
    assert [s["station"] for s in monitor.snapshot()["stations"]] == ["XX0002"]
    assert monitor.detail("XX0001") is None
