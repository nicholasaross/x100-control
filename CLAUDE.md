# CLAUDE.md

Local voice control for Nick's ViewSonic X100-4K projector: "Hey Jarvis, projector on" (or "off"),
with nothing leaving the house. README.md is Nick's guide to setting it up and using it.

This file holds what every session needs before changing anything. The detail is in `docs/`. **Read the one
for your subject before you start on it:**

| Before you work on | Read |
|---|---|
| Anything about power: `x100_bridge/core.py`, `plug.py`, `plugwatch.py`, or `x100/` | `docs/x100-4k.md`: how the projector behaves, and the evidence. Then `docs/bridge.md`: what the bridge does about it, and why |
| The restart at the wall (the backstop) | `docs/plug-backstop.md` too |
| The listener, its chimes, spoken replies and greetings | `docs/listener.md` |
| The Pi, its Wi-Fi, its logs, or the plug | `docs/pi-and-plug.md` |
| Building or installing a release | `docs/releasing.md` |
| What's been tried, and which build ran when | `docs/history.md` |

Keep this file short, as every session loads all of it. New evidence, dates and numbers go in `docs/`.

## Rules that stop the projector hanging

One mistake hangs the projector until it's switched off at the wall. These were learnt the hard way, from
traces on Nick's projector. Don't relax any of them without a new trace showing it's safe, and agree it with
Nick first.

- **Its power query always answers "on", even in standby.** In standby, volume and mute answer, but input
  doesn't. While it starts, for 30 to 76 s, only the power query answers.
- **After its mains power returns, ask it nothing but the power query until it has booted.** Any other question
  in the first half minute hangs it. The bridge leaves it alone for `X100_POWER_UP_QUIET_SECONDS`: 300 s, and
  60 s on Nick's Pi. No question sooner than 60 s is known to be safe.
- **Its standby often answers everything as if it were on, after its power has been off,** until it's next
  started. Only the plug's watts tell the two apart.
- **No "off" in the 120 s after a start** (`X100_START_HOLD_SECONDS`). One after 66 s hung it.
- **Ask it nothing in standby, or after an "off".** Those questions were behind most of the times it hung in
  standby. With `X100_PLUG_STATE` the bridge goes by the plug's watts instead: about 150 W on, 12 W in standby.
  Keep that on, and the plug's readings fresh.
- **Never resend "on".** Hung, it acknowledges "on" but doesn't start. Two seconds after an "on", volume still
  answering means it's still in standby. If the answer to "on" or "off" is lost, find out what it did instead.
- **Any off or restart of the plug is a power cut for the projector.** Leave it alone for 5 minutes afterwards.
- **`x100ctl` needs the bridge stopped, and most of it asks everything,** `status` and plain `trace` included. So it
  first asks whether the projector has had power for 5 minutes: use `--yes` only if you know it has. See from the plug
  that it's on, too, before that or a script of your own asks it anything. While it may be booting, use only
  `x100ctl listen`, which sends nothing, or `x100ctl trace --power-only`, `x100ctl probe` or `x100-bridge --check`,
  which ask only the power query.

**Any change to power handling needs a test** in `tests/test_power_quirks.py` that first shows the hazard in the
simulator (`x100/mock.py`, in quirks mode), then shows it prevented.

If it hangs, `docs/x100-4k.md` says how to recover it, and what to read first.

## The set-up in Nick's house

- A Raspberry Pi 3 (`x100-pi.local`) runs both services:
  - **`x100-bridge`** is the only thing that talks to the projector, over RS-232 through an FTDI USB adapter. It
    serves the local HTTP API on 127.0.0.1:8661.
  - **`x100-listener`** hears "Hey Jarvis" (openWakeWord), then a command (a sherpa-onnx keyword spotter), and
    posts it to the bridge. Its mic and speaker are a Jabra Speak 510.
- Nick logs in as `x100-controller`; the services run as `x100`. The code is in `/opt/x100-control`, with a
  Python 3.11 venv in `.venv`.
- Settings live in `/opt/x100-control/bridge.env` and `listener.env`. They hold the API token, so they never go
  in the repo, and neither do certs/, models/, clips/, greetings/ or config/inputs.json.
