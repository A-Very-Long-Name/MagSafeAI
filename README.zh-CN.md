# MagSafeAI

[English](README.md) · [交互式灯效指南](https://a-very-long-name.github.io/MagSafeAI/zh/) · [默认配置](config.json) · [源码](magai/)

**看一眼充电头，就知道任务是否需要你回来处理。** MagSafeAI 让 MacBook 的 MagSafe 3 指示灯显示 ChatGPT、Work 和 Codex 的任务状态。发出请求后可以切换会话，也可以去用其他应用。只要桌面应用继续提供对应任务的事件，指示灯就会跟着原任务变化。

**2.6.6** · 实验性 macOS 工具 · 从源码构建 · 中文命令行

## 怎么看灯

多个会话按表中顺序优先提示。出现未查看的结果后，需要回到对应会话并聚焦它的窗口。只打开其他会话，提示会保留。

| 灯光模拟 | 含义 |
|:--|:--|
| <img width="240" src="docs/assets/waiting.gif" alt="橙色快闪，亮灭各 200 毫秒"> | **需要回应 · 橙色快闪**<br>提问卡、审批或必填输入待处理。即使任务可以继续，提问卡也会触发提示。亮灭各 200 毫秒，持续到所有提示解除。 |
| <img width="240" src="docs/assets/failed.gif" alt="橙灯连闪两下，稍停后重复"> | **任务失败 · 橙色双闪**<br>整轮任务明确失败。亮 200 毫秒，灭 170 毫秒，再亮 200 毫秒，停 800 毫秒。单次工具报错、重试或取消不会触发双闪。 |
| <img width="240" src="docs/assets/running.gif" alt="接头固件控制的橙色慢闪"> | **执行中 · 橙色慢闪**<br>正在提交请求、生成回答或执行工具。默认由接头固件控制闪烁。图中亮灭各一秒，仅为示意。 |
| <img width="240" src="docs/assets/completed.gif" alt="绿灯每 1.25 秒渐暗渐亮一次"> | **有结果待查看 · 绿色呼吸**<br>任务明确完成，或合并聊天有结束信号和新增结果记录。每轮点亮 1,120 毫秒，短暂熄灭 130 毫秒，利用接头自身的过渡持续呼吸，直到查看。 |
| <img width="240" src="docs/assets/idle.gif" alt="系统充电灯，以绿色常亮为例"> | **空闲 · 系统接管**<br>程序交还灯控，macOS 根据充电状态决定显示什么颜色。图中以常绿为例。 |

动图为模拟效果。接头下方的色条表示亮灯时段，竖线表示当前进度。实际亮度、原生节奏和系统调度可能有差异。[交互式指南](https://a-very-long-name.github.io/MagSafeAI/zh/#demo)可以单独查看某种状态，也可以切到静帧。

<details>
<summary>其他灯效与配置名称</summary>

| 示例 | 对应设置 |
|:--|:--|
| [橙色常亮](docs/assets/orange.gif) · [绿色常亮](docs/assets/idle.gif) · [熄灭](docs/assets/off.gif) | `orange`、`green` 和 `off` 分别固定灯色或熄灭。`auto` 交还系统。 |
| [绿色慢闪](docs/assets/green-slow.gif) · [橙色慢闪](docs/assets/running.gif) | `green_slow` 和 `orange_slow_software` 可以调整节拍。默认的 `orange_slow` 由固件控制。 |
| [橙色快闪](docs/assets/waiting.gif) · [橙色分组区间](docs/assets/burst-envelope.gif) | 默认提问提示使用 `orange_fast_software`。原生 `orange_fast` 的效果因接头而异。`orange_burst` 动图只表示允许硬件闪烁的 560 毫秒和停顿的 800 毫秒，区间内的实际闪烁由固件决定。 |
| [绿灯呼吸](docs/assets/completed.gif) · [橙色双闪](docs/assets/failed.gif) | `green_breathe` 和 `double` 分别用于结果与失败提示。 |

</details>

## 构建与检查

需要配备 MagSafe 3 的 MacBook、Apple 命令行工具和 Python 3.10 或更新版本。请以日常登录账户执行。构建过程会适配本机架构和用户 ID，使用临时签名。运行时无需第三方 Python 包。兼容范围受已验证的 Apple 芯片硬件和桌面应用事件格式限制。仅用 USB-C 供电时没有 MagSafe 指示灯。

```sh
git clone https://github.com/A-Very-Long-Name/MagSafeAI.git
cd MagSafeAI
./build.sh
python3 -B -m unittest discover -s tests -v
python3 -B tests/live_offline.py --isolated
```

这两组测试使用合成数据和模拟硬件，不接管实体灯。它们无法证明其他型号、客户端版本和云端任务都能提供相同事件。公开仓库不包含本机二进制、聊天历史或实机测试记录。

### 选择安装方式

**使用实体灯。** 请先查看[原生助手](native/guard.c)和[安装逻辑](magai/privileged.py)。硬件控制依赖非公开的 ACLC 接口。macOS 会要求管理员确认安装专用助手。避免同时运行其他灯控程序。

```sh
./magsafe-ai install
./magsafe-ai doctor
./magsafe-ai status
```

**仅观察任务。** 全新安装时，可用 `./magsafe-ai install --observe-only` 替代常规安装。它会保存 `hardware=false`，跳过特权助手。之后如果要控制实体灯，先用 `./magsafe-ai config` 查看配置位置，将生效文件里的 `hardware` 改为 `true`，再执行 `./magsafe-ai install`。

安装后用户服务随登录启动，可以关闭终端。请保持桌面应用在后台运行。建议在会话 A 发送一项任务，尚未结束时切到 B。出现未读结果后，先聚焦 B，再回到 A。在没有更高优先级提示的情况下，只有回到 A 才会解除它的绿灯。

### 可选的提问卡识别

部分 ChatGPT / Work 合并会话的提问卡只出现在桌面界面里。全新安装默认关闭 **MagSafeAI Cards**。

1. 运行 `./magsafe-ai cards authorize`。
2. 在「系统设置 → 隐私与安全性 → 辅助功能」中开启 **MagSafeAI Cards**。终端和 Python 都不需要这个权限。
3. 运行 `./magsafe-ai cards on`。关闭时用 `cards off`，也可以再到系统设置里撤回授权。重新构建后可能需要重新授权。

如果卡片一直没有出现在可访问且能识别会话的窗口里，可能漏报。已识别的卡片不会因为切走就自动消失。遇到跳过后只收起面板、没有答复记录的情况，若只有一张归属明确的卡，程序会在对应会话前台连续两次确认卡片消失、普通输入框恢复，再解除提示。多卡归属不清时会保留提示。可用 `status` 查看短编号，核实后用 `ack-card` 单独消除一张卡的本地灯光提示。它不会在应用里代答、跳过或审批。

## 常用操作

在项目目录执行，也可打开[管理指示灯.command](管理指示灯.command)使用中文菜单。安装后的命令行入口位于 `~/Library/Application Support/MagSafeAI/v2/app/magsafe-ai`。

| 接在 `./magsafe-ai` 后面的参数 | 用途 |
|:--|:--|
| `status --recent`、`doctor --json` | 核对任务、卡片编号、供电、来源、用户服务和助手。 |
| `reset`、`enable` | 交还系统并保持暂停，或恢复控制。 |
| `stop`、`start`、`restart` | 管理用户服务。只暂停灯控时仍会跟踪任务。 |
| `autostart off`、`autostart on` | 设置是否登录启动。 |
| `source codex off`、`source codex on` | 控制单个来源，可选 `codex`、`work` 和 `chatgpt`。 |
| `seen TURN`、`ack-card ID` | 将一轮结果标为已查看，或单独解除一张已核实的卡片提示。用 `status` 中的编号替换占位符。 |
| `config`、`reload`、`logs -n 50` | 查看配置位置、校验改动和查看最近的本地诊断。 |
| `test alerts`、`test failed --seconds 16.44` | **实体灯模拟**提问、继续工作和失败，或单独测试失败双闪。真实提示可能提前结束模拟。 |
| `uninstall` | 移除用户服务、本地配置、状态、日志和专用助手。需要保留的设置请事先备份。源码目录保留。 |

## 运行边界

- **合并聊天。** ChatGPT 和 Work 可以共用一条会话路径。如果只收到同一轮结束和新增历史记录，不能断定任务一定成功。`merged_result` 默认设为 `notify`，此时亮绿灯并标为“结果待查看”。设为 `strict` 则只为明确完成的任务亮绿灯。证据不足的状态不会当作成功。
- **回答后仍在慢闪。** 部分普通聊天在回答结束后仍保留发送标识。若只有这一项证据，工作灯默认显示 120 秒，`prompt_only_seconds` 可设为 15–3600 秒的整数。若已有会话在发送后更新了记录，且没有异步任务标记，最早在提交 15 秒后让出工作灯。这一轮仍为未确认。只留下发送标识的长回答可能提前停止慢闪，收到对应的生成事件后会恢复。已确认的运行、待答卡片和未读结果均不受此时限影响。
- **查看结果。** 默认的 `view_policy` 是 `focused`。需要在活动窗口打开正确会话。窗口归属不明时，提示可能保留。切到别的会话不会替换正在执行的任务。
- **事件可用性。** 客户端更新可能改变数据库结构、事件名称或提问控件。睡眠、完全退出应用或云端任务没有本地事件时，追踪可能不完整。多窗口、重启恢复及不同硬件需单独验证。
- **配置。** 编辑 `~/Library/Application Support/MagSafeAI/v2/config.json`。仓库里的 [config.json](config.json) 是默认模板。出现意外时先执行 `reset`。安装器会保留无法识别的旧助手，需要先用匹配版本移除再替换。

## 本地数据与权限

[用户服务](magai/service.py)根据[桌面事件](magai/desktop.py)和[本地只读查询](magai/sources.py)关联任务。[任务判断](magai/model.py)和[灯效计时](magai/lamp.py)彼此独立。本地状态文件为恢复任务保留会话与轮次 ID，诊断日志使用短编号。请勿公开状态目录。运行时不会向服务器发送聊天数据。

辅助功能是范围较大的系统权限。可选的[提问卡观察器](native/cards.m)只检查目标应用的控件结构、路由和固定界面标记，不收集题目或答案正文，不点击按钮，也不输入文字。

特权助手接受安装账户发出的本地请求，同账户下的其他进程也可能访问它。[设备层](native/device.c)只允许写入 `00`、`01`、`03`、`04`、`06` 和 `07` 六种灯控值。没有充电控制接口，不保存管理员密码，不修改 sudoers。连接中断或租期到期后，助手会尝试恢复系统控制。硬件故障仍可能影响复位。

## 重建模拟图

[接头原图](docs/assets/connector.svg)和[动画生成器](tools/generate-gifs.cjs)按默认配置绘制。外形参考 [Apple 官方 MagSafe 3 图片](https://www.apple.com/newsroom/2021/10/apple-unveils-game-changing-macbook-pro/)和 [Austin Mann 实拍近景](https://www.austinmann.com/trek/macbook-pro-m1-max-for-photographers)，页面没有嵌入产品照片。

如需重新生成，可在开发环境准备 Node.js、npm 和带 ffprobe 的 FFmpeg。依次执行 `npm ci --prefix tools --ignore-scripts`、`npm run --prefix tools render`、`npm run --prefix tools verify`。校验程序会解码每张 GIF，检查逐帧灯色、时长、周期和循环设置。[英文页](docs/index.html)和[中文页](docs/zh/index.html)只用 HTML、CSS 与 JavaScript。

MagSafeAI 是独立项目，与 Apple 和 OpenAI 无隶属关系。
