import json
import math
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from gmaps_timeline_video import cli


def test_parse_latlng_and_iso():
    assert cli.parse_latlng("37.7749, -122.4194") == (37.7749, -122.4194)
    assert cli.parse_latlng("37.7749°, -122.4194°") == (37.7749, -122.4194)
    assert cli.parse_latlng("invalid") is None

    dt = cli.parse_iso("2025-06-15T12:30:00+02:00")
    assert dt == datetime(2025, 6, 15, 10, 30, 0)
    assert cli.parse_iso(None) is None
    assert cli.parse_iso("not-a-date") is None


def test_parse_time_bound():
    assert cli.parse_time_bound("2025", is_end=False) == datetime(2025, 1, 1)
    assert cli.parse_time_bound("2025", is_end=True) == datetime(2026, 1, 1)
    assert cli.parse_time_bound("2025-12", is_end=True) == datetime(2026, 1, 1)
    assert cli.parse_time_bound("2025-06-15", is_end=False) == datetime(2025, 6, 15, 0, 0)
    with pytest.raises(ValueError):
        cli.parse_time_bound("bad-bound")


def test_load_waypoints_redaction_and_filtering(tmp_path: Path):
    payload = {
        "semanticSegments": [
            {
                "startTime": "2025-01-01T08:00:00Z",
                "endTime": "2025-01-01T09:00:00Z",
                "visit": {
                    "topCandidate": {
                        "semanticType": "HOME",
                        "placeLocation": {"latLng": "37.7749, -122.4194"},
                    }
                },
            },
            {
                "startTime": "2025-01-01T09:00:00Z",
                "endTime": "2025-01-01T10:00:00Z",
                "activity": {
                    "distanceMeters": 10000.0,
                    "topCandidate": {"type": "IN_PASSENGER_VEHICLE"},
                    "start": {"latLng": "37.7749, -122.4194"},
                    "end": {"latLng": "37.8044, -122.2712"},
                },
            },
            {
                "startTime": "2025-06-01T10:00:00Z",
                "endTime": "2025-06-01T11:00:00Z",
                "visit": {
                    "topCandidate": {
                        "semanticType": "INFERRED_WORK",
                        "placeLocation": {"latLng": "37.8044, -122.2712"},
                    }
                },
            },
        ]
    }
    json_path = tmp_path / "Timeline.json"
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    waypoints, total_m, private_pts = cli.load_waypoints(json_path, privacy_radius_m=350.0)
    assert len(private_pts) == 2
    assert total_m == pytest.approx(10000.0)
    assert waypoints[0].is_privacy_redacted is True
    assert waypoints[0].label is None
    assert waypoints[2].is_privacy_redacted is True

    filtered, _, _ = cli.load_waypoints(
        json_path,
        start_time=datetime(2025, 5, 1),
        end_time=datetime(2025, 7, 1),
    )
    assert len(filtered) == 1
    assert filtered[0].t.month == 6


