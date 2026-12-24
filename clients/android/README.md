# agents deck: tablet and Mac panel

The deck from the desk panel, full screen on an Android tablet (a kiosk, its
home screen) and on the Mac (the **Agents Panel** app), with Claude's usage on
the left and the Mac's load on the right. One Flutter app for both, drawn with
[`clients/flutter/agents_ui`](../flutter/agents_ui).

## What it adds to the deck

- **New agent**: tap a free cell for the folders of `~/projetos` (with search);
  tap one and Claude starts there (`agentctl new`); **+** up right makes a new
  folder there first (a new project). **Hold** a free cell to
  *continue a session*: a folder's conversations, a detail with the last prompt
  and reply, and Continue (`agentctl resume`). Its search also looks through
  every conversation (titles and what was said, accents aside) and lights up
  where the words were.
- **Inventory pages**: real pages under the deck, a new empty page once the last
  one fills up, and agents shift over when one leaves (no holes, page by page). Drag a
  tile onto a page's bar (or to a side of the screen and hold) to take it to
  another page.
- **Accounts**: squares above the usage on the left, one per Claude account
  (agentctl's) and one for Codex (ChatGPT). Tap one: new agents run in it
  and the panel shows its limits (Codex: the week and 5 hours). Hold one to
  log it in again; **+** logs in a new Claude account (`~/.claude-N`, added
  to agentctl's accounts). The login opens in iTerm on the Mac, with the
  browser there, and the account turns on once it's in.
- **Chat** (the bubble beside back on an agent's page): the whole conversation,
  newest at the bottom, and a box to send it a message (typed in now, or queued
  until its turn ends).
- **Rename**: tap the agent's name; it goes through Claude's own `/rename`.
- **Stop** from the tablet (its certificate has the `act` scope), with a guard
  against the "sessions auto" ghost that could bring a stopped agent back.
- **Battery** of the device itself, a sound and a buzz on the tablet when an
  agent finishes, and on the Mac: **1-9** on the first nine tiles of the page as
  keyboard shortcuts.
- Agents opened from here go to iTerm2 **side by side** (like cmd-D, up to 4
  per tab, then a new tab).

## Pieces

| | |
|---|---|
| `lib/` | the app (tablet and Mac) |
| `tool/deck-extras.py` | the Mac-side service: `:7342` (TLS, paired devices) and `extras.sock` beside agentctl's socket (the Mac panel). Usage, CPU/memory/disk, projects, sessions, new/continue/stop/rename, chat. LaunchAgent `dev.raiget.agentsdeck-extras` |
| `tool/usb-link.sh` | keeps the tablet linked over USB (`adb reverse`), tells it the Mac's Wi-Fi address, keeps it landscape |
| `tool/side-by-side.py` | `claude lado`: an iTerm window with the deck's agents in columns |
| `tool/panel_icon.js` | the Agents Panel icon |
| `lib/tunnel.dart` | away from home: the deck through a Cloudflare Tunnel on the Mac |
| `tool/iphone.sh` | the app on an iPhone: install, and copy in the pairing, the Mac's address and the tunnel (what adb does for the tablet) |

## From anywhere (Cloudflare Tunnel)

USB first, then the Mac's Wi-Fi address, then the tunnel. A `cloudflared`
on the Mac (LaunchAgent `dev.raiget.agentsdeck-tunnel`, its token in
`~/.config/cloudflare/`) carries two hostnames as raw TCP (`tcp://` ingress)
to `:7341` (agentctl) and `:7342` (deck-extras). The app speaks the
`cloudflared access tcp` protocol itself (the bytes in WebSocket frames) through
a port on 127.0.0.1, and runs its usual TLS through it: the pairing
certificate and the Mac's pinned fingerprint end to end. Cloudflare only
relays encrypted bytes, and only paired devices get in.

The hostnames go in `tunnel.txt` (`deck-host,extras-host`): the `tunnel`
extra on the tablet (`am start … --es tunnel a,b`), `tool/iphone.sh tunnel
a,b` on the iPhone.

## iPhone

```sh
tool/iphone.sh install                       # build, sign (Xcode's team), install
agentctl pair iphone --bundle /tmp/iphone.json
tool/iphone.sh bundle /tmp/iphone.json       # copies it in, deletes the file
tool/iphone.sh host 192.168.0.104            # the Mac on the Wi-Fi (optional)
tool/iphone.sh tunnel deck.example.dev,deck-extras.example.dev
```

## Build

```sh
flutter build apk --release --target-platform android-arm64   # tablet
flutter build macos --release                                  # Agents Panel.app
```

The tile numbers on the Mac use PP Neue Machina Ultrabold, which is not in the
repository (a licensed font): put `PPNeueMachina-Ultrabold.otf` in `fonts/`
before building, or drop the `fonts:` entry from `pubspec.yaml`.

Or both plus the DMG: `tool/build-release.sh [out-dir]` (tests, APK, the
app, `Agents-Panel.dmg` with `dmg/`'s installer). On every push to `main`,
`.github/workflows/panel.yml` runs it on a self-hosted runner on the Mac
(label `agents-panel`, in `~/actions-runner/agents-panel`, a LaunchAgent) and
publishes a release with the DMG and the APK, keeping the last five.

### Windows 11 (x64)

Extract the full `Agents-Panel-Windows-x64.zip` and open `agents_panel.exe` while
your local `agentctl serve` is running under the same Windows account. The
bundle includes the Flutter files, `deck-extras.exe`, and the Visual C++ runtime
DLLs. Keep them together. Leave `deviceAddr` empty if you only use the panel
locally.

The panel reads the Windows daemon through its Unix socket using the Go
helper. The socket defaults to `%LOCALAPPDATA%\agents-deck\agentd.sock` and
respects `AGENTSTERM_HOME`. The helper reads CPU, memory and free disk through
Windows APIs. To show Claude limits, open the local web dashboard and enable
**Settings → Agents → Report usage from every Claude session**. Reopen the
Claude session if it was already running. The panel shows the next report
that Claude sends to the daemon.
The Windows panel can start Claude Code or Codex in a console and resume
saved Claude sessions. Install the corresponding CLI on PATH. The project
picker uses `AGENTS_PANEL_PROJECTS` when set and otherwise looks under
`projetos` or `Projects` in the Windows profile. Chat can send to an idle
Claude console when Claude reports the session and its process. Worked today
counts overlapping Claude conversation intervals once.

To build on Windows, install Flutter 3.50.1, Go and Visual Studio with the
**Desktop development with C++** workload. From the repository root, run
`./clients/android/tool/build-windows.ps1`. It checks the Windows socket against
an isolated demo and puts the complete ZIP in `dist/`. The **Agents Panel for
Windows** workflow runs the same build on a Windows runner.
