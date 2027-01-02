# gmaps-timeline-video

Generate vertical (1080×1920, 30 FPS) satellite travel animation videos from Google Maps Timeline JSON exports.

## Exporting Your Google Maps Timeline JSON

1. **Android** (OS-level Location settings): Open **Settings → Location → Location services → Timeline → Export Timeline data** (exporting from inside the Google Maps app may not be available). Save the generated `Timeline.json` (in Google Maps `semanticSegments` format) to your computer.
2. **iOS** (in-app Maps settings): Open **Google Maps**, tap your **profile picture / account icon → Settings → Location & Privacy** (or **Personal content** on some app versions) **→ Export Timeline data → Save to Files**, then transfer the exported JSON file (often `location-history.json` or `Timeline.json`) to your computer. Exact labels and availability can vary by app/OS version.
3. *(Optional)* If you have a multi-year export, you can pass `--start` and `--end` directly to `gmaps-timeline-video` to render a specific year or date range.

## Installation

### Recommended (virtual environment)

```bash
cd /path/to/gmaps-timeline-video
python3 -m venv .venv
.venv/bin/pip install --upgrade pip setuptools wheel
.venv/bin/pip install -e .
```

Then run `gmaps-timeline-video` directly (or activate `.venv/bin/activate` first):

```bash
.venv/bin/gmaps-timeline-video /path/to/Timeline.json -o /path/to/output.mp4
```

### Alternative (current Python environment)

```bash
python3 -m pip install -e .
```

Or install only the runtime dependencies from `requirements.txt`:

```bash
python3 -m pip install -r requirements.txt
```

### Offline / No-Build-Isolation Environments

`pip install .` (and `-e .`) uses `setuptools.build_meta` from `pyproject.toml`. If you run with `--no-build-isolation` or in an offline environment and see `BackendUnavailable: Cannot import 'setuptools.build_meta'`, you have two options:

1. Install build tools (`setuptools` and `wheel`) into your environment/wheelhouse, then retry `pip install --no-build-isolation -e .`.
2. Run directly from the source tree without installing:

```bash
PYTHONPATH=/path/to/gmaps-timeline-video/src python3 -m gmaps_timeline_video.cli /path/to/Timeline.json -o /path/to/output.mp4
```

## Container Build & Run

A `Containerfile` is included for building a self-contained image with `podman` or `docker`:

```bash
cd /path/to/gmaps-timeline-video
podman build -t gmaps-timeline-video -f Containerfile .
```

Run it with your Timeline JSON and optional cached satellite tiles mounted into the container (mounting a font directory is only needed to override the bundled fonts):

```bash
podman run --rm \
  -v /path/to/data:/data:Z \
  -v /path/to/tiles:/tiles:ro,Z \
  gmaps-timeline-video /data/Timeline.json \
    -o /data/Timeline.mp4 \
    --tiles-dir /tiles \
    -v
```

*(You can substitute `docker` for `podman`.)*

## Usage

```bash
gmaps-timeline-video /path/to/Timeline.json -o /path/to/output.mp4
```

### Common Options

- `--year`: Shortcut to render a calendar year or inclusive range (`YYYY` or `YYYY-YYYY`; mutually exclusive with `--start` and `--end`).
- `--start` / `--end`: Filter by time range (`ISO datetime`, `YYYY-MM-DD`, `YYYY-MM`, or `YYYY`).
- `--duration`: Override total output length in seconds.
- `--seconds-per-year`: Pace scaling when `--duration` is omitted (default: `180.0`s/year; expect roughly `100 MB` of MP4 output per year of data at default settings).
- `--header`, `--title`, `--subtitle`, `--intro-sec`: Customize HUD header, intro card text, and intro duration.
- `--smart-pacing` / `--no-smart-pacing`: Fast-forward local dwell stretches while giving balanced leg-level screen time to road, rail, and flight trips (default: enabled).
- `--dwell-radius-km`, `--dwell-speedup`, `--trip-weight`: Tune local dwell compression (`15.0` km, `0.25` speedup) and trip/flight pacing multiplier (`1.0`).
- `--flight-weight-base`, `--flight-weight-slope`, `--jump-threshold`: Tune long-haul flight and jump pacing. `FLYING` segments, steps exceeding `--jump-threshold`, and waypoint jumps `>= 180 km` (unless explicitly rail or human-powered) are always persisted (never dropped by stride decimation), preserve their activity color coding, and render `FLYING` segments with curved arcs.
- `--privacy-radius-m`: Redaction radius around `HOME` and `INFERRED_WORK` coordinates (default: `350.0`m; suppresses labels on redacted visits while keeping route continuity).
- `--tiles-dir` / `--font-dir`: Override satellite tile cache and Barlow Condensed font directories. Barlow Condensed `.ttf` fonts are bundled in the package (`src/gmaps_timeline_video/fonts/barlow-condensed/`), and font lookup falls back through: `font_dir` → bundled package fonts → system font directories / `fc-match` → sized Pillow fallback with a warning.
- `--units`: Distance units for HUD labels (`km` or `mi`; default: `km`), scaling cumulative and total distance readouts.
- `--no-watermark`: Disable the subtle `github.com/dustinblack/gmaps-timeline-video` watermark in the HUD (enabled by default).
- `--force`: Overwrite the output file if it already exists (by default, existing output files are not overwritten and exit with an error; missing parent directories are created automatically).
- `-v` / `--verbose`, `-q` / `--quiet`: Control progress output (mutually exclusive; numeric bounds are validated for finiteness/range and `--crf` is validated to `0–51`).

## Android App (In Development)

A Kotlin + Jetpack Compose app scaffold lives under `android/` on the `dev` branch (alongside the maintained Python CLI on `main`). It uses Storage Access Framework pickers, `WorkManager` + foreground export with `MediaCodec`/`MediaMuxer`, and a `km`/`mi` `FilterChip` selector (default: `km`). Building locally with Gradle requires JDK 17 or 21.

## Development & Tests

Run the Python CLI test suite from the virtual environment:

```bash
.venv/bin/pytest -v
```

Planned enhancements (such as optional major place names along the route) are tracked in GitHub Issue #1.

## Font License

Bundled Barlow Condensed fonts are licensed under the SIL Open Font License, Version 1.1 (`src/gmaps_timeline_video/fonts/barlow-condensed/OFL.txt`).