def _write_minimal_timeline(path: Path) -> None:
    payload = {
        "semanticSegments": [
            {
                "startTime": "2025-01-01T08:00:00Z",
                "endTime": "2025-01-01T09:00:00Z",
                "activity": {
                    "distanceMeters": 5000.0,
                    "topCandidate": {"type": "WALKING"},
                    "start": {"latLng": "37.7749, -122.4194"},
                    "end": {"latLng": "37.7849, -122.4094"},
                },
            }
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("extra_args", "exc_type"),
    [
        (["-v", "-q"], ValueError),
        (["--duration", "0"], ValueError),
        (["--duration", "nan"], ValueError),
        (["--seconds-per-year", "-1"], ValueError),
        (["--intro-sec", "-0.5"], ValueError),
        (["--privacy-radius-m", "nan"], ValueError),
        (["--jump-threshold", "inf"], ValueError),
        (["--crf", "52"], ValueError),
        (["--start", "2025-05-01", "--end", "2025-01-01"], ValueError),
    ],
)
def test_cli_validation_errors(tmp_path: Path, monkeypatch, extra_args, exc_type):
    json_path = tmp_path / "Timeline.json"
    _write_minimal_timeline(json_path)
    out_path = tmp_path / "out.mp4"
    monkeypatch.setattr(
        sys, "argv", ["gmaps-timeline-video", str(json_path), "-o", str(out_path), *extra_args]
    )
    with pytest.raises(exc_type):
        cli.main()


def test_cli_non_overwrite_default_and_force_flag(tmp_path: Path, monkeypatch):
    json_path = tmp_path / "Timeline.json"
    _write_minimal_timeline(json_path)
    out_path = tmp_path / "out.mp4"
    out_path.write_bytes(b"existing")

    monkeypatch.setattr(
        sys, "argv", ["gmaps-timeline-video", str(json_path), "-o", str(out_path)]
    )
    assert cli.main() == 1

    recorded_cmds = []

    class FakeStdin:
        def write(self, data):
            return len(data)

        def close(self):
            pass

    class FakeStderr:
        def read(self):
            return b""

        def close(self):
            pass

    class FakeProc:
        def __init__(self, cmd):
            recorded_cmds.append(cmd)
            self.stdin = FakeStdin()
            self.stderr = FakeStderr()

        def wait(self):
            return 0

    monkeypatch.setattr(cli.iio_ff, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd))
    monkeypatch.setattr(cli, "render_satellite_bg", lambda *a, **kw: cli.Image.new("RGB", (cli.WIDTH, cli.HEIGHT)))

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gmaps-timeline-video",
            str(json_path),
            "-o",
            str(out_path),
            "--force",
            "--duration",
            "0.1",
            "--intro-sec",
            "0",
            "-q",
        ],
    )
    cli.main()
    assert recorded_cmds
    assert "-y" in recorded_cmds[0]
    assert "-n" not in recorded_cmds[0]

    out_missing = tmp_path / "nested" / "fresh.mp4"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gmaps-timeline-video",
            str(json_path),
            "-o",
            str(out_missing),
            "--duration",
            "0.1",
            "--intro-sec",
            "0",
            "-q",
        ],
    )
    cli.main()
    assert out_missing.parent.exists()
    assert "-n" in recorded_cmds[1]
    assert "-y" not in recorded_cmds[1]
    assert math.isfinite(cli.haversine_m(0.0, 0.0, 1.0, 1.0))


def test_units_flag_and_hud_rendering(tmp_path: Path, monkeypatch):
    json_path = tmp_path / "Timeline.json"
    _write_minimal_timeline(json_path)
    out_path = tmp_path / "units.mp4"

    recorded_cmds = []
    drawn_texts = []

    class FakeStdin:
        def write(self, data):
            return len(data)

        def close(self):
            pass

    class FakeStderr:
        def read(self):
            return b""

        def close(self):
            pass

    class FakeProc:
        def __init__(self, cmd):
            recorded_cmds.append(cmd)
            self.stdin = FakeStdin()
            self.stderr = FakeStderr()

        def wait(self):
            return 0

    orig_draw = cli.ImageDraw.ImageDraw

    class RecordingDraw(orig_draw):
        def text(self, xy, text, *args, **kwargs):
            drawn_texts.append(text)
            return super().text(xy, text, *args, **kwargs)

    monkeypatch.setattr(cli.iio_ff, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: FakeProc(cmd))
    monkeypatch.setattr(cli, "render_satellite_bg", lambda *a, **kw: cli.Image.new("RGB", (cli.WIDTH, cli.HEIGHT)))
    monkeypatch.setattr(cli.ImageDraw, "Draw", lambda img: RecordingDraw(img))

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gmaps-timeline-video",
            str(json_path),
            "-o",
            str(out_path),
            "--duration",
            "0.1",
            "--intro-sec",
            "0",
            "-q",
        ],
    )
    cli.main()
    assert any(t.endswith(" km") for t in drawn_texts)

    drawn_texts.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gmaps-timeline-video",
            str(json_path),
            "-o",
            str(out_path),
            "--force",
            "--units",
            "mi",
            "--duration",
            "0.1",
            "--intro-sec",
            "0",
            "-q",
        ],
    )
    cli.main()
    assert any(t.endswith(" mi") for t in drawn_texts)
    assert recorded_cmds
