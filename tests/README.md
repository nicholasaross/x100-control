# Tests

    pip install -e '.[test]' numpy scipy
    pytest -n 12

The code runs on Python 3.11 only, as the Pi does, so test on 3.11. With uv, which downloads it if needed:

    uv venv -p 3.11 .venv311
    uv pip install -p .venv311/bin/python -e '.[test]' numpy scipy
    .venv311/bin/python -m pytest -q -n 12

`-n 12` runs 12 tests at a time (pytest-xdist), which takes a bit over a minute. Nearly all of their time is
waiting, so a few cores are enough. One at a time, without it, they take about 10 minutes.

The linters should find nothing:

    ruff check --select E4,E7,E9,F .
    shellcheck deploy/*.sh tools/*.sh alexa/infra/*.sh

GitHub runs the tests and the linters on each pull request and on `main`: `.github/workflows/checks.yml`. If a
command changes, change it in both. 11 tests are skipped there: the 10 Alexa schema tests in `test_lambda.py`,
and `test_voice_e2e.py` (counted as one), as they need files that aren't in the repo.

Many of the tests measure real time. If one fails only now and then, find out why, rather than running it again.

* `test_protocol.py` – encoder/decoder checked byte-for-byte against ViewSonic's published command list.
* `test_serial.py` – the RS-232 path, as on the Pi that does everything: the driver, the bridge (with
  its real 0.1 s pause between commands), the real `x100-bridge` process and `x100ctl probe`, all
  against the simulated projector on a pseudo-terminal.
* `test_projector.py` – driver against the simulated projector over real TCP (reconnects, line noise,
  one-way links, PJLink).
* `test_bridge.py` – bridge logic: deferral during warm-up, auto power-on, errors, one-way mode.
* `test_power_quirks.py` – the X100-4K's power reporting, as traced on a real one (its power query says
  "on" in standby too), against the simulator's quirks mode: telling standby, start-up and on apart, an
  "on" straight after an "off", start-up hiccups, an ignored "on", the remote, and `x100ctl` on it. Also
  the hangs the real one had: after an early "off", and when asked things while booting after a power
  cut, including a cut short enough to fall between two polls. Each is reproduced in the simulator,
  then shown prevented: the bridge holds back power commands after a start, after a power cut asks
  only about power and then leaves the projector alone, and in standby asks only about power. And
  the standby that answers like on after some power cuts: "on" there says so, rather than "ok". A
  single missed reply isn't taken for a power cut, a standby reading straight after "on" is checked
  again, and a hang's log line says what came before it. And a power cycle by the plug on its
  mains, too quick for checks once an hour to see: the bridge leaves the projector alone once the plug
  reports it, and takes a plug that reconnects to its broker for a restart unless its reading shows it
  kept running, or the projector is on. A count of switch-ons that goes up means an off and on unseen,
  and a projector that draws nothing with the plug's power on has been unplugged from it. And the
  backstop, which restarts a hung projector at the wall through a fake plug switch: the hazards (a
  reading as it boots after the restart, a cut while it's on, a second restart in the same hang, a
  bridge restarted mid-way that reads it at once), then each prevented. Also its other rules: no cut
  without fresh readings, or when the draw reacted to the "on", and just after an "off" it waits before it
  cuts. What calls that wait off (a start by its remote, "off", a power cut by something else, readings
  that don't come back), and that "on" from the standby that answers like on needs the plug's watts. And
  the hold after a start, timed from the remote's start when the bridge's "on" didn't take, and from the
  latest start when it went off and on again. An "off" waiting out that hold is dropped once the projector
  has gone off some other way. An "on" after that waits too, rather than being taken for done: it's sent
  once the hold is over, asks nothing meanwhile, and is dropped if the projector comes on first. And five
  faults found by reading the code, each shown and then prevented: questions put to a sleeping projector as
  the bridge starts, timers forgotten when it restarts, an "on" or "off" sent twice when its answer is
  lost, a command sent while it's still starting, and a plug that's out of touch answering for it. And a
  command that goes out after its caller has been told it failed. And `x100ctl` while it boots: what's safe
  then, and that the rest sends nothing until it's told that the projector has had power for 5 minutes.
* `test_logging.py` – the log: the serial traffic in words, bytes sent unasked, what the plug's draw
  says the projector did (from the real readings of 9 to 17 November), the standby period lines and
  hangs, the daily totals, the reply the listener played, and the plug recorder.
* `test_plug.py` – reading that plug: its MQTT status, its settings, a broker that isn't there, and a
  cut it reports over MQTT, end to end. And switching it for the backstop: its settings, its sign-in,
  and only `on` and `off` sent, never retained (the tests with a broker skip if `amqtt` isn't installed).
* `test_wifi_watch.py` – `deploy/x100-wifi-watch.sh`, run for real against stand-ins for `nmcli`, the network
  settings and the Wi-Fi chip's driver. It rejoins the Wi-Fi once NetworkManager has given up, leaves it alone while
  it's trying or the radio is off, keeps trying without filling the log, and changes nothing with `--check`. It
  keeps a spare copy of the settings, and puts back only what a power cut has wiped. It restarts a stuck chip, not
  too often, and never leaves it halfway. Needs bash.
* `test_replies.py` – the spoken replies: the bridge's reason for a refusal, the line the listener picks
  for each answer, the gruff effect (lower, at much the same pace), making the clips once and afresh when
  a line changes, loading them at the speaker's rate and volume, the chime a reply falls back to, and
  fetching the voice (checked, unpacked once, and refused if it reaches outside its folder). A stand-in
  voice is used, so nothing is downloaded. Needs numpy and scipy.
* `test_greetings.py` – the hello, goodbye and thank-you in place of the two rising notes: which clip plays at each
  time of day, how often the one for any time does (always, for a change of input), the spoken replies left alone
  (also with the real bridge and the simulated projector), clips made equally loud, what's said about a clip or a
  `greetings.csv` that's no good, and the service playing one. The clips are made up, as real ones aren't in the
  repo. Needs numpy and scipy.
* `test_local_api.py` – the bridge's HTTP API against the real core and the simulated projector: auth,
  malformed requests, deferral, errors, timeouts (a command the bridge didn't get to in time is never
  carried out, and one it had begun may be), the ack going out before the state read-back, the
  listener's client, and the real `x100-bridge` process in local-only mode.
* `test_listener.py` – the listener's state machine with fake engines (wake → command → dispatch,
  timeouts, cooldown, pre-roll, chimes muting the mic, level matching, the wake word resting while the
  spotter listens), mic formats (mono, 2-channel 32-bit, 48 kHz decimation, overruns), waiting for a
  missing mic, a mic that goes just before it's started (PortAudio never comes back from that, so the
  program has to end), settings, the `--wav` speed report, model checksums and the Pi power check. Needs
  numpy and scipy; skipped without them.
* `test_voice_e2e.py` – real speech end to end (below), plus the real wake word's reset and thread
  settings. Skipped unless its models and voices are set up.
* `test_lambda.py` – the optional Alexa route: directives through the Lambda, and full voice sessions
  (Lambda → fake IoT → real bridge → TCP → simulated projector).
* `test_install.py` – two parts of `deploy/install.sh`, as they stand in the script: that an upgrade keeps
  the settings, and the copies of them the plug's scripts make, and what it tells you to do next. Needs
  bash, and rsync for the first.
* `test_version.py` – `--version` on all three programs, and the release build ID: which files ship,
  that any change gives a new ID while your settings don't, and that the zip keeps the exec bits.
* `test_mqtt_integration.py` – the real bridge process over MQTT, including mutual TLS with a client
  certificate (skipped if `amqtt` isn't installed).

## Real speech, end to end

`test_voice_e2e.py` synthesises "Hey Jarvis, projector on" and friends with 14 Piper voices, mixes in
film-like noise, and runs them through the real openWakeWord and sherpa-onnx models, the listener, the
bridge's API and the simulated projector. It reports accuracy and latency (run with `-s` to see the
tables). It needs Python 3.11 (openWakeWord's tflite-runtime dependency stops there):

    uv venv -p 3.11 .venv311
    uv pip install -p .venv311/bin/python -e '.[listener,test]'
    MODELS_DIR=test-models .venv311/bin/x100-listener --download-models

    mkdir -p test-voices && cd test-voices
    for v in en_GB-vctk-medium en_US-libritts_r-medium en_GB-alan-medium en_US-lessac-medium; do
      curl -fsSL https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-$v.tar.bz2 | tar xj
    done
    cd ..

    X100_TEST_MODELS=test-models X100_TEST_VOICES=test-voices .venv311/bin/python -m pytest -s tests/test_voice_e2e.py

The voices are about 340 MB. Synthesised clips are cached in `tests/data/e2e-cache` (or
`X100_TEST_CACHE`), so reruns hear the same audio; delete the folder for a fresh draw. The pass marks
sit a little below what was measured, so they catch regressions rather than promise accuracy for a
real voice.

## Alexa schema

Lambda responses are validated against Amazon's published Smart Home message schema when it's available:

    mkdir -p tests/data
    curl -fsSL -o tests/data/alexa_smart_home_message_schema.json \
      https://raw.githubusercontent.com/alexa/alexa-smarthome/master/validation_schemas/alexa_smart_home_message_schema.json
