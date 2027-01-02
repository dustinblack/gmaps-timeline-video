#!/usr/bin/env python3
"""Reusable vertical travel animation generator for Google Maps Timeline JSON exports."""

import argparse
import importlib.resources
import json
import logging
import math
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import imageio_ffmpeg as iio_ff
import numpy as np
from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
HEIGHT = 1920
FPS = 30
DEFAULT_DURATION_SEC_PER_YEAR = 180.0
INTRO_SEC = 3.0
OUTRO_START_FRAC = 0.90

TILE_SIZE = 256
KM_PER_MILE = 1.609344
FLIGHT_FALLBACK_DISTANCE_M = 180_000.0
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "gmaps-timeline-video"
DEFAULT_TILES_DIR = DEFAULT_CACHE_DIR / "tiles_esri_satellite"
DEFAULT_FONT_DIR = DEFAULT_CACHE_DIR / "fonts" / "barlow-condensed"
BUNDLED_FONT_SUBDIR = Path("fonts") / "barlow-condensed"

logger = logging.getLogger(__name__)

ACTIVITY_COLORS: Dict[str, Tuple[int, int, int]] = {
    "FLYING": (255, 110, 199),
    "IN_PASSENGER_VEHICLE": (64, 196, 255),
    "IN_TRAIN": (120, 255, 170),
    "IN_BUS": (255, 190, 92),
    "WALKING": (255, 235, 130),
    "IN_SUBWAY": (168, 130, 255),
    "CYCLING": (80, 255, 235),
    "IN_TRAM": (190, 145, 255),
    "IN_FERRY": (90, 165, 255),
    "MOTORCYCLING": (255, 145, 70),
}
DEFAULT_COLOR = (130, 210, 255)


@dataclass
class Waypoint:
    t: datetime
    lat: float
    lon: float
    dist_m: float
    act_type: str
    label: Optional[str]
    is_privacy_redacted: bool


def parse_latlng(s: str) -> Optional[Tuple[float, float]]:
    if not s or "," not in s:
        return None
    parts = s.replace("°", "").split(",")
    try:
        return float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        return None


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def parse_time_bound(s: Optional[str], is_end: bool = False) -> Optional[datetime]:
    if not s:
        return None
    raw = s.strip()
    if len(raw) == 4 and raw.isdigit():
        year = int(raw)
        return datetime(year + 1, 1, 1) if is_end else datetime(year, 1, 1)
    if len(raw) == 7 and raw[4] == "-":
        year, month = map(int, raw.split("-"))
        if is_end:
            if month == 12:
                return datetime(year + 1, 1, 1)
            return datetime(year, month + 1, 1)
        return datetime(year, month, 1)
    dt = parse_iso(raw)
    if dt is not None:
        return dt
    raise ValueError(f"Invalid time bound: {s!r}. Use ISO timestamp, YYYY-MM-DD, YYYY-MM, or YYYY.")


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def latlon_to_webmerc(lat: float, lon: float) -> Tuple[float, float]:
    lat_c = max(min(lat, 85.05112878), -85.05112878)
    x = (lon + 180.0) / 360.0
    sin_lat = math.sin(math.radians(lat_c))
    y = 0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)
    return x, y


def is_private_coord(
    lat: float,
    lon: float,
    private_pts: List[Tuple[float, float]],
    radius_m: float = 350.0,
) -> bool:
    for plat, plon in private_pts:
        if haversine_m(lat, lon, plat, plon) <= radius_m:
            return True
    return False


def load_waypoints(
    json_path: Path,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    privacy_radius_m: float = 350.0,
) -> Tuple[List[Waypoint], float, List[Tuple[float, float]]]:
    raw_text = json_path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        idx = 0
        length = len(raw_text)
        merged_segs = []
        data = None
        while idx < length:
            while idx < length and raw_text[idx].isspace():
                idx += 1
            if idx >= length:
                break
            try:
                obj, end_idx = decoder.raw_decode(raw_text, idx)
            except json.JSONDecodeError:
                if data is None:
                    raise
                break
            if isinstance(obj, dict):
                if data is None:
                    data = obj
                segs_part = obj.get("semanticSegments")
                if isinstance(segs_part, list):
                    merged_segs.extend(segs_part)
            idx = end_idx
        if data is None:
            raise
        if merged_segs:
            data = {**data, "semanticSegments": merged_segs}
    segs = data.get("semanticSegments", [])

    private_pts: List[Tuple[float, float]] = []
    for s in segs:
        v = s.get("visit")
        if v:
            tc = v.get("topCandidate", {})
            st = tc.get("semanticType", "")
            if st in ("HOME", "INFERRED_WORK"):
                pt = parse_latlng(tc.get("placeLocation", {}).get("latLng", ""))
                if pt:
                    private_pts.append(pt)

    events = []
    total_activity_m = 0.0

    for s in segs:
        t0 = parse_iso(s.get("startTime"))
        t1 = parse_iso(s.get("endTime")) or t0
        if t0 is None:
            continue
        if start_time is not None and t1 < start_time:
            continue
        if end_time is not None and t0 > end_time:
            continue

        if "activity" in s:
            act = s["activity"]
            dist_m = float(act.get("distanceMeters") or 0.0)
            total_activity_m += dist_m
            act_type = act.get("topCandidate", {}).get("type", "UNKNOWN")
            p_start = parse_latlng(act.get("start", {}).get("latLng", ""))
            p_end = parse_latlng(act.get("end", {}).get("latLng", ""))
            if p_start and p_end:
                events.append((t0, "act_start", p_start[0], p_start[1], 0.0, act_type, None))
                events.append((t1, "act_end", p_end[0], p_end[1], dist_m, act_type, None))
        elif "visit" in s:
            v = s["visit"]
            tc = v.get("topCandidate", {})
            st = tc.get("semanticType", "UNKNOWN")
            pt = parse_latlng(tc.get("placeLocation", {}).get("latLng", ""))
            if pt:
                redacted = st in ("HOME", "INFERRED_WORK") or is_private_coord(
                    pt[0], pt[1], private_pts, privacy_radius_m
                )
                label = None if redacted else (st if st != "UNKNOWN" else None)
                events.append((t0, "visit", pt[0], pt[1], 0.0, "VISIT", label))
        elif "timelinePath" in s:
            pts = s["timelinePath"]
            for item in pts:
                pt = parse_latlng(item.get("point", ""))
                tt = parse_iso(item.get("time")) or t0
                if start_time is not None and tt < start_time:
                    continue
                if end_time is not None and tt > end_time:
                    continue
                if pt:
                    events.append((tt, "path", pt[0], pt[1], 0.0, "PATH", None))

    events.sort(key=lambda e: e[0])

    waypoints: List[Waypoint] = []
    cum_m = 0.0
    prev_pt: Optional[Tuple[float, float]] = None

    for t, kind, lat, lon, dist_m, act_type, label in events:
        if kind == "act_end" and dist_m > 0:
            cum_m += dist_m
        redacted = is_private_coord(lat, lon, private_pts, privacy_radius_m)
        if prev_pt is not None and haversine_m(prev_pt[0], prev_pt[1], lat, lon) < 1.0 and kind == "path":
            continue
        waypoints.append(
            Waypoint(
                t=t,
                lat=lat,
                lon=lon,
                dist_m=cum_m,
                act_type=act_type,
                label=label,
                is_privacy_redacted=redacted,
            )
        )
        prev_pt = (lat, lon)

    if waypoints and waypoints[-1].dist_m > 0 and total_activity_m > 0:
        scale = total_activity_m / waypoints[-1].dist_m
        for wp in waypoints:
            wp.dist_m *= scale

    return waypoints, total_activity_m, private_pts


