# MagSafeAI

[简体中文](README.zh-CN.md) · [Interactive light guide](https://a-very-long-name.github.io/MagSafeAI/) · [Configuration](config.json) · [Source](magai/)

**Glance at your charging cable to see when a task needs you.** MagSafeAI turns the light on a MacBook’s MagSafe 3 connector into a local indicator for ChatGPT, Work and Codex. Start a task, switch conversations or move to another app. The indicator follows the original task while the desktop app keeps reporting it.

Version **2.6.6** · Experimental macOS utility · Build from source · Chinese command-line messages

## Reading the light

The first applicable row wins across all conversations. A result stays unread until you focus the matching conversation. Opening an unrelated chat leaves it alone.

| Signal | What it means |
|:--|:--|
| <img width="240" src="docs/assets/waiting.gif" alt="Amber blinking evenly, 200 ms on and 200 ms off"> | **Waiting for you** · Fast amber<br>A question card, approval or required input is pending. This includes questions that let the task continue. The light repeats every 400 ms until all such alerts clear. |
| <img width="240" src="docs/assets/failed.gif" alt="Two amber flashes followed by a longer gap"> | **Failed** · Double amber<br>The entire turn explicitly failed. Two 200 ms pulses are separated by 170 ms, followed by an 800 ms pause. A retried tool call or a cancellation alone does not trigger this signal. |
| <img width="240" src="docs/assets/running.gif" alt="Slow amber blink governed by the connector"> | **Working** · Slow amber<br>A request is starting, generating a response or using a tool. The default uses the connector’s own clock. The illustrated one-second half-cycle is approximate. |
| <img width="240" src="docs/assets/completed.gif" alt="The green light dims and returns every 1.25 seconds"> | **Ready to review** · Breathing green<br>A task completed, or a merged chat ended with a new result. The controller holds green for 1,120 ms and dips for 130 ms, repeating until viewed. The connector supplies the fade. |
| <img width="240" src="docs/assets/idle.gif" alt="Steady green as one possible system charging indication"> | **Idle** · System charging light<br>MagSafeAI releases control. macOS chooses the color based on charging. Steady green is one example. |

The illustrations are simulations. The bar below each connector shows when the light is on, and the marker tracks time. Physical brightness, hardware timing and scheduling can vary. The [interactive guide](https://a-very-long-name.github.io/MagSafeAI/#demo) shows one signal at a time and supports still images.

<details>
<summary>View the other light patterns and mode names</summary>

| Example | Use |
|:--|:--|
| [Steady amber](docs/assets/orange.gif) · [Steady green](docs/assets/idle.gif) · [Off](docs/assets/off.gif) | `orange`, `green` and `off` hold a fixed value. `auto` hands control back to macOS. |
| [Slow green](docs/assets/green-slow.gif) · [Slow amber](docs/assets/running.gif) | `green_slow` and `orange_slow_software` use configurable periods. The default `orange_slow` uses firmware timing. |
| [Fast amber](docs/assets/waiting.gif) · [Burst interval](docs/assets/burst-envelope.gif) | `orange_fast_software` is the default question signal. Native `orange_fast` varies by connector. The `orange_burst` preview shows the 560 ms hardware window and 800 ms pause. Firmware controls any pulses inside the window. |
| [Green breathing](docs/assets/completed.gif) · [Double amber](docs/assets/failed.gif) | `green_breathe` and `double` are the defaults for results and failures. |

</details>

## Build and check

Use a MagSafe 3 MacBook, Apple Command Line Tools and Python 3.10 or newer. Run the following as your normal login user. The build targets the local architecture and user ID, uses ad hoc signing and requires no third-party Python packages. Compatibility is limited to tested Apple silicon hardware and desktop event formats. A USB-C power connection has no MagSafe light.

```sh
git clone https://github.com/A-Very-Long-Name/MagSafeAI.git
cd MagSafeAI
./build.sh
python3 -B -m unittest discover -s tests -v
python3 -B tests/live_offline.py --isolated
```

The tests above use synthetic fixtures and simulated hardware. They cannot establish that a different cable, desktop release or cloud task produces the expected events. The public repository excludes machine-specific binaries, chat history and hardware test records.

### Choose an installation

**Use the physical light.** Review the [native helper](native/guard.c) and [installation code](magai/privileged.py) first. Hardware access relies on the private ACLC interface. macOS asks for administrator approval to install a dedicated helper. Avoid using another LED controller at the same time.

```sh
./magsafe-ai install
./magsafe-ai doctor
./magsafe-ai status
```

**Observe tasks only.** On a fresh install, use `./magsafe-ai install --observe-only` in place of the regular install. It saves `hardware=false` and skips installing the helper. To enable hardware later, run `./magsafe-ai config`, set `hardware` to `true` in the active JSON file and run `./magsafe-ai install` again.

The user agent starts at login. You can close Terminal. Keep the desktop app running in the background. To verify the setup, send a request in conversation A and switch to B while it runs. When an unread result arrives, focus B first, then A. The green signal should clear only for A, subject to any higher-priority task.

### Optional question card detection

Some merged ChatGPT / Work cards exist only in the desktop interface. The optional **MagSafeAI Cards** reader is off on a fresh install.

1. Run `./magsafe-ai cards authorize`.
2. In System Settings → Privacy & Security → Accessibility, enable **MagSafeAI Cards**. Terminal and Python do not need this permission.
3. Run `./magsafe-ai cards on`. Use `cards off` to stop the reader and remove its permission in System Settings if desired. A rebuild can require a new grant.

A card may be missed until it appears in an accessible window with a recognizable conversation. Switching away preserves a detected card. When the app closes a card without recording an answer, the reader can clear a single known card after confirming its disappearance and the normal composer twice in the focused conversation. Uncertain or multiple cards may stay pending. Check the short ID in `status` before using `ack-card`. This dismisses one local alert without answering, skipping or approving anything in the app.

## Everyday commands

Run these from the checkout, or open [管理指示灯.command](管理指示灯.command) for a Chinese menu. The installed CLI is also at `~/Library/Application Support/MagSafeAI/v2/app/magsafe-ai`.

| Command after `./magsafe-ai` | Effect |
|:--|:--|
| `status --recent`, `doctor --json` | Inspect tasks, card IDs, power, source health, the agent and helper. |
| `reset`, `enable` | Give the light back to the system and stay paused, or resume control. |
| `stop`, `start`, `restart` | Manage the user agent. Pausing the light alone keeps tracking tasks. |
| `autostart off`, `autostart on` | Change login behavior. |
| `source codex off`, `source codex on` | Toggle one source. Available keys are `codex`, `work` and `chatgpt`. |
| `seen TURN`, `ack-card ID` | Mark one result viewed, or dismiss one known card alert locally. Replace the placeholder with the identifier from `status`. |
| `config`, `reload`, `logs -n 50` | Locate the active settings, validate changes and inspect recent local diagnostics. |
| `test alerts`, `test failed --seconds 16.44` | **Physical preview** of a question, continued work and failure, or repeated double flashes. A real alert may interrupt it. |
| `uninstall` | Remove the agent, local configuration, task state, logs and helper. Back up any settings you want first. The checkout stays in place. |

## Behavior and limitations

- **Merged chats.** ChatGPT and Work can share a conversation route. A matching end signal and a new history entry can establish a result without an explicit success flag. The default `merged_result` setting, `notify`, shows green and labels it “结果待查看” (result to review). Select `strict` for explicit completions only. Unconfirmed states never count as success.
- **Slow amber after a reply.** Some plain chats retain a submission ID after a reply. If this is the only evidence, the light yields after `prompt_only_seconds` (default 120, configurable from 15 to 3600). It may yield as early as 15 seconds after submission if an existing conversation has a newer revision and no asynchronous status. The turn stays unconfirmed. A long reply with no progress events can therefore go dark early. A matching progress event restores the indication. Confirmed execution, pending cards and unread results have no such time limit.
- **Focus.** The default `view_policy` is `focused`. Return to the correct conversation in the active window. Ambiguous window ownership can leave an alert pending. The newest visible conversation never substitutes for a different running task.
- **Availability.** App updates may change local database layouts, event names and card controls. Tracking may be incomplete during sleep, after a full app exit or when a cloud task has no local events. Multiple windows, reboot recovery and different hardware need separate verification.
- **Configuration.** Edit `~/Library/Application Support/MagSafeAI/v2/config.json`. The repository’s [config.json](config.json) is the default template. Use `reset` if behavior is unexpected. An existing helper with an unrecognized version is preserved. Use the matching checkout for removal before replacing it.

## What runs on your Mac

The [user agent](magai/service.py) correlates [desktop events](magai/desktop.py) with [read-only local queries](magai/sources.py). [Task state](magai/model.py) and [light timing](magai/lamp.py) are separate. Local state includes conversation and turn IDs for recovery. Diagnostic logs use short identifiers. Keep the state directory private. The runtime sends no chat data to a server.

Accessibility is a broad system permission. The optional [card reader](native/cards.m) limits itself to app controls and route metadata. It checks structure and fixed UI markers without collecting question or answer text, clicking buttons or entering text.

The privileged helper receives local requests from the installing account. Other processes under that user may also access it. The [device layer](native/device.c) restricts LED writes to `00`, `01`, `03`, `04`, `06` and `07`. It exposes no charging controls, stores no administrator password and makes no sudoers changes. The helper attempts to restore automatic control on disconnect or lease expiry. A hardware fault can still prevent recovery.

## Rebuild the illustrations

The [original connector drawing](docs/assets/connector.svg) and [renderer](tools/generate-gifs.cjs) use the default timings. The drawing takes visual cues from [Apple’s MagSafe 3 photos](https://www.apple.com/newsroom/2021/10/apple-unveils-game-changing-macbook-pro/) and [Austin Mann’s close-ups](https://www.austinmann.com/trek/macbook-pro-m1-max-for-photographers). No product photographs are embedded.

Optional development tools are Node.js, npm and FFmpeg with ffprobe. Run `npm ci --prefix tools --ignore-scripts`, `npm run --prefix tools render` and `npm run --prefix tools verify`. The verifier decodes the GIFs and checks each frame’s lamp color, delay, cycle and loop count. The [English](docs/index.html) and [Chinese](docs/zh/index.html) pages use plain HTML, CSS and JavaScript.

MagSafeAI is an independent project with no affiliation to Apple or OpenAI.
