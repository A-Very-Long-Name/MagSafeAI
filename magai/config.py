"""Strict, last-known-good settings. No shell commands or executable paths."""

import json
import os
import tempfile
from pathlib import Path

from .lamp import MODES, STATES

HOME = Path.home()
BUILD = "2.6.6"
ROOT = Path(__file__).resolve().parents[1]
BASE = HOME / "Library/Application Support/MagSafeAI"
DATA = BASE / "v2"
APP = DATA / "app"
CONFIG = DATA / "config.json"
STATE = DATA / "state.json"
CONTROL = DATA / "control.sock"
RUNLOCK = DATA / "agent.lock"
LOGFILE = DATA / "events.log"
LABEL = "local.magsafeai.agent"
PLIST = HOME / "Library/LaunchAgents" / (LABEL + ".plist")
CODEX = HOME / ".codex"
LOGS = HOME / "Library/Logs/com.openai.codex"
DEFAULT = json.loads((ROOT / "config.json").read_bytes())


def require(condition, name):
    if not condition:
        raise ValueError("invalid " + name)


def validate(data):
    require(type(data) is dict, "config")
    data.setdefault("card_accessibility", False)
    data.setdefault("card_poll_seconds", DEFAULT["card_poll_seconds"])
    data.setdefault("prompt_only_seconds", DEFAULT["prompt_only_seconds"])
    require(
        type(data["prompt_only_seconds"]) is int and 15 <= data["prompt_only_seconds"] <= 3600,
        "prompt_only_seconds",
    )
    require(type(data["card_accessibility"]) is bool, "card_accessibility")
    require(
        type(data["card_poll_seconds"]) in (int, float) and 0.8 <= data["card_poll_seconds"] <= 12,
        "card_poll_seconds",
    )
    data.setdefault("view_policy", DEFAULT["view_policy"])
    # Upgrade pre-2.5 timed question overlays to the common waiting display.
    # User settings for all unrelated modes are retained.
    seconds = data.pop("question_notice_seconds", 0)
    require(type(seconds) is int and 0 <= seconds <= 60, "question_notice_seconds")
    if type(data.get("modes")) is dict:
        legacy = "question" in data["modes"]
        old = data["modes"].pop("question", "orange_fast")
        require(
            isinstance(old, str) and (old in MODES or old == "orange_question"), "modes.question"
        )
        timing = data.get("timing")
        # Upgrade the stock 2.4 waiting profile only. Keep explicitly tuned
        # profiles, even if an unrelated setting happens to use a legacy key.
        if (
            legacy
            and old == "orange_question"
            and data["modes"].get("waiting") == "orange_fast"
            and type(timing) is dict
            and all(
                type(timing.get(k)) is int and timing[k] == 150
                for k in ("fast_on_ms", "fast_off_ms")
            )
        ):
            data["modes"]["waiting"] = DEFAULT["modes"]["waiting"]
            for key in ("fast_on_ms", "fast_off_ms"):
                timing[key] = DEFAULT["timing"][key]
        for k, v in data["modes"].items():
            if v == "orange_question":
                data["modes"][k] = DEFAULT["modes"]["waiting"]
    if type(data.get("timing")) is dict:
        for key in ("question_burst_ms", "question_gap_ms", "question_pause_ms"):
            old = data["timing"].pop(key, 100)
            require(type(old) is int and 100 <= old <= 30000, "timing." + key)
        for key in ("green_on_ms", "green_off_ms", "failure_burst_ms", "native_gap_ms"):
            data["timing"].setdefault(key, DEFAULT["timing"][key])
    require(data.keys() == DEFAULT.keys(), "config keys")
    require(data["view_policy"] in ("focused", "single", "document", "manual"), "view_policy")
    for k in ("enabled", "autostart", "hardware"):
        require(type(data[k]) is bool, k)
    for k in ("sources", "modes", "timing"):
        require(type(data[k]) is dict and data[k].keys() == DEFAULT[k].keys(), k)
    require(all(type(v) is bool for v in data["sources"].values()), "sources")
    require(data["merged_result"] in ("strict", "notify"), "merged_result")
    p = data["priority"]
    require(
        isinstance(p, list)
        and all(isinstance(x, str) for x in p)
        and len(p) == len(STATES)
        and set(p) == set(STATES),
        "priority",
    )
    require(data["modes"]["idle"] == "auto", "idle")
    for k, v in data["modes"].items():
        require(isinstance(v, str) and v in MODES, "modes." + k)
    for k, v in data["timing"].items():
        if k == "native_gap_ms":
            require(type(v) is int and (v == 0 or 100 <= v <= 1500), "timing." + k)
            continue
        require(
            type(v) is int and (1 <= v <= 10 if k == "failure_count" else 100 <= v <= 30000),
            "timing." + k,
        )
    for k, low, high in [("log_bytes", 32768, 8388608), ("log_files", 1, 12)]:
        require(type(data[k]) is int and low <= data[k] <= high, k)
    require(
        type(data["poll_seconds"]) in (int, float) and 0.75 <= data["poll_seconds"] <= 60,
        "poll_seconds",
    )
    require(data["log_level"] in ("DEBUG", "INFO", "WARNING", "ERROR"), "log_level")
    return data


def read(path=CONFIG):
    if path.is_symlink() or path.stat().st_size > 64 * 1024 or not path.is_file():
        raise ValueError("config path/size")
    return validate(json.loads(path.read_bytes()))


def atomic_bytes(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic(path, value, pretty=False):
    data = json.dumps(
        value,
        ensure_ascii=False,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
        allow_nan=False,
    )
    atomic_bytes(path, (data + "\n").encode())


def set_item(key, value):
    data = read()
    data[key] = value
    atomic(CONFIG, validate(data), True)
    return data
