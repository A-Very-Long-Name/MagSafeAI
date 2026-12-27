"""Install/remove only the fixed ACLC daemon. No sudoers changes or shell input."""

import hashlib
import os
import plistlib
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UID = os.getuid()
LABEL = f"local.magsafeai.guard.{UID}"
BIN = Path("/Library/PrivilegedHelperTools") / LABEL
PLIST = Path("/Library/LaunchDaemons") / (LABEL + ".plist")
SOCK = Path("/private/var/run") / (LABEL + ".sock")
LEASE = SOCK.with_suffix(".lease")
SOURCE = ROOT / "bin/guard"


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def manifest(scheduling="Standard"):
    if scheduling not in ("Background", "Standard"):
        raise ValueError("invalid guard scheduling")
    data = (
        (ROOT / "launchd/local.magsafeai.guard.plist.in")
        .read_bytes()
        .replace(b"@UID@", str(UID).encode())
    )
    expected = {
        "Label": LABEL,
        "ProgramArguments": [str(BIN)],
        "UserName": "root",
        "GroupName": "wheel",
        "KeepAlive": True,
        "RunAtLoad": True,
        "ProcessType": "Standard",
        "ThrottleInterval": 3,
        "ExitTimeOut": 8,
        "Umask": 63,
    }
    if plistlib.loads(data) != expected:
        raise RuntimeError("Unexpected privileged manifest")
    expected["ProcessType"] = scheduling
    return plistlib.dumps(expected)


def safe_dirs():
    if UID < 500 or os.geteuid() != UID:
        raise RuntimeError("请以登录用户运行")
    for folder in (BIN.parent, PLIST.parent):
        s = folder.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid or s.st_mode & 0o022:
            raise RuntimeError("Unexpected ownership or permissions: " + str(folder))


def admin(script, action):
    """Use the system authorization dialog. Never ask Python for a password."""
    print(
        f"即将{action}受限 ACLC 助手 {LABEL}，仅操作 MagSafe 指示灯，不改充电策略及 sudo 权限。",
        flush=True,
    )
    src = "on run argv\n do shell script (item 1 of argv) with administrator privileges with prompt (item 2 of argv)\nend run"
    args = [
        "/usr/bin/osascript",
        "-e",
        src,
        script,
        f"MagSafeAI 需要{action}仅允许当前用户控制 MagSafe 指示灯的助手。",
    ]
    subprocess.run(args, check=True)


def guard_schedule():
    try:
        if all(
            p.is_file()
            and not p.is_symlink()
            and p.stat().st_uid == 0
            and not p.stat().st_mode & 0o022
            for p in (BIN, PLIST)
        ) and digest(BIN) == digest(SOURCE):
            raw = PLIST.read_bytes()
            for profile in ("Standard", "Background"):
                if raw == manifest(profile):
                    return profile
    except OSError:
        pass
    return None


def matches():
    return guard_schedule() is not None


def schedule_script(old, new):
    """Only one launchd field can differ. No replacement program or arguments."""
    before, after = manifest(old), manifest(new)
    old_hash = hashlib.sha256(before).hexdigest()
    new_hash = hashlib.sha256(after).hexdigest()
    return f"""set -eu
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
test ! -L {BIN} && test ! -L {PLIST} || exit 73
test "$(/usr/bin/shasum -a 256 {BIN} | /usr/bin/cut -d " " -f1)" = {digest(SOURCE)}
test "$(/usr/bin/shasum -a 256 {PLIST} | /usr/bin/cut -d " " -f1)" = {old_hash}
/usr/bin/codesign --verify --strict {BIN}
/bin/launchctl print system/{LABEL} >/dev/null
d=$(/usr/bin/mktemp -d /Library/LaunchDaemons/.magsafeai.XXXXXXXX)
stopped=0
newjob=0
cleanup() {{
    result=$?
    trap - EXIT
    if test "$stopped" = 1; then
        if test "$newjob" = 1; then /bin/launchctl bootout system/{LABEL} || :; fi
        /bin/mv -f "$d/old.plist" {PLIST}
        /bin/launchctl bootstrap system {PLIST}
    fi
    /bin/rm -f "$d/old.plist" "$d/new.plist"
    /bin/rmdir "$d"
    exit "$result"
}}
trap cleanup EXIT
/bin/cp -p {PLIST} "$d/old.plist"
printf '%s' {shlex.quote(after.decode("ascii"))} > "$d/new.plist"
/usr/sbin/chown root:wheel "$d/new.plist"
/bin/chmod 0644 "$d/new.plist"
/usr/bin/plutil -lint "$d/new.plist" >/dev/null
test "$(/usr/bin/shasum -a 256 "$d/new.plist" | /usr/bin/cut -d " " -f1)" = {new_hash}
test "$(/usr/bin/shasum -a 256 "$d/old.plist" | /usr/bin/cut -d " " -f1)" = {old_hash}
/bin/launchctl bootout system/{LABEL}
stopped=1
for n in 1 2 3 4 5 6 7 8; do if test ! -S {SOCK}; then break; fi; /bin/sleep 1; done
test ! -S {SOCK}
test ! -s {LEASE}
/bin/mv -f "$d/new.plist" {PLIST}
/bin/launchctl bootstrap system {PLIST}
newjob=1
for n in 1 2 3 4 5 6 7 8; do if test -S {SOCK}; then break; fi; /bin/sleep 1; done
test -S {SOCK}
/bin/launchctl print system/{LABEL} >/dev/null
stopped=0"""