- Logs, on the Pi: `journalctl -u x100-bridge -u x100-listener -f`. Every reading from the plug is in
  `journalctl -u x100-plug-recorder`. The Pi has no clock battery, so a boot's first lines can be days out.
- The projector's mains goes through a Shelly plug, which the bridge reads over MQTT. It also switches it, to
  restart a hung projector (`X100_PLUG_BACKSTOP`, on since 6 December). To read it on the Pi, with no password:
  `mosquitto_sub -h 127.0.0.1 -p 1884 -t x100-plug/status/switch:0 -C 1 -W 90`.
  - Don't update its firmware without a reason: its output stayed off afterwards.
  - Saving its MQTT page clears its broker password, and restarts it. Read `docs/pi-and-plug.md` first.
- The Pi is on Wi-Fi only. If it doesn't answer, ask Nick first: he may have unplugged it. Or it may still be
  running, so ask what Jarvis says before taking it for dead. SSH to it by name, as the Mac knows its host key
  only as `x100-pi.local`. Once it's plugged in, leave it 2 minutes: a power cut sooner can wipe its Wi-Fi settings.
- Only one program can have the serial port at a time. To use `x100ctl` on the Pi, first run
  `sudo systemctl stop x100-bridge`, then from `/opt/x100-control`:
  `sudo -u x100 .venv/bin/x100ctl --env-file bridge.env <command>`.
- The optional Alexa route (`alexa/`) is off and unused. Its tests still run.

## Code map

- `x100/`: the projector library.
  - `protocol.py`: frames. `transport.py`: serial and TCP. `projector.py`: the driver.
  - `mock.py`: the simulator, including the real projector's quirks. `cli.py`: `x100ctl`.
- `x100_bridge/`:
  - `core.py`: `BridgeCore`, which holds state, deferral, polling and all the power rules.
  - `local_api.py`: the HTTP API. `main.py`: the program.
  - `plug.py`: reads the plug's MQTT status, and passes it to `BridgeCore` (`PlugWatcher`, which never
    publishes). Switches the plug for the backstop (`PlugSwitch`, its own broker login). Also the plug
    recorder (`x100-bridge --record-plug`).
  - `plugwatch.py`: what the projector's draw says it did: starts, offs, presses, boots, and what came of the
    bridge's own "on" and "off".
- `x100_listener/`:
  - `listener.py`: a pure state machine. `wake.py`, `commands.py`: the engines.
  - `audio.py`, `chimes.py`, `client.py`. `models.py`: model downloads and checksums.
  - `replies.py`: the spoken replies. `greetings.py`: the hello, goodbye and thank-you, from Nick's own clips.
- `deploy/`: `install.sh`, systemd units, `*.env.example`, the Wi-Fi check (`x100-wifi-watch.sh`), and the plug's
  setup, run by hand (`x100-mqtt-setup.sh` and `x100-backstop.sh check|on|off`).
- `tools/make_release.py`: builds the release zip.

## The listener, in short

- **Keep ONNX intra-op spinning off** (`allow_spinning=0` in `wake.py`). With it on, it used 236% CPU.
- **Everything plays at 48 kHz** (`play_rate` in `chimes.py`), not at the speaker's default rate. Otherwise the
  Jabra plays it three times too fast.
- **Don't set `WAKE_THRESHOLD` by the scores in the log.** They're from the first frame to reach it, not the peak.
- The bridge gives each refusal a `reason`, and `replies.py` picks the spoken line from it. install.sh makes the
  clips. A line without its clip plays a chime.
- The greetings stand in for the "ok" chime. Git ignores `greetings/`, as the clips may not be shareable, and
  README.md repeats their times: change both.

## Tests and checks

