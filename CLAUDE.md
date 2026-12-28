# CLAUDE.md

Local voice control for Nick's ViewSonic X100-4K projector: "Hey Jarvis, projector on" (or "off"),
with nothing leaving the house. README.md is Nick's guide to setting it up and using it, and
tests/README.md covers the tests. This file holds what a new session needs to know before
changing anything.

## The setup in Nick's house

- A Raspberry Pi 3 (`x100-pi.local`, 64-bit Raspberry Pi OS Lite) runs both services:
  - **`x100-bridge`** is the only thing that talks to the projector. It uses RS-232 through an FTDI
    USB adapter (`/dev/serial/by-id/usb-FTDI_USB_Serial_Converter_FTF4MRDZ-if00-port0`), and
    serves the local HTTP API on 127.0.0.1:8661.
  - **`x100-listener`** hears "Hey Jarvis" (openWakeWord), then "projector on/off" (a sherpa-onnx
    keyword spotter), and posts the command to the bridge. The mic is a Jabra Speak 510 (16 kHz
    mono), whose speaker plays the chimes. The listener finds it by name: it was `hw:2,0`, and
    `hw:1,0` after a reboot on 18 October.
- Nick logs in as `x100-controller`; the services run as `x100`.
- `deploy/install.sh` puts the code in `/opt/x100-control`, with a Python 3.11 venv in `.venv`.
- Settings live in `/opt/x100-control/bridge.env` and `listener.env`. They hold the API token, so
  they never go in the repo, and neither do certs/, models/, clips/, greetings/ or config/inputs.json.
- Logs: `journalctl -u x100-bridge -u x100-listener -f` on the Pi. Every reading from the plug is in
  `journalctl -u x100-plug-recorder` (below).
  - Since 18 October they survive reboots, through `/etc/systemd/journald.conf.d/50-persistent.conf`
    (`Storage=persistent`, `SystemMaxUse=200M`). Raspberry Pi OS otherwise keeps them in memory only,
    which is how the logs of a crash between 16 and 18 October were lost.
  - The Pi has had its official power supply since 18 October. Before that it logged undervoltage
    many times an hour.
  - The Pi has no clock battery. After a boot its log carries the time it shut down until the
    network corrects the clock, so the first lines of a boot can be days out.
- **The Pi is on Wi-Fi only, and the plug needs that:** the plug signs in to the broker at the Pi's Wi-Fi
  address.
  - It drops off every few days as it moves between access points, and is back within seconds. But on 15
    December at 09:21 it failed at the password step. NetworkManager took that for a wrong password, and
    never tried again: no lines from it at all for 47 hours, until Nick power-cycled the Pi.
  - The Pi looked dead from the Mac (no ping, no `x100-pi.local`), but the listener and the bridge ran on.
    So if it doesn't answer, ask what Jarvis says before taking it for dead. "I can't restart it from
    here" means the bridge has lost touch with the plug.
  - Since then, `x100-wifi-watch` (`deploy/x100-wifi-watch.sh`, as root) looks once a minute, and
    rejoins it if NetworkManager has given up. `deploy/x100-wifi-watch.sh --check` only looks, and needs
    no sudo. On the Pi since 11:18 on 17 December.
  - SSH to the Pi by name: the Mac knows its host key only as `x100-pi.local`.
- **The projector's mains goes through a Shelly Plus Plug UK** (Gen2, stable firmware 2.0.3), since
  31 October. The bridge has read it (`X100_PLUG_MQTT`, below) since 17 November, and switches it
  for the backstop (below) since 6 December.
  - It's set to switch its output on at start-up (`initial_state`), and on again 2 minutes after
    any off (`auto_on`). Its cloud link and its own setup network are off, and an admin password
    is set.
  - It restores the projector's power after a power cut and after an ordinary restart, as tested
    on 2 November. But after its own firmware updates the output stayed off, so don't update it
    without a reason, and check the output after one.
  - Any off or restart of the plug is a power cut for the projector: leave it alone for 5 minutes
    afterwards.
  - It publishes its status over MQTT to Mosquitto on the Pi, under `x100-plug/`. Its MQTT control
    is on since 6 December, for the backstop: it takes `on` and `off` on `x100-plug/command/switch:0`,
    and its `source` is then `mqtt`. On the network, Mosquitto takes only the plug, signed in. On the
    Pi itself, anyone can read, and only the bridge's own login (`x100-bridge`) can write, to that one
    topic. So reading the plug needs no password:
    `mosquitto_sub -h 127.0.0.1 -p 1884 -t x100-plug/status/switch:0 -C 1 -W 90` on the Pi. It
    sends about once a minute, and on any change: `output`, `apower` (watts), `source` (what last
    switched it), `counts.switch_on` (how many times it has been switched on) and more.
  - Now and then it drops off the broker and back within a few seconds, without restarting: 4 times
    from 8 to 16 November. Its `source` and `counts.switch_on` then stay as they were. After a
    restart, its `source` is `init`.
  - Saving its MQTT settings page clears the password it signs in to the broker with, as the page
    shows that box empty. The broker then turns it away ("not authorised" in
    `/var/log/mosquitto/mosquitto.log`, which needs sudo), and the bridge has no readings. So type
    that password again whenever the page is saved. Saving there also restarts the plug, which is a
    power cut for the projector.
- **On its HDMI:** one Roku stick, powered from the projector's USB port, with "1-touch play" (CEC)
  off. A Fire TV stick was removed on 2 November. The projector's "Auto Power On (CEC)" is off.
  The household switches the projector with its own remote.
- Only one program can have the serial port at a time. To use `x100ctl` on the Pi, first run
  `sudo systemctl stop x100-bridge`, then from `/opt/x100-control`:
  `sudo -u x100 .venv/bin/x100ctl --env-file bridge.env <command>`.
- The optional Alexa route (`alexa/`) is off and unused. Its tests still run.

## Code map

- `x100/`: the projector library.
  - `protocol.py`: frames.
  - `transport.py`: serial and TCP.
  - `projector.py`: the driver.
  - `mock.py`: the simulator, including the real projector's quirks.
  - `cli.py`: `x100ctl`.
- `x100_bridge/`:
  - `core.py`: `BridgeCore`, which holds state, deferral, polling and all the power rules below.
  - `local_api.py`: the HTTP API.
  - `plug.py`: reads the plug's MQTT status, and passes it to `BridgeCore` (`PlugWatcher`, which never
    publishes). Switches the plug for the backstop (`PlugSwitch`, its own broker login). Also the plug
    recorder (`x100-bridge --record-plug`).
  - `plugwatch.py`: what the projector's draw says it did, for the log only: starts, offs, presses,
    boots, and what came of the bridge's own "on" and "off".
  - `main.py`.
