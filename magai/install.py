"""Verified copies only. Never overwrite a prior project's job or data."""

import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import config as cfg
from . import privileged
from .control import optional

DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/{cfg.LABEL}"
MARKER = cfg.DATA / ".owner-v2"
MANIFEST = cfg.DATA / "agent.plist"
OWNER = f"{cfg.LABEL} v2 uid={os.getuid()}\n".encode()
CLI = cfg.APP / "magsafe-ai"
RUNTIME = (
    "config.json",
    "magsafe-ai",
    "bin/guard",
    "bin/events",
    "bin/MagSafeAI Cards.app/Contents/Info.plist",
    "bin/MagSafeAI Cards.app/Contents/MacOS/MagSafeAI Cards",
    "bin/MagSafeAI Cards.app/Contents/_CodeSignature/CodeResources",
    "bin/probe",
    "launchd/local.magsafeai.agent.plist.in",
    "launchd/local.magsafeai.guard.plist.in",
)
RUNTIME += tuple(
    "magai/" + name + ".py"
    for name in (
        "__init__",
        "cli",
        "config",
        "control",
        "cards",
        "desktop",
        "driver",
        "exercise",
        "install",
        "lamp",
        "model",
        "privileged",
        "service",
        "sources",
        "diagnostics",
        "events",
    )
)


def require_user():
    if os.getuid() < 500 or os.getuid() != os.geteuid():
        raise RuntimeError("请使用登录账户直接运行，无需 sudo")
    if len(os.fsencode(cfg.CONTROL)) >= 104:
        raise RuntimeError("用户目录过长，macOS 无法创建控制套接字")


def private_dir(p, create=False):
    if create:
        p.mkdir(mode=0o700, exist_ok=True)
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise RuntimeError("目录不属于当前用户或可被他人修改 " + str(p))


def owned():
    return (
        MARKER.is_file()
        and not MARKER.is_symlink()
        and MARKER.read_bytes() == OWNER
        and MARKER.stat().st_uid == os.getuid()
    )


def validate_data(create=False):
    require_user()
    private_dir(cfg.BASE, create)
    private_dir(cfg.DATA, create)
    if not owned():
        if not create or any(cfg.DATA.iterdir()):
            raise RuntimeError("v2 目录缺少本插件标记，已保留原文件")
        cfg.atomic_bytes(MARKER, OWNER)
    if cfg.DATA.stat().st_mode & 0o077:
        raise RuntimeError("v2 必须是用户专用目录，权限应为 0700")
    for path in (cfg.APP, cfg.APP / "magai", cfg.APP / "bin", cfg.APP / "launchd"):
        if path.is_symlink():
            raise RuntimeError("安装路径指向链接，已停止")
        if path.exists():
            private_dir(path)
    c = cfg.APP / "bin/MagSafeAI Cards.app"
    for path in (c, c / "Contents", c / "Contents/MacOS", c / "Contents/_CodeSignature"):
        if path.is_symlink():
            raise RuntimeError("观察器目录指向链接，已停止")
        if path.exists():
            private_dir(path)
    for file in (cfg.STATE, cfg.RUNLOCK, cfg.LOGFILE, cfg.CONFIG, cfg.CONTROL):
        if file.is_symlink():
            raise RuntimeError("不使用链接文件 " + file.name)


@contextmanager
def locked(create=False):
    validate_data(create)
    fd = os.open(cfg.DATA, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_NB | fcntl.LOCK_EX)
        except BlockingIOError:
            raise RuntimeError("另一个安装或管理命令正在运行") from None
        yield
    finally:
        os.close(fd)


def run(*args, check=True):
    r = subprocess.run(
        ["/bin/launchctl", *map(str, args)], capture_output=True, text=True, timeout=16
    )
    if check and r.returncode:
        raise RuntimeError(
            f"launchctl {args[0]} ({r.returncode}) " + (r.stderr or r.stdout).strip()[:250]
        )
    return r


def loaded():
    r = run("print", TARGET, check=False)
    if r.returncode:
        if r.returncode in (3, 113) or "Could not find service" in r.stderr:
            return False
        raise RuntimeError(f"无法查询本用户 launchd ({r.returncode})")
    path = re.search(r"^\s*path = (.+)$", r.stdout, re.M)
    if not path or path[1] not in (str(cfg.PLIST), str(MANIFEST)) or str(CLI) not in r.stdout:
        raise RuntimeError("同名服务来自其他安装，未作改动")
    return True