The code runs on Python 3.11 only, as the Pi does. Nick decided on 7 November 2026 to stay there for the
foreseeable future, so test on 3.11 alone, and write code for it. The listener needs it, as tflite-runtime has
no Pi builds for anything newer.

    .venv311/bin/python -m pytest -q -n 12                # about a minute and a half
    ruff check --select E4,E7,E9,F .                      # clean
    shellcheck deploy/*.sh tools/*.sh alexa/infra/*.sh    # clean

GitHub runs the same on each pull request. tests/README.md says how to set up `.venv311`, and what the skipped
tests need: the Alexa schema ones, and the real-speech ones.

- **pip refuses other Pythons, but uv doesn't:** it ignores the upper bound in `requires-python`. install.sh asks
  uv for 3.11 by name, and here `.python-version` makes it uv's default.
- **Two exceptions run elsewhere:** `tools/make_release.py` runs under the Mac's own `python3` (3.13 now), using
  only the standard library. And the unused Alexa Lambda (`alexa/infra/template.yaml`) runs on AWS's Python 3.13.

## Releasing to the Pi

`docs/releasing.md` has the commands. In short: build from a clean, committed tree with
`python3 tools/make_release.py`, ask Nick, then run the install in a tab of his Terminal panel, where he types
the password. Check that the build ID it prints matches, and tag the commit `build-<id>`. The zip takes what's
in the folder, whether git has it or not, so anything private there has to be in its `SKIP_DIRS` or the like.

The build on the Pi is `75a1f6d9`, since 2 January.

## Working with Nick

- Nick runs commands on the Pi from his Mac's Terminal. For each step, give one command, the state
  things should be in first, and the output to expect.
- He tests on the real projector, so say what he should see and hear (the projector, the chimes)
  at each step.
- Ask him before anything that sends commands to the projector, restarts the services or installs
  a build. Reading logs and `--version` is fine.
- Never handle his passwords: not sudo's, and not the plug's admin password. When one is needed,
  run the command in a tab of his Terminal panel so he types it there, then read the result from
  the tab. Don't store a password anywhere to use later.
- Docs and messages use British spelling and plain, short sentences.
- Work on a branch and open a pull request. `main` is what gets released.

## The repo is public

- It's `nicholasaross/x100-control` on GitHub, under the MIT licence. Anyone can read every file,
  commit message and pull request, so write them all for that.
- Never commit tokens, keys or `*.env` files. Add no more about Nick's house or network than is
  already here.
- Commits use Nick's GitHub noreply address, `67790949+nicholasaross@users.noreply.github.com`.
  His Mac's git settings already do. Before pushing, check with `git log -1 --format=%ae`.
- The old private repo, `nicholasaross/x100-control-private`, is archived. Don't push to it. The
  merge messages for "pull request #1" and "#2" in `main`'s early history refer to PRs there.

## Open items (as of 2027-01-02)

- **Two of the power fixes of 28 and 29 December have been seen on the real projector** (`docs/history.md`): the bridge
  started in standby and asked it nothing, and an input asked for from standby waited until it took commands. The rest
  are for rare faults.
- **Switching inputs by voice needs more tries.** Since build aec03b17 it's tuned on a recording of Nick
  (`docs/listener.md`): it catches 91% of a test made from it, against 41%. In use, "switch to HDMI three", "two" and
  "one" have each worked once. Just before "two", one wake-up caught nothing, which may have been a miss.
- **The fix for a listener that sticks,** if the Jabra goes in the half minute while it loads, hasn't been tried on the
  Pi. `docs/listener.md` says how to.
- **It still hangs in standby now and then:** twice in about 55 standby periods since 17 November, against 9
  times in 28 before. The backstop restarted it both times. Without the plug's readings, it hung once in 5 (2
  January). `docs/x100-4k.md` says what to look at if it happens again, and how to keep count.
- **Whether restarting the Pi's Wi-Fi chip frees one that's really stuck isn't known.** Since build 75a1f6d9
  `x100-wifi-watch` does that, and puts back network settings that a power cut has wiped (`docs/pi-and-plug.md`). Both
  faults happened on 30 December, and the Pi was off the network for 3 days. Restarting a chip that worked took 5 s.
  After another dropout, read `journalctl -u x100-wifi-watch`.
- **It misses about 1 command in 11,** after waking. Proposed to Nick on 27 December, not answered yet: the low
  note only when no command follows a loud "Hey Jarvis", and a recording of just those (`docs/listener.md`). It would
  have sounded for all 10 misses on 29 December.
- **Not yet seen on the real projector:**
  - The waiting restart. Look for `backstop: … waiting until` in the bridge's log.
  - That the power query every 2 s is harmless while it boots. So far only a single power query during a boot is
    known to be fine. `x100ctl trace --power-only --interval 2` across a power-up would show it.
- **A possible next step:** `X100_PLUG_STATE` on by default when a plug is set.
