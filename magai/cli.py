"""Human-readable CLI, stable JSON on request. No root invocation needed."""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import config as cfg
from . import diagnostics, install, privileged
from .control import call, optional
from .exercise import exercise, follow_demo
from .lamp import MODES, STATES, Guard

NAMES = {
    "idle": "空闲",
    "running": "运行中",
    "starting": "正在提交",
    "finishing": "正在接收结果",
    "waiting": "等待用户",
    "failed": "失败",
    "completed": "完成",
    "result": "结果待查看",
    "unknown": "状态未确认",
    "cancelled": "已取消",
    "interrupted": "中断",
    "superseded": "已换轮",
    "ended": "已结束",
}
SOURCES = {"chatgpt": "独立聊天兼容", "work": "合并聊天 / Work", "codex": "Codex"}
REASONS = {
    "active": "自动控制",
    "startup": "正在启动",
    "manual": "手测中",
    "paused": "已暂停",
    "observe-only": "仅监听",
    "observer-down": "等待观察数据",
    "sleep": "睡眠中",
    "detached": "未确认供电连接",
    "no-source": "没有可靠来源",
}
MODES_ZH = {
    "auto": "系统接管",
    "orange_slow": "橙慢闪",
    "orange_fast": "橙快闪",
    "green_slow": "绿慢闪",
    "green_breathe": "绿灯呼吸（近似）",
    "double": "软件橙双闪",
    "orange_burst": "原生橙快闪分组（双闪）",
    "off": "熄灭",
    "green": "绿常亮",
    "orange": "橙常亮",
    "orange_slow_software": "软件橙慢闪",
    "orange_fast_software": "软件橙快闪",
}


def on(x):
    return "开" if x else "关"


def at(x):
    return datetime.fromtimestamp(x).strftime("%m-%d %H:%M:%S") if x else "—"


def show_status(d, as_json=False, recent=False):
    if not d:
        d = dict(agent="stopped", installed=install.owned(), autostart=cfg.PLIST.exists())
    if as_json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    if d.get("agent") != "running":
        print("用户服务未运行。安装", on(d.get("installed")), "  登录项", on(d.get("autostart")))
        return
    print(
        f"MagSafeAI {d['build']}  PID {d['pid']}  启动于 {at(d['started'])}  自动控制 {on(d['enabled'])}  登录启动 {on(d['autostart'])}"
    )
    print("来源  " + "   ".join(SOURCES[k] + " " + on(v) for k, v in d["sources"].items()))
    print(
        "桌面进程",
        d["desktop_pid"] or "未运行",
        " 活动会话",
        d.get("focus") or "未确认",
        " 事件监听",
        on(d["fsevents"]),
        " 数据",
        ", ".join(k + " " + ("可用" if v else "不可用") for k, v in d["available"].items()),
    )
    print(
        "MagSafe 3",
        {1: "已连接", 0: "未连接"}.get(d["magsafe"], "未知"),
        " 助手接口",
        on(d["helper_socket"]),
    )
    reader = d.get("card_reader", {})
    if reader.get("enabled"):
        print(
            "合并提问卡识别",
            {True: "已授权", False: "等待辅助功能授权", None: "连接中"}.get(reader.get("trusted")),
            "窗口采样",
            reader.get("samples", 0),
        )
    lamp = d["lamp"]
    if not d.get("observer_ready", True):
        print("等待新的窗口、电源和任务数据，已暂停自动显示")
    if lamp.get("stale_connections") or d.get("slow_stages"):
        print(
            "本次运行  丢弃超时连接",
            lamp.get("stale_connections", 0),
            " 慢操作",
            d.get("slow_stages", 0),
        )
    label = NAMES[lamp["logical"]]
    if d.get("demo"):
        label = "模拟 · " + d["demo"]["label"]
    elif lamp.get("notice") == "question":
        label = f"等待回答 · 待处理提问卡 {d.get('pending_cards', 0)}"
    if lamp["logical"] == "completed" and any(
        t["status"] == "result" and t["unread"] for t in d["tasks"]
    ):
        label = "结果待查看"
    mode = MODES_ZH.get(lamp["mode"], lamp["mode"])
    reason = REASONS.get(lamp["reason"], lamp["reason"])
    pending = lamp.get("pending", False)
    if pending or lamp["reason"] == "manual":
        mode = "目标 " + mode if pending else "自动显示已让出"
    print(
        f"状态  {label}  {mode}  {reason}  连接占用 {on(lamp['connected'])}  最近 ACLC {lamp['aclc'] or '—'} ({at(lamp['sample_at'])})"
    )
    if pending:
        print("等待控制器确认，距重试约", lamp["retry_seconds"], "秒")
    c = d["counts"]
    print(
        f"任务  运行 {c['running']}  阻塞 {c['waiting']}  待答卡片 {d.get('pending_cards', 0)}  未查看 {c['unread']}  未确认 {c['unknown']}"
    )
    for t in d["recent" if recent else "tasks"]:
        label = NAMES.get(t["status"], t["status"])
        if t["status"] == "result" and t["seen"]:
            label = "结果已查看"
        if t["status"] == "unknown" and t["evidence"] in ("prompt-only", "prompt-catalog-only"):
            label = "仅确认发送，已让出工作灯"
        print(
            " ",
            at(t["changed"]),
            t["source"] + "/" + t["via"],
            "会话",
            t["session"],
            "轮次",
            t["turn"],
            label,
            "未读" if t["unread"] else "",
            t["phase"] or t["evidence"],
            f"待答卡片 {t['pending_cards']}" if t.get("pending_cards") else "",
        )
        for item in t.get("local_cards", []):
            print("    本地提问卡", item["id"], at(item["created"]))
    if d.get("settings_error"):
        print("配置错误，保留有效设置", d["settings_error"])
    if lamp["error"]:
        print("灯控异常", lamp["error"])
    if d["source_errors"]:
        print("数据异常", d["source_errors"])