def is_ours(p):
    if not os.path.lexists(p):
        return False
    try:
        if not p.is_symlink() and p.is_file() and p.stat().st_uid == os.getuid():
            x = plistlib.loads(p.read_bytes())
            args = x.get("ProgramArguments", [])
            if x.get("Label") == cfg.LABEL and args[1:] == ["-I", "-B", str(CLI), "_serve"]:
                return True
    except (plistlib.InvalidFileException, ValueError, TypeError, AttributeError):
        pass
    raise RuntimeError("保留未知的登录服务清单 " + str(p))


def agent_bytes(python=None):
    doc = plistlib.loads((cfg.ROOT / "launchd/local.magsafeai.agent.plist.in").read_bytes())
    args = doc["ProgramArguments"]
    if doc["Label"] != cfg.LABEL or args != ["@PYTHON@", "-I", "-B", "@CLI@", "_serve"]:
        raise RuntimeError("登录服务模板不匹配")
    args[0] = str(Path(python or sys.executable).absolute())
    args[3] = str(CLI)
    return plistlib.dumps(doc)


def write_agent_manifest(autostart, install=False):
    validate_data()
    private_dir(cfg.PLIST.parent, True)
    has_login = is_ours(cfg.PLIST)
    has_manual = is_ours(MANIFEST)
    if install or not has_manual:
        cfg.atomic_bytes(MANIFEST, agent_bytes())
    data = MANIFEST.read_bytes()
    if autostart:
        if not has_login or cfg.PLIST.read_bytes() != data:
            cfg.atomic_bytes(cfg.PLIST, data)
    elif has_login:
        cfg.PLIST.unlink()
    return cfg.PLIST if autostart else MANIFEST


