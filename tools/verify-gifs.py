"""Decode the published GIFs and test the LED pixel and frame clock. Requires FFmpeg."""

import json
import subprocess
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"
T = json.loads((ROOT / "config.json").read_text())["timing"]
SLOW = [T["slow_on_ms"], T["slow_off_ms"]]
DOUBLE = [T["failure_on_ms"], T["failure_gap_ms"]] * T["failure_count"]
DOUBLE[-1] = T["failure_pause_ms"]
MODES = {
    "running": ("amber", SLOW, 2),
    "waiting": ("amber", [T["fast_on_ms"], T["fast_off_ms"]], 10),
    "completed": ("breath", [T["green_on_ms"], T["green_off_ms"]], 3),
    "failed": ("amber", DOUBLE, 3),
    "idle": ("green", [4000], 1),
    "off": ("off", [4000], 1),
    "orange": ("amber", [4000], 1),
    "green-slow": ("green", SLOW, 2),
    "burst-envelope": ("amber", [T["failure_burst_ms"], T["failure_pause_ms"]], 3),
}


def check(name, color, durations, repeats):
    path = ASSETS / (name + ".gif")
    assert b"NETSCAPE2.0\x03\x01\x00\x00" in path.read_bytes(), name
    stats = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=width,height:frame=pts_time,duration_time,pkt_duration_time",
                "-of",
                "json",
                path,
            ]
        )
    )
    assert stats["streams"] == [{"width": 560, "height": 346}], name
    frames = stats["frames"]
    rgb = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            path,
            "-fps_mode",
            "passthrough",
            "-vf",
            "format=rgb24,crop=1:1:272:153",
            "-f",
            "rawvideo",
            "-",
        ]
    )
    assert len(rgb) == len(frames) * 3, name
    now, period = 0, sum(durations)
    intervals = []
    for n, frame in enumerate(frames):
        assert Decimal(frame["pts_time"]) * 1000 == now
        dt = int(Decimal(frame.get("duration_time") or frame["pkt_duration_time"]) * 1000)
        assert dt >= 20 and dt % 10 == 0
        r, g, b = rgb[3 * n : 3 * n + 3]
        state = "green" if g - r > 35 else "amber" if r - g > 35 and r - b > 80 else "off"
        if color == "breath":
            assert state != "amber"
            intervals.append((now % period, dt, g - r))
        elif not intervals or state != intervals[-1][0]:
            intervals.append((state, dt))
        else:
            intervals[-1] = state, intervals[-1][1] + dt
        now += dt
    assert now == period * repeats, (name, now)
    if color == "breath":
        cycle = intervals[: len(intervals) // repeats]
        contrast = [g for _, _, g in cycle]
        assert len(set(contrast)) >= 8 and min(contrast) < 18 and max(contrast) > 80
        assert intervals == cycle * repeats
    else:
        expected = [(color if i % 2 == 0 else "off", d) for i, d in enumerate(durations)]
        assert intervals == expected * repeats, (name, intervals)
    print(f"{name:<16} {len(frames):>3} frames · {period} ms × {repeats} · OK")


if __name__ == "__main__":
    assert {p.stem for p in ASSETS.glob("*.gif")} == set(MODES)
    for key, value in MODES.items():
        check(key, *value)
