# The listener: what's been learnt

For `x100_listener/`. README.md has the settings, and tests/README.md the accuracy tests with real speech.

All dates are in 2026, unless they say otherwise.

## Chimes, and false wakes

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
  - **Don't set `WAKE_THRESHOLD` (0.4) by the scores in the log.** They're from the first 80 ms frame to
    reach the threshold, not the peak. 8 of Nick's 35 real wakes were logged under 0.5, and 14 of the 42 in
    December. But in a replay on the Mac (13 of its voices, 468 runs, the real models), those logged at 0.40
    to 0.45 went on to peak at 0.96 (the median). So they don't show that a higher threshold would miss him,
    or that some of his stay under 0.4. Until 28 December, CLAUDE.md took them to show both.
  - How loud the wake word was tells them apart better than its score. The log has it as the boost the
    command got (`command boosted +7 dB`; loud enough, and it isn't mentioned). From 1 to 27 December, half
    of the wakes with a command needed 7 dB or less, and half of the others 28 dB or more. At 10 dB or less
    were 33 of the 46 with a command, and 70 of the 1,331 without.
  - Since build 1cf456d9, the log says how loud it was at its loudest (`peak -3 dB`; 0 is all the mic can give), and
    when no command is caught, how loud whatever followed was. So a missed command can be told from a false wake, and
    from one said too loud.
  - **It misses about 1 command in 11,** after waking. From 2 November to 27 December it caught 90. About 9
    more times it woke, caught nothing, and a second try within 17 s worked. 7 of those 9 were at 10 dB or
    less. Why isn't known, as no recordings are kept. In the same replay, `KWS_BOOST=2.5`,
    `KWS_THRESHOLD=0.15` and `PREROLL=1.0` caught no more than the settings now (419 to 423 of 457). Nor does how
    loud he was explain it. In each quarter of the range, from needing no boost to 13 dB or more, 19 to 30 were caught
    and 2 missed (said again within 30 s).
  - `SAVE_CLIPS_DIR` keeps only 0.5 s before the wake word, which is too little to replay with `--wav`: only
    16 of 226 such clips woke it again. With 2 s kept, all 226 did.

## Greetings

- **Greetings (`greetings.py`) stand in for the two rising notes:** a hello for "projector on" and a goodbye for
  "projector off", in Japanese, by the time of day. Agreed with Nick on 28 December 2026. And a thank-you for a
  change of input, which he asked for on 29 December.
  - Only for a plain "ok": done, there and then (or nothing to do, as it's on already). An "off" or an input that waits
    still gets "Righto…", and nothing when it goes out, as the listener isn't told.
  - For an input, "ok" is the projector accepting the command. The bridge doesn't ask it afterwards which input it's on,
    or know if there's a picture.
  - `greetings/` in Nick's checkout holds the clips, `SOURCE.md` (where they came from, and their terms) and
    `greetings.csv` (when each plays). **Git ignores the folder,** as this repo is public and the clips may not be
    shareable. README.md's table of them, with the credit to the artist, repeats the times: change both.
  - "Thank you very much" is for `any` time: 33% of the time it plays in place of either (`ANY_TIME_CHANCE`), as he
    asked. For a change of input it plays every time. That goes for any clip whose type is `either` and time is `any`,
    so his `greetings.csv` could stay as it was.
  - On the Pi they're in `/opt/x100-control/models/greetings/`, as install.sh keeps `models/` as it is. They go
    there apart from the zip ([releasing.md](releasing.md)). The listener reads them as it starts.
  - They're made equally loud, with the highest peak among them where the spoken replies' is. At matching peaks they
    differed by up to 5 dB. On the Jabra, Nick finds them about as loud as the gruff voice (29 December). By the usual
    measure (LUFS) the voice is 3 dB louder than these, but half a dB quieter above 300 Hz, which is most of what a
    small speaker plays.
  - A greeting without its clip plays the rising notes (`chime_for`), and the log says why as it starts
    (`greetings: …`). Any other name it doesn't know plays the falling notes.

## Everything plays at 48 kHz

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

## Spoken replies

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
  - An input that has to wait, as from standby, gets "Righto. It'll switch over in about a minute." Nick asked for it
    on 29 December. Before, it got the two level notes, as a volume or a mute that waits still does.
  - Speech peaks at twice `CHIME_VOLUME`, as it sounds quieter than a tone at the same peak. Asked about
    the loudness too on 27 December, Nick said it sounds right.

## Phrases for inputs

- **`EXTRA_PHRASES` can switch inputs by voice** (README.md, More commands). Nick's `listener.env` has had "switch to
  HDMI one" and "two", and "projector HDMI one" and "two", since build e9ad9cd2 on 29 December, and the same for "three"
  and "four" since 1cf456d9, that afternoon.
- **Nick's first try, with e9ad9cd2:**
  - With the projector on, "switch to HDMI two" and then "one" worked first time, with the thank-you.
  - "HDMI three" got no answer. It had no phrase, and the bridge didn't know its code.
  - From standby, "switch to HDMI two" got no answer 5 times. It woke each time, but caught no command, so nothing
    reached the bridge.
  - Later it woke 3 more times and caught nothing. Two of those were probably "projector on", as the next try, "turn on
    the projector", worked. So it wasn't stuck. On the Mac, his whole sequence in one go gave each of 28 voices the same
    answer to "two" after the "off" as before it.
- **It hears letters, not meanings.** Asked to write down "HDMI two", the model mostly put "TOO" or "TO" for the 28
  voices, and only "TWO" counted. "HDMI" itself came out as "HDM I" or "AGE DMI".
- **His second try, with build 1cf456d9, that afternoon:**
  - From standby, "switch to HDMI two" worked first time. He heard "Righto…", and it switched 91 s after the "on", as
    the start was a slow one ([bridge.md](bridge.md)). With it on, "one" worked twice, and "three" once.
  - But it caught only 4 of the 11 commands it woke for, and never "four".
  - The Pi kept up: 30 ms a frame, as before.
  - He says it fast, in one go. Those it caught came 1.5 to 2.2 s after the wake word. The 28 voices, made to do the
    same, got 78% in quiet, not 95%. He got far less.
- **So he recorded himself,** that afternoon: 24 commands, from around the room, through the Jabra. The recording isn't
  in the repo, and won't be kept.
  - Every "Hey Jarvis" woke it. But of his four "switch to HDMI …"s, 1cf456d9 caught only "three".
  - He wasn't too loud: nothing reached full scale.
  - The model doesn't hear the D in his "HDMI". It wrote "HM I", "AGE MY", "H MIT" or "EACH TO MY".
  - From further away, it lost his "switch to" as well: "SWISH THE", "SWEET", "SO IT'S TO" or "SWITCHED HER".
- **Build aec03b17 is tuned on that** (`SOUNDS_LIKE`): three more spellings of "HDMI", and before "HDMI", part of
  "switch to" is enough ("switch", "swish" or "to"). To test it on more than four commands, 14 of his openings were
  each joined to his "HDMI one" to "four". 1cf456d9 catches 41% of those, about what he found:

  | His commands | 1cf456d9 | aec03b17 |
  |---|---|---|
  | "switch to HDMI …", as he said it (four, each starting at 4 points in a frame) | 7 of 16 | 16 of 16 |
  | the same with his other openings | 91 of 224 | 204 of 224 |
  | those, over noise 12 dB down | 51 of 224 | 159 of 224 |
  | those, in an echoing room | 43 of 224 | 175 of 224 |
  | on and off, as said, faster, over noise and in the echoing room | 22 of 24 | 22 of 24 |

  - Expect a little less than that in use. The spellings came from the same four "HDMI"s that they're tested on.
  - In use: "switch to HDMI three" worked first time on the evening of 29 December. "Two" and "one" worked on
    2 January 2027. Half a minute before "two", a wake-up caught nothing, which may have been a miss. So it needs more
    tries.
  - 10 of 720 went to the wrong input: "three" was taken for "four" 9 times, and for "two" once.
  - The 28 voices gained 2 or 3 points. On, off and restart are listened for just as before, and on and off scored the
    same.
  - It takes the spotter no longer on the Mac, with 325 spellings rather than 82.
- **Why it doesn't listen for less than that.** A short phrase seems to get through on its first word alone:
  - **Just "HDMI two":** "HM I" is also "hmm, I". "Hmm, I won" set it off.
  - **Just "channel two":** 65 of his 68 were caught. But so were 604 of 831 bits of talk with "channel" in it. Talk
    sets off about 46 false wakes a day, and an input asked for in standby turns the projector on.
  - **"Switch to channel two"** is safer, but it caught only 40 of his 52. So it's no better than "HDMI" now.
  - With part of "switch to", none of 4,061 bits of ordinary talk was taken for an input. In talk made of little but
    "hmm, I", "to him, I" and "at that age my", 66 of 2,101 were. It takes a false wake just before as well, so it
    should be very rare. If the input ever changes by itself, look here first.
- **"HDMI" is a hard word for this model,** above all in British voices. It writes "HD MY", "WHICH DEAR MY" (for
  "haitch") or "EACH DAY IN MY". Said fast by 12 voices, 8 of them British, in quiet and over a fan's noise, "switch to
  HDMI two" and "four" were caught 64 times in 91. "Switch to channel two" and "four" were caught 79 times in 87.
  "Input" (63 of 87), "source" and "number" were no better than "HDMI".
- **Since build 1cf456d9 it listens for each spelling** (`SOUNDS_LIKE` in `commands.py`), with a lower bar, as the
  model's belief is shared out between them. The share of the 28 voices heard right before it and with it, from about 28
  takes of each phrase in quiet, and twice that in the other two:

  | Said | In quiet | Over noise, 20 dB down | Across an echoing room |
  |---|---|---|---|
  | "switch to HDMI one", … "four" | 88%, now 95% | 66%, now 81% | 59%, now 81% |
  | of those, "… two" | 89%, now 96% | 52%, now 83% | 57%, now 89% |
  | "projector HDMI one", … "four" | 85%, now 88% | 55%, now 57% | 59%, now 72% |
  | "projector on", "turn on the projector" | 93% | 72% | 66% |
  | "projector off", "turn the projector off" | 96% | 95% | 96% |

  - On, off and restart are listened for exactly as before, and all ten of their phrases scored the same with and
    without the new spellings.
  - Distorted by being 12 dB too loud, "switch to HDMI …" gets 88%, not 69%. On and off lose only 4 to 7 points.
  - In 42 minutes of ordinary talk, as if "Hey Jarvis" had just been heard, 23 bits were taken for a command, against 22
    before. All were "projector off", from one passage about a projector and turning a light off. None was an input.
  - A wider search (`KWS_PATHS=8` or more) caught a few more still. But it also took more talk for "off" (38 bits, not
    23), and a few more "on"s, so it stays at 6.
  - "Three" is taken for "four" now and then (3 in 137 "switch to"s), as "four" also counts when it's heard as "for".
- **"Switch to HDMI …" is the one to say.** About 1 in 10 of "projector HDMI …" was taken for "projector off" (12 of 112
  in quiet, through the whole listener), before the new spellings and since. Keep those phrases in the setting even so.
  Without them, "projector HDMI one" was taken for "on" or "off" about 1 time in 3, not 1 in 20.
  - "Projector input one" did worse than either. So did just "HDMI one" and "HDMI two", meant to catch any wording.
  - Spelling it out ("H D M I"), or `KWS_BOOST=2.5`, was no better.

## Speed, and the engines

- **On the Pi 3**, the wake word takes about 26 ms per 80 ms frame and the command spotter about
  24 ms.
- **Keep ONNX intra-op spinning off** (`allow_spinning=0` in `wake.py`). With it on, the listener
  used 236% CPU.
- **Thread defaults:** `WAKE_THREADS` and `KWS_THREADS` default to 2 on machines with 4 or more
  cores.
- **Wake word and spotter:** the wake word rests while the spotter listens. openWakeWord's raw
  buffer is capped at 16000 samples, which gives identical scores.
- **A missing mic:** the listener waits for it, and loads its models once the mic appears. If the mic goes while
  it's listening, it stops within 5 s, and systemd starts it again. That worked at 08:18 on 29 December.
- **If the mic goes just before it starts listening,** in the half minute while the models load, the listener ends
  after 10 s (`START_SECONDS` in `audio.py`), and systemd starts it again. Until this fix (29 December), it stuck, and
  heard nothing until it was restarted.
  - It happened that morning. The Jabra was plugged back in for 21 s, and went again while the models loaded. 13
    minutes later the listener had logged nothing more, and used no processor time. Restarting the Pi cured it.
  - The cause: starting the mic never came back. PortAudio's own thread fails, and ends without letting go of the lock
    that the listener's is waiting for (`CallbackThreadFunc` in `pa_linux_alsa.c`: 19.6, which the Pi has, and 19.7 are
    the same). The check for a silent mic comes after that, so it never ran.
  - Tried on the Mac with PortAudio 19.6's own thread code: the old listener stuck, and ignored the signal to stop. The
    new one ended after 10 s. Closing the mic by then crashes the program, so it ends without tidying up.
  - In build b36ad2db, installed at 10:21 on 29 December, but not tried on the Pi yet. To try it: unplug the Jabra and
    plug it back in, unplug it again 15 s later, and plug it in for good a minute after that. It should be listening
    within another minute, and the log should say `didn't start within 10 s`.
  - A build without the fix has stuck if the log's last lines are `Expression 'AlsaStart( stream, 0 )' failed` and
    `Expression 'alsa_snd_pcm_drop( stream->capture.pcm )' failed`, straight after `listening for "hey jarvis"`. To
    restart it, `sudo systemctl kill -s KILL x100-listener`: systemd starts it again 3 s later. It can't answer
    `systemctl restart`, which takes 90 s then.
  - That was the only time from 2 November to 29 December that it went silent when it should have been listening: its
    `stats:` lines come every 10 minutes. So there's no systemd watchdog. If it ever sticks some other way, that's what
    to add. It would have to allow for the wait for a missing mic, and for about 30 s of loading.
