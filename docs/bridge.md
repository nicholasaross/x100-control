# What the bridge does about the projector's quirks

How `BridgeCore` (`x100_bridge/core.py`) behaves, and why. The quirks themselves are in
[x100-4k.md](x100-4k.md), with the evidence. Read both before changing anything about power. The restart
at the wall has its own design, in [plug-backstop.md](plug-backstop.md).

All dates are in 2026.

## After a failed reading, or a power cut

- **After any failed reading:** asks only the power query, 2 s after the first failure and then
  every 30 s (`X100_OUTAGE_PROBE_SECONDS`).
- **Once the projector answers again:** sends nothing at all for 300 s
  (`X100_POWER_UP_QUIET_SECONDS`), and refuses commands meanwhile with a message saying until
  when. Then it takes one full reading, rather than assuming standby: missed replies can look like
  a cut while it stays on. Going by the plug's watts (below), it needs none.
- **When the Pi has been up for less than 300 s:** starts the same way, since the Pi and the
  projector may have shared the power cut.

## When the bridge itself restarts

- **Carries on with the waits that were running,** since 28 December, from `timers.json` in `state_dir`
  (systemd's `StateDirectory=`, `/var/lib/x100-bridge`). They are the 120 s after a start, the quiet
  after a cut, the few seconds after an "off", the backstop's 2 minutes, and the plug's count of
  switch-ons. The log says `carrying on from before the bridge restarted: …`.
  - The projector takes no notice of a bridge that restarts. In the simulator, an "off" asked of a new
    bridge went out 66 to 97 s after a start, and hung it. Now it waits until 122 s, as without the restart.
  - After the Pi restarts too, a wait can only come out longer than it need be: how long the Pi was off
    isn't known.
  - Not kept: commands that were waiting, and that the backstop has given up on a hang.

## In standby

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

## Knowing it's an X100-4K

- **Is told it's an X100-4K** by `X100_QUIRKS=true` in bridge.env. Without it, the bridge learns
  that from the first reading that shows a standby or a start. After a power cut that can take until
  the projector is next started, and none of these rules apply until then. install.sh keeps an
  existing bridge.env, so Nick's needs the line adding by hand.

## When a reading of "on" isn't believed

- **After a power cut, or whenever the bridge starts:** until a reading shows a standby or a start,
  a reading of "on" isn't believed for "on" or an input. They get NOT_IN_OPERATION (`looks_on`),
  saying since when and to start it with its remote this once, and nothing is sent. "Off" goes out
  as usual.
  - Any start counts, not just the Pi's: on 18 October a restart for a new build found that
    standby, hours after a wall power-cycle, and took it for on.
  - The price: after a restart while it really is on, "on" gets that answer instead of "ok".
  - With `X100_PLUG_STATE` and fresh readings showing standby power (25 W or less), it's in standby,
    whatever it would answer, so since 28 December it isn't asked. "On" goes out from there, as from
    any standby, with the usual check 2 s later (`_check_not_cold`, `_standby_watts`). Nick agreed
    this on 7 December, after the three traces in [x100-4k.md](x100-4k.md). In build a9e3a9ea,
    installed at 12:31 that day. Without fresh readings it still refuses, as nothing else tells that standby from on.
  - Before that, the reading was taken for on first, which logged a start by its remote that never
    happened ("the bridge didn't start it") and ended the standby period, then went back to
    standby by the watts. Seen on 7 December. Without the plug, that line now says it may be the
    standby that answers like on.
- **Counts a start seen from what looked like on** (that standby), so an "off" after it is held as
  usual. For the 120 s after any start it has seen, it keeps reading everything, not just the power
  query, because its answers dip like standby as it starts.

## Checking what it sees

- **Checks a standby reading again when it was on,** unless the bridge has just switched it off.
  It believes the reading only once a second reading agrees: 15 s later (`standby_confirm_seconds`),
  waiting 2 s for the answer about its input (`confirm_input_wait`). A command in between counts as
  that second reading. Otherwise one slow answer would stick, as standby means power checks only.
  If an "on" brings the first such reading, it waits for the second, a second or so later: then it goes
  out, or is dropped if the projector was on after all. (Before 17 December it got "ok", unsent.)
- **For 90 s after its own "on" (`X100_WARMUP_SECONDS`), takes a standby reading for a start-up dip,**
  but not once it has been on and a second reading has shown it off again.

## The 120 s after a start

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

## "On" and "off" are sent once

- **Never resends "on" by itself,** except once after the backstop's restart at the wall (below). 2 s
  after "on" it checks whether volume still answers. If it does, the projector is still in standby,
  and the bridge reports that it hasn't started.
- **When "on" or "off" gets no answer, or one it can't read, it finds out what came of it,** since 28
  December. Before, the driver sent it again 2 s later without a word. For an "on" that had started it, that
  broke the rule above. An "off" that had worked got no answer the second time either, as in standby it
  doesn't answer "off", so the bridge took that for a power cut.
  - It asks the power query once. With no answer to that, it has no power, perhaps: as after any failed reading.
  - Otherwise, "on" is checked as above. For "off" it watches the plug for up to 4 s (`off_check_seconds`), as
    the draw falls within a second or two. With no news from the plug, it asks about the input, once: that's
    answered only while it's on.
  - If nothing came of it, the command was lost. The caller hears "That didn't work. Have a look at the log.",
    and can ask again at once. It isn't taken for a hang, so the backstop leaves it alone.
  - It isn't known to have happened on the real projector: it was found by reading the code.
- **Drops a command once its caller has been told it failed,** since 29 December. The local API gives the
  bridge 10 s to get to a command (`LOCAL_API_TIMEOUT`), as it may be busy. Before, a command that ran out of
  time stayed in the queue, and went out when the bridge got to it, up to a minute after it was asked for.
  - In the simulator, an "on" went out like that while the projector's remote was starting it: a second "on" as
    it starts, which the rule above is there to prevent.
  - If the bridge has begun on it by then, it has another 10 s to finish, so the listener hears what came of it.
    The listener waits 25 s (`BRIDGE_TIMEOUT`), longer than both. It used to wait 10 s too, so it gave up just
    before the bridge's own answer came, and said it couldn't reach the bridge.
  - A command from Alexa has nobody waiting here, so it still goes by its age (`CMD_MAX_AGE`, 60 s).
  - This one was found by reading the code too.

## Reading the plug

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

## On or standby, by the plug's watts

- **Can tell on from standby by the plug's watts, with `X100_PLUG_STATE=true`.** It's off by
  default. It began as an experiment, and since 17 November it has stopped most of the standby
  hangs ([x100-4k.md](x100-4k.md)), so use it with the X100-4K. README.md and
  bridge.env.example say so. While the plug's readings are fresh, the bridge asks the projector nothing
  except what a command needs: no polls, no power checks, and no reading before "on", or in standby as
  the bridge starts or the power comes back.
  - The bands: standby at 25 W or less (`X100_PLUG_STANDBY_WATTS`), on at 50 W or more
    (`X100_PLUG_ON_WATTS`). In between, it's starting up or going off, whichever way it was
    heading. In between for longer than 90 s (`plug_follow_seconds`), it's on (a dim picture, say),
    unless the bridge switched it off. The real draw while starting and stopping isn't known yet.
  - After "on", it still checks once that volume has stopped answering, so a hang gets an answer
    at once.
  - It takes one full reading if it finds the projector on when the bridge starts or after a cut, once the
    120 s after a start are over: that's for its input and volume, and does no harm while it's on. Until 28
    December it took it in standby too, and the first standby to hang after 17 November had one.
    - The price: when the bridge has started in standby, `/state` doesn't know the input and volume until a
      command sets or reads them.
    - Until the plug's first reading, up to a minute after the bridge starts, a command still asks the
      projector. An "on" then can get "Can't tell if it's on, mate", as one did on 29 December, 55 s after the
      bridge had been restarted. The projector was on.
  - A start by its remote is seen from the watts, and starts the 120 s hold.
  - **A command that comes while it starts waits until the projector takes commands,** since 28 December. By
    the watts it's on about 17 s after the start, but it answers only the power query until 40 to 43 s (67 s
    once, and 76 s on 29 December). So "projector HDMI two" from standby sent the input at 32 s, and it was always lost.
    - From about 32 s, it's asked about its input every 2 s until it answers, which does no harm as it starts.
      The command follows 15 s later (`settle_seconds`), at about 57 s.
    - If it answers the first time it's asked, it's taken to have done so since 45 s (`start_answers_seconds`),
      so from 60 s a command goes straight out. After 90 s (`warmup_seconds`) it isn't asked.
    - An input or a volume waits for up to 2 minutes from the bridge's own "on", if that came after it: after
      a restart at the wall, say.
  - **Once the plug's last reading is 90 s old (`plug_overdue_seconds`), it no longer answers a command,**
    since 28 December. The plug sends one about once a minute, and any change at once, so it's out of touch.
    The projector is asked first instead, as without the plug. Before, if its remote had switched it off
    since, "on" got "ok" and nothing was sent.
    - "On" from standby and "off" from on still go straight out, and "off" while it's going off still gets
      "ok". They need no answer, and in standby the questions are the risk.
    - A reading from before the bridge's own "on" or "off" doesn't overrule it.
    - Gaps that long are rare. In 38 days of readings, from 17 November to 29 December, there were five, of 93 to
      96 s: 18 s in all past the 90. Longer ones were outages: 9 minutes on 6 December, the evening the plug was set
      up for the backstop, the Wi-Fi's from 15 to 17 December, and the Pi being off from 27 to 29 December.
    - What's left: within those 90 s, the bridge doesn't know what the remote has done.
  - With no reading for 180 s (`plug_stale_seconds`), it asks the projector of its own accord too, as without
    the plug, and logs that. First it asks only the power query, and the rest after the usual quiet: if the
    plug lost its power, the projector may have too, and be booting. It logs again when the readings are back.
  - The daily line and the hang line count the readings from the plug.