- `x100_listener/`:
  - `listener.py`: a pure state machine.
  - `wake.py`, `commands.py`: the engines.
  - `audio.py`, `chimes.py`, `client.py`.
  - `replies.py`: the spoken replies. `greetings.py`: the hello and goodbye, from Nick's own clips.
  - `models.py`: model downloads and checksums.
- `deploy/`: `install.sh`, systemd units and `*.env.example`. `x100-wifi-watch.sh`, which the service of
  that name runs. Also the plug's setup, run by hand:
  `x100-mqtt-setup.sh` (the broker, and the bridge's login) and `x100-backstop.sh check|on|off`.
- `tools/make_release.py`: builds the release zip.

## The X100-4K's quirks

These were learnt the hard way, from traces on Nick's projector. They are why the power logic in
`x100_bridge/core.py` looks the way it does. Don't relax any of them without a new trace showing
it's safe, and agree it with Nick first: one mistake hangs the projector until it's switched off at
the wall.

- **Its power query always answers "on", even in standby.** The bridge tells standby, start-up and
  on apart from the other answers:
  - In standby, volume and mute answer but input doesn't.
  - While starting from standby, only the power query answers, for 30–70 s (67 s on 15 October).
    Just before it comes on, it can answer mute on, then input 0x01, for a few seconds. (The 0x01 may only
    come from the trace asking every second: below.) Polling during a normal start-up is safe.
- **After mains power returns, it hangs if it's asked anything except the power query.**
  - For about 25–30 s its main processor boots and only the power query answers. Then it gives odd
    values (mute on, volume 0/16, input 0x10) and flips between standby and starting.
  - Any other question in that window hangs it. Hung, it sits in standby, acknowledges "on" without
    starting, and ignores its remote and its own button. It stays that way until it has been off at
    the wall and then boots undisturbed.
  - Silent power-ups were fine (twice before, and twice more on 15 October). It says nothing
    unprompted as it powers up: `x100ctl listen` heard nothing across a 10 s cut on 15 October.
  - Afterwards, its standby often answers everything as if it were on (input HDMI 1, volume 6 or 9,
    mute off) until it's next started. Nothing the bridge can ask tells that standby from on, but
    the plug's watts do (below). After 4 of the 6 power-ups checked:
    - 15 October: seen 8 and 13 minutes after one power-up, but not 9 minutes after the next.
    - 6 December: seen 10 minutes after a power-up through the plug, but not 65 s after the one
      before it.
    - 7 December: seen 60 s after the backstop's restart, and 61 s after a 30 s cut by the plug.
  - Its remote starts it from that standby, and so did a serial "on", all three times traced: on 6
    December 14 minutes after a power-up, and on 7 December 18 minutes and 61 s after one. Each was
    an ordinary start. `x100ctl trace on` showed only the power query answering from 1 s to 40-43 s,
    and on from 45-51 s. Its draw dipped to 7-10 W, then reached 148 W 16-17 s after the "on".
  - A cut short enough to fall between two polls looks like nothing happened: it answers again by the
    next poll, and booting looks just like starting up. In the simulator, that poll's question about
    the input hangs it. It was first blamed for the 14 October hang, but none has been seen since
    (below).
- **An "off" 66 s after "on", just as the picture appeared, also hung it.**
- **It also hung in standby, whatever switched it off, until the bridge stopped asking it questions
  there** (the answer, 5 December, below). The next "on" is acknowledged without starting, and
  doesn't change its draw at all. A wall power-cycle clears it, and once so far its remote did (below).
  - On 14 and 15 October that followed "off"s 17 and 6 minutes after a start, which looked like a
    pattern.
  - But from 18 to 27 October, with clean power and every change logged, it hung in 4 of 9 standby
    periods. The "off"s before them were from the bridge after 91 minutes on, and from the remote
    (or the projector itself) after 2 hours on. Other standby periods, after similar "off"s, were fine.
  - So it was either the projector by itself, or something the bridge does in standby: build
    e776ca5b and later ask "power?" every 2 s, about 43,000 times a day.
  - From 2 to 16 November, with that check once an hour and the CEC traffic cut, it still hung in 4
    of 16 standby periods (7, 8, 9 and 16 November). One came after only 3 checks in 2.6 h. So the
    standby checks aren't the cause. There may have been more standby periods from 2 to 8 November,
    as the bridge doesn't see a remote start, and the plug wasn't being recorded yet.
  - Who sent the "off" may matter. From 18 October to 16 November, a standby that began with the
    bridge's own "off" hung 3 times in 5. One that began any other way (the remote, the projector
    itself, or a cut the bridge thought it saw) hung 5 times in 21. That could still be chance,
    about 1 in 7. After its own "off", the bridge asks everything 7 s later, as it cools down.
  - Until 14 November every standby period had this, hung or not: the bridge asks everything in the
    first minute after the "off", in the poll that sees the standby and the check 15 s later. On 14
    November the bridge missed two remote starts, so it asked nothing after the "off"s that ended
    them, and neither standby hung. That was the first hint. The plug's watts can tell standby
    without asking (below).
  - **The answer, 5 December.** From 17 November the bridge asked the projector nothing in standby
    or after an "off", going by the plug's watts instead (`X100_PLUG_STATE`). It still sent its own
    serial "off". To 5 December it hung in none of 16 standby periods, against 9 of 28 from 18
    October to 17 November.
    - 6 of the 16 began with the bridge's own "off", which had hung it 4 times in 6. They lasted up
      to 4 days.
    - By chance, that's about 1 in 100 overall, and 3 in 100 for the bridge's "off".
    - So the serial "off" isn't the cause, and the questions were at least most of it.
    - **But it has hung twice since, with fresh readings from the plug,** in about 35 standby periods
      from 17 November to 17 December. So the questions aren't the whole story:
      - 8 December, 13:15: 24.7 h into a standby. The bridge had started during it, and read it in full
        once then. After that it asked nothing.
      - 17 December, 08:39: an "on" 72 s after the bridge's own "off", with nothing asked in between. The
        next "on", 4 min 54 s after the "off", was ignored too, so it wasn't still shutting down. No
        "on" of the bridge's had gone out that soon after an "off" since 17 November (the soonest was
        19 minutes), though its remote started it 7 s and 38 s after one. So perhaps the early "on" hung
        it, or perhaps it was hung already. For the 47 hours before, and that morning while it was on,
        the bridge had been asking it questions, without the plug's readings.
      - The backstop restarted it both times, and it started.
    - Not settled: whether it's only the questions in the first minute after the "off", or any
      question in standby. Two full readings in standby, hours after an "off", were fine on 17
      November.
    - So keep `X100_PLUG_STATE` on, and the plug's readings fresh: without them, the bridge asks
      again.
  - In standby it runs its fans for about 10 minutes every 35–80 minutes, at 13–15 W. The hangs
    don't follow them. Of the two hung "on"s the plug recorded, one came during a fan run, and one
    33 minutes after one. A hung projector keeps running them.
  - On 16 November, an hour into a hang, its remote got it out without a power-cycle. The first press
    didn't start it, but its draw looked like a boot: a dip to 7 W, then 12–17.5 W. It was still at
    15.5 W 65 s later, and the second press, at 72 s, started it as usual. On 9 and 17 November
    the remote got no reaction at all, in the 2 and 5 minutes after the hang was found.
