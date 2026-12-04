# frames_dashboard

Single-window view of every RMS station: its latest captured frame, with
click-to-full-resolution, and what its RMS instance is doing (capturing day or
night, which stage of the post-processing it is in, how long that has taken,
warnings and errors). RMS itself is not modified: the status is read from each
station's log file and from the process table.

## Install (one command)

```bash
curl -fsSL https://raw.githubusercontent.com/Cybis320/cc-rms-frames-dashboard/master/install.sh | bash
```

Clones (or updates) the repo into `~/source/CC_Utils/frames_dashboard`,
installs the package into the RMS virtualenv at `~/vRMS` (or a local `.venv`
if there isn't one), and puts a **Frames Dashboard** icon on the Desktop and
in the app menu. Idempotent — re-run the same command any time.

Updates install themselves: the installer schedules the shared hourly
[cc-utils](cc-utils/README.md) updater (one crontab line, tagged
`# cc-utils-update`). The older one-liner that curled `scripts/deploy.sh` still
works.
A dashboard server that was already running when an update landed is
restarted on the next click of the icon.

Overridable via environment: `CC_DEST` (checkout location), `CC_VENV`
(virtualenv to install into), `CC_REPO_URL`, `CC_NO_AUTOUPDATE=1`.

To uninstall:

```bash
pkill -f 'frames_dashboard --port' || true
rm -f ~/.local/share/applications/frames-dashboard.desktop \
      "$(xdg-user-dir DESKTOP)/frames-dashboard.desktop"
rm -rf ~/source/CC_Utils/frames_dashboard
```

## Desktop icon

```bash
./scripts/install-desktop.sh
```

Installs a **Frames Dashboard** launcher on the Desktop and in the app menu.
Clicking it starts the server if it isn't already running, then opens the
dashboard in your browser; clicking it again just reopens the tab against the
server already running, so repeat clicks never stack up duplicate servers. The
server keeps running after the browser closes — stop it with
`pkill -f 'frames_dashboard --port'`. Its output goes to
`~/.local/state/frames-dashboard.log`.

The installer marks the entry as trusted via `gio`, which GNOME requires or the
icon appears as "Untrusted application launcher" and won't run when clicked.

## Run from a terminal

```bash
cd ~/source/CC_Utils/frames_dashboard
python3 -m frames_dashboard
```

Then open <http://localhost:8420>.

Useful flags:

| Flag | Default | Purpose |
| --- | --- | --- |
| `--host` | `127.0.0.1` | Use `0.0.0.0` to reach the dashboard from another machine on the LAN |
| `--port` | `8420` | |
| `--data-root` | `~/RMS_data` | |

Pillow is the only dependency, and it is optional — without it the server just
serves the original images and lets the browser scale them.

## Using it

The stations are the folders of the data directory (`~/RMS_data`) that RMS has
written into: one with a `FramesFiles`, `CapturedFiles` or `logs` folder. The
directory is followed while the dashboard runs, so a station that is added
appears within seconds and one whose folder is deleted goes away, with no
restart. There is no station list to maintain.

The grid shows all the stations at once. Each tile carries the station ID, the
age of its newest frame, and a status dot: green under 5 minutes, amber under
30, red beyond that (or if no frames were found at all).

Click any tile to open it full-screen. In the viewer:

- **Actual size (1:1)** — switch between fit-to-window and true 1920×1080
  pixels; drag to pan when zoomed. `f` or `space` toggles it.
- **← / →** — step to the previous/next station without going back to the grid.
- **Esc** — close.

The grid re-polls every 10 seconds and each tile refreshes itself as soon as
that station writes a new frame.

### Station status

Under each image is the station's status, refreshed every 5 seconds. Times are
UTC.

- **Headline** — capture mode (day/night), the current stage, what it is
  working on, how long it has been in that stage and how long the stage took
  the run before.
- **Pipeline** — the nine post-processing stages RMS runs after a night
  (finish detection, ML filter, recalibration, reports, flux, field sums and
  flat, summary, archive with the FF timelapse, frames timelapse), with the
  time each took. While RMS is only capturing, the last run is shown dimmed.
- **Numbers** — capture buffer fill, dropped frames, detection lag and star
  count at night, CPU of the station's whole process tree, uptime, next
  day/night switch.
- **Problems** — warnings and errors RMS logged in the last hour (repeats
  counted), plus checks of the dashboard's own: RMS not running, capture
  stalled, a stop requested (Ctrl+C) with RMS still running, a timelapse the
  log says is encoding with no ffmpeg alive, buffer filling, dropped frames.
  A problem turns the card's border and dot amber or red.
- **Timeline** — the last 36 hours: capture mode on top, processing stages
  below, a red tick for each error, a white tick for a start or a stop request.

Click the status to open the station's details: every warning and error of the
last 36 hours, the duration of each stage over the last runs, and the log with
the routine lines (per-block, per-frame, per-FF) left out. **← / →** steps
through the stations, **Esc** closes.

**Status only** in the header hides the images, so all the stations fit on one
screen. The header also shows the host's load, free memory, swap and free space
on the data disk.

## How it works

`scanner.py` finds each station's newest capture. `FramesFiles` nests
`year/day/hour` and every level sorts chronologically by name, so it walks the
newest branch downward and stops at the first level that yields a frame —
a handful of directory listings rather than a full tree walk. Capture times come
from the filename (`STATION_YYYYMMDD_HHMMSS_mmm_d.png`, UTC) rather than mtime,
which survives file copies. Both `.png` (current RMS) and `.jpg` (older builds)
captures are recognised.

`status.py` follows each station's newest log in `<data-root>/<station>/logs`
(the two newest are read in full at startup, for the history, at a third of a
core) and recognises RMS's stages by the wording of its log lines. The wordings
are in one table at the top of the file: if RMS rewords a line, that is where to
update it. Until then the stage shown lags, and the latest log line shown with
it gives the mismatch away. The process tree comes from `/proc` (Linux only;
elsewhere the process checks are skipped). Nothing is ever written or sent to
RMS: `/api/status` and `/api/status/<station>` are read-only.

`server.py` serves 640px thumbnails to the grid, cached in memory and keyed by
path + mtime so a new capture invalidates its own entry. Thumbnails are always
JPEG; the full-resolution image is read from disk in its original format (PNG
or JPEG) only when you actually open a tile, and images are addressed by
station ID rather than by client-supplied path.
