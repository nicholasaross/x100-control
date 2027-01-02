# x100-control: local voice control for the ViewSonic X100-4K

ViewSonic retired the vRemote cloud service in April 2026, which took Alexa and Google voice control
with it. This replaces it with one small box by the projector and nothing in the cloud:

> **"Hey Jarvis, projector on."** … two rising notes, and the projector starts.

```
Projector room: everything on one Raspberry Pi 3

 Jabra Speak 510 ─USB─► x100-listener ──127.0.0.1:8661──► x100-bridge ─USB-RS232─► X100-4K
 (mic and chimes)        1 "Hey Jarvis"         openWakeWord       queues commands      RS-232 port
                         2 "projector on/off"   sherpa-onnx        during warm-up,
                         3 chime                                   polls the state
```

* **Fast.** About half a second from the end of "projector on" to the projector receiving the command,
  measured (see [How well it works](#how-well-it-works)), against an estimated 1.5–3 s through Alexa.
* **Private.** Voice control needs no network at all: mic, Pi and projector are wired together. Audio
  never leaves the Pi, both services are firewalled to your local network, and the wake-word engine's
  Microsoft telemetry is switched off (see [Privacy](#privacy)). The Pi uses Wi-Fi only for setting up,
  updates and SSH.
* **Hard to set off by accident.** It needs the wake word *and* a command straight after it. Speech
  without "Hey Jarvis", chatter after it, a minute of film-like noise: none of it acted in testing.
* **Room to grow.** The bridge can also take commands from your network (a phone shortcut, say), and
  the optional Alexa route runs on the same Pi without moving anything ([Other layouts](#other-layouts)).

## What you can say

Say "Hey Jarvis", then the command, in one breath or with a pause of up to 3.5 seconds.

| Say | Does |
|---|---|
| "Hey Jarvis, projector on" / "…turn on the projector" / "…switch on the projector" | Power on, including from standby |
| "Hey Jarvis, projector off" / "…turn off the projector" / "…turn the projector off" | Power off |
| "Hey Jarvis, restart the projector" / "…reboot the projector" | Only with the backstop (below): switches its plug off for 30 s, then on, and once it has booted, switches the projector on. Not while it's on. Within 2 minutes of a start or an "off", it says so, waits, and then does it |

What you hear back:

| You hear | Meaning |
|---|---|
| two rising notes, or a [greeting](#greetings) of your own | done: the projector accepted it |
| a gruff voice | anything else, said out loud: "Righto. It'll go off in a minute or two." when it waits (an "off" in the 2 minutes after a start, say), and what went wrong when it didn't work, such as "The plug's switched off…" or "The power's only just come back. Give it a few minutes." The log says more. |
| one low note | heard "Hey Jarvis" but no command after it |

The voice is Piper's semaine voice, as its gloomy "Obadiah", made lower and gruffer. The install makes
its clips once, downloading the voice (80 MB) the first time. `x100-listener --env-file listener.env
--play-replies` plays them all, to check how they sound and how loud (`CHIME_VOLUME` sets both). The lines
are in `x100_listener/replies.py`. Without the clips, or with `REPLIES=chimes` in listener.env, you hear
chimes instead: two level notes when it waits, and two falling notes when anything went wrong.

More phrases (inputs, mute, volume) are one line of settings each: see [More commands](#more-commands).

### Greetings

With voice clips, "projector on" can get a hello and "projector off" a goodbye, by the time of day, in place of the
two rising notes. A [change of input](#more-commands) can get a thank-you. Everything else sounds as before: an "off"
or an input that has to wait still gets "Righto…", and nothing more when it's done.

The clips used here are by the voice artist **[Maya Hinanogi](https://hinanogimaya.com/) (雛乃木まや)**, whose
[free voice clips](https://hinanogimaya.com/download/) anyone may use, commercially or not. Credit isn't required,
but the site says it's very welcome. Thank you!

| Projector | Plays from | Phrase | Meaning | Original clip |
|---|---|---|---|---|
| on | 05:00 | おはようございます (ohayou gozaimasu) | Good morning | [voice-ohayougozaimasu.wav](https://hinanogimaya.com/459/) |
| on | 12:00 | こんにちは (konnichiwa) | Hello, or good afternoon | [voice-konnithiha.wav](https://hinanogimaya.com/459/) |
| on | 21:00 | こんばんは (konbanwa) | Good evening | [voice-konbanha.wav](https://hinanogimaya.com/459/) |
| off | 05:00 | いってらっしゃい (itterasshai) | Have a good day (said to someone heading out) | [voice-itterassyai-akarume.wav](https://hinanogimaya.com/2844/) |
| off | 11:00 | また明日 (mata ashita) | See you tomorrow | [voice-mata-ashita-akarume.wav](https://hinanogimaya.com/2986/) |
| off | 21:00 | お休みなさい (oyasuminasai) | Good night | [voice-oyasuminasai-akarume.wav](https://hinanogimaya.com/753/) |
| on or off, 33% of the time; a change of input, every time | any time | ありがとうございます！ (arigatou gozaimasu) | Thank you very much | [voice-arigatou-gozaimasu-akarume.wav](https://hinanogimaya.com/624/) |

Each one links to its page on the artist's site, to hear it and download it. The clips aren't in this repo, as the
site doesn't say whether they may be passed on. The copies used here are changed a little: the silence is trimmed,
the volume matched, and they're 48 kHz mono.

To use these or your own, put them in a folder called `greetings`, as 16-bit mono WAV files. Git ignores the folder,
and it's never in the release zip. A `greetings.csv` in it says when each one plays. For example:

```
filename,english_translation,type,play_from
morning.wav,Good morning,greeting,05:00
evening.wav,Good evening,greeting,18:00
see-you-tomorrow.wav,See you tomorrow,goodbye,05:00
good-night.wav,Good night,goodbye,21:00
thanks.wav,Thank you,either,any
```

* `type` is `greeting` (for "on"), `goodbye` (for "off") or `either`.
* A clip plays from its `play_from` until the next of its type starts, past midnight too. The time is the Pi's own
  (`timedatectl` shows it, with its time zone).
* One with `any` there plays 33% of the time, whatever the hour, in place of the one for the time of day. If its
  `type` is `either`, it's also what plays for a change of input, every time.

Then copy the folder to the Pi, and from there to where the listener can read it. This is also how to change a clip
or a time later. Upgrades keep them.

```bash
scp -r greetings x100-controller@x100-pi.local:
ssh -t x100-controller@x100-pi.local 'sudo rsync -rtp --delete --chown=x100:x100 --chmod=D755,F644 greetings/ /opt/x100-control/models/greetings/ && sudo systemctl restart x100-listener'
```

The listener's log then says how many it has (`greetings: 5 in …`), and what's wrong with any it can't play: you
hear the two rising notes for those. `--check` says which would play now, and `--play-replies` plays them after the
spoken replies. They're made equally loud, and `CHIME_VOLUME` sets how loud. For the notes again, remove the Pi's
`models/greetings` folder and restart the listener.

## What you need

* A **Raspberry Pi 3 B or B+** (1 GB; any newer Pi works too), a good **5 V 2.5 A** supply (the Jabra
  and the serial adapter draw power from the Pi) and an 8 GB+ SD card.
* Your **Jabra Speak 510**, plugged in by USB. It's a standard USB sound card, and its speaker plays the
  chimes. If `--test-mic` shows it struggling while a film plays, the step up is the **ReSpeaker
  XVF3800 USB 4-Mic Array** (the plain USB version: the kit with a XIAO ESP32 board ships with
  different firmware), with a small powered speaker on its 3.5 mm jack for the chimes.
* A **USB to RS-232 adapter** with a DB9 plug. It must be true RS-232 (FTDI or Prolific chip), not a
  3.3 V "TTL" serial cable, which is a different thing and can't talk to the projector.
* A **DB9 null-modem cable**, from the adapter to the projector's RS-232 port (DB9). Both ends are
  usually male, so the cable is female to female; check the projector's port before buying. A
  null-modem adapter on a straight cable does the same job.
* Perhaps a **USB extension** for the Jabra: see [placement](#4-placement-and-tuning).
* About an hour.

---

## 1. Projector settings

On the projector: **Setting → Advanced Settings → RS-232 Control → On**. That's all; the projector
doesn't need to be on your network.

## 2. Wire it up

Pi → USB → RS-232 adapter → null-modem cable → the projector's **RS-232** port. Jabra → USB → Pi. The
serial link runs at 115200 baud, 8N1; only pins 2, 3 and 5 are used.

## 3. The Raspberry Pi

**Flash the SD card** with [Raspberry Pi Imager](https://www.raspberrypi.com/software/): device
*Raspberry Pi 3*, OS *Raspberry Pi OS (other) → **Raspberry Pi OS Lite (64-bit)***. It must be the
**64-bit** image: the wake-word engine needs onnxruntime, which has no 32-bit ARM build. In Imager's
settings set the hostname `x100-pi`, the user `x100-controller`, your Wi-Fi, and turn on SSH.

**Install** from your Mac or PC, in the folder with the zip, with the adapter and the Jabra plugged
into the Pi:

```bash
scp x100-control.zip x100-controller@x100-pi.local:
ssh x100-controller@x100-pi.local
sudo apt update && sudo apt install -y unzip    # if the image doesn't have it
unzip x100-control.zip && cd x100-control
sudo deploy/install.sh
```

That installs everything in `/opt/x100-control` and needs no editing afterwards:

* the system packages, a Python 3.11 environment (fetched by `uv` if the OS has a newer Python), and
  the models (about 10 MB, checksum-verified);
* `bridge.env`, with the serial adapter found automatically (its `/dev/serial/by-id/…` name, which
  survives reboots) and the bridge's API kept to the Pi itself;
* `listener.env`, pointed at that bridge, with a freshly generated token that the two share;
* two systemd services, `x100-bridge` and `x100-listener`, running as an unprivileged `x100` user,
  and a third, `x100-plug-recorder`, which records a smart plug's readings if you have one;
* a small service, `x100-wifi-watch`, that keeps the Pi on the Wi-Fi. It rejoins if the Pi gives up on it, restarts
  the Wi-Fi chip if that's stuck, and puts back the Pi's network settings if a power cut has wiped them. Voice
  control works without the Wi-Fi, but the bridge needs it to read and switch a smart plug.

To upgrade, copy the new zip over in the same way, then run
`rm -rf x100-control && unzip x100-control.zip && cd x100-control && sudo deploy/install.sh`.
It keeps your settings and restarts the services, so the new code is running when it finishes.
Releases up to build 3dc308bf left a file of root's in that folder: if `rm` says "Permission
denied", use `sudo rm -rf x100-control` this once.

The install ends by printing the release it installed, and you can check that any time:

```bash
/opt/x100-control/.venv/bin/x100ctl --version     # e.g. x100-control 2.0.1 (build 3f9c2a1b, 2026-10-12)
```

Every zip has its own build, a fingerprint of all its files, so the same build means the same code.
The services log the same line when they start (`journalctl -u x100-bridge -u x100-listener`), and
the listener's `--check` says whether the bridge is on the same build.

**Check the projector answers.** Only one program can use the serial port at a time, so stop the
bridge while you do:

```bash
cd /opt/x100-control
sudo systemctl stop x100-bridge
sudo -u x100 .venv/bin/x100ctl --env-file bridge.env probe       # should say "two-way OK"
sudo -u x100 .venv/bin/x100ctl --env-file bridge.env on --wait   # the projector should start
sudo -u x100 .venv/bin/x100ctl --env-file bridge.env learn-inputs   # optional
sudo systemctl start x100-bridge
```

If the projector's mains power has been off, leave it for 5 minutes first. While it boots, anything
but `probe`, `listen` and `trace --power-only` hangs it, so `x100ctl` asks you about that before the
rest. Answer `y` if it has had power for longer.

`learn-inputs` asks you to select each input with the remote and records the code the projector
reports. An X100-4K's codes for HDMI 1 to 4 are built in, so you only need it for other inputs, or if a
command goes to the wrong one.

**Check the mic.** Likewise, stop the listener first:

```bash
sudo systemctl stop x100-listener
sudo -u x100 .venv/bin/x100-listener --env-file listener.env --list-devices   # the Jabra should be listed
sudo -u x100 .venv/bin/x100-listener --env-file listener.env --test-mic       # live scores, sends nothing
sudo -u x100 .venv/bin/x100-listener --env-file listener.env --check          # models, mic, bridge, power
sudo systemctl start x100-listener
journalctl -f -u x100-listener -u x100-bridge                                   # watch it work
```

**Optional: a smart plug on the projector's mains.** A Shelly Gen2 plug (a Shelly Plus Plug, say)
lets the bridge see every power cut, tell on from standby without asking the projector, and restart
a hung projector at the wall ([How well it works](#how-well-it-works) says why that matters for an
X100-4K). From the unpacked release folder:

```bash
sudo deploy/x100-mqtt-setup.sh
```

It sets up Mosquitto on the Pi. The plug signs in from your network, on port 1883, with a password
you choose the first time. Programs on the Pi read it on port 1884, with no password. It also makes
the bridge a broker login of its own, for the backstop, and writes it into `bridge.env`, so nobody
types or sees it. In the plug's web page, turn MQTT on with the server it prints, user `x100-plug`,
your password, the prefix `x100-plug`, and "Generic status update over MQTT". Set the plug to come
on at power-up, with an auto-on after 2 minutes, so the projector always gets its power back. Then
add these to `/opt/x100-control/bridge.env`, and `sudo systemctl restart x100-bridge`:

```
X100_PLUG_MQTT=127.0.0.1:1884
X100_PLUG_PREFIX=x100-plug
X100_PLUG_STATE=true
```

For the backstop too, tick "MQTT control" in the plug's MQTT settings, and leave "RPC over MQTT"
off. That page shows its password box empty, and saving it so clears the password: type it again
each time you save. Saving also restarts the plug, which is a power cut for the projector. With the
projector in standby:

```bash
sudo deploy/x100-backstop.sh check   # stops the bridge; the plug goes off for 30 s, and back on
sudo deploy/x100-backstop.sh on      # 5 minutes later: the backstop on, and the bridge started
```

`sudo deploy/x100-backstop.sh off` turns it off again.

## 4. Placement and tuning

**Where the Jabra sits matters more than anything else.** The Pi can stay by the projector, but put
the Jabra on a side table **by the seats, facing you**, and away from whatever plays the film's sound.
If that's the projector's own speakers, a USB extension cable gets the Jabra over to you: up to 5 m
passive, or an active one beyond. The Jabra's echo cancellation only removes what *it* plays; it
can't remove the film.

**`--test-mic`** shows the wake score live, the input level, how long each 80 ms frame takes and
whether the Pi is keeping up:

```
wake 0.97 [###################] level  -31.2 dBFS  frame  21.4 ms  cpu  34%  overruns 0  listening
  12.40 s  wake word (score 0.97, peak -6 dB)
  13.36 s  heard "projector on" 0.9 s after the wake word -> power=ON
```

1. Say "Hey Jarvis" a few times from your seat. Your scores should land well above `WAKE_THRESHOLD`
   (0.4). If they hover around it, lower it to 0.3.
2. Play a film at your usual volume and watch for a while. The score should stay near zero. If the
   film pushes it over the threshold, raise it (0.5–0.6), move the Jabra, or turn the "didn't catch
   that" note off with `UNCLEAR_CHIME=false`.
3. Say the full commands, with and without the film. If "Hey Jarvis" works but commands are missed,
   look at each `peak`. Near 0 dB you're too loud for the mic: move it further off, or speak more softly.
   Otherwise try `KWS_BOOST=2.5` or `KWS_THRESHOLD=0.15`.
4. Check the Pi keeps up: frame times well under 80 ms and `overruns 0`. If not: run `--check` (it
   reports under-voltage), compare thread settings (see [Speed on the Pi 3](#speed-on-the-pi-3)), or
   move the SD card to a Pi 4 (same image).
5. Once everything works, try `X100_MIN_GAP=0.03` in `bridge.env` (then
   `sudo systemctl restart x100-bridge`). It shortens the pause the bridge keeps between commands to
   the projector, taking most of 0.1 s off every command. Go back to 0.1 if the projector ever
   ignores one.

Every setting is described in `deploy/listener.env.example` and `deploy/bridge.env.example`.
`SAVE_CLIPS_DIR=clips` keeps a WAV of everything that triggers the listener; replay one with different
settings using `x100-listener --env-file listener.env --wav clips/<file>.wav` (nothing is sent).

## More commands

Add phrases in `listener.env` with `EXTRA_PHRASES`, numbers written as words. The ops are the
bridge's: `power`, `input` (an input's name, such as "HDMI 3"), `volume` (0–50), `volume_delta`,
`mute`, `key` (a remote key code). For example, on one line:

```
EXTRA_PHRASES={"switch to HDMI one": [{"op": "input", "value": "HDMI 1"}], "switch to HDMI two": [{"op": "input", "value": "HDMI 2"}], "switch to HDMI three": [{"op": "input", "value": "HDMI 3"}], "switch to HDMI four": [{"op": "input", "value": "HDMI 4"}], "projector HDMI one": [{"op": "input", "value": "HDMI 1"}], "projector HDMI two": [{"op": "input", "value": "HDMI 2"}], "projector HDMI three": [{"op": "input", "value": "HDMI 3"}], "projector HDMI four": [{"op": "input", "value": "HDMI 4"}], "projector mute": [{"op": "mute", "value": true}], "projector unmute": [{"op": "mute", "value": false}], "projector louder": [{"op": "volume_delta", "value": 3}], "projector quieter": [{"op": "volume_delta", "value": -3}]}
```

Then restart the listener: `sudo systemctl restart x100-listener`.

With the projector on, "Hey Jarvis, switch to HDMI two" switches there and then. You hear the two rising
notes, or a [thank-you](#greetings) if you have a clip for it: the projector accepted the command, whether or
not there's a picture on that input. From standby it says "Righto. It'll switch over in about a minute.",
turns the projector on, and switches once it has warmed up.

Say "switch to HDMI two", not "projector HDMI two". Of 28 of macOS's voices, 26 or 27 were heard saying the
first, whichever the number. With the second it was 21 to 23, and about 1 in 10 were taken for "projector off".
Keep the "projector HDMI" phrases in the setting even so: without them, that happens more often. Don't shorten
them to "HDMI two", which did far worse. The other phrases here haven't been tried, so try each with
`--test-mic`. Phrases that sound alike ("one" and "on") are best avoided.

---

## How well it works

Measured here (`tests/test_voice_e2e.py`). The real wake-word and command models, the real listener,
the real bridge and its API were driven by synthesised speech from 14 voices (British and American,
male and female), with a simulated projector. Two independent sets of clips were drawn with the final
settings, and the ranges below cover both. Since then, power control has been checked on your X100-4K
over RS-232 (see the last point), and seven of the clips gave the same results on your Pi 3 as here
(see [Speed on the Pi 3](#speed-on-the-pi-3)). With your own voice and the Jabra, from 2 November to
27 December 2026, it caught 90 commands. It missed about 1 in 11 after waking, and those worked when
said again. How often "Hey Jarvis" doesn't wake it isn't known, as nothing is logged then.

| Condition | Acted correctly |
|---|---|
| Clean speech, five phrasings | 60–64 of 70 (86–91%) |
| Quiet speech (−30 dBFS, a distant talker) | 11–12 of 14 |
| Under film-like noise and chatter, 20 dB below the voice | 12 of 14 |
| …15 dB below | 12–13 of 14 (at most 1 heard as the other command) |
| …10 dB below | 7–10 of 14 (1–2 heard as the other command) |
| Things that aren't commands: speech without "Hey Jarvis", "Hey Jarvis, what time is it?", a minute of film-like noise, a minute of silence | none acted (0 of 58, both times) |

* **Latency:** median **0.52 s** from the end of the phrase to the projector receiving the command,
  90th percentile 0.78 s. That's recognition (0.37 s median) plus the bridge (about 0.1 s), measured
  before the change below. Now "on" from standby goes out at once, and "off" asks two questions
  first, so the bridge's share is a few milliseconds for "on" and about 0.2 s for "off". That 0.2 s is
  the cautious pause kept between commands to the projector, which `X100_MIN_GAP` shortens once you've
  tested your projector. The projector's own response
  time comes on top and isn't known yet; the RS-232 link itself adds well under 20 ms (USB serial
  adapters hold short replies back for a few milliseconds). Frames took at most about 25 ms to process
  here; a Pi 3 is much slower, so it adds a little (see below).
* **Most misses are the wake word**, which on some of the synthetic *British* voices scored as low as
  0.04. The pre-trained "Hey Jarvis" model is the weak link, and your own voice is what counts: check
  your scores with `--test-mic` and set `WAKE_THRESHOLD` from them.
* **Tuning on this data more than doubled quiet-speech success.** Changes: a wider search in the
  command spotter, a wake threshold of 0.4 instead of 0.5, and matching the command's volume to how
  loudly "Hey Jarvis" was said. On the same clips the original settings managed 51 of 70 clean and 5
  of 14 quiet. The cost was about 25 ms of latency.
* **"On" and "off" can be confused under heavy noise** (the "f" gets masked). In practice that does
  nothing: you only say "on" when it's off, so a misheard "off" has nothing to turn off. If the
  projector doesn't react after the two rising notes, say it again.
* **Rhymes:** "Hey *Travis*, projector on" also worked for 5–7 of the 14 voices. It still needs the
  full command straight after, so it won't happen by accident.
* **Your X100-4K's power reporting**, from traces on it (`x100ctl trace`): asked, it says "on" even in
  standby, so the bridge tells standby, starting up and on apart by which questions it answers
  (`x100ctl status` says which). "On" takes effect at once: the fans start, the ViewSonic logo shows
  after about 20 s and the picture after about a minute. An "on" straight after an "off" is held for
  5 s, which worked on yours; commands that need the picture (an input change, say) wait until it has
  been answering for 15 s.
* **Your X100-4K hangs if it's asked things while it boots after a power cut.** After you switch it
  on at the wall it answers only the power question for about 30 s, while its main processor boots.
  Asked anything else then (the bridge polling it, or `x100ctl trace`), it hung every time, whether it
  had been on or in standby before the cut. Hung, it sits in standby and won't start, not even from
  its own remote, until it has been switched off at the wall again. Left alone, it started fine. It
  also hung after an "off" 66 s after "on", just after the picture appeared. And from 14 to 27
  October it sometimes hung in standby, after an "off" from the bridge or from its remote, soon after
  a start or hours later: 9 times in 28 standby periods from 18 October to 17 November. The bridge's own
  questions in standby, soon after an "off", seem to bring most of them on. From 17 November, going by
  a smart plug's watts instead (`X100_PLUG_STATE`, below), the bridge asked it nothing in standby, and
  to 17 December it hung twice in about 35 standby periods. So the questions aren't the only cause.
  Both times, the backstop (below) got it going again. Once, its remote got it out of a hang in standby: the
  first press didn't start it, but it seemed to reboot for over a minute, and the second started it.
  So the bridge:
  * asks only the power question once the projector stops answering, every 30 s, and when it answers
    again sends nothing at all for 5 minutes. Commands in that time get a spoken reply saying so, and
    the log says until when; the remote works once the projector has started up. Then it reads it
    once, to see whether it's on or in standby;
  * in standby, asks only the power question, every 2 s, and the rest only when a command comes. A
    power cut short enough to fall between two questions can't be seen, and booting looks just like
    starting up, so a routine question then would hang it. When the projector is on, the same check
    runs between the usual questions. A cut of more than a few seconds is seen and gets the 5
    minutes' quiet. The projector misses a reply now and then, so only two unanswered checks in a
    row count as a cut. And a standby reading straight after it was on is checked again before the
    bridge believes it, as one slow answer while on can look like standby. The price: in standby, the
    bridge doesn't notice the remote starting the projector until the next command, so an "off" after
    that waits 2 minutes, and "on" takes about a second longer while the bridge checks first. A
    command within 5 minutes of a cut too short to see can still hang it;
  * after a power cut, often finds its standby answering just as if it were on, until it's next
    started (after 4 of 6 power-ups checked). Nothing it answers tells that standby from on. So after
    a cut, and after the bridge itself restarts, until it has seen the projector in standby or
    starting, "on" (or an input) gets a spoken reply, and the log says to start it with its remote
    this once. "Off" works as usual. With `X100_PLUG_STATE` and fresh readings from the plug, the
    watts tell that standby from on, and "on" goes out from there as from any standby: it started all
    three times that was traced;
  * leaves the projector alone for the first 5 minutes after the Pi itself starts, since a mains cut
    takes out both;
  * with a smart plug on the projector's mains that reports over MQTT (a Shelly Plus Plug, say),
    sees every power cut, however short. While the plug's output is off, it sends the projector
    nothing, and once it's back on it gives it the 5 minutes' quiet. A plug that reconnects to its
    MQTT broker may have restarted, which cuts the power too. So until the plug's next reading, for
    up to 10 s, it sends nothing. Then it takes it as a cut, unless the reading shows the plug didn't
    restart (it wasn't last switched by its start-up, and hasn't been switched on again), or the
    projector is drawing full power. A plug that drops out for a moment doesn't hold anything up.
    And if the plug's power is on but the projector draws almost nothing (3 W or less: unplugged
    from the plug, say), it sends nothing, and gives it the 5 minutes' quiet once it draws again.
    It only reads the plug, and switches it only for the backstop, below. `X100_PLUG_MQTT` and
    `X100_PLUG_PREFIX` in `bridge.env` turn this on (the example file says how), and
    `x100-bridge --check` tests them;
  * with that plug and `X100_PLUG_STATE=true`, tells on from standby by what the projector draws:
    standby at 25 W or less, on at 50 W or more, and starting or stopping in between. Then it asks the
    projector nothing except what a command needs: no checks in standby, no questions as it goes off,
    and none before "on", or in standby when the bridge starts or the power comes back. It still checks
    once after "on" that the projector started. With this it hangs far less often in standby, so use it
    with an X100-4K. The watts say on well before the projector takes commands. So an input or a volume
    while it starts waits until about a minute after the start. The plug sends a reading about once a
    minute. If the last one is over 90 s old when a command needs it, the bridge asks the projector
    instead, and with none for 3 minutes it asks as usual;
  * with that plug and `X100_PLUG_BACKSTOP=true`, restarts a hung projector at the wall. It's off
    unless it's set ([docs/plug-backstop.md](docs/plug-backstop.md) has the design). When its "on"
    is acknowledged but it hasn't started 2 s later, and its draw shows no change at all 10 s after
    the "on", it's hung. The bridge then says "It's hung, so I'm restarting it at the wall", switches
    the plug off for 30 s and back on, leaves the projector alone for the usual quiet, and switches it
    on. "Restart the projector" does the same when asked. It never cuts the power
    while the projector draws more than standby, while its draw is changing, or within 2 minutes of
    a start or an "off". Then it says "I'll restart it shortly", and does it once the 2 minutes are up,
    unless the projector has started meanwhile, or you say "off". It needs fresh readings from the plug,
    and a way to switch it: the plug's "MQTT control" on, and a broker login of the bridge's own
    (`X100_PLUG_CONTROL_USER`, `X100_PLUG_CONTROL_PASSWORD`). By itself, it restarts it once per
    hang: if the "on" after the restart hangs too, it stops, and says so at the next command.
    Asking still works. If the bridge itself restarts in the middle of one, it finishes it, with the
    same quiet;
  * sends no power command for 2 minutes after the projector starts (by voice, remote or its button):
    an "off" waits, and a repeated "on" isn't sent. With a plug, the 2 minutes run from the start its
    draw shows, so after an "on" it didn't take, from its remote's start. If the projector goes off some
    other way meanwhile, the waiting "off" is dropped, and another start begins the 2 minutes again. An
    "on" after that waits for the rest of the 2 minutes, says so, and then goes out. If the bridge itself
    restarts, it carries on with these 2 minutes, and with the quiet after a power cut;
  * never sends "on" by itself, and says "ok" to an "on" only once the projector has visibly started
    (from standby it stops answering about its volume at once), about 3 s after the command. If "on" or
    "off" gets no answer, it isn't sent again: the bridge looks at what the projector does. If nothing
    came of it, you hear "That didn't work. Have a look at the log.", and can ask again at once.

  Best avoided all the same: switching it off at the wall. If it ever hangs, first try its remote:
  press once, wait about 70 s, and press again. If it still won't start, switch it off at the wall
  for 2 minutes and back on, then leave it 3 minutes before using its remote. `X100_START_HOLD_SECONDS`,
  `X100_POWER_UP_QUIET_SECONDS`, `X100_OUTAGE_PROBE_SECONDS`, `X100_POWER_CHECK_SECONDS` and the start-up timings
  (`X100_COOLDOWN_SECONDS`, `X100_WARMUP_SECONDS`, `X100_SETTLE_SECONDS`) are in `bridge.env`.
  `X100_QUIRKS=true` there tells the bridge it's an X100-4K from the start. Without it, the bridge
  learns that from the first standby or start it sees, and after a power cut that can take until the
  projector is next started.

## Speed on the Pi 3

The listener has 80 ms to deal with each 80 ms of audio. Measured on your Pi 3 with the test clips,
milliseconds per frame:

| Cores (`WAKE_THREADS`, `KWS_THREADS`) | 1 | 2 | 4 |
|---|---|---|---|
| Listening for the wake word (a minute of film-like noise) | 48 | 36 | 75 |
| …keeping 1 s of raw audio instead of openWakeWord's 10 s | | **26** | |
| Listening for a command ("Hey Jarvis, projector on") | 29 | **23** | – |

So both engines use 2 cores on a machine with 4 or more (and 1 on smaller ones, where 2 was slower),
and they take turns: the wake word rests while the spotter listens for a command, then starts again
from a quiet room. openWakeWord keeps 10 s of raw audio and copies all of it for every frame, though
it only reads the last 0.11 s; keeping 1 s gives identical scores and took the wake word from 36 to
26 ms. Its extra thread now sleeps between frames: openWakeWord leaves ONNX Runtime's spin-waiting
on, which kept the Pi 3 at 236% of a core for that 26 ms of work. The listener's log shows its CPU use
every 10 minutes (`stats:`). Starting up takes about 17 s. While the mic is missing, the listener waits for it rather than
exiting and restarting, which reloaded the models every few seconds.

To measure it yourself, or to try other settings, run a recording through with `--wav` (nothing is
sent to the bridge). Stop the service first so it isn't competing for the processor:

```bash
sudo systemctl stop x100-listener
cd /opt/x100-control
sudo -u x100 env WAKE_THREADS=1 .venv/bin/x100-listener --env-file listener.env --wav <recording.wav> --seconds 20
```

It ends with how long each kind of frame took, and a verdict: under 80 ms keeps up with a live mic. To
keep a setting, put it in `listener.env`, then `sudo systemctl start x100-listener`. "The frame that
woke it" is always slower, as it replays the last 0.5 s into the spotter; the next frames catch up.

## Troubleshooting

| Symptom | Check |
|---|---|
| `probe`: "No RS-232 answer" | **RS-232 Control** is on (step 1). The cable: null-modem first; if that's what you have, try a straight one, as projectors differ. The adapter is real RS-232, not TTL. `ls /dev/serial/by-id/` shows it, and `X100_SERIAL` in `bridge.env` matches. Then `probe --scan-baud`. |
| `probe` or the bridge: permission denied on the serial port | Run it as `sudo -u x100 …` (the installer put `x100` in the `dialout` group). |
| `probe` answers strangely, or the bridge logs junk | Something else has the port open: `sudo systemctl stop x100-bridge` before using `x100ctl`. |
| Power commands behave oddly (ignored, or "on" straight after "off" does nothing) | With the bridge stopped, `x100ctl --env-file bridge.env trace off` (or `trace on`) sends the command and logs what the projector reports every second until it settles, with a summary at the end. |
| No reaction, no chime | Watch `journalctl -u x100-listener -f` while you speak. No "wake word" line: check scores with `--test-mic`, `WAKE_THRESHOLD`, the Jabra's mute button (red light) and `MIC_DEVICE`. |
| One low note after "Hey Jarvis" | It heard the wake word but not the command. Say the command within 3.5 s, a little closer; or `KWS_BOOST=2.5`. |
| Two falling notes or a spoken reply | The log line says why. `BRIDGE_UNREACHABLE`: `x100-bridge` isn't running (`systemctl status x100-bridge`). `UNAUTHORIZED`: `BRIDGE_TOKEN` doesn't match `LOCAL_API_TOKEN`. `ENDPOINT_UNREACHABLE`: the bridge can't reach the projector (cable, adapter, RS-232 Control). `TIMEOUT`: the bridge was too busy. The line says whether it dropped the command: if so, say it again. |
| Chimes where you'd expect the voice | Its clips aren't made yet: the listener's log says which. Run `cd /opt/x100-control && sudo -u x100 .venv/bin/x100-listener --env-file listener.env --make-replies`, then `sudo systemctl restart x100-listener`. Or `REPLIES=chimes` is set in listener.env. |
| The voice sounds rushed and high, and the chimes are over in a blip | The speaker is being played at the wrong rate. Builds before 27 December 2026 did this on the Jabra Speak 510, so install a newer one. The listener's log says the rate (`chimes on …, at 48000 Hz`), and warns if the speaker `plays too fast` even so: then set `CHIME_DEVICE` to another speaker. |
| Two rising notes (or a greeting) but nothing happened | It probably heard the other command (on/off) and there was nothing to do. Say it again. |
| Two rising notes where you'd expect a greeting | The listener's log says why as it starts: look for `greetings:`. If it's "Permission denied", copy them again as in [Greetings](#greetings): the `--chmod` there lets the `x100` user read them. |
| Two falling notes or a spoken reply after "on", and the log says the projector "hasn't started" | It acknowledged "on" but stayed in standby: it has probably hung. Try its remote: press once, wait about 70 s, and press again. If that can't start it either, switch it off at the wall for 2 minutes, back on, and leave it 3 minutes before using the remote (the bridge stays quiet meanwhile). |
| "That didn't work. Have a look at the log.", and the log says the projector "didn't answer 'on'" (or 'off') | The command was lost on its way, and the projector hasn't done it. Say it again. If it happens often, check the serial cable and its adapter. |
| "It's hung, so I'm restarting it at the wall" (the backstop) | Leave it: the plug goes off for 30 s, then on, and the projector comes on two or three minutes after you spoke. Commands meanwhile get "It's restarting". `backstop:` lines in the bridge's log say each step. If it says "I restarted it, but it still wouldn't start", switch it off at the wall for 2 minutes. |
| "…I'll restart it shortly. Give it a few minutes." | It went off or started less than 2 minutes ago, too soon to cut its power. Leave it: the bridge restarts it once the 2 minutes are up, and it comes on about 2 minutes after that. To call it off, say "projector off", or start it with its remote. |
| The bridge's log says "backstop: gave up: the plug didn't switch off" | The plug took no notice of the bridge: check its "MQTT control" is on, and that the bridge's broker login may publish to `<prefix>/command/switch:0`. The bridge won't try again by itself until the projector has started. |
| Two falling notes or a spoken reply, and the log says the projector "may still be booting" | It stopped answering for a while (a power cut, say), and questions while it boots can hang it, so the bridge leaves it alone after it answers again: 5 minutes, or `X100_POWER_UP_QUIET_SECONDS` (the log says until when). The reply says "Give it a few minutes", or "Give it a minute" in the last 90 s. Its remote works once it has started up. |
| Two falling notes or a spoken reply, and the log says the projector's plug "has switched its power off" | The plug's output is off, so the projector has no power. Switch it back on with the plug's button. Then the bridge leaves the projector alone for 5 minutes while it boots. |
| Two falling notes or a spoken reply, and the log says the projector's plug "has just reconnected" | The plug may have restarted, which cuts the projector's power. The bridge waits for the plug's next reading, for up to 10 s. Try again then. |
| The bridge's log says it "can't read the projector's plug" | The bridge carries on without it. Check `X100_PLUG_MQTT` and that the broker is running, then `x100-bridge --env-file bridge.env --check`. |
| Two falling notes or a spoken reply, and the log says the projector "looks on, but after a power cut its standby can look just the same" | After a power cut, its standby often answers just like on. So after one, or after the bridge restarts, the bridge can't tell whether it's on. If it isn't, start it with its remote this once. After that, voice works as usual. With a plug and `X100_PLUG_STATE`, the plug's watts tell, so this only happens when the bridge has no recent readings from the plug. |
| Wondering what the projector does as it powers up | With the bridge stopped: `x100ctl --env-file bridge.env listen` sends nothing and prints anything it says by itself; `trace --power-only` asks only the power question, once a second. Plain `trace` asks everything, which hangs it if it's booting. So `x100ctl` first asks you whether it has had power for 5 minutes. |
| The low note during films | The soundtrack set off the wake word: raise `WAKE_THRESHOLD`, move the Jabra away from the speakers, or `UNCLEAR_CHIME=false`. |
| `--test-mic` shows overruns, or frames near 80 ms | The Pi is falling behind: `--check` for under-voltage (use the 2.5 A supply), compare `WAKE_THREADS` and `KWS_THREADS` (see [Speed on the Pi 3](#speed-on-the-pi-3)), or a Pi 4. |
| The listener's log says "Waiting for the mic" | It can't find the mic: plug it in (it carries on by itself within 5 s), or check `MIC_DEVICE` against `--list-devices`. |
| `--test-mic` says the device is busy | The service has the mic: `sudo systemctl stop x100-listener` first. |
| "I can't restart it from here" when you ask for a restart, and the log says "there are no recent readings from the plug" | The bridge has lost touch with the plug, perhaps because the Pi or the plug is off the Wi-Fi. Switch the projector off at the wall, or with the plug's button, if it needs it now. Then see the next line. |
| `x100-pi.local` doesn't answer, but "Hey Jarvis" still does | The Pi is off the network. `x100-wifi-watch` rejoins the Wi-Fi within a minute or two once it can, and restarts the Wi-Fi chip after about 5 minutes. If it's still off after 10 minutes, unplug the Pi for 10 s, then leave it on for at least 2 minutes. Afterwards, `journalctl -u x100-wifi-watch` says when the Wi-Fi was off and why it couldn't rejoin. If it says there's no saved Wi-Fi network, the settings are gone and it had no spare copy: [docs/pi-and-plug.md](docs/pi-and-plug.md) says how to put them back. |
| You want the Pi's Wi-Fi off | `sudo nmcli radio wifi off`, which `x100-wifi-watch` leaves alone. A smart plug's broker address is the Pi's Wi-Fi address, so change that in the plug first if the Pi moves to a cable. |
| Anything else | `LOG_LEVEL=DEBUG` in either settings file. The bridge then logs every byte to and from the projector, and `x100ctl -v raw "…"` sends any frame by hand. |

## Rehearse without the projector

`python -m x100.mock --pty` runs a simulated X100-4K (warm-up, cool-down, refusals in standby) on a
serial device of its own and prints its name. Point `X100_SERIAL` at it and the whole chain, live voice
included, works against the simulator. (`--port 4661` instead simulates the LAN control port.)

## How it behaves

* **Listening:** openWakeWord scores each 80 ms frame for "Hey Jarvis". When it fires, the last
  0.5 s of audio plus the next 3.5 s go to sherpa-onnx's keyword spotter, so a command said in the same
  breath isn't clipped; the wake word rests meanwhile, so a Pi 3 only ever runs one of them. After a
  command there's a 2-second pause before it listens again, and the mic is ignored while a chime or spoken reply plays
  so it can't hear itself.
* **The bridge** answers as soon as the projector accepts the write, except that an "on" is answered
  once the projector has visibly started (see above). During warm-up and cool-down the projector
  refuses most commands, so the bridge queues them and runs them in order once it's ready.
  Turning off cancels anything queued. State is polled every 30 s (every 2 s around changes), so it
  stays right when you use the remote, except that an X100-4K in standby is asked only whether it has
  power (see above).
* **Audio** stays in the Pi's memory and is dropped as it's processed. `SAVE_CLIPS_DIR` is the only
  thing that writes audio to disk, and it keeps the newest 500 clips.
* **The log** (`journalctl -u x100-bridge -u x100-listener`) says what happened, and why:
  * `projector: OFF -> WARMING (the bridge sent 'on')`: each change in what the bridge believes.
  * `serial (command power=ON): power? on (31 ms) · 'on' ok (45 ms)`: what it asked the projector,
    and what came back, unless the projector is simply on and nothing's happening.
  * `plug: the projector came on: a dip to 6.8 W at 07:25:16, then 92 W 15 s later; 2 s after the
    bridge's 'on'`: what its draw shows, with a plug. Also its "off"s, presses of its remote that
    didn't start it, an "on" it ignored, steps in its standby draw, and how long it took to boot when
    its power came back.
  * `standby period: 2.4 h from 10:53:56 on 17 Nov (the bridge switched it off; …); ended by …`:
    one line as each standby ends, with what was asked meanwhile, and whether it then started or hung.
  * `bridge: ok, 3714 ms …; played the ok chime`: what the listener heard, the bridge's answer, and
    what you heard back.
  * `in the last 24 h: …`: once a day, the totals, including hangs and what the plug saw.
* **The plug recorder,** with a plug: the `x100-plug-recorder` service writes a line for every reading
  the plug sends (watts, volts, amps), about 2,500 a day, even while the bridge is stopped:
  `journalctl -u x100-plug-recorder --since today`. It only reads.

## Privacy

Nothing leaves the house, and that's enforced rather than just intended:

* **Telemetry off.** openWakeWord runs on onnxruntime, and its official builds upload usage telemetry
  to Microsoft by default. In testing, a process that loaded the wake-word model looked up
  `mobile.events.data.microsoft.com` within 15 seconds. The listener sets `ORT_DISABLE_TELEMETRY=1`
  before onnxruntime loads, and with that set the same test made no network calls at all. The other
  engine (sherpa-onnx) bundles an onnxruntime with no telemetry in it.
* **Firewalled.** The bridge and the listener may only reach the Pi itself and private LAN addresses
  (`IPAddressAllow` in their unit files). The models are downloaded once by the installer, outside the
  services. If the kernel couldn't enforce this, systemd says so when a service starts:
  `journalctl -b -u x100-listener -u x100-bridge | grep -i firewall` should print nothing.
* **No cloud accounts.** The Alexa route is the one exception, and it's off unless you set it up.

## Security notes

* The bridge's API listens on the Pi only (`127.0.0.1`), and every call except `/healthz` needs the
  token anyway. Opening it to your network (`LOCAL_API_BIND=0.0.0.0:8661`) is for a phone shortcut or
  a listener elsewhere; it's plain HTTP, so keep it to the home network, not a guest one.
* The bridge, the listener and the plug recorder run as the unprivileged `x100` user, with the
  filesystem read-only apart from their own folders (`config/`, `clips/`).
* `x100-wifi-watch` runs as root, as only root may rejoin the Wi-Fi with nobody logged in, or restart its chip.
  It's one short script, with no network access of its own. It keeps a spare copy of the Pi's network settings,
  the Wi-Fi password included, in `/var/lib/x100-wifi-watch`. Like the originals, only root can read it, and the
  script never shows it or sends it anywhere.

---

## Other layouts

**A phone shortcut or another device controlling the projector.** Set
`LOCAL_API_BIND=0.0.0.0:8661` in `bridge.env` and restart the bridge; the token is
`LOCAL_API_TOKEN` there. For example, an iPhone Shortcut ("Get contents of URL") or:

```bash
curl -H "Authorization: Bearer <token>" -d '{"ops":[{"op":"power","value":"ON"}]}' http://x100-pi.local:8661/command
```

**Alexa as well, later.** No new hardware and no change of layout: the Alexa route is an outbound
connection the Pi's bridge makes to your own AWS account. Follow [alexa/README.md](alexa/README.md),
which ends with `sudo deploy/install.sh --alexa` on the Pi.

**The projector on your network, with the bridge elsewhere.** If the projector's CONTROL port is ever
cabled to the network, the bridge can run on any always-on machine (the Jetson, say) and talk to it
over the LAN:

* **Projector:** Setting → Network Settings → **Wired LAN Control** (Configure IP: Automatic, with a
  DHCP reservation) and **Standby LAN Control → On**. Open `http://<its IP>/` once and set a password
  if asked (the default is `0000`): some LAN modules only start answering after this.
* **Bridge machine:** `sudo deploy/install.sh --bridge`, or Docker:
  `cp deploy/bridge.env.example bridge.env`; set `X100_HOST`, `LOCAL_API_BIND=0.0.0.0:8661` and a
  token (`openssl rand -hex 16`); then `docker compose up -d`. `x100ctl --host <IP> probe` checks the
  projector first; if port 4661 accepts connections but never answers, it explains `X100_ONE_WAY`
  and PJLink.
* **Pi:** `sudo deploy/install.sh --listener`, then set `BRIDGE_URL=http://<bridge>:8661` and
  `BRIDGE_TOKEN` in `listener.env`.

**An ESP32 board instead of the Pi.** Not built yet, but planned for. An ESPHome board (ReSpeaker Lite
with a XIAO ESP32S3, or Home Assistant's Voice Preview Edition) would stream audio over the LAN to the
listener running on a Linux machine. The listener only sees an `AudioSource` and a `ChimePlayer`
(`x100_listener/audio.py`, `chimes.py`), so the board needs those two plus its ESPHome configuration.

## Project layout

```
x100/             projector library: protocol, serial/TCP transports, PJLink, simulator, x100ctl
x100_bridge/      the bridge: command handling and state (core.py), local HTTP API (local_api.py),
                  the optional smart plug on the projector's mains (plug.py), and what its draw
                  says the projector did, for the log (plugwatch.py)
x100_listener/    the listener: audio in, wake word, command spotter, state machine, chimes, spoken
                  replies and greetings, CLI
deploy/           install.sh, systemd units (the bridge, the listener, the plug recorder, the Wi-Fi check),
                  settings examples, the Wi-Fi check itself (x100-wifi-watch.sh), and the smart plug's
                  setup: x100-mqtt-setup.sh (the broker) and x100-backstop.sh
tools/            check-pi-wheels.sh: checks every listener package has a 64-bit ARM build;
                  make_release.py: builds the zip and stamps its build ID
alexa/            the optional Alexa route: Lambda, CloudFormation, deploy and teardown scripts
docs/             what's been learnt: how the projector behaves (x100-4k.md), what the bridge does about it
                  (bridge.md), the listener (listener.md), Nick's Pi and plug (pi-and-plug.md), releasing
                  (releasing.md), and what was tried and when (history.md). Also the design of the restart
                  at the wall (plug-backstop.md)
tests/            see tests/README.md
.github/          the checks GitHub runs on each pull request and on main: the linters and the tests
Dockerfile, docker-compose.yml    the bridge in Docker, for the LAN layout
```

## Tests

```bash
pip install -e '.[test]' numpy scipy     # Python 3.11, as on the Pi
pytest -n 12                             # 12 at a time: a bit over a minute
```

This covers:
- the protocol bytes, checked against ViewSonic's published list
- the driver and the bridge over RS-232, against the simulated projector on a pseudo-terminal: the real
  bridge process in the Pi's layout, and `x100ctl probe`
- the same over TCP, for the LAN layout
- the local API
- the listener's state machine with fake engines, and its mic formats (the Jabra's mono, the XVF3800's
  2-channel 32-bit, and 48 kHz)
- the optional Alexa route
- `--version` and the build ID: the same files always give the same ID, and any change a new one

The real-speech test needs a Python 3.11 environment with `.[listener]`, plus downloaded models and
voices: see [tests/README.md](tests/README.md). `tools/check-pi-wheels.sh` checks that every listener
package installs on the Pi without compiling.