## Restarting a hung projector at the wall

- **Can restart a hung projector at the wall, with `X100_PLUG_BACKSTOP=true`** (off by default; in
  build 6242a37a, installed on 22 November 2026, and on in Nick's bridge.env since 21:07 on 6
  December). [plug-backstop.md](plug-backstop.md) is the design Nick agreed.
  - A hang: its "on" is acknowledged, volume still answers 2 s later, and the plug's readings show
    no change at all in its draw by 10 s after the "on" (`plug_cause_seconds`). The listener hears
    "restarting" at once (an answer that's ok, and deferred). If the draw changes before the cut,
    it doesn't cut.
  - Then: the plug off (MQTT control: `off` on `<prefix>/command/switch:0`), back on 30 s later
    (`X100_BACKSTOP_OFF_SECONDS`), the usual quiet, and "on" once the watts show standby. Since
    7 December that includes the standby that answers like on (above). Before, it sent no "on" from there.
  - Also when asked: "restart the projector" or "reboot the projector" (the op `restart`), then
    "on" too.
  - Never while it draws over 25 W, or has in the last 30 s (`backstop_calm_seconds`), or while
    its draw is changing, or within 120 s of a start or "off" its draw showed. Never without a
    reading in the last 90 s, or without a way to switch the plug (`X100_PLUG_CONTROL_USER` and
    `_PASSWORD`, a broker login that may publish to that topic only).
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
  - It notes a restart under way in `backstop.json`, next to `timers.json`.
    A bridge restarted in the middle of one leaves the projector alone, switches the plug back on
    if need be, and finishes it.
  - Its lines in the log start `backstop:`. The daily line counts the restarts and how many worked.

## What it logs

- **Logs a start it didn't ask for.** When only the power query answers, that line can't tell a
  remote start from a boot after a blip, but it shows what the projector looked like before a hang.
- **Logs every change in the power state it acts on,** as `projector: OFF -> WARMING (why)`. The
  reason is a command it sent, a reading with what the projector answered, or a cut. The first
  reading after starting has its own line instead ("projector reachable", or by the watts,
  "the projector is in standby (the plug: 12 W)").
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
