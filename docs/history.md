# What's been tried, and what was installed when

Settled items, kept for looking back on. What's still open is in CLAUDE.md. All dates are in 2026, unless they say otherwise.

## Builds on the Pi

Each build's commit has the tag `build-<id>`.

| Build | Installed | What it brought |
|---|---|---|
| `94bd0861` | 14 October | The first |
| `e776ca5b` | 15 to 18 October | "On" isn't believed after a power cut; in standby, only the power query, every 2 s |
| `df034892` | 18 October | Every change of power state in the log |
| `91c5549f` | 30 October, 17:35 | One missed reply isn't taken for a cut; the log says what came before a hang. With it, checks went to once an hour (`X100_POWER_CHECK_SECONDS=3600`) |
| `bbc37ab4` | 2 November | A standby reading is checked again when it was on |
| `2d0dd24e` | 17 November, 16:53 | The plug's readings, `X100_PLUG_STATE`, fuller logs |
| `3dc308bf` | 17 November, 17:34 | The "Give it a minute" reply, and serial times without the pause between commands |
| `6242a37a` | 22 November, 19:07 | The backstop, off, and the hold after a start timed from the start its draw shows |
| `a9e3a9ea` | 7 December, 12:31 | "On" from the standby that answers like on, by the watts |
| `3c55fa0d` | 17 December, 11:18 | The Wi-Fi check, the waiting "off" and the waiting restart |
| `8f216d82` | 17 December, 13:32 | The waiting "on" |
| `96c840f8` | 27 December, 09:04 | The voice and the chimes at 48 kHz |
| `b36ad2db` | 29 December, 10:21 | The greetings, the power fixes and smaller things below, and a listener that ends if its mic goes as it loads, instead of sticking |
| `e9ad9cd2` | 29 December, 11:26 | Spoken answers to a change of input. With it, phrases for HDMI 1 and 2 went into `listener.env` (`EXTRA_PHRASES`). Switching worked with the projector on; from standby, the listener missed it ([listener.md](listener.md)) |
| `1cf456d9` | 29 December, 13:11 | "HDMI one" to "HDMI four" heard however they're spelt, the codes for HDMI 3 and 4, and in the log, how loud each "Hey Jarvis" was, and what followed a missed command. With it, phrases for HDMI 3 and 4. An input asked for from standby waited, and went in. But only 4 of 11 commands were caught ([listener.md](listener.md)) |
| `aec03b17` | 29 December, 14:37 | "Switch to HDMI …" heard the way Nick says it: three more spellings of "HDMI", and part of "switch to" is enough. Tuned on a recording of him ([listener.md](listener.md)). Nothing changed in the settings. "Switch to HDMI three" worked first time that evening, and "two" and "one" worked on 2 January 2027 |
| `75a1f6d9` | 2 January 2027, 20:27 | `x100-wifi-watch` puts back network settings that a power cut has wiped, and restarts a stuck Wi-Fi chip ([pi-and-plug.md](pi-and-plug.md)). The restart was tried once, and worked. Nothing else changed |

## The hang test, 18 October to 5 December