- **It misses a reply to the power query now and then:** about once a day at one check every 2 s,
  from 21 October. On 24 October it stayed on throughout one, so it wasn't a power cut.
- **It draws about 150 W when on, and about 12 W in standby** (measured through the plug on 2
  November). Its digital audio port glows red in standby. So the plug's reading tells on from
  standby. It may tell one standby from another too, but that isn't settled:
  - The standby that answers like on drew a steady 14-15 W for over 13 minutes, both times it was
    watched (6 and 7 December). The ordinary standby just before each drew 11.5-12.8 W. But fan
    runs in standby draw 13-15 W too, for about 10 minutes.
  - A start, by a serial "on" or its remote (9 recorded from 11 to 16 November): a dip to 6–9 W,
    then 25–42 W for about 11 s, then about 150 W some 17 s after the "on".
  - An "off" falls below 25 W within a second (once with one reading of 47 W on the way), then to
    about 12 W.
  - From 8 to 16 November standby stayed between 11.5 and 15.4 W, fan runs included.
- **While on, it can be slow to answer about its input:** on 2 November, 31 s after its picture
  appeared, it didn't answer within 0.6 s but did answer about volume and mute. That looks just like
  standby. Perhaps its menu was open, or an input was being unplugged.
- **Asked about its input within about 0.8 s of its volume or mute, it answers 0x01, whatever the input.** A
  little later it's right (0x03 for HDMI 1).
  - From 17 November to 27 December, 58 of the 59 answers that soon were wrong, and 179 of the 180 later
    ones right. Both exceptions came during a start. The wrong ones came 0.26 to 0.75 s after, and the
    soonest right ones 0.81 and 1.5 s after.
  - It's the projector's own answer. On 27 December, a capture of every frame while it was on had exactly
    one answer to each of 68 questions. So it isn't a copy of the power query's answer, as was thought from
    7 December.
  - It does no harm: the bridge goes by whether it answers about its input, not by what it says, and asks
    about that before volume and mute. But `x100ctl trace` and `watch` ask everything every second, so the
    input they show is wrong from the second round on. `--interval 2` should show the right one.
- **After its mains power returns, it can give each answer about input, volume and mute twice,** the copy
  within 0.1 s (`nobody was waiting for` in the log). The bridge clears the line before each question, so it
  does no harm.
  - Seen after 5 power-ups from 17 November to 17 December, in standby and on, but not after 2 others. Also
    on the morning of 17 December, after no power-up that's known. That stopped once it had been off and on.
  - On 17 November a 0x06 in standby looked like a slow answer about its input. It was a copy of the answer
    about its volume, which was 6. So ordinary standby doesn't answer about its input at all.