def wait_ready(timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            s = optional(timeout=1)
            if (
                s
                and s.get("observer_ready", True)
                and s.get("monitor_sample_at")
                and s.get("observer_pid")
                and s["scans"] > 0
            ):
                return s
        except (TimeoutError, ConnectionResetError):
            pass
        time.sleep(0.12)
    raise RuntimeError("登录服务未报告就绪，请查看 logs 和 doctor")


def start():
    validate_data()
    settings = cfg.read()
    manifest = write_agent_manifest(settings["autostart"])
    if loaded():
        if not optional():
            run("kickstart", TARGET)
    else:
        if optional():
            raise RuntimeError("检测到独立运行的实例，保留原实例")
        run("bootstrap", DOMAIN, manifest)
    return wait_ready()


def stop():
    validate_data()
    if loaded():
        run("bootout", TARGET)
    stop_at = time.monotonic() + 12
    while time.monotonic() < stop_at:
        if not loaded():
            # bootout can return before SIGTERM cleanup finishes.
            try:
                fd = os.open(cfg.RUNLOCK, os.O_RDWR | os.O_NOFOLLOW)
            except FileNotFoundError:
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
        time.sleep(0.1)
    raise RuntimeError("原实例尚未停止，没有启动第二个实例")


def stage(dest):
    for name in RUNTIME:
        p = cfg.ROOT / name
        if not p.is_file() or p.is_symlink():
            raise RuntimeError("缺少可验证的文件 " + name)
        dst = dest / name
        dst.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        shutil.copyfile(p, dst)
        dst.chmod(
            0o700
            if name in ("magsafe-ai", "bin/events", "bin/probe", "bin/guard") or "/MacOS/" in name
            else 0o600
        )
        if privileged.digest(dst) != privileged.digest(p):
            raise RuntimeError("复制校验失败 " + name)
    for n in ("guard", "events", "probe", "MagSafeAI Cards.app"):
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", dest / "bin" / n], check=True)
    subprocess.run(
        [sys.executable, "-I", "-B", dest / "magsafe-ai", "_check"], check=True, timeout=12
    )


def upgrade_failure_profile(data):
    """Migrate only a complete stock profile shared by the old app and user."""
    keys = (
        "failure_burst_ms",
        "failure_count",
        "failure_on_ms",
        "failure_gap_ms",
        "failure_pause_ms",
    )

    def profile(settings):
        return (settings["modes"]["failed"], *(settings["timing"][k] for k in keys))

    previous_stock = {
        ("orange_burst", 560, 2, 150, 150, 1000),
        ("double", 560, 2, 200, 200, 1000),
    }
    if profile(data) not in previous_stock:
        return
    try:
        previous = cfg.read(cfg.APP / "config.json")
    except (ValueError, OSError, TypeError):
        return
    if profile(previous) == profile(data):
        data["modes"]["failed"] = cfg.DEFAULT["modes"]["failed"]
        for k in keys:
            data["timing"][k] = cfg.DEFAULT["timing"][k]


def install(observe=False):
    require_user()
    if not sys.platform == "darwin":
        raise RuntimeError("仅支持 macOS")
    cfg.validate(cfg.DEFAULT)
    if cfg.ROOT == cfg.APP:
        raise RuntimeError("更新请使用交付目录中的 install.sh")
    with locked(True):
        # Detect conflicts before requesting elevated access.
        is_ours(cfg.PLIST)
        is_ours(MANIFEST)
        running = loaded()
        if not running and optional():
            raise RuntimeError("已有独立实例")
        existing = cfg.CONFIG.exists()
        config = cfg.read() if existing else dict(cfg.DEFAULT)
        if existing:
            upgrade_failure_profile(config)
        if observe:
            config["hardware"] = False
        old_config = cfg.CONFIG.read_bytes() if existing else None
        saved = {p: p.read_bytes() if p.exists() else None for p in (cfg.PLIST, MANIFEST)}
        with tempfile.TemporaryDirectory(dir=cfg.DATA, prefix=".install-") as td:
            dest = Path(td) / "app"
            backup = Path(td) / "previous"
            stage(dest)
            if config["hardware"]:
                privileged.install()
            if running:
                stop()
            if cfg.APP.exists():
                cfg.APP.rename(backup)
            try:
                dest.rename(cfg.APP)
                if not existing or observe or json.loads(old_config) != config:
                    cfg.atomic(cfg.CONFIG, config, True)
                write_agent_manifest(config["autostart"], True)
                info = start()
                if info["build"] != cfg.BUILD:
                    raise RuntimeError("实际运行版本不匹配")
                return info
            except BaseException:
                # Roll back only files that belong to this plugin.
                if loaded():
                    stop()
                if cfg.APP.exists():
                    cfg.APP.rename(dest)
                if backup.exists():
                    backup.rename(cfg.APP)
                for p, data in {**saved, cfg.CONFIG: old_config}.items():
                    if data is not None:
                        cfg.atomic_bytes(p, data)
                    else:
                        p.unlink(missing_ok=True)
                if running:
                    start()
                raise


def uninstall(keep_helper=False):
    require_user()
    if not cfg.DATA.exists():
        if loaded() or is_ours(cfg.PLIST):
            raise RuntimeError("登录项存在但归属记录缺失，已保留")
        if not keep_helper:
            privileged.uninstall()
        return []
    with locked():
        login = is_ours(cfg.PLIST)
        manual = is_ours(MANIFEST)
        was_running = loaded()
        stop()
        if not keep_helper:
            try:
                privileged.uninstall()
            except BaseException:
                if was_running:
                    start()
                raise
        if login:
            cfg.PLIST.unlink()
        if manual:
            MANIFEST.unlink()
        for name in RUNTIME:
            (cfg.APP / name).unlink(missing_ok=True)
        contents = "bin/MagSafeAI Cards.app/Contents"
        for d in (
            contents + "/MacOS",
            contents + "/_CodeSignature",
            contents,
            "bin/MagSafeAI Cards.app",
            "magai",
            "launchd",
            "bin",
            ".",
        ):
            p = cfg.APP / d
            if p.is_dir() and not p.is_symlink() and not any(p.iterdir()):
                p.rmdir()
        for p in cfg.DATA.iterdir():
            if p in (cfg.STATE, cfg.CONFIG, cfg.RUNLOCK, cfg.CONTROL) or re.fullmatch(
                r"events\.log(?:\.\d+)?|(?:state|config)-invalid-\d+\.json", p.name
            ):
                if p.is_file() or p.is_socket() or p.is_symlink():
                    p.unlink()
        MARKER.unlink()
        remains = [p.name for p in cfg.DATA.iterdir()]
    if not remains:
        cfg.DATA.rmdir()
    if not any(cfg.BASE.iterdir()):
        cfg.BASE.rmdir()
    return remains