- **The standby hangs are far rarer now the bridge asks nothing in standby, but they haven't stopped:**
  2 since 5 December, and a third on 2 January 2027, when the Pi had been without the plug's readings for 3 days
  ([x100-4k.md](x100-4k.md)). The hang test ran from 18 October to 5 December, and is closed.
  - None in the 20 standby periods from 09:00 on 17 December to 27 December.
  - From 17:06 on 2 November to 17 November it hung in 5 of 18 standby periods (7, 8, 9, 16 and
    17 November), with build bbc37ab4, hourly checks (`X100_POWER_CHECK_SECONDS=3600`), and the
    CEC traffic cut (the Fire TV stick removed, the Roku's "1-touch play" off). From 18 to 27
    October, at one check every 2 s, it was 4 of 9. So neither change stopped it.
  - **Since 16:53 on 17 November** (build 2d0dd24e), with `X100_PLUG_MQTT=127.0.0.1:1884`,
    `X100_PLUG_PREFIX=x100-plug`, `X100_PLUG_STATE=true` and `X100_POWER_UP_QUIET_SECONDS=60` added to
    bridge.env: while the plug's readings are fresh, the bridge asks the projector nothing in standby, and
    nothing after an "off". It still sends its own serial "off".
  - **The result, read on 5 December:** no hangs in 16 standby periods, 6 of them after the bridge's own
    "off". All 17 voice commands got "ok". The numbers are in [x100-4k.md](x100-4k.md). Keep
    `X100_PLUG_STATE=true` in Nick's bridge.env.

## Reading the plug, and the backstop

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
      sent no "on" and there was no picture: the reason for the change on 7 December.
    - A restart by itself, after a hang, has worked both times: at 13:15 on 8 December and 08:43 on 17
      December. It had started again 1 min 46 s after the "on" that hung.
    - On 17 December it first refused, twice: the projector had gone off less than 2 minutes before
      ("restart_wait"). Nick had to ask a third time. So he agreed that day that it should say it will
      restart it shortly, and do it once the 2 minutes are up ([bridge.md](bridge.md)).

## On or standby by the plug's watts

- **Telling on from standby by the plug's watts (`X100_PLUG_STATE`), on since 17 November.** It
  showed that the questions after an "off" hung it ([x100-4k.md](x100-4k.md)).
  - The 25 W and 50 W bands hold against the starts and "off"s recorded from 8 to 16 November
    ([x100-4k.md](x100-4k.md), what it draws). From 17 November to 5 December the bridge's `plug:` lines
    found 16 starts and 16 "off"s, each with the right cause.
  - Still off by default in the code. README.md and `bridge.env.example` no longer call it an
    experiment, and recommend it for an X100-4K. Making it the default when a plug is set is a
    possible next step.

## Five faults found by reading the code, 28 December

Found in a review of the code, and fixed the same day with Nick's OK. Only the first is known to have happened on the real
projector, as it did every time. The others were shown in the simulator. The fixes are in build b36ad2db. The first was
seen as it was installed: the bridge started in standby, and asked the projector nothing before the "on" that started it
14 minutes later. The others haven't been tried on the real one yet. The fourth couldn't come up in Nick's house
until the next build, as his `listener.env` had no phrases for inputs. [bridge.md](bridge.md) says what the bridge
does now.

1. **It questioned the projector in standby** as the bridge started, and after every power cut, though the plug's watts
   already said it was in standby. The first of the two hangs since 17 November came in a standby with such a reading.
2. **It forgot its timers when it restarted.** An "off" could then go out within the 120 s after a start.
3. **It sent "on" or "off" twice when an answer was lost.** One that came with a bit wrong got the caller no answer at all.
4. **"Projector HDMI two" from standby never switched the input.** It was sent before the projector takes commands.
5. **It went by the plug's last reading for 3 minutes after the plug had gone.** If its remote had switched the projector
   off meanwhile, "on" got "ok" and nothing was sent.

In 2,000 random evenings in the simulator, with Nick's settings and far more going wrong than in his house, the bridge put
8,900 questions to a sleeping projector instead of 13,400. An "off" went out too soon after a start in none, instead of 8.
What it still gets wrong there comes from a plug that's out of touch, or its remote pressed in the last few seconds.

## Four smaller things from the same review, 29 December

Fixed with Nick's OK. The first two could have sent the projector something at the wrong moment. The simulator showed
both, but neither is known to have happened on the real one.

1. **A command that timed out could still go out,** up to a minute after it was asked for. In the simulator, an "on" did
   so just as the projector's remote was starting it. Now it's dropped ([bridge.md](bridge.md)).
2. **`x100ctl probe` and `x100-bridge --check` asked the projector everything,** which hangs it while it boots, and
   install.sh suggested `probe` after every install. Now both ask only the power query, and the rest of `x100ctl` first
   asks whether the projector has had power for 5 minutes. install.sh gives its steps only when something needs setting
   up.
3. **Each install deleted the copies of bridge.env** that the plug's scripts make beside it.
4. **README.md still said that a real voice and the Jabra were untested.**

## Other settled items

- **A crash between 16 and 18 October** happened before the journal was persistent. Nick doesn't
  remember the details, so it can't be placed.
- **"On" from the standby that answers like on, agreed on 7 December** ([bridge.md](bridge.md)). In build
  a9e3a9ea, installed at 12:31 that day. Seen on the real projector on 8 December: the backstop's "on"
  went out from there at 13:17:29, and it started (`backstop: done: the projector has started, from the
  standby that answers as if it were on`).
- **`x100-wifi-watch`, the waiting "off" and the waiting restart,** built on 17 December, are in build
  3c55fa0d, installed at 11:18 that day. `x100-wifi-watch` started, and logged `watching the Wi-Fi: …`.
  By 27 December it hadn't had to step in: NetworkManager had recovered by itself each time. On 30 December it did,
  and couldn't help: first the Wi-Fi chip had stuck, and then a power cut had wiped the saved settings
  ([pi-and-plug.md](pi-and-plug.md)). Its repairs for both are in build 75a1f6d9, since 2 January 2027.
  The waiting restart hasn't been needed yet: look for `backstop: … waiting until`.
- **The "on" that was answered "ok" but not sent,** found in the simulator on 17 December and fixed that
  day with Nick's OK ([bridge.md](bridge.md), the 120 s after a start). In build 8f216d82, installed at 13:32.
  - Seen on the real projector at 17:10 that day: its remote had started it and switched it off again, and
    "on" came 8 s later. It waited until 120 s after the start, went out, and the projector started.
  - One gap is left, as too rare to matter: by the plug's watts, if it goes off again within about 17 s of
    a start, before its draw has reached 50 W, "on" still gets "ok" until the 120 s are up. Whether it
    takes an "off" that early isn't known (the simulator's doesn't).
