#!/bin/zsh
# A local menu for the installed service. No install, deletion or privilege prompts.
set -u
cd "${0:A:h}" || exit 1
run_cli() {
    ./magsafe-ai "$@"
}
if [[ "${1:-}" == "--status" ]]; then
    run_cli status
    exit $?
fi
while true; do
    printf '\n  MagSafeAI  ·  本机指示灯\n\n'
    run_cli status
    printf '\n  [1] 暂停并复位    [2] 启用自动控制   [3] 最近十轮\n'
    printf '  [4] 诊断          [5] 最近的日志     [6] 启动服务\n'
    printf '  [7] 停止服务      [8] 五种灯效测试   [9] 打开配置目录\n'
    printf '  [10] 模拟提问卡、等待回答、恢复工作和任务失败（约 35 秒）\n'
    printf '  [11] 单独模拟任务失败（橙色双闪，约 16 秒）\n'
    printf '  [回车] 刷新       [q] 退出菜单并保留后台服务\n\n'
    printf '  请选择  '
    IFS= read -r choice || exit 0
    case "$choice" in
        1) run_cli reset ;;
        2) run_cli enable && run_cli start ;;
        3) run_cli status --recent ;;
        4) run_cli doctor ;;
        5) run_cli logs -n 25 ;;
        6) run_cli start ;;
        7) run_cli stop ;;
        8) run_cli test all ;;
        9) /usr/bin/open -R "$HOME/Library/Application Support/MagSafeAI/v2/config.json" ;;
        10) run_cli test alerts ;;
        11) run_cli test failed --seconds 16.44 ;;
        q|Q) exit 0 ;;
        "") continue ;;
        *) printf '  请选择列出的数字或 q。\n' ;;
    esac
    printf '\n  按回车返回菜单  '
    IFS= read -r reply || exit 0
done
