"""Opt-in macOS integration check using a separate, hardware-free LaunchAgent.

Copies the sources for this test only. The production agent has no hooks to
override its incoming events, installation path, bundle, label, logs or socket.
"""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--isolated", action="store_true", required=True)
    ap.parse_args()
    if os.geteuid() < 500 or sys.platform != "darwin":
        raise RuntimeError("login user on macOS only")
    source = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="msai-", dir="/private/tmp") as tmp:
        base = Path(tmp)
        project = base / "src"
        label = "local.magsafeai.lab." + base.name
        target = f"gui/{os.getuid()}/" + label
        folder = base / "private"
        area = folder / "v2"
        manifest = base / "Library/LaunchAgents" / (label + ".plist")
        (base / "Library").mkdir()
        folder.mkdir()
        (folder / "calibration.log").write_text("preserve")
        for name in ("magai", "bin", "launchd"):
            shutil.copytree(
                source / name, project / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        for name in ("magsafe-ai", "config.json"):
            shutil.copy2(source / name, project / name)
        f = project / "magai/config.py"
        lines = f.read_text().splitlines()
        for i, line in enumerate(lines):
            key = line.split("=", 1)[0].strip()
            if key == "HOME":
                lines[i] = "HOME=Path(" + repr(tmp) + ")"
            if key == "BASE":
                lines[i] = "BASE=HOME/'private'"
            if key == "LABEL":
                lines[i] = "LABEL=" + repr(label)
        f.write_text("\n".join(lines) + "\n")
        template = project / "launchd/local.magsafeai.agent.plist.in"
        template.write_text(template.read_text().replace("local.magsafeai.agent", label))
        assert label in f.read_text() and tmp in f.read_text()
        defaults = json.loads((project / "config.json").read_bytes())
        defaults["hardware"] = False
        (project / "config.json").write_text(json.dumps(defaults))
        # Even if test code is changed, never call the privileged installer.
        with (project / "magai/privileged.py").open("a") as p:
            p.write(
                "\ndef forbidden(): raise RuntimeError('lab cannot provision hardware')\ninstall=uninstall=forbidden\n"
            )

        def cli(*args, ok=True):
            r = subprocess.run(
                [sys.executable, "-I", "-B", project / "magsafe-ai", *args],
                capture_output=True,
                text=True,
                timeout=35,
            )
            if ok != (r.returncode == 0):
                raise RuntimeError((args, r.stderr[-400:]))
            return r.stdout

        def state():
            return json.loads(cli("status", "--json"))

        def note(*msg):
            print(time.strftime("%H:%M:%S"), *msg, flush=True)

        def loaded():
            return not subprocess.run(
                ["/bin/launchctl", "print", target], capture_output=True
            ).returncode

        assert not loaded()
        try:
            cli("install", "--observe-only")
            x = state()
            assert not x["hardware"] and not x["lamp"]["write_count"] and loaded()
            assert plistlib.loads(manifest.read_bytes())["Label"] == label
            note("installed: running detached, hardware off, private job")
            cli("disable")
            assert not state()["enabled"]
            cli("enable")
            assert state()["enabled"]
            cli("source", "codex", "off")
            assert not state()["sources"]["codex"]
            cli("source", "codex", "on")
            cli("autostart", "off")
            assert not manifest.exists() and loaded()
            note("pause, enable, per-source setting, disable login passed")
            cli("stop")
            assert not loaded() and state()["agent"] == "stopped"
            cli("start")
            assert loaded() and not manifest.exists()
            cli("autostart", "on")
            assert manifest.exists()
            before = state()["pid"]
            cli("restart")
            assert state()["pid"] != before and loaded()
            note("stop/start/manual launch and restart passed")
            conf = area / "config.json"
            saved = json.loads(conf.read_bytes())
            invalid = dict(saved, priority=["bogus"])
            conf.write_text(json.dumps(invalid))
            cli("reload", ok=False)
            end = time.monotonic() + 7
            while time.monotonic() < end and state()["settings_error"] is None:
                time.sleep(0.3)
            assert state()["settings_error"] and state()["priority"] == saved["priority"]
            conf.write_text(json.dumps(saved))
            cli("reload")
            assert state()["settings_error"] is None
            note("rejected invalid settings, last known good and repair passed")
            cli("install", "--observe-only")
            assert state()["agent"] == "running"
            assert json.loads(conf.read_bytes()) == saved
            note("verified update preserved user settings")
            cli("uninstall", "--keep-helper")
            assert not area.exists() and not manifest.exists() and not loaded()
            assert (folder / "calibration.log").read_text() == "preserve"
            note("uninstalled user job and files, old calibration untouched")
        finally:
            if loaded():
                subprocess.run(["/bin/launchctl", "bootout", target], timeout=15, check=True)


if __name__ == "__main__":
    main()