def show_doctor(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for key, value in report.items():
            if key in ("agent", "issues"):
                continue
            if type(value) is bool:
                value = "正常" if value else "未通过 / 未启用"
            print(f"{key:20}", str(value))
        show_status(report.get("agent"))
        issues = report["issues"]
        print(
            "需检查 " + ", ".join(issues) if issues else "必需接口检查通过。当前读数和状态见上方。"
        )
    return int(bool(report["issues"]))


def options():
    p = argparse.ArgumentParser(prog="magsafe-ai", description="本机 MagSafe 3 任务指示灯")
    p.add_argument("--version", action="version", version=cfg.BUILD)
    cmd = p.add_subparsers(dest="action", required=True)
    cmd.add_parser("install", help="安装并启动").add_argument(
        "--observe-only", action="store_true", help="仅监听，不装助手"
    )
    cmd.add_parser("uninstall", help="卸载本插件").add_argument(
        "--keep-helper", action="store_true", help="只移除用户服务，保留系统助手"
    )
    for name, desc in [
        ("start", "启动"),
        ("stop", "停止至下次登录"),
        ("restart", "安全重启"),
        ("enable", "恢复控制"),
        ("disable", "暂停控制"),
        ("reset", "强制复位并保持暂停"),
        ("reload", "验证并重载配置"),
        ("config", "显示生效配置和位置"),
    ]:
        cmd.add_parser(name, help=desc)
    for name in ("status", "doctor"):
        c = cmd.add_parser(name, help="查看状态" if name == "status" else "只读诊断")
        c.add_argument("--json", action="store_true")
        if name == "status":
            c.add_argument("--recent", action="store_true")
    cmd.add_parser("scheduling", help="仅调整专用灯控助手的调度等级，需管理员验证").add_argument(
        "profile", choices=("standard", "background")
    )
    cmd.add_parser("cards", help="可选的本机窗口提问卡识别").add_argument(
        "value", choices=["on", "off", "authorize"]
    )
    c = cmd.add_parser("source", help="各来源开关")
    c.add_argument("name", choices=sorted(SOURCES))
    c.add_argument("value", choices=["on", "off"])
    cmd.add_parser("autostart", help="下次登录自动启动").add_argument(
        "value", choices=["on", "off"]
    )
    cmd.add_parser("seen", help="手动确认 status 显示的一个轮次").add_argument("turn")
    cmd.add_parser("ack-card", help="只解除一张本地提问卡的灯光提示，不代答、不审批").add_argument(
        "id"
    )
    c = cmd.add_parser("logs", help="本地轮转日志")
    c.add_argument("-n", "--lines", type=int, default=60)
    c.add_argument("-f", "--follow", action="store_true")
    c = cmd.add_parser("test", help="模拟任务状态或手动校验灯效")
    c.add_argument(
        "mode",
        nargs="?",
        default="all",
        choices=sorted(MODES | set(STATES) | {"idle", "all", "full", "alerts", "question"}),
        help="alerts 模拟提问卡、等待回答、恢复工作与整轮失败。all 手测五种状态，full 八段校灯",
    )
    c.add_argument("--seconds", type=float, default=6)
    return p.parse_args()


def change(a):
    try:
        data = cfg.read()
    except (ValueError, FileNotFoundError):
        if a.action != "reset":
            raise
        # Emergency release also works with a damaged configuration. Preserve
        # the damaged file for the owner and leave automatic control paused.
        if cfg.CONFIG.exists():
            if not cfg.CONFIG.is_file() or cfg.CONFIG.is_symlink():
                raise
            import time

            saved = cfg.DATA / ("config-invalid-" + str(time.time_ns()) + ".json")
            cfg.CONFIG.rename(saved)
            print("原配置无法解析，已保留于", saved)
        data = dict(cfg.DEFAULT, autostart=cfg.PLIST.exists(), enabled=False)
    if a.action in ("enable", "disable", "reset"):
        data["enabled"] = a.action == "enable"
    if a.action == "autostart":
        data["autostart"] = a.value == "on"
    if a.action == "cards":
        data["card_accessibility"] = a.value == "on"
    if a.action == "source":
        data["sources"][a.name] = a.value == "on"
    cfg.validate(data)
    if a.action != "reload":
        cfg.atomic(cfg.CONFIG, data, True)
    if a.action in ("autostart", "reload"):
        install.write_agent_manifest(data["autostart"])
    if a.action != "reset":
        optional("reload")
    if a.action == "cards" and a.value == "on":
        optional("refresh-cards")
    return data


def test(a):
    if not 1 <= a.seconds <= 120:
        raise RuntimeError("手测时长应为 1–120 秒")
    cfgdata = cfg.read() if cfg.CONFIG.exists() else cfg.DEFAULT
    if not cfgdata["hardware"]:
        raise RuntimeError("已设置仅观察模式")
    if a.mode in ("alerts", "question", *STATES) and optional("status"):
        if a.mode == "alerts":
            return follow_demo(call)
        state = "waiting" if a.mode == "question" else a.mode
        return follow_demo(call, state, a.seconds)
    acquired = optional("acquire-test", seconds=max(55, a.seconds + 15))
    try:
        exercise(
            cfgdata, None if a.mode in ("all", "full") else a.mode, a.seconds, a.mode == "full"
        )
    finally:
        if acquired:
            optional("release-test")


def execute(a):
    op = a.action
    if op == "doctor":
        return show_doctor(diagnostics.inspect(), a.json)
    if op == "status":
        show_status(optional(), a.json, a.recent)
    elif op == "config":
        print(cfg.CONFIG)
        print(
            json.dumps(
                cfg.read() if cfg.CONFIG.exists() else cfg.DEFAULT, ensure_ascii=False, indent=2
            )
        )
    elif op == "logs":
        if not 1 <= a.lines <= 10000:
            raise RuntimeError("日志行数应为 1–10000")
        os.execv(
            "/usr/bin/tail",
            ["tail", "-n", str(a.lines)] + (["-F"] if a.follow else []) + [str(cfg.LOGFILE)],
        )
    elif op == "cards" and a.value == "authorize":
        from .cards import authorize

        install.validate_data()
        authorize()
        print("请仅向 MagSafeAI Cards 授权辅助功能。识别开关可用 cards on / cards off 控制。")
    elif op == "scheduling":
        with install.locked():
            new = a.profile.title()
            if privileged.guard_schedule() != new:
                s = optional()
                if s and (s.get("pending_cards") or s["counts"]["waiting"] or s.get("demo")):
                    raise RuntimeError("请先处理提问或等待灯效测试结束")
                acquired = s and optional("acquire-test", seconds=120, timeout=9)
                try:
                    privileged.set_guard_schedule(new)
                finally:
                    if acquired:
                        optional("release-test", timeout=9)
            print("灯控助手调度", privileged.guard_schedule())
    elif op == "install":
        show_status(install.install(a.observe_only))
    elif op == "uninstall":
        remains = install.uninstall(a.keep_helper)
        print("用户服务已移除。" if a.keep_helper else "本插件的用户服务与系统助手已移除。")
        if remains:
            print("保留目录中不属于本插件的文件", len(remains))
    elif op in ("start", "stop", "restart"):
        with install.locked():
            if op in ("stop", "restart"):
                install.stop()
            if op == "stop":
                print("用户服务已停止。下次登录按自动启动设置执行。")
            else:
                show_status(install.start())
    elif op == "test":
        test(a)
    elif op == "ack-card":
        call("ack-card", id=a.id)
        print("已解除本地卡片灯光提示", a.id)
    elif op == "seen":
        call("seen", id=a.turn)
        print("已确认轮次", a.turn)
    elif op == "reset":
        if cfg.DATA.exists():
            with install.locked():
                change(a)
        if optional("reset") is None:
            Guard().release(True)
        print("ACLC 已复位。执行 enable 恢复自动控制。")
    else:
        with install.locked():
            change(a)
        show_status(optional())
    return 0


def main():
    try:
        if sys.argv[1:] == ["_check"]:
            from . import service

            cfg.validate(cfg.DEFAULT)
            install.agent_bytes()
            return 0
        if sys.argv[1:] == ["_serve"]:
            from . import service

            install.validate_data()
            return service.main()
        install.require_user()
        return execute(options())
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        if isinstance(e, subprocess.CalledProcessError):
            print("命令未成功", Path(e.cmd[0]).name, "返回值", e.returncode, file=sys.stderr)
        else:
            print("MagSafeAI", e, file=sys.stderr)
        return 1