- So the bridge:
  - **After any failed reading:** asks only the power query, 2 s after the first failure and then
    every 30 s (`X100_OUTAGE_PROBE_SECONDS`).
  - **Once the projector answers again:** sends nothing at all for 300 s
    (`X100_POWER_UP_QUIET_SECONDS`), and refuses commands meanwhile with a message saying until
    when. Then it takes one full reading, rather than assuming standby: missed replies can look like
    a cut while it stays on.
  - **When the Pi has been up for less than 300 s:** starts the same way, since the Pi and the
    projector may have shared the power cut.
  - **In standby:** asks only the power query, every 2 s (`X100_POWER_CHECK_SECONDS`; Nick's
    bridge.env sets 3600; with `X100_PLUG_STATE` and fresh readings from the plug, there are none),
    and asks the rest only when a command comes.
    When it's on, the same check runs between the 30 s polls. Each check waits 2 s for its answer
    (`power_check_wait`), and silence counts as a cut only after two unanswered tries in a row
    (`power_check_tries`), so one missed reply isn't taken for one. A cut of more than a few
    seconds is seen, and gets the 300 s quiet.
    - The price: a remote start from standby goes unseen until the next command, so an "off" then
      waits the full 120 s, and "on" takes about a second longer, as the bridge reads first.
    - Still at risk: a command within 300 s of a cut too short to see.
  - **Is told it's an X100-4K** by `X100_QUIRKS=true` in bridge.env. Without it, the bridge learns
    that from the first reading that shows a standby or a start. After a power cut that can take until
    the projector is next started, and none of these rules apply until then. install.sh keeps an
    existing bridge.env, so Nick's needs the line adding by hand.
  - **After a power cut, or whenever the bridge starts:** until a reading shows a standby or a start,
    a reading of "on" isn't believed for "on" or an input. They get NOT_IN_OPERATION (`looks_on`),
    saying since when and to start it with its remote this once, and nothing is sent. "Off" goes out
    as usual.
    - Any start counts, not just the Pi's: on 18 October a restart for a new build found that
      standby, hours after a wall power-cycle, and took it for on.
    - The price: after a restart while it really is on, "on" gets that answer instead of "ok".
    - With `X100_PLUG_STATE` and fresh readings showing standby power (25 W or less), a reading of
      "on" is that standby, and is taken for standby at once. "On" then goes out from there, as from
      any standby, with the usual check 2 s later (`_check_not_cold`, `_standby_watts`). Nick agreed
      this on 7 December, after the three traces above. In build a9e3a9ea, installed at 12:31 that
      day. Without fresh readings it still refuses, as nothing else tells that standby from on.
    - Before that, the reading was taken for on first, which logged a start by its remote that never
      happened ("the bridge didn't start it") and ended the standby period, then went back to
      standby by the watts. Seen on 7 December. Without the plug, that line now says it may be the
      standby that answers like on.
  - **Counts a start seen from what looked like on** (that standby), so an "off" after it is held as
    usual. For the 120 s after any start it has seen, it keeps reading everything, not just the power
    query, because its answers dip like standby as it starts.
  - **Logs a start it didn't ask for.** When only the power query answers, that line can't tell a
    remote start from a boot after a blip, but it shows what the projector looked like before a hang.
  - **Logs every change in the power state it acts on,** as `projector: OFF -> WARMING (why)`. The
    reason is a command it sent, a reading with what the projector answered, or a cut. The first
    reading after starting has its own line instead ("projector reachable").
  - **Checks a standby reading again when it was on,** unless the bridge has just switched it off.
    It believes the reading only once a second reading agrees: 15 s later (`standby_confirm_seconds`),
    waiting 2 s for the answer about its input (`confirm_input_wait`). A command in between counts as
    that second reading. Otherwise one slow answer would stick, as standby means power checks only.
    If an "on" brings the first such reading, it waits for the second, a second or so later: then it goes
    out, or is dropped if the projector was on after all. (Before 17 December it got "ok", unsent.)
  - **For 90 s after its own "on" (`X100_WARMUP_SECONDS`), takes a standby reading for a start-up dip,**
    but not once it has been on and a second reading has shown it off again.
  - **Says what came before a hang.** "Acknowledged power on but hasn't started" now adds how long it
    had been in standby, how it got there (the bridge, its remote or itself, or a cut), and how many
    power checks, unanswered ones and full readings the bridge made meanwhile. An "on" that doesn't
    start it leaves it in the same standby, so a second try says the same.
  - **Logs the serial traffic in words, unless it's simply on:** `serial (power check): power? on
    (35 ms)`, `serial (command power=OFF): power? on (31 ms) · input? 0x03 (40 ms) · 'off' ok
    (45 ms)`. One line per poll, check or command, just before any change it leads to. Each time runs
    from when the command went out: the 0.1 s pause kept between commands (`X100_MIN_GAP`) isn't in it. Not the polls
    while it's on and nothing's happening, nor standby checks less than 60 s apart
    (`SERIAL_CHECKS_LOGGED_FROM`), which would be thousands a day. Bytes it sends unasked are logged
    too (`the projector sent … bytes nobody was waiting for`), as is a retry on a reopened link.
  - **Logs what the projector's draw says it did,** with a plug (`plugwatch.py`), as `plug: …` lines:
    each start and "off", and whether the bridge caused it (within 10 s of its "on" or "off"); a press
    that reached it without starting it (the dip with no start, as on 16 November); an "on" or "off"
    it ignored; and each boot when its power came back, and how long it took. It acts on none of it.
    - Also steps in its standby draw: minutes after 4 of 8 remote "off"s (8 to 17 November), it dipped
      from about 11.3 W to 9-10 W, then sat at about 10.5 W (or went back to 12-13 W). Nothing pressed
      anything. A press draws over 16 W within 20 s of its dip; a step doesn't. Not a sign of a hang:
      none came in the 3 standbys that hung, but none came in 4 of the 8 that didn't either.
    - Replayed over the plug's readings from 8 to 17 November, it found the 11 starts and 12 "off"s
      with the right cause, the 5 "on"s a hang ignored, the one press, 5 steps and 3 boots.
  - **Logs each standby period as it ends:** `standby period: 2.4 h from 10:53:56 on 17 Nov (the
    bridge switched it off; its draw fell at 10:53:58); meanwhile 3 power checks (0 unanswered), 2 full
    readings (at +7 s, +2.4 h), 1 commands; ended by the bridge's 'on': it was acknowledged, but the
    projector didn't start`. With the plug, its own start and "off" times are used, so remote ones count too.
  - **Once a day (`summary_seconds`), logs what it asked and missed:** `in the last 24 h: … power
    checks (… unanswered), … full readings, … commands, … outages, … hangs; the plug saw … starts (…
    by the bridge), … offs (… by the bridge), …; OFF … h, ON … h`.
  - **Reads the plug, if `X100_PLUG_MQTT` and `X100_PLUG_PREFIX` are set.** It subscribes to
    `<prefix>/status/switch:0` and `<prefix>/online`, and only reads.
    - While the plug's output is off, it sends nothing, and refuses commands saying so. When the
      output comes back on, it gives the same 300 s quiet as after any cut.
    - The same while the plug's output is on but the projector draws 3 W or less
      (`X100_PLUG_UNPLUGGED_WATTS`): it has no power, unplugged from the plug, say. The quiet then
      starts once it draws power again. On 17 November it was unplugged for about 1 s, which the
      bridge didn't see, and 34 s into the boot a command made it ask everything. Standby has never
      read below 11.5 W, and the dip as it starts never below 5.6 W. The plug's first readings
      after its own power comes back can be 0 W too, for about a second.
    - A plug that reconnects to the broker (a live `online true`, not the retained one) may have
      restarted, which cuts the power. It sends nothing until the plug's next reading, for up to
      10 s (`plug_check_seconds`). Then it takes it as a cut, unless that reading shows the plug kept
      running: last switched by something other than `init`, and switched on no more times than
      before. Without a reading, or with either fact missing, it's a cut.
    - A reading at any time with more switch-ons than the last one means the plug switched off and
      on unseen (its button, say, while it was out of touch): that's a cut too.
    - Either way, if the projector is drawing 50 W or more (`plug_on_watts`), it's on and past
      booting, so it isn't treated as a cut.
    - If the broker can't be reached, or the settings are wrong, it logs that once and carries on
      as without a plug.
  - **Can tell on from standby by the plug's watts, with `X100_PLUG_STATE=true`.** It's off by
    default. It began as an experiment, and since 17 November it has stopped the standby hangs
    (above), so use it with the X100-4K. README.md and bridge.env.example say so. While the plug's
    readings are fresh, the bridge asks the projector nothing except what a command needs: no polls,
    no power checks, and no reading before "on".
    - The bands: standby at 25 W or less (`X100_PLUG_STANDBY_WATTS`), on at 50 W or more
      (`X100_PLUG_ON_WATTS`). In between, it's starting up or going off, whichever way it was
      heading. In between for longer than 90 s (`plug_follow_seconds`), it's on (a dim picture, say),
      unless the bridge switched it off. The real draw while starting and stopping isn't known yet.
    - After "on", it still checks once that volume has stopped answering, so a hang gets an answer
      at once.
    - It still takes one full reading when it starts and after the quiet that follows a cut. If
      that reading says on while the watts say standby, it's the standby that answers like on, and
      "on" goes out from there (above).
    - A start by its remote is seen from the watts, and starts the 120 s hold.
    - With no reading for 180 s (`plug_stale_seconds`; the plug sends one about once a minute), it
      asks the projector as without the plug, and logs that. It logs again when the readings are back.
    - The daily line and the hang line count the readings from the plug.
  - **For 120 s after a start (`X100_START_HOLD_SECONDS`):** sends no power command. An "off"
    waits, and a repeated "on" isn't sent. With a plug, the 120 s run from when its draw shows the
    start beginning: after an "on" it didn't take, from its remote's start, not the "on".
    - Each new start begins the 120 s again, even within the last one's. Without the plug's watts, a dip
      in its answers as it starts looks the same, so an "off" can wait up to a minute or so longer.
    - A waiting "off" is dropped once the projector has gone off some other way: at once by the plug's
      watts, or after 15 s of standby readings (`standby_confirm_seconds`), as those dips are shorter.
    - If it has gone off since that start (its remote, say), an "on" waits too: "Righto. It's only just
      been switched, so it'll come on in a minute or two" (`queued_on_held`). It goes out once the 120 s are
      up. Meanwhile the bridge asks nothing for it. It's dropped if the projector comes on some other way,
      "off" is asked, or a restart is. Before 17 December it got "ok", and nothing was sent; or after a
      start by its remote, "It's only just been started".
    - Why a waiting "off" is dropped: on 17 December, without the plug's readings, one was waiting when
      the projector went off and, 62 s later, on again, neither by the bridge. The "off" stayed, and its
      hold still ran from the first time the bridge saw it on. It happened to expire, but could have gone
      out too soon after the real start. `test_power_quirks.py` shows that hang in the simulator, then
      prevented.
  - **Never resends "on" by itself,** except once after the backstop's restart at the wall (below). 2 s
    after "on" it checks whether volume still answers. If it does, the projector is still in standby,
    and the bridge reports that it hasn't started.
  - **Can restart a hung projector at the wall, with `X100_PLUG_BACKSTOP=true`** (off by default; in
    build 6242a37a, installed on 22 November 2026, and on in Nick's bridge.env since 21:07 on 6
    December). `docs/plug-backstop.md` is the design Nick agreed.
    - A hang: its "on" is acknowledged, volume still answers 2 s later, and the plug's readings show
      no change at all in its draw by 10 s after the "on" (`plug_cause_seconds`). The listener hears
      "restarting" at once (an answer that's ok, and deferred). If the draw changes before the cut,
      it doesn't cut.
    - Then: the plug off (MQTT control: `off` on `<prefix>/command/switch:0`), back on 30 s later
      (`X100_BACKSTOP_OFF_SECONDS`), the usual quiet and one reading, and "on" from standby. Since
      7 December that includes the standby that answers like on, by the watts (above). Before, it
      sent no "on" from there.
    - Also when asked: "restart the projector" or "reboot the projector" (the op `restart`), then
      "on" too.
    - Never while it draws over 25 W, or has in the last 30 s (`backstop_calm_seconds`), or while
      its draw is changing, or within 120 s of a start or "off" its draw showed. Never without fresh
      readings, or without a way to switch the plug (`X100_PLUG_CONTROL_USER` and `_PASSWORD`, a
      broker login that may publish to that topic only).
    - Too soon after a start or an "off" (or the 30 s), it says it will restart it shortly
      ("restarting_soon" for a hang, "restart_soon" when asked: both ok, and deferred), waits, and then
      does. Called off if the projector starts, "off" is asked, or its power is cut some other way.
      Never more than 3 minutes after the reply (`backstop_wait_seconds`). If its draw is changing when
      asked, it's probably starting, so there's no promise ("restart_wait"). Agreed and
      installed on 17 December (build 3c55fa0d). Not yet seen on the real projector.
    - By itself, once per hang. If the "on" after it hangs too, or the plug doesn't switch when told,
      it pauses until the projector has next started. Asking still works. The next command gets the
      news ("restart_failed", "restart_unable"), and later hangs "hung_again".
    - While it's at work, commands get "restart_busy". "Off" before the cut calls it off; after the
      cut, the restart finishes but sends no "on".
    - It notes a restart under way in `state_dir` (systemd's `StateDirectory=`, `/var/lib/x100-bridge`).
      A bridge restarted in the middle of one leaves the projector alone, switches the plug back on
      if need be, and finishes it.
    - Its lines in the log start `backstop:`. The daily line counts the restarts and how many worked.
- **To recover a hung projector,** first try its remote: press once, wait about 70 s, and press
  again. That worked on 16 November, but not on 9 November. If it still doesn't start, switch it off
  at the wall for 2 minutes, then back on. Leave it 3 minutes before using its remote. The bridge
  stays quiet meanwhile.
- **For investigating, with the bridge stopped:**
  - `x100ctl listen` sends nothing and prints whatever the projector says unprompted.
  - `x100ctl trace --power-only` asks only the power query.
  - Plain `trace` asks everything, which hangs it while it boots.
  - `x100ctl -v` logs every frame sent and received.
- **`x100/mock.py` reproduces all of this in quirks mode,** through `hang_if_asked_while_booting`,
  `hang_if_off_within`, `cold_standby_after_power_up`, `power_cut()`, `power_restored()` and
  `boot_seconds`. `hang_if_asked_after_off` stands for the standby hangs: questions soon after an
  "off" hang it. It comes from counts, not a trace, so how soon is a guess. Any change to power
  handling needs a test in `tests/test_power_quirks.py` that first shows the hazard in the
  simulator, then shows it prevented.

## Listener notes

- **Chimes:** two rising notes for ok, two level notes for queued (accepted, but waiting until the
  projector is ready, such as an "off" in the 2 minutes after a start), two falling notes for fail,
  and one low note when no command followed "Hey Jarvis".
  - The low note is off on Nick's Pi since 22 November (`UNCLEAR_CHIME=false` in listener.env). From 2 to
    22 November "Hey Jarvis" fired 1,022 times, and only 35 were followed by a command: about 50 false
    wakes a day, from voices in the room, as often with the projector off as on. The note helped only 4
    times, when a real command wasn't caught. Without it, a missing "ok" chime says "say it again".
  - From 1 to 27 December it fired 1,363 times, 42 of them with a command. 78 clear ones (0.9 or more)
    had none, but nobody reached for the remote within 3 minutes of any, so they were probably voices
    in the room too. 3 commands were a second try within a minute.
  - Raising `WAKE_THRESHOLD` (0.4) would miss Nick: 8 of his 35 real wakes scored under 0.5, and 14 of
    the 42 in December. So some of his are probably under 0.4, and missed with nothing in the log.
  - How loud the wake word was tells them apart better than its score. The log has it as the boost the
    command got (`command boosted +7 dB`; loud enough, and it isn't mentioned). From 1 to 27 December, half
    of the wakes with a command needed 7 dB or less, and half of the others 28 dB or more. At 10 dB or less
    were 33 of the 46 with a command, and 70 of the 1,331 without. So if it misses Nick, try a lower
    threshold for loud wakes only: for all of them, it would bring many more false ones.
- **Greetings (`greetings.py`) stand in for the two rising notes:** a hello for "projector on" and a goodbye for
  "projector off", in Japanese, by the time of day. Agreed with Nick on 28 December 2026.
  - Only for a plain "ok" to a power command: done, there and then (or nothing to do, as it's on already). An "off"
    that waits still gets "Righto…", and no goodbye when it goes out, as the listener isn't told.
  - `greetings/` in Nick's checkout holds the clips, `SOURCE.md` (where they came from, and their terms) and
    `greetings.csv` (when each plays). **Git ignores the folder,** as this repo is public and the clips may not be
    shareable. README.md's table of them, with the credit to the artist, repeats the times: change both.
  - "Thank you very much" is for `any` time: 33% of the time it plays in place of either (`ANY_TIME_CHANCE`), as he
    asked.
  - On the Pi they're in `/opt/x100-control/models/greetings/`, as install.sh keeps `models/` as it is. They go
    there apart from the zip (Releasing to the Pi, below). The listener reads them as it starts.
  - They're made equally loud, with the highest peak among them where the spoken replies' is. At matching peaks they
    differed by up to 5 dB. The gruff voice's own loudness was only estimated, with the same effect on the Mac's
    voices, as the Pi was off the network: from 1 dB quieter to 3 dB louder than these.
  - A greeting without its clip plays the rising notes (`chime_for`), and the log says why as it starts
    (`greetings: …`). Any other name it doesn't know plays the falling notes.
- **Everything is played at 48 kHz** (`play_rate` in `chimes.py`), not at the speaker's default rate.
  Until this fix (27 December), the voice and the chimes played three times too fast on the Jabra, and as
  much too high.
  - PortAudio asks the mic side first, and keeps its rate for the speaker: 16 kHz in the listener. But the
    Jabra's speaker asks for full USB packets (`bmAttributes 0x81` in `lsusb -v`), so Linux sends it 48
    samples a millisecond at any rate. 2 s of silence took 0.65 s at 16 kHz, and 2 s at 48 kHz.
  - Nick reported it on 7 December. That day's test missed it: while the service has the mic, any other
    program sees only the speaker, so its default is 48 kHz. That goes for `--play-replies` too.
  - PortAudio also drops what's left in its buffer when a stream stops, so each sound now has 0.2 s of
    silence after it.
  - The log says the rate (`chimes on …, at 48000 Hz`), and warns once if a spoken reply `plays too fast`.
  - In build 96c840f8, installed at 09:04 on 27 December. Nick heard a reply from it at 09:23, and it sounds
    right. There was no `plays too fast` in the log.
  - To hear the listener itself, say "Hey Jarvis, restart the projector" with the picture showing. It
    refuses out loud, and sends nothing. In standby, the same words restart the projector.
- **Spoken replies (`replies.py`) stand in for the level and falling notes.** Nick chose the voice on
  7 November 2026: Piper's semaine voice, speaker 2 ("Obadiah"), 3.5 semitones lower at the same
  pace, with a little growl and gravel ("gruff"; the "sillier" 6.5 semitones was too much).
  - The bridge gives each refusal a `reason` ("plug_off", "booting", …: `BridgeError`), and the
    listener picks the line from that, or from the code when there's no reason.
  - While it's left alone after a power cut, the reason is "booting" ("Give it a few minutes"), or with
    90 s of the wait left or less, "booting_minute" ("Give it a minute"): all of Nick's 60 s wait.
  - Its log says what it played after each command: `said "It didn't start. …"`, or the chime.
  - Clips are made once by `x100-listener --make-replies`, which install.sh runs. It fetches the
    voice first (80 MB, checksummed, unpacked only inside its own folder). They're named by a hash
    of the line, voice and effect, so changing any of them makes fresh clips at the next install.
  - A reply with no clip plays its chime. `REPLIES=chimes` turns the voice off.
  - Speech peaks at twice `CHIME_VOLUME`, as it sounds quieter than a tone at the same peak. Asked about
    the loudness too on 27 December, Nick said it sounds right.
- **On the Pi 3**, the wake word takes about 26 ms per 80 ms frame and the command spotter about
  24 ms.
- **Keep ONNX intra-op spinning off** (`allow_spinning=0` in `wake.py`). With it on, the listener
  used 236% CPU.
- **Thread defaults:** `WAKE_THREADS` and `KWS_THREADS` default to 2 on machines with 4 or more
  cores.
- **Wake word and spotter:** the wake word rests while the spotter listens. openWakeWord's raw
  buffer is capped at 16000 samples, which gives identical scores.
- **A missing mic:** the listener waits for it, and loads its models once the mic appears.

## Tests and checks

The code runs on Python 3.11 only, as the Pi does: `requires-python` in pyproject.toml says so,
and `.python-version` points uv at it. The listener needs it, as tflite-runtime has no Pi builds for
anything newer. Nick decided on 7 November 2026 to stay on 3.11 for the foreseeable future, so test
on 3.11 alone, and write code for it. tests/README.md has the details, including the real-speech tests.

    uv venv -p 3.11 .venv311                     # the Pi's Python; uv downloads it if needed
    uv pip install -p .venv311/bin/python -e '.[test]' numpy scipy
    .venv311/bin/python -m pytest -q -n 12       # 12 at a time: a bit over a minute

- **12 at a time (`-n 12`, from pytest-xdist),** however few cores there are, as nearly all of the tests' time
  is waiting. One at a time, without `-n`, they take about 10 minutes.
- **GitHub runs all of this too,** on each pull request and on `main`: `.github/workflows/checks.yml`, as two
  checks, Linters and Tests. Change a command here and there together.
- **pip refuses other Pythons, but uv doesn't:** uv ignores the upper bound in `requires-python`.
  install.sh asks uv for 3.11 by name, and here `.python-version` makes it uv's default.
- **Two exceptions run elsewhere:** `tools/make_release.py` runs under the Mac's own `python3`
  (3.13 now), using only the standard library. And the unused Alexa Lambda
  (`alexa/infra/template.yaml`) runs on AWS's Python 3.13.
- **Other skips need setting up first.** The Alexa schema tests and the real-speech tests skip until
  that's done, as tests/README.md describes.

    ruff check --select E4,E7,E9,F .                       # clean
    shellcheck deploy/*.sh tools/*.sh alexa/infra/*.sh     # clean

## Releasing to the Pi

- **Build:** `python3 tools/make_release.py` writes `x100-control.zip` in the folder above the repo.
  On Nick's Mac the repo is `~/Projects/x100-control`, so the zip is `~/Projects/x100-control.zip`.
  - The zip is stamped with a build ID, a hash of the released files. `x100ctl --version` and the
    service logs show it.
  - Build from a clean, committed tree.
  - Once Nick installs a build, tag its commit `build-<id>`.
  - It takes what's in the folder on disk, whether git has it or not, so anything private there has to be in its
    `SKIP_DIRS` or the like, as `greetings/` is.
- **Install,** from the repo folder on Nick's Mac:

      scp ../x100-control.zip x100-controller@x100-pi.local:
      ssh x100-controller@x100-pi.local
      rm -rf x100-control && unzip -q x100-control.zip && cd x100-control && sudo deploy/install.sh

  - Builds up to 3dc308bf left a root-owned cache file in the unpacked folder: their package check
    ran Python as root from it, which also imported the unpacked copy, not the installed one.
    install.sh now runs its Python with `-P` and clears any root-owned cache it finds there. The
    first install after them (6242a37a, 22 November) needed `sudo rm` once, and left nothing of
    root's behind, so a plain `rm` works now.

  - `install.sh` keeps bridge.env, listener.env, config/, models and clips. It clears anything else out of
    `/opt/x100-control`, including copies like `bridge.env.bak-…`, so keep those somewhere else.
  - It ends by printing the installed build ID. Check that it matches the one make_release printed.
  - Older zips from before the move may still be in Nick's home folder. Never send those.
- **Install over SSH:** Nick's SSH key is on the Pi, so `scp` and read-only `ssh` commands work from
  his Mac. sudo there needs his password (`sudo -n true` fails). So run the install in a tab of his
  Terminal panel, as `ssh -t x100-controller@x100-pi.local 'rm -rf x100-control && unzip -q
  x100-control.zip && cd x100-control && sudo deploy/install.sh'`, and he types the password there.
  It ends with `Installed: … (build <id>, …)` and `Connection to x100-pi.local closed.`
- **The greetings go separately,** the first time and whenever a clip or a time changes. `scp -r greetings
  x100-controller@x100-pi.local:`, then in a tab of Nick's Terminal panel, for his password, the `sudo rsync` command
  in README.md (Greetings). It lets the `x100` user read them (on the Mac, only Nick can), and restarts just the
  listener. Its log should then say `greetings: 7 in /opt/x100-control/models/greetings`.
- **Tags so far:** `build-94bd0861`, `build-e776ca5b`, `build-df034892`, `build-91c5549f`,
  `build-bbc37ab4`, `build-2d0dd24e`, `build-3dc308bf`, `build-6242a37a`, `build-a9e3a9ea`,
  `build-3c55fa0d`, `build-8f216d82`, and `build-96c840f8`, the build installed since 09:04 on 27 December.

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

## Open items (as of 2026-12-28)

- **The greetings aren't on the Pi yet,** and nobody has heard them on the Jabra. They need a build with
  `greetings.py`, and then the clips (Releasing to the Pi, above). Then Nick is to say whether they're as loud as the
  gruff voice.
- **The standby hangs are far rarer now the bridge asks nothing in standby, but they haven't stopped:**
  2 since 5 December (its quirks, above). The hang test ran from 18 October to 5 December, and is closed.
  - None in the 20 standby periods from 09:00 on 17 December to 27 December.
  - From 17:06 on 2 November to 17 November it hung in 5 of 18 standby periods (7, 8, 9, 16 and
    17 November), with build bbc37ab4, hourly checks (`X100_POWER_CHECK_SECONDS=3600`), and the
    CEC traffic cut (the Fire TV stick removed, the Roku's "1-touch play" off). From 18 to 27
    October, at one check every 2 s, it was 4 of 9. So neither change stopped it.
  - **Since 16:53 on 17 November:** build 2d0dd24e (3dc308bf since 17:34: the "Give it a minute"
    reply, and serial times without the pause between commands; 6242a37a since 19:07 on 22
    November: the backstop, off, and the hold after a start timed from the start its draw shows;
    a9e3a9ea since 12:31 on 7 December: "on" from the standby that answers like on, by the watts;
    3c55fa0d since 11:18 on 17 December: the Wi-Fi check, the waiting "off" and the waiting restart;
    8f216d82 since 13:32 that day: the waiting "on"; 96c840f8 since 09:04 on 27 December: the voice and
    the chimes at 48 kHz),
    with `X100_PLUG_MQTT=127.0.0.1:1884`, `X100_PLUG_PREFIX=x100-plug`, `X100_PLUG_STATE=true` and
    `X100_POWER_UP_QUIET_SECONDS=60` added to bridge.env. While the plug's readings are fresh, the
    bridge asks the projector nothing in standby, and nothing after an "off". It still sends its own
    serial "off".
  - **The result, read on 5 December:** no hangs in 16 standby periods, 6 of them after the
    bridge's own "off". All 17 voice commands got "ok". The numbers are with its quirks, above.
    Keep `X100_PLUG_STATE=true` in Nick's bridge.env.
  - If a hang comes back after the bridge's "on", the backstop now restarts it at the wall by
    itself (`backstop:` lines in the log). Otherwise, read the plug before anyone power-cycles it
    (MQTT, above), then try the remote twice, about 70 s apart. Then look in the log for `no
    reading from the projector's plug`: without the plug's readings, the bridge asks the projector
    again. If they were fresh, the questions aren't the whole story: look next at its firmware and
    its standby settings. RS-232 control has to stay on.
  - The 60 s wait after the power returns, in place of 300 s: the longest boot after a power-up
    seen so far (53 s) and a few seconds more. When the wait ends the bridge asks everything at
    once, so this is when the first questions arrive. The evidence, in seconds after the power
    returns:
    - 0–30: only the power query answers, and questions every second from the start hung it twice.
      On 17 November it was still answering only the power query at 34 s.
    - 0–53: the boot shows in the plug's watts. On 9 November: a peak of 19.6 W at 33 s, then a
      steady 12 W from 53 s. On 17 November: a peak of 18.9 W at 36 s, and 12.8 W by 43 s.
    - 46: on 17 November its remote started it as usual 46 s after the power returned.
    - 65: on 6 December, after a restart of the plug, the bridge's full reading at the end of its
      60 s wait came about 65 s after the power returned. It found an ordinary standby, and was
      fine.
    - 60-61: on 7 December, the backstop's reading at the end of its 60 s wait, and a trace's
      reading and serial "on" 61 s after a cut by the plug, were fine. That's the earliest question
      known to be safe.
    - 80 to 300: on 7 November a full reading and "on" came somewhere in this range after a plug
      power-cycle, and were fine.
    - 480 and more: full readings 8, 9 and 13 minutes after power-ups on 15 October were fine.
    - The 300 s came with the first build, with no reason recorded.
    - Not a power-up: on 16 November, after a remote press out of a hang, a boot-like draw was
      still going at 65 s, when the second press came at 72 s.

    The wait never starts before the power returns: it counts from the plug's report, the
    projector's first answer to a check, or the Pi's own start-up. To show 60 s safe directly: stop
    the bridge, press the plug's button (it comes back on after 2 minutes), run `x100ctl status`
    60 s after it does, then start the projector with its remote.

  To keep count:
  - `journalctl -u x100-bridge | grep "standby period:"`: one line per standby period, saying how
    and when it began, what was asked meanwhile, and how it ended (started, hung, or a cut).
  - The `plug:` lines show every start and "off", by the bridge or not, and each "on" a hang ignored.
  - The daily `in the last 24 h:` lines give the totals, hangs included.
- **Recordings of the plug, on the Pi.** The `x100-plug-recorder` service has recorded every message
  from the plug since 16:53 on 17 November: `journalctl -u x100-plug-recorder`, one line each, and
  it survives restarts. It shows every start and "off", however made, each fan run and each boot.
  - Before it, from 20:11 on 8 November to 16:59 on 17 November, a temporary `mosquitto_sub`
    recorded the same to `~/plug-capture.log` (11.6 MB), the source of most of November's findings.
    It was stopped with Nick's OK. Keep the log: delete it only with his OK.
- **The bridge has read the plug since 17 November.** It sees the plug's off and on, its restarts,
  and the projector being unplugged from it, so a cut between hourly checks is no longer missed.
  - Why: on 7 November it hung in standby, and Nick power-cycled it with the plug's button, off for
    about 30 s. With hourly checks the bridge saw nothing, so an "on" while it booted would have gone
    straight to it. His "on" came 1.5 to 5 minutes later, and worked. On 2 November a restart of the
    plug for a settings change went unseen the same way.
  - Power-cycling a hang (the backstop): agreed with Nick on 22 November 2026, built, and turned on
    at 21:07 on 6 December (`X100_PLUG_BACKSTOP=true`). With few hangs now, it seldom acts.
    Nick set it up himself, with two scripts that are now in `deploy/` (`x100-mqtt-setup.sh`, and
    `x100-backstop.sh check|on|off`):
    - The plug's MQTT control is on. RPC over MQTT stays off.
    - The broker has a login for the bridge, `x100-bridge`, on port 1884, that may publish to
      `x100-plug/command/switch:0` and nothing else. Its password was made up on the Pi and written
      straight into bridge.env (`X100_PLUG_CONTROL_USER`, `X100_PLUG_CONTROL_PASSWORD`), so nobody
      has seen it.
    - The checks in `docs/plug-backstop.md`, with the bridge stopped: the plug ignored an `off` from a
      client without that login, and switched off, and on 30 s later, for the bridge's login.
    - A restart when asked worked on 7 December, at 11:22, in standby: the reply at once, the plug
      off for 30 s, the 60 s wait, one reading. It found the standby that answers like on, so it
      sent no "on" and there was no picture: the reason for the change above.
    - A restart by itself, after a hang, has worked both times: at 13:15 on 8 December and 08:43 on 17
      December. It had started again 1 min 46 s after the "on" that hung.
    - On 17 December it first refused, twice: the projector had gone off less than 2 minutes before
      ("restart_wait"). Nick had to ask a third time. So he agreed that day that it should say it will
      restart it shortly, and do it once the 2 minutes are up (its quirks, above).
- **Telling on from standby by the plug's watts (`X100_PLUG_STATE`), on since 17 November.** It
  showed that the questions after an "off" hung it (above).
  - The 25 W and 50 W bands hold against the starts and "off"s recorded from 8 to 16 November (its
    draw, above). From 17 November to 5 December the bridge's `plug:` lines found 16 starts and 16
    "off"s, each with the right cause.
  - Still off by default in the code. README.md and `bridge.env.example` no longer call it an
    experiment, and recommend it for an X100-4K. Making it the default when a plug is set is a
    possible next step.
- **A crash between 16 and 18 October** happened before the journal was persistent. Nick doesn't
  remember the details, so it can't be placed.
- **"On" from the standby that answers like on, agreed on 7 December** (its quirks, above). In build
  a9e3a9ea, installed at 12:31 that day. Seen on the real projector on 8 December: the backstop's "on"
  went out from there at 13:17:29, and it started (`backstop: done: the projector has started, from the
  standby that answers as if it were on`).
- **`x100-wifi-watch`, the waiting "off" and the waiting restart,** built on 17 December, are in build
  3c55fa0d, installed at 11:18 that day. `x100-wifi-watch` started, and logged `watching the Wi-Fi: …`.
  How it does against a real failure isn't known yet, as that can't be staged without cutting the Pi off:
  look for its lines in `journalctl -u x100-wifi-watch` after the Pi next drops out. By 27 December it
  hadn't had to step in: NetworkManager had recovered by itself each time. The waiting restart
  hasn't been needed yet either: look for `backstop: … waiting until`.
- **The "on" that was answered "ok" but not sent,** found in the simulator on 17 December and fixed that
  day with Nick's OK (its quirks, above: the 120 s after a start). In build 8f216d82, installed at 13:32.
  - Seen on the real projector at 17:10 that day: its remote had started it and switched it off again, and
    "on" came 8 s later. It waited until 120 s after the start, went out, and the projector started.
  - One gap is left, as too rare to matter: by the plug's watts, if it goes off again within about 17 s of
    a start, before its draw has reached 50 W, "on" still gets "ok" until the 120 s are up. Whether it
    takes an "off" that early isn't known (the simulator's doesn't).
- **Not yet shown on the real projector:** that the power query every 2 s is harmless while it boots.
  So far only a single power query during a boot is known to be fine. `x100ctl trace --power-only
  --interval 2` across a power-up would show it.
