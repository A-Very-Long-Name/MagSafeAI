"""Read-only checks for the installed user agent, data sources and guard."""

import os
import platform
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

from . import config as cfg
from . import install, privileged
from .control import call, optional
from .lamp import QUERY, Guard

SCHEMA = {
    "history": (
        "thread_history_1.sqlite",
        {
            "thread_turns": (
                "thread_id",
                "turn_id",
                "started_at",
                "completed_at",
                "status",
                "rowid",
            ),
            "thread_items": ("thread_id", "turn_id", "item_type", "rollout_ordinal"),
        },
    ),
    "state": (
        "state_5.sqlite",
        {
            "threads": ("originator", "source", "thread_source", "id"),
            "thread_read_receipts": ("thread_id", "first_unread_turn", "last_published_turn"),
        },
    ),
    "global": (".codex-global-state.sqlite", {"settings": ("key", "value")}),
    "catalog": (
        "sqlite/codex.db",
        {
            "local_thread_catalog": (
                "source_kind",
                "missing_candidate",
                "thread_id",
                "source_updated_at",
                "conversation_origin",
            ),
            "active_chat_turns": ("thread_id", "observed_at_ms"),
        },
    ),
}


def schema(path, tables):
    from .sources import ReadOnly

    db = ReadOnly(path)
    try:
        conn = db.open()
        for table, names in tables.items():
            conn.execute("SELECT " + ",".join(names) + " FROM " + table + " LIMIT 0")
        conn.execute("""SELECT json_extract('{"x":1}','$.x')""")
        return True
    finally:
        db.close()


def app():
    path = Path("/Applications/ChatGPT.app/Contents/Info.plist")
    d = plistlib.loads(path.read_bytes())
    return dict(
        bundle=d.get("CFBundleIdentifier"),
        version=d.get("CFBundleShortVersionString"),
        build=d.get("CFBundleVersion"),
    )


def inspect():
    import sqlite3

    report = {}
    problems = []

    def attempt(name, func, required=True):
        try:
            report[name] = func()
            if required and not report[name]:
                problems.append(name)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, sqlite3.Error) as e:
            report[name] = {"error": type(e).__name__}
            if required:
                problems.append(name)

    def plist_ok():
        return (
            install.is_ours(install.MANIFEST)
            and install.is_ours(cfg.PLIST) == cfg.read()["autostart"]
            and (not cfg.PLIST.exists() or cfg.PLIST.read_bytes() == install.MANIFEST.read_bytes())
        )

    def socket_private():
        st = privileged.SOCK.lstat()
        return (
            stat.S_ISSOCK(st.st_mode)
            and st.st_uid == os.getuid()
            and stat.S_IMODE(st.st_mode) == 0o600
        )

    def match():
        return all(
            (cfg.APP / name).is_file()
            and not (cfg.APP / name).is_symlink()
            and privileged.digest(cfg.APP / name) == privileged.digest(cfg.ROOT / name)
            for name in install.RUNTIME
        )

    def enabled_login():
        data = install.run("print-disabled", install.DOMAIN).stdout
        return not any(
            cfg.LABEL in line and ("disabled" in line or "=> true" in line)
            for line in data.splitlines()
        )

    report.update(
        build=cfg.BUILD,
        macOS=platform.mac_ver()[0],
        arch=platform.machine(),
        python=sys.version.split()[0],
        uid=os.getuid(),
    )
    attempt("desktop", app)
    attempt("config", lambda: bool(cfg.read()))
    attempt("installed", install.owned)
    attempt("same_runtime", match)
    attempt("manifest", plist_ok)
    attempt("launchd", install.loaded)
    attempt("login_allowed", enabled_login)
    attempt(
        "observer_signed",
        lambda: (
            subprocess.run(
                ["/usr/bin/codesign", "--verify", "--strict", cfg.ROOT / "bin/events"],
                capture_output=True,
                timeout=4,
            ).returncode
            == 0
        ),
    )
    for key, (path, tables) in SCHEMA.items():
        attempt("schema_" + key, lambda: schema(cfg.CODEX / path, tables))
    attempt("logs_path", cfg.LOGS.is_dir)
    attempt("agent", optional)
    current = report.get("agent") or {}
    reader = current.get("card_reader", {})
    if reader.get("enabled"):
        attempt(
            "card_reader_signed",
            lambda: (
                subprocess.run(
                    [
                        "/usr/bin/codesign",
                        "--verify",
                        "--strict",
                        cfg.APP / "bin/MagSafeAI Cards.app",
                    ],
                    capture_output=True,
                    timeout=5,
                ).returncode
                == 0
            ),
        )
        attempt(
            "card_reader_ready",
            lambda: bool(
                reader.get("connected") and reader.get("trusted") and not reader.get("failures")
            ),
        )
    hw = current.get("hardware", True)
    attempt("guard_matches", privileged.matches, hw)
    attempt("guard_schedule", privileged.guard_schedule, hw)
    attempt("guard_private", socket_private, hw)
    attempt(
        "guard_loaded",
        lambda: install.run("print", "system/" + privileged.LABEL, check=False).returncode == 0,
        hw,
    )

    def probe():
        if current.get("agent") == "running":
            return call("probe")
        g = Guard()
        try:
            r = g.request(QUERY)
            return dict(aclc=f"{r.value:02x}", cable=r.cable, latency_ms=r.ms)
        finally:
            g.close()

    if hw:
        attempt("ACLC", probe)
    if current.get("settings_error"):
        problems.append("settings_error")
    if current.get("agent") == "running" and not current.get("observer_ready", True):
        problems.append("observer_not_ready")
    if current.get("desktop_pid"):
        if not current.get("available", {}).get("local") and current.get("sources", {}).get(
            "codex"
        ):
            problems.append("local")
        if not current.get("available", {}).get("merged") and any(
            current["sources"][k] for k in ("chatgpt", "work")
        ):
            problems.append("merged")
    if report.get("ACLC", {}).get("error"):
        problems.append("ACLC_read")
    report["issues"] = problems
    return report