def set_guard_schedule(new):
    safe_dirs()
    old = guard_schedule()
    if old is None or not SOCK.is_socket():
        raise RuntimeError("无法确认现有助手，未更改调度")
    if new == old:
        return
    script = schedule_script(old, new)
    subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
    admin(script, "调整调度并重启")
    if guard_schedule() != new or not SOCK.is_socket():
        raise RuntimeError("未确认新调度，请运行 doctor")


def install():
    safe_dirs()
    if matches() and SOCK.is_socket():
        return
    if any(os.path.lexists(p) for p in (BIN, PLIST, SOCK, LEASE)):
        raise RuntimeError("Existing helper or lease detected. Will not overwrite.")
    if SOURCE.is_symlink() or not SOURCE.is_file():
        raise RuntimeError("Run ./build.sh first")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", SOURCE], check=True)
    if str(SOCK).encode() not in SOURCE.read_bytes():
        raise RuntimeError("Rebuild guard for this login UID")
    with tempfile.TemporaryDirectory(prefix="magsafeai-") as tmp:
        td = Path(tmp)
        binary = td / "guard"
        binary.write_bytes(SOURCE.read_bytes())
        config = td / "guard.plist"
        config.write_bytes(manifest())
        subprocess.run(["/usr/bin/plutil", "-lint", config], check=True, stdout=subprocess.DEVNULL)
        # Root copies to a root-only staging directory and verifies both files
        # against the bytes authorized before either is installed or executed.
        script = f"""set -eu
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
for p in {BIN} {PLIST} {SOCK} {LEASE}; do test ! -e "$p" && test ! -L "$p" || exit 73; done
d=$(/usr/bin/mktemp -d /Library/PrivilegedHelperTools/.magsafeai.XXXXXXXX)
trap '/bin/rm -f "$d/guard" "$d/guard.plist"; /bin/rmdir "$d"' EXIT
/usr/bin/install -m 0555 -o root -g wheel {shlex.quote(str(binary))} "$d/guard"
/usr/bin/install -m 0644 -o root -g wheel {shlex.quote(str(config))} "$d/guard.plist"
test "$(/usr/bin/shasum -a 256 "$d/guard" | /usr/bin/cut -d " " -f1)" = {digest(binary)}
test "$(/usr/bin/shasum -a 256 "$d/guard.plist" | /usr/bin/cut -d " " -f1)" = {digest(config)}
/usr/bin/codesign --verify --strict "$d/guard"
/usr/bin/plutil -lint "$d/guard.plist" >/dev/null
/bin/ln "$d/guard" {BIN}
if ! /bin/ln "$d/guard.plist" {PLIST}; then /bin/rm -f {BIN}; exit 73; fi
if ! /bin/launchctl bootstrap system {PLIST}; then /bin/rm -f {PLIST} {BIN}; exit 71; fi"""
        admin(script, "安装")
    for _ in range(50):
        if SOCK.is_socket() and matches():
            return
        time.sleep(0.1)
    raise RuntimeError("安装后未检测到助手套接字，请先运行 doctor")


def uninstall():
    safe_dirs()
    if not any(os.path.lexists(p) for p in (BIN, PLIST, SOCK, LEASE)):
        return
    if not matches():
        raise RuntimeError("助手或清单已变化，禁止删除未知版本。请用匹配的安装副本卸载。")
    script = f"""set -eu
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
test "$(/usr/bin/shasum -a 256 {BIN} | /usr/bin/cut -d " " -f1)" = {digest(BIN)}
test "$(/usr/bin/shasum -a 256 {PLIST} | /usr/bin/cut -d " " -f1)" = {digest(PLIST)}
if /bin/launchctl print system/{LABEL} >/dev/null 2>&1; then /bin/launchctl bootout system/{LABEL}; fi
for n in 1 2 3 4 5 6 7 8; do if test ! -S {SOCK}; then break; fi; /bin/sleep 1; done
if test -s {LEASE}; then /bin/launchctl bootstrap system {PLIST}; exit 75; fi
/bin/rm -f {PLIST} {BIN} {SOCK} {LEASE}"""
    admin(script, "卸载")
    if any(os.path.lexists(p) for p in (PLIST, BIN, SOCK, LEASE)):
        raise RuntimeError("卸载不完整")


if __name__ == "__main__":
    if sys.argv[1:] == ["install"]:
        install()
    elif sys.argv[1:] == ["uninstall"]:
        uninstall()
    else:
        raise SystemExit("install | uninstall")
