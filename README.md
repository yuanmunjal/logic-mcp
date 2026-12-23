<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/logicmcp-dark.svg">
  <img alt="logic-mcp" src="./assets/logicmcp-light.svg" width="100%">
</picture>

An MCP server that lets Claude work inside **Logic Pro** on a Mac: press play, move faders, set plugin values, write MIDI, and read back what Logic is doing.

Built and used with Logic Pro 11.0.1.

## Install

You need macOS, Logic Pro, Python 3.10 or later, and the Xcode command line tools.

```bash
git clone https://github.com/yuanmunjal/logic-mcp.git
cd logic-mcp
./build.sh
claude mcp add logic-pro --scope user -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

Then two settings, once:

1. **Accessibility.** In System Settings → Privacy & Security → Accessibility, allow the app that runs the server. Without it, only the MIDI and file tools work.
2. **Control surface.** In Logic Pro → Control Surfaces → Setup, add a **Mackie Control**. Set its output port to `logicctl In` and its input port to `logicctl Out`. Both ports appear only while the server is running.

Ask Claude to run `logic_status` to check both.

## What it can do

38 tools, in five groups.

| Group | Examples |
|---|---|
| Transport and mixer | play, record, move a fader, turn a pan knob, read all eight visible channels |
| Menus, keys and windows | click any menu command by name, send a shortcut, find and press a button, take a screenshot |
| Plugins | list installed Audio Units, read a plugin's values, set one or many |
| Composing | turn chords, notes and drum patterns into a MIDI file and bring it into Logic |
| Projects and references | read a project's tempo and key, measure the tempo, key and sections of a reference track |

## How it works

Logic can't be modified, because its app bundle is signed and sealed. Its AppleScript dictionary has one command. So the server uses the four ways in that Logic does offer:

| Way in | How | Needs Accessibility |
|---|---|---|
| Menus and windows | macOS Accessibility | Yes |
| Shortcuts | Synthetic key presses | Yes |
| Mixer and transport | Mackie Control over MIDI | No |
| Projects and presets | Reading the files | No |

Mackie Control matters most, because it works in both directions. Menus and shortcuts can act but never answer. A control surface gets a constant feed of track names, fader positions, button lights and the playhead, so the server knows what Logic is doing without looking at the screen.

### One trap worth knowing

Don't use a single IAC bus for both directions. It loops back, so your own button press looks identical to Logic's confirmation of it, and filtering out the echo throws away Logic's real reply. This server publishes two separate virtual ports instead.

## Limits

- For a plugin with its own custom window, switch it to **View → Controls** first. Custom windows show nothing to Accessibility.
- Logic only updates the control surface when something changes. `logic_mcu_refresh` forces a full update.
- Reference analysis can confuse a major key with its relative minor, so it reports the runner-up too. Tempo is far less certain on a solo vocal than on a programmed beat, and the confidence score says so.
- It measures sound. It can't tell you whether something sounds good.

## Layout

```
server.py            the MCP server
src/logicctl.swift   helper for Accessibility, key presses and MIDI
logic/               control surface, plugins, projects, MIDI files, analysis
build.sh             builds the helper and installs what Python needs
```

## License

[MIT](LICENSE). Not affiliated with Apple. Logic Pro is a trademark of Apple Inc.