def fetch_tile(z: int, x: int, y: int, tiles_dir: Path) -> Optional[Image.Image]:
    n = 1 << z
    x = x % n
    if y < 0 or y >= n:
        return None
    tile_path = tiles_dir / str(z) / str(x) / f"{y}.jpg"
    if tile_path.exists():
        try:
            return Image.open(tile_path).convert("RGB")
        except Exception:
            pass
    tile_path.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
    req = urllib.request.Request(url, headers={"User-Agent": "TimelineVideoRenderer/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read()
        tile_path.write_bytes(data)
        return Image.open(BytesIO(data)).convert("RGB")
    except Exception:
        return None


def render_satellite_bg(
    cx: float,
    cy: float,
    span_x: float,
    span_y: float,
    tiles_dir: Path,
) -> Image.Image:
    approx_tiles = max(1.0, span_x * (1 << 6))
    z = int(max(2, min(11, round(6 - math.log2(max(approx_tiles, 0.25))))))
    n = 1 << z

    x0 = cx - span_x * 0.5
    x1 = cx + span_x * 0.5
    y0 = cy - span_y * 0.5
    y1 = cy + span_y * 0.5

    tx0 = int(math.floor(x0 * n))
    tx1 = int(math.floor(x1 * n))
    ty0 = max(0, int(math.floor(y0 * n)))
    ty1 = min(n - 1, int(math.floor(y1 * n)))

    if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 36:
        z = max(2, z - 2)
        n = 1 << z
        tx0 = int(math.floor(x0 * n))
        tx1 = int(math.floor(x1 * n))
        ty0 = max(0, int(math.floor(y0 * n)))
        ty1 = min(n - 1, int(math.floor(y1 * n)))

    canvas_w = (tx1 - tx0 + 1) * TILE_SIZE
    canvas_h = (ty1 - ty0 + 1) * TILE_SIZE
    canvas = Image.new("RGB", (canvas_w, canvas_h), (12, 18, 28))

    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            tile = fetch_tile(z, tx, ty, tiles_dir)
            if tile is not None:
                px = (tx - tx0) * TILE_SIZE
                py = (ty - ty0) * TILE_SIZE
                canvas.paste(tile, (px, py))

    left_px = (x0 * n - tx0) * TILE_SIZE
    right_px = (x1 * n - tx0) * TILE_SIZE
    top_px = (y0 * n - ty0) * TILE_SIZE
    bottom_px = (y1 * n - ty0) * TILE_SIZE

    cropped = canvas.crop((left_px, top_px, right_px, bottom_px)).resize(
        (WIDTH, HEIGHT), Image.Resampling.BILINEAR
    )
    arr = np.asarray(cropped, dtype=np.float32)
    arr = arr * 0.58 + np.array([6.0, 12.0, 22.0], dtype=np.float32)
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    return Image.fromarray(arr, mode="RGB")


def _resolve_font_path(font_dir: Path, name: str) -> Optional[Path]:
    candidate = font_dir / name
    if candidate.is_file():
        return candidate

    try:
        packaged = importlib.resources.files("gmaps_timeline_video").joinpath(
            str(BUNDLED_FONT_SUBDIR / name)
        )
        if packaged.is_file():
            with importlib.resources.as_file(packaged) as bundled_path:
                return Path(bundled_path)
    except Exception:
        pass

    system_dirs = [
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path.home() / ".local/share/fonts",
    ]
    for sys_dir in system_dirs:
        if not sys_dir.exists():
            continue
        for match in sys_dir.rglob(name):
            if match.is_file():
                return match

    fc_match = shutil.which("fc-match")
    if fc_match:
        try:
            stem = Path(name).stem.replace("-", " ")
            proc = subprocess.run(
                [fc_match, "-f", "%{file}", stem],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            matched_path = Path(proc.stdout.strip())
            if proc.returncode == 0 and matched_path.is_file():
                return matched_path
        except Exception:
            pass

    return None


def load_fonts(font_dir: Path) -> Dict[str, ImageFont.FreeTypeFont]:
    def f(name: str, size: int):
        font_path = _resolve_font_path(font_dir, name)
        if font_path is not None:
            return ImageFont.truetype(str(font_path), size)
        logger.warning(
            "Font %s not found in %s, bundled resources, or system fonts; falling back to sized default font.",
            name,
            font_dir,
        )
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    return {
        "year": f("BarlowCondensed-Bold.ttf", 136),
        "month": f("BarlowCondensed-SemiBold.ttf", 54),
        "date": f("BarlowCondensed-Regular.ttf", 36),
        "km": f("BarlowCondensed-Bold.ttf", 84),
        "label": f("BarlowCondensed-Medium.ttf", 32),
        "title": f("BarlowCondensed-Bold.ttf", 68),
    }


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = max(0.0, min(1.0, (x - edge0) / max(1e-9, edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def infer_defaults(waypoints: List[Waypoint], start_dt: Optional[datetime], end_dt: Optional[datetime]) -> Tuple[str, str, str, float]:
    t_first = start_dt or waypoints[0].t
    t_last = end_dt or waypoints[-1].t
    span_days = max(1.0, (t_last - t_first).total_seconds() / 86400.0)
    years = span_days / 365.25

    if t_first.year == t_last.year:
        span_label = str(t_first.year)
    else:
        span_label = f"{t_first.year}–{t_last.year}"

    header = span_label
    title = f"{span_label} TIMELINE"
    subtitle = "A YEAR IN MOTION" if abs(years - 1.0) <= 0.35 else "TIME IN MOTION"
    return header, title, subtitle, years


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a 1080x1920 30FPS vertical travel animation from any Google Maps Timeline JSON."
    )
    parser.add_argument(
        "input_json",
        type=Path,
        help="Path to Google Maps Timeline JSON export (semanticSegments format)",
    )
    parser.add_argument(
        "-o", "--output",
        type=Path,
        default=None,
        help="Output MP4 path (default: <input_stem>.mp4 next to input JSON)",
    )
    parser.add_argument(
        "--year",
        type=str,
        default=None,
        help="Calendar year or inclusive range (YYYY or YYYY-YYYY, e.g. 2025 or 2023-2025)",
    )
    parser.add_argument(
        "--start",
        type=str,
        default=None,
        help="Inclusive start of time range (ISO datetime, YYYY-MM-DD, YYYY-MM, or YYYY)",
    )
    parser.add_argument(
        "--end",
        type=str,
        default=None,
        help="Inclusive end of time range (ISO datetime, YYYY-MM-DD, YYYY-MM, or YYYY)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Total output duration in seconds. If omitted, scales to ~180s per year of data.",
    )
    parser.add_argument(
        "--seconds-per-year",
        type=float,
        default=DEFAULT_DURATION_SEC_PER_YEAR,
        help="Pace scaling when --duration is omitted (default: 180.0s/year)",
    )
    parser.add_argument(
        "--header",
        type=str,
        default=None,
        help="Top-left header text (default: inferred year or year range)",
    )
    parser.add_argument(
        "--title",
        type=str,
        default=None,
        help="Intro title text (default: '<YEAR> TIMELINE')",
    )
    parser.add_argument(
        "--subtitle",
        type=str,
        default=None,
        help="Intro subtitle text (default: 'A YEAR IN MOTION' or 'TIME IN MOTION')",
    )
    parser.add_argument(
        "--intro-sec",
        type=float,
        default=INTRO_SEC,
        help="Intro title duration in seconds (default: 3.0)",
    )
    parser.add_argument(
        "--smart-pacing",
        action="store_true",
        default=True,
        help="Fast-forward local dwell/home stretches while giving balanced leg-level screen time to road, rail, and flight trips (default: enabled)",
    )
    parser.add_argument(
        "--no-smart-pacing",
        dest="smart_pacing",
        action="store_false",
        help="Disable smart pacing and use legacy per-step Mercator weights",
    )
    parser.add_argument(
        "--dwell-radius-km",
        type=float,
        default=15.0,
        help="Local radius in km treated as boring/home dwell for fast-forwarding (default: 15.0)",
    )
    parser.add_argument(
        "--dwell-speedup",
        type=float,
        default=0.25,
        help="Pacing weight multiplier inside local dwell stretches (default: 0.25; lower = faster)",
    )
    parser.add_argument(
        "--trip-weight",
        type=float,
        default=1.0,
        help="Relative pacing multiplier for multi-waypoint trips and flights (default: 1.0)",
    )
    parser.add_argument(
        "--flight-weight-base",
        type=float,
        default=12.0,
        help="Base pacing weight for FLYING / long Mercator jumps (default: 12.0)",
    )
    parser.add_argument(
        "--flight-weight-slope",
        type=float,
        default=140.0,
        help="Distance pacing weight slope for FLYING / long Mercator jumps (default: 140.0)",
    )
    parser.add_argument(
        "--jump-threshold",
        type=float,
        default=0.08,
        help="Mercator step threshold treated as a long jump (default: 0.08)",
    )
    parser.add_argument(
        "--privacy-radius-m",
        type=float,
        default=350.0,
        help="Redaction radius around HOME/INFERRED_WORK in meters (default: 350.0)",
    )
    parser.add_argument(
        "--tiles-dir",
        type=Path,
        default=DEFAULT_TILES_DIR,
        help="Directory for cached satellite map tiles (default: ~/.cache/gmaps-timeline-video/tiles_esri_satellite)",
    )
    parser.add_argument(
        "--font-dir",
        type=Path,
        default=DEFAULT_FONT_DIR,
        help="Directory containing Barlow Condensed TTF fonts (default: ~/.cache/gmaps-timeline-video/fonts/barlow-condensed)",
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=20,
        help="x264 CRF quality factor (default: 20)",
    )
    parser.add_argument(
        "--units",
        choices=["km", "mi"],
        default="km",
        help="Distance units for HUD labels (default: km)",
    )

    parser.add_argument(
        "--no-watermark",
        action="store_true",
        help="Disable the subtle GitHub repository watermark in the HUD",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output file if it already exists",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable detailed progress, filtering, tile cache, and timing output",
    )
    parser.add_argument(
        "-q", "--quiet",
        action="store_true",
        help="Suppress periodic progress output (errors still print)",
    )
    return parser.parse_args()


def main() -> Optional[int]:
    args = parse_args()
    t_start = time.time()

    json_path = args.input_json.resolve()
    if not json_path.exists():
        raise FileNotFoundError(f"Input JSON not found: {json_path}")

    out_path = (args.output or json_path.with_suffix(".mp4")).resolve()
    if args.verbose and args.quiet:
        raise ValueError("--verbose and --quiet cannot be used together.")
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        raise ValueError("--duration must be a finite positive number.")
    if not math.isfinite(args.seconds_per_year) or args.seconds_per_year <= 0:
        raise ValueError("--seconds-per-year must be a finite positive number.")
    if not math.isfinite(args.intro_sec) or args.intro_sec < 0:
        raise ValueError("--intro-sec must be a finite non-negative number.")
    if not math.isfinite(args.privacy_radius_m) or args.privacy_radius_m < 0:
        raise ValueError("--privacy-radius-m must be a finite non-negative number.")
    if not math.isfinite(args.jump_threshold) or args.jump_threshold < 0:
        raise ValueError("--jump-threshold must be a finite non-negative number.")
    if not math.isfinite(args.dwell_radius_km) or args.dwell_radius_km < 0:
        raise ValueError("--dwell-radius-km must be a finite non-negative number.")
    if not math.isfinite(args.dwell_speedup) or args.dwell_speedup <= 0:
        raise ValueError("--dwell-speedup must be a finite positive number.")
    if not math.isfinite(args.trip_weight) or args.trip_weight <= 0:
        raise ValueError("--trip-weight must be a finite positive number.")
    if not (0 <= args.crf <= 51):
        raise ValueError("--crf must be between 0 and 51.")
    if out_path.exists() and not args.force:
        print(
            f"Error: Output file already exists: {out_path}. Use --force to overwrite.",
            file=sys.stderr,
        )
        return 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.year is not None:
        if args.start is not None or args.end is not None:
            raise ValueError("--year cannot be used together with --start or --end.")
        raw_year = args.year.strip()
        if "-" in raw_year:
            parts = [p.strip() for p in raw_year.split("-", 1)]
            if len(parts) != 2 or not (len(parts[0]) == 4 and parts[0].isdigit() and len(parts[1]) == 4 and parts[1].isdigit()):
                raise ValueError("--year must be YYYY or YYYY-YYYY.")
            year_start, year_end = int(parts[0]), int(parts[1])
            if year_start > year_end:
                raise ValueError("--year range start must not be after end.")
            range_label_start = f"{year_start:04d}"
            range_label_end = f"{year_end:04d}"
        else:
            if not (len(raw_year) == 4 and raw_year.isdigit()):
                raise ValueError("--year must be YYYY or YYYY-YYYY.")
            year_start = year_end = int(raw_year)
            range_label_start = f"{year_start:04d}"
            range_label_end = f"{year_end:04d}"
        if year_start < 1 or year_end > 9999:
            raise ValueError("--year must be between 1 and 9999.")
        start_dt = datetime(year_start, 1, 1)
        end_dt = datetime(year_end + 1, 1, 1) if year_end < 9999 else datetime(9999, 12, 31, 23, 59, 59)
    else:
        start_dt = parse_time_bound(args.start, is_end=False)
        end_dt = parse_time_bound(args.end, is_end=True)
        if start_dt and end_dt and start_dt > end_dt:
            raise ValueError("--start must not be after --end")
        range_label_start = args.start or "beginning"
        range_label_end = args.end or "end"

    if not args.quiet:
        print(f"Timeline renderer: reading {json_path.name}...", flush=True)
        if args.verbose:
            print(f"  Input:  {json_path}", flush=True)
            print(f"  Output: {out_path}", flush=True)
            if args.year is not None or args.start or args.end:
                print(f"  Range:  {range_label_start} .. {range_label_end}", flush=True)
            print(f"  Tiles:  {args.tiles_dir}", flush=True)
            print(f"  Fonts:  {args.font_dir}", flush=True)

    waypoints, total_km_m, _ = load_waypoints(
        json_path,
        start_time=start_dt,
        end_time=end_dt,
        privacy_radius_m=args.privacy_radius_m,
    )
    if not waypoints:
        raise RuntimeError(f"No waypoints found in {json_path} for the requested range.")

    default_header, default_title, default_subtitle, years = infer_defaults(
        waypoints, start_dt, end_dt
    )
    if args.year is not None:
        year_label = f"{range_label_start}" if range_label_start == range_label_end else f"{range_label_start}–{range_label_end}"
        default_header = year_label
        default_title = f"{year_label} TIMELINE"
        default_subtitle = "A YEAR IN MOTION" if range_label_start == range_label_end else "TIME IN MOTION"
        years = float(year_end - year_start + 1)
    header_text = args.header if args.header is not None else default_header
    title_text = args.title if args.title is not None else default_title
    subtitle_text = args.subtitle if args.subtitle is not None else default_subtitle

    duration_sec = (
        float(args.duration)
        if args.duration is not None
        else max(15.0, years * float(args.seconds_per_year))
    )
    total_frames = max(1, int(round(FPS * duration_sec)))
    intro_sec = max(0.0, min(float(args.intro_sec), duration_sec * 0.4))

    n_wp = len(waypoints)
    merc_coords = np.array([latlon_to_webmerc(w.lat, w.lon) for w in waypoints], dtype=np.float64)
    min_x, min_y = merc_coords.min(axis=0)
    max_x, max_y = merc_coords.max(axis=0)
    global_cx = 0.5 * (min_x + max_x)
    global_cy = 0.5 * (min_y + max_y)
    global_span_x = max(max_x - min_x, 0.04) * 1.35

    fonts = load_fonts(args.font_dir)
    ffmpeg_exe = iio_ff.get_ffmpeg_exe()

    if not args.quiet:
        print(
            f"Loaded {n_wp} waypoints ({total_km_m / 1000:,.1f} km) from {json_path.name}; "
            f"span={waypoints[0].t.date()}..{waypoints[-1].t.date()} ({years:.2f} yrs) -> "
            f"duration={duration_sec:.1f}s ({total_frames} frames) @ {FPS}fps",
            flush=True,
        )
    if args.verbose:
        print(f"  Header: {header_text!r} | Title: {title_text!r} | Subtitle: {subtitle_text!r}", flush=True)
        print(f"  CRF: {args.crf} | FFmpeg: {ffmpeg_exe}", flush=True)
        print("  Projecting Web Mercator coordinates & initializing encoder...", flush=True)

    overwrite_flag = ["-y"] if args.force else ["-n"]
    cmd = [
        ffmpeg_exe,
        *overwrite_flag,
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-s", f"{WIDTH}x{HEIGHT}",
        "-pix_fmt", "rgb24",
        "-r", str(FPS),
        "-i", "-",
        "-an",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "fast",
        "-crf", str(args.crf),
        str(out_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    stderr_chunks: List[str] = []

    def _drain_stderr(pipe) -> None:
        try:
            data = pipe.read()
            if data:
                stderr_chunks.append(data.decode("utf-8", errors="replace"))
        finally:
            pipe.close()

    stderr_thread: Optional[threading.Thread] = None
    if proc.stderr is not None:
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
        stderr_thread.start()

    n_wp = len(waypoints)
    cam_cx, cam_cy = merc_coords[0, 0], merc_coords[0, 1]
    cam_span_x = 0.03
    cam_span_y = cam_span_x * (HEIGHT / WIDTH)

    glow_size = 140
    glow = Image.new("RGBA", (glow_size, glow_size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    for r in range(64, 4, -2):
        alpha = int(180 * ((1.0 - r / 64.0) ** 2.2))
        gdraw.ellipse(
            (glow_size // 2 - r, glow_size // 2 - r, glow_size // 2 + r, glow_size // 2 + r),
            fill=(255, 205, 70, alpha),
        )
    gdraw.ellipse(
        (glow_size // 2 - 9, glow_size // 2 - 9, glow_size // 2 + 9, glow_size // 2 + 9),
        fill=(255, 250, 220, 255),
    )

    # Pre-render static top/bottom scrims once
    top_scrim = Image.new("RGBA", (WIDTH, 360), (0, 0, 0, 0))
    ts_draw = ImageDraw.Draw(top_scrim)
    for y in range(0, 360, 4):
        a = int(175 * (1.0 - y / 360.0))
        ts_draw.rectangle([0, y, WIDTH, y + 4], fill=(6, 10, 18, a))

    bot_scrim = Image.new("RGBA", (WIDTH, 340), (0, 0, 0, 0))
    bs_draw = ImageDraw.Draw(bot_scrim)
    for y in range(0, 340, 4):
        a = int(195 * (y / 340.0))
        bs_draw.rectangle([0, y, WIDTH, y + 4], fill=(6, 10, 18, a))

    try:
        intro_frames = int(FPS * intro_sec)
        travel_start = intro_frames
        travel_end = int(total_frames * OUTRO_START_FRAC)
        progress_interval = max(1, int(FPS * (2.0 if args.verbose else 6.0)))

        seg_merc_dist = np.zeros(n_wp, dtype=np.float64)
        step_dists_m = np.zeros(n_wp, dtype=np.float64)
        for k in range(1, n_wp):
            step_dists_m[k] = haversine_m(
                waypoints[k - 1].lat, waypoints[k - 1].lon,
                waypoints[k].lat, waypoints[k].lon,
            )
        if not args.smart_pacing:
            for k in range(1, n_wp):
                d = math.hypot(
                    merc_coords[k, 0] - merc_coords[k - 1, 0],
                    merc_coords[k, 1] - merc_coords[k - 1, 1],
                )
                if waypoints[k].act_type == "FLYING" or d > args.jump_threshold:
                    w = args.flight_weight_base + min(d, 0.6) * args.flight_weight_slope
                else:
                    w = 1.0 + min(d, args.jump_threshold) * 2.0
                seg_merc_dist[k] = seg_merc_dist[k - 1] + w
        else:
            dwell_radius_m = args.dwell_radius_km * 1000.0
            leg_start = 0
            legs = []
            for k in range(1, n_wp):
                is_flight_k = (
                    waypoints[k - 1].act_type == "FLYING"
                    or waypoints[k].act_type == "FLYING"
                    or (
                        step_dists_m[k] >= FLIGHT_FALLBACK_DISTANCE_M
                        and waypoints[k - 1].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                        and waypoints[k].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                    )
                )
                gap_sec = (waypoints[k].t - waypoints[k - 1].t).total_seconds()
                if is_flight_k or gap_sec > 14400 or (k - leg_start) >= 120:
                    legs.append((leg_start, k, is_flight_k))
                    leg_start = k
            if leg_start < n_wp:
                legs.append((leg_start, n_wp, False))

            leg_budgets = []
            for a, b, is_flt in legs:
                if b <= a + 1:
                    leg_budgets.append(0.0)
                    continue
                leg_dist_km = float(step_dists_m[a + 1 : b].sum()) / 1000.0
                disp_km = haversine_m(waypoints[a].lat, waypoints[a].lon, waypoints[b - 1].lat, waypoints[b - 1].lon) / 1000.0
                eff_km = max(leg_dist_km, disp_km)
                budget = (0.35 + 1.6 * math.log1p(eff_km)) * args.trip_weight
                if is_flt:
                    budget = max(budget, args.flight_weight_base * 0.6) * 1.25
                leg_budgets.append(budget)

            max_budget = max(leg_budgets) if leg_budgets else 1.0
            cap_budget = max(max_budget * 0.35, 1.0) if len(legs) > 3 else max_budget
            weights = np.zeros(n_wp, dtype=np.float64)
            flight_weights: Dict[int, float] = {}
            for k in range(1, n_wp):
                is_flight_k = (
                    waypoints[k - 1].act_type == "FLYING"
                    or waypoints[k].act_type == "FLYING"
                    or (
                        step_dists_m[k] >= FLIGHT_FALLBACK_DISTANCE_M
                        and waypoints[k - 1].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                        and waypoints[k].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                    )
                )
                if is_flight_k:
                    d_km = step_dists_m[k] / 1000.0
                    fw = max(args.flight_weight_base, 1.5 + 3.2 * math.log1p(d_km)) * args.trip_weight
                    flight_weights[k] = fw

            for (a, b, is_flt), budget in zip(legs, leg_budgets):
                if b <= a + 1:
                    continue
                # Shared compressed scale so long drives/rail and flights stay in proportion.
                scaled_budget = min(budget, max_budget * 0.65) if (not is_flt and len(legs) > 3) else min(budget, max_budget)
                span_d = step_dists_m[a + 1 : b]
                if float(span_d.sum()) > 1e-6:
                    shares = span_d / float(span_d.sum())
                else:
                    shares = np.full(b - a - 1, 1.0 / (b - a - 1), dtype=np.float64)
                leg_anchor_lat, leg_anchor_lon = waypoints[a].lat, waypoints[a].lon
                for idx_s, k in enumerate(range(a + 1, b)):
                    if k in flight_weights:
                        weights[k] = max(flight_weights[k], 1e-4)
                        continue
                    w = scaled_budget * float(shares[idx_s])
                    if not is_flt and dwell_radius_m > 0:
                        dist_anchor = haversine_m(leg_anchor_lat, leg_anchor_lon, waypoints[k].lat, waypoints[k].lon)
                        if dist_anchor <= dwell_radius_m and step_dists_m[k] < dwell_radius_m:
                            w *= args.dwell_speedup
                        else:
                            leg_anchor_lat, leg_anchor_lon = waypoints[k].lat, waypoints[k].lon
                    weights[k] = max(w, 1e-4)
            for k, fw in flight_weights.items():
                if weights[k] <= 1e-4:
                    weights[k] = max(fw, 1e-4)
            # Smooth boundary spikes slightly to avoid lingering pauses at leg destinations.
            if n_wp > 3:
                smoothed = weights.copy()
                smoothed[1:-1] = 0.5 * weights[1:-1] + 0.25 * weights[:-2] + 0.25 * weights[2:]
                weights = smoothed
            np.cumsum(weights, out=seg_merc_dist)
        total_pace = max(seg_merc_dist[-1], 1e-9)
        pace_norm = seg_merc_dist / total_pace

        for frame_idx in range(total_frames):
            prog = frame_idx / max(1, total_frames - 1)
            if frame_idx < travel_start:
                travel_prog = 0.0
            else:
                travel_prog = min(
                    1.0, (frame_idx - travel_start) / max(1, travel_end - travel_start)
                )
            reveal_ease = smoothstep(OUTRO_START_FRAC, 1.0, prog)
            intro_alpha = (
                1.0 - smoothstep(max(0.0, intro_sec - 0.8), intro_sec, frame_idx / FPS)
                if intro_sec > 0
                else 0.0
            )

            i0 = int(np.searchsorted(pace_norm, travel_prog, side="right")) - 1
            i0 = max(0, min(n_wp - 2, i0))
            p0, p1 = pace_norm[i0], pace_norm[i0 + 1]
            frac = (travel_prog - p0) / max(p1 - p0, 1e-9)
            frac = max(0.0, min(1.0, frac))
            wp_f = i0 + frac
            i0 = min(n_wp - 2, int(math.floor(wp_f)))
            frac = wp_f - i0
            wp0 = waypoints[i0]
            wp1 = waypoints[i0 + 1]

            dot_x = merc_coords[i0, 0] + (merc_coords[i0 + 1, 0] - merc_coords[i0, 0]) * frac
            dot_y = merc_coords[i0, 1] + (merc_coords[i0 + 1, 1] - merc_coords[i0, 1]) * frac
            cum_km = (wp0.dist_m + (wp1.dist_m - wp0.dist_m) * frac) / 1000.0

            if not args.smart_pacing:
                win = merc_coords[max(0, i0 - 25) : min(n_wp, i0 + 25)]
                local_span = max(float(win[:, 0].max() - win[:, 0].min()) * 2.4, 0.012)
                local_span = min(local_span, global_span_x)
            else:
                win_start = i0
                while win_start > max(0, i0 - 25):
                    d_prev = math.hypot(
                        merc_coords[win_start, 0] - merc_coords[win_start - 1, 0],
                        merc_coords[win_start, 1] - merc_coords[win_start - 1, 1],
                    )
                    if d_prev > args.jump_threshold or waypoints[win_start].act_type == "FLYING":
                        break
                    win_start -= 1
                win_end = i0
                while win_end + 1 < min(n_wp, i0 + 25):
                    d_next = math.hypot(
                        merc_coords[win_end + 1, 0] - merc_coords[win_end, 0],
                        merc_coords[win_end + 1, 1] - merc_coords[win_end, 1],
                    )
                    if d_next > args.jump_threshold or waypoints[win_end + 1].act_type == "FLYING":
                        break
                    win_end += 1
                win = merc_coords[win_start : win_end + 1]
                local_span = max(float(win[:, 0].max() - win[:, 0].min()) * 2.4, 0.012)
                local_span = min(local_span, global_span_x)
                step_merc = math.hypot(
                    merc_coords[i0 + 1, 0] - merc_coords[i0, 0],
                    merc_coords[i0 + 1, 1] - merc_coords[i0, 1],
                )
                if waypoints[i0].act_type == "FLYING" or waypoints[i0 + 1].act_type == "FLYING" or step_merc > args.jump_threshold:
                    flight_span = min(global_span_x, max(local_span, step_merc * 1.45))
                    local_span = max(local_span, flight_span)

            target_span_x = local_span * (1.0 - reveal_ease) + global_span_x * reveal_ease
            target_cx = dot_x * (1.0 - reveal_ease) + global_cx * reveal_ease
            target_cy = dot_y * (1.0 - reveal_ease) + global_cy * reveal_ease

            if frame_idx >= travel_start:
                dx = target_cx - cam_cx
                dy = target_cy - cam_cy
                dist = math.hypot(dx, dy)
                if not args.smart_pacing:
                    jump_factor = min(1.0, dist / max(global_span_x * 0.28, 1e-6))
                    jump_span_x = min(global_span_x, max(target_span_x, dist * 1.65))
                    desired_span_x = (
                        target_span_x * (1.0 - jump_factor * 0.72)
                        + jump_span_x * (jump_factor * 0.72)
                    )
                    track_alpha = 0.24 / (1.0 + 1.15 * (jump_factor ** 1.3))
                    span_alpha = 0.055 + 0.035 * jump_factor
                else:
                    jump_factor = min(1.0, dist / max(global_span_x * 0.28, 1e-6))
                    jump_span_x = min(global_span_x, max(target_span_x, dist * 1.45))
                    desired_span_x = (
                        target_span_x * (1.0 - jump_factor * 0.55)
                        + jump_span_x * (jump_factor * 0.55)
                    )
                    track_alpha = 0.24 / (1.0 + 1.15 * (jump_factor ** 1.3))
                    span_alpha = (0.12 if dist < global_span_x * 0.05 else 0.065) + 0.03 * jump_factor
                step_x = dx * track_alpha
                step_y = dy * track_alpha
                edge_margin_x = cam_span_x * 0.35
                edge_margin_y = cam_span_y * 0.32
                if abs(dx - step_x) > edge_margin_x:
                    step_x = dx - math.copysign(edge_margin_x, dx)
                if abs(dy - step_y) > edge_margin_y:
                    step_y = dy - math.copysign(edge_margin_y, dy)

                cam_cx += step_x
                cam_cy += step_y
                cam_span_x += (desired_span_x - cam_span_x) * span_alpha
                cam_span_y = cam_span_x * (HEIGHT / WIDTH)

            img = render_satellite_bg(cam_cx, cam_cy, cam_span_x, cam_span_y, args.tiles_dir).convert("RGBA")
            overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)

            def to_px(mx: float, my: float) -> Tuple[float, float]:
                px = (mx - (cam_cx - cam_span_x * 0.5)) / cam_span_x * WIDTH
                py = (my - (cam_cy - cam_span_y * 0.5)) / cam_span_y * HEIGHT
                return px, py

            step = max(1, n_wp // 1600)
            glow_alpha = int(60 + 25 * reveal_ease)
            line_alpha = int(205 + 35 * reveal_ease)

            def arc_points(p_a: Tuple[float, float], p_b: Tuple[float, float]) -> List[Tuple[float, float]]:
                dx_px = p_b[0] - p_a[0]
                dy_px = p_b[1] - p_a[1]
                span_px = math.hypot(dx_px, dy_px)
                if span_px <= 8.0:
                    return [p_a, p_b]
                curve = min(220.0, max(8.0, span_px * 0.22))
                nx = -dy_px / span_px
                ny = dx_px / span_px
                if ny > 0:
                    nx, ny = -nx, -ny
                steps_arc = max(12, min(64, int(span_px / 18.0)))
                pts = []
                for s in range(steps_arc + 1):
                    t = s / steps_arc
                    lift = 4.0 * t * (1.0 - t) * curve
                    pts.append((p_a[0] + dx_px * t + nx * lift, p_a[1] + dy_px * t + ny * lift))
                return pts

            def draw_segment(idx_a: int, idx_b: int, act_type: str, is_flight: bool) -> None:
                p_a = to_px(merc_coords[idx_a, 0], merc_coords[idx_a, 1])
                p_b = to_px(merc_coords[idx_b, 0], merc_coords[idx_b, 1])
                col = ACTIVITY_COLORS.get(act_type, DEFAULT_COLOR)
                pts = arc_points(p_a, p_b) if is_flight else [p_a, p_b]
                draw.line(pts, fill=(col[0], col[1], col[2], glow_alpha), width=12)
                draw.line(pts, fill=(col[0], col[1], col[2], line_alpha), width=4)

            last_k = 0
            for k in range(1, i0 + 1):
                d_step = math.hypot(
                    merc_coords[k, 0] - merc_coords[k - 1, 0],
                    merc_coords[k, 1] - merc_coords[k - 1, 1],
                )
                d_meters = haversine_m(
                    waypoints[k - 1].lat,
                    waypoints[k - 1].lon,
                    waypoints[k].lat,
                    waypoints[k].lon,
                )
                explicit_flight = waypoints[k - 1].act_type == "FLYING" or waypoints[k].act_type == "FLYING"
                inferred_flight = (
                    d_meters >= FLIGHT_FALLBACK_DISTANCE_M
                    and waypoints[k - 1].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                    and waypoints[k].act_type not in ("IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "CYCLING", "WALKING")
                )
                is_flight = explicit_flight or inferred_flight
                is_jump = is_flight or d_step > args.jump_threshold
                if is_jump:
                    if last_k < k - 1:
                        draw_segment(last_k, k - 1, waypoints[last_k].act_type, False)
                    if is_flight:
                        seg_act = "FLYING"
                    elif waypoints[k].act_type in ACTIVITY_COLORS:
                        seg_act = waypoints[k].act_type
                    elif waypoints[k - 1].act_type in ACTIVITY_COLORS:
                        seg_act = waypoints[k - 1].act_type
                    else:
                        seg_act = "FLYING"
                    draw_segment(k - 1, k, seg_act, True)
                    last_k = k
                elif (k - last_k) >= step or k == i0:
                    draw_segment(last_k, k, waypoints[last_k].act_type, False)
                    last_k = k

            p_prev = to_px(merc_coords[i0, 0], merc_coords[i0, 1])
            p_dot = to_px(dot_x, dot_y)
            tail_is_flight = wp0.act_type == "FLYING" or wp1.act_type == "FLYING"
            tail_act = wp0.act_type if wp0.act_type not in ("VISIT", "PATH", "UNKNOWN") else wp1.act_type
            if tail_is_flight:
                tail_act = "FLYING"
            col_cur = ACTIVITY_COLORS.get(tail_act, DEFAULT_COLOR)
            tail_pts = arc_points(p_prev, p_dot) if tail_is_flight else [p_prev, p_dot]
            draw.line(tail_pts, fill=(col_cur[0], col_cur[1], col_cur[2], 240), width=5)

            img = Image.alpha_composite(img, overlay)

            gx = int(p_dot[0] - glow_size // 2)
            gy = int(p_dot[1] - glow_size // 2)
            img.paste(glow, (gx, gy), glow)

            hud = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
            hud.alpha_composite(top_scrim, (0, 0))
            hud.alpha_composite(bot_scrim, (0, HEIGHT - 340))
            hdraw = ImageDraw.Draw(hud)

            cur_dt = wp0.t
            year_bbox = hdraw.textbbox((64, 74), header_text, font=fonts["year"])
            date_x = max(350, year_bbox[2] + 44)
            hdraw.text((64, 74), header_text, font=fonts["year"], fill=(255, 255, 255, 245))
            hdraw.text(
                (date_x, 108),
                cur_dt.strftime("%B").upper(),
                font=fonts["month"],
                fill=(255, 212, 102, 245),
            )
            hdraw.text(
                (date_x, 168),
                cur_dt.strftime("%d %b %Y"),
                font=fonts["date"],
                fill=(210, 222, 238, 210),
            )

            unit_suffix = "mi" if args.units == "mi" else "km"
            unit_scale = (1.0 / KM_PER_MILE) if args.units == "mi" else 1.0
            km_str = f"{cum_km * unit_scale:,.0f} {unit_suffix}"
            hdraw.text((64, HEIGHT - 235), km_str, font=fonts["km"], fill=(255, 220, 120, 250))
            if reveal_ease > 0.25:
                hdraw.text(
                    (64, HEIGHT - 140),
                    f"TOTAL: {(total_km_m / 1000.0) * unit_scale:,.0f} {unit_suffix}",
                    font=fonts["label"],
                    fill=(235, 242, 250, int(235 * reveal_ease)),
                )

            if not args.no_watermark:
                wm_text = "github.com/dustinblack/gmaps-timeline-video"
                wm_bbox = hdraw.textbbox((0, 0), wm_text, font=fonts["date"])
                wm_w = wm_bbox[2] - wm_bbox[0]
                wm_h = wm_bbox[3] - wm_bbox[1]
                hdraw.text(
                    (WIDTH - 64 - wm_w, HEIGHT - 140 + (32 - wm_h) // 2),
                    wm_text,
                    font=fonts["date"],
                    fill=(210, 222, 238, 125),
                )

            bar_x0, bar_x1, bar_y = 64, WIDTH - 64, HEIGHT - 76
            hdraw.rounded_rectangle(
                [bar_x0, bar_y - 4, bar_x1, bar_y + 4],
                radius=4,
                fill=(255, 255, 255, 65),
            )
            fill_x = int(bar_x0 + (bar_x1 - bar_x0) * prog)
            if fill_x > bar_x0:
                hdraw.rounded_rectangle(
                    [bar_x0, bar_y - 4, fill_x, bar_y + 4],
                    radius=4,
                    fill=(255, 205, 70, 245),
                )

            if intro_alpha > 0.01:
                title_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
                tdraw = ImageDraw.Draw(title_layer)
                scrim_a = int(155 * intro_alpha)
                tdraw.rectangle([0, 0, WIDTH, HEIGHT], fill=(6, 10, 18, scrim_a))
                tb = tdraw.textbbox((0, 0), title_text, font=fonts["year"])
                sb = tdraw.textbbox((0, 0), subtitle_text, font=fonts["month"])
                tx = (WIDTH - (tb[2] - tb[0])) // 2
                ty = HEIGHT // 2 - 120
                sx = (WIDTH - (sb[2] - sb[0])) // 2
                sy = ty + (tb[3] - tb[1]) + 56
                tdraw.text(
                    (tx, ty),
                    title_text,
                    font=fonts["year"],
                    fill=(255, 255, 255, int(250 * intro_alpha)),
                )
                tdraw.text(
                    (sx, sy),
                    subtitle_text,
                    font=fonts["month"],
                    fill=(255, 212, 102, int(240 * intro_alpha)),
                )
                img = Image.alpha_composite(img, title_layer)

            img = Image.alpha_composite(img, hud).convert("RGB")
            try:
                proc.stdin.write(img.tobytes())
            except (BrokenPipeError, OSError):
                break

            if not args.quiet and (frame_idx % progress_interval == 0 or frame_idx == total_frames - 1):
                elapsed = time.time() - t_start
                done_frames = frame_idx + 1
                fps_actual = done_frames / max(elapsed, 1e-6)
                eta_sec = (total_frames - done_frames) / max(fps_actual, 1e-6)
                if args.verbose:
                    print(
                        f"Frame {done_frames}/{total_frames} ({done_frames/total_frames*100:.1f}%) | "
                        f"date={cur_dt.strftime('%Y-%m-%d')} | km={cum_km:,.0f} | "
                        f"fps={fps_actual:.2f} | elapsed={elapsed:.1f}s | eta={eta_sec:.1f}s",
                        flush=True,
                    )
                else:
                    print(
                        f"Frame {done_frames}/{total_frames} ({done_frames/total_frames*100:.1f}%) - "
                        f"{elapsed:.1f}s (ETA {eta_sec:.0f}s)",
                        flush=True,
                    )
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        if stderr_thread is not None:
            stderr_thread.join(timeout=10)
        rc = proc.wait()
        stderr_data = "".join(stderr_chunks)

    if rc != 0:
        tail = "\n".join(stderr_data.splitlines()[-20:])
        raise RuntimeError(f"ffmpeg exited with code {rc}\n{tail}")
    print(
        f"Done in {time.time() - t_start:.1f}s -> {out_path} "
        f"({duration_sec:.1f}s, {total_frames} frames, header={header_text!r})"
    )


if __name__ == "__main__":
    main()
