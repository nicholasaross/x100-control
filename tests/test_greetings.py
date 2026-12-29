"""Greetings (x100_listener/greetings.py): which clip plays when, how often the one for any time does, what's
left alone, and what happens when a clip or greetings.csv is no good. The clips are made up here: the real ones
aren't in the repo. Needs numpy and scipy, as the listener does.
"""

import datetime as dt
import logging
import os
import random
import sys
import wave

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from x100.mock import MockServer  # noqa: E402
from x100_bridge.local_api import LocalApi  # noqa: E402
from x100_listener import main as lmain  # noqa: E402
from x100_listener.chimes import CHIMES, chime_for, pick_sound, tone  # noqa: E402
from x100_listener.client import BridgeClient, Result  # noqa: E402
from x100_listener.config import ListenerConfig  # noqa: E402
from x100_listener.greetings import ANY_TIME_CHANCE, Greetings  # noqa: E402
from x100_listener.replies import _write_wav  # noqa: E402

from .test_listener import HDMI as SAY_HDMI  # noqa: E402
from .test_listener import ON as SAY_ON  # noqa: E402
from .test_listener import OFF as SAY_OFF  # noqa: E402
from .test_listener import PRO, SIL, WAKE, FakeSpotter, FakeWake, Rig, frame  # noqa: E402
from .test_power_quirks import ON, bridge, wait_for  # noqa: E402
from .test_replies import HDMI, OFF, TOKEN, JabraOnAPi  # noqa: E402

CSV = """filename,english_translation,type,play_from
morning.wav,Good morning,greeting,05:00
afternoon.wav,Good afternoon,greeting,12:00
evening.wav,Good evening,greeting,21:00
have-a-good-day.wav,Have a good day,goodbye,05:00
see-you-tomorrow.wav,See you tomorrow,goodbye,11:00
good-night.wav,Good night,goodbye,21:00
thank-you.wav,Thank you,either,any
"""
CLIPS = [line.split(",")[0] for line in CSV.splitlines()[1:]]


class Dice(random.Random):
    """Always rolls this."""

    def __init__(self, roll):
        super().__init__()
        self.roll = roll

    def random(self):
        return self.roll


NEVER, ALWAYS = Dice(0.99), Dice(0.0)  # the clip for any time


def clip(spikes=1.0, seconds=0.5, rate=48000):
    """A steady buzz with a few spikes, so many times higher."""
    x = 0.1 * np.sin(2 * np.pi * 300 * np.arange(int(seconds * rate)) / rate)
    x[::4800] = 0.1 * spikes
    return x


def make_greetings(models, text=CSV, clips=CLIPS):
    folder = models / "greetings"
    folder.mkdir(parents=True)
    (folder / "greetings.csv").write_text(text, encoding="utf-8")
    for name in clips:
        _write_wav(str(folder / name), 48000, clip())
    return folder


def at(folder, time="12:30", dice=NEVER):
    return Greetings(str(folder), clock=lambda: dt.datetime.strptime("2026-12-28 " + time, "%Y-%m-%d %H:%M"),
                     chance=dice)


# ---------------------------------------------------------------------------- which one, and when


@pytest.mark.parametrize("ops, time, name", [
    (ON, "00:00", "evening.wav"),    # still last night's
    (ON, "04:59", "evening.wav"),
    (ON, "05:00", "morning.wav"),
    (ON, "11:59", "morning.wav"),
    (ON, "12:00", "afternoon.wav"),
    (ON, "20:59", "afternoon.wav"),
    (ON, "21:00", "evening.wav"),
    (ON, "23:59", "evening.wav"),
    (OFF, "00:00", "good-night.wav"),
    (OFF, "04:59", "good-night.wav"),
    (OFF, "05:00", "have-a-good-day.wav"),
    (OFF, "10:59", "have-a-good-day.wav"),
    (OFF, "11:00", "see-you-tomorrow.wav"),
    (OFF, "20:59", "see-you-tomorrow.wav"),
    (OFF, "21:00", "good-night.wav"),
])
def test_each_plays_from_its_time_until_the_next_one_starts(tmp_path, ops, time, name):
    assert at(make_greetings(tmp_path), time).pick(ops).name == name


def test_the_order_of_the_rows_doesnt_matter(tmp_path):
    first, *rows = CSV.splitlines()
    folder = make_greetings(tmp_path, "\n".join([first, *reversed(rows)]))
    assert at(folder, "05:00").pick(ON).name == "morning.wav" and at(folder, "03:00").pick(OFF).name == "good-night.wav"


def test_the_one_for_any_time_plays_33_percent_of_the_time(tmp_path):
    """Nick asked for this on 28 December 2026: for on and off, whatever the time."""
    folder = make_greetings(tmp_path)
    assert ANY_TIME_CHANCE == 0.33
    dice = random.Random(2026)
    for ops in (ON, OFF):
        for time in ("03:00", "08:00", "15:00", "22:00"):
            greetings = at(folder, time, dice)
            played = [greetings.pick(ops).name for _ in range(4000)]
            assert played.count("thank-you.wav") / 4000 == pytest.approx(0.33, abs=0.03)
            assert set(played) == {"thank-you.wav", at(folder, time).pick(ops).name}


@pytest.mark.parametrize("time", ["03:00", "08:00", "15:00", "22:00"])
def test_a_change_of_input_gets_the_one_for_any_time_every_time(tmp_path, time):
    """Nick asked for a thank-you on 29 December 2026. On and off get it only now and then."""
    folder = make_greetings(tmp_path)
    for dice in (NEVER, ALWAYS):
        assert at(folder, time, dice).pick(HDMI).name == "thank-you.wav"


def test_a_change_of_input_never_gets_a_hello_or_a_goodbye(tmp_path):
    """Only a clip that's "either", for any time. Without one, it's the two rising notes."""
    folder = make_greetings(tmp_path, CSV.replace("thank-you.wav,Thank you,either,any",
                                                  "hello.wav,Hello,greeting,any\nthanks.wav,Thanks,either,05:00"))
    greetings = at(folder, dice=ALWAYS)
    assert greetings.problems == [] and greetings.pick(ON).name == "hello.wav"
    assert greetings.pick(HDMI) is None


@pytest.mark.parametrize("ops", [[{"op": "mute", "value": True}], [{"op": "volume_delta", "value": 3}],
                                 [{"op": "restart"}], []])
def test_nothing_else_gets_one(tmp_path, ops):
    assert at(make_greetings(tmp_path), dice=ALWAYS).pick(ops) is None


def test_a_command_of_your_own_that_switches_it_on_gets_one_too(tmp_path):
    ops = [{"op": "power", "value": "on"}, {"op": "input", "value": "HDMI 2"}]
    assert at(make_greetings(tmp_path)).pick(ops).name == "afternoon.wav"


# ---------------------------------------------------------------------------- in the listener


def heard(result, say, greetings):
    rig = Rig(dispatch=lambda phrase: result)
    rig.listener.greetings = greetings
    rig.play(SIL, SIL, WAKE, SIL, PRO, say, SIL)
    return rig.chimes.played


def test_it_takes_the_place_of_the_two_rising_notes(tmp_path):
    folder = make_greetings(tmp_path)
    done = Result(True, seconds=0.05)
    assert heard(done, SAY_ON, None) == ["ok"]
    assert heard(done, SAY_ON, at(folder, "08:00")) == ["morning.wav"]
    assert heard(done, SAY_OFF, at(folder, "22:00")) == ["good-night.wav"]
    assert heard(done, SAY_OFF, at(folder, "22:00", ALWAYS)) == ["thank-you.wav"]
    assert heard(done, SAY_HDMI, None) == ["ok"]
    assert heard(done, SAY_HDMI, at(folder, "22:00")) == ["thank-you.wav"]


@pytest.mark.parametrize("result, say, reply", [
    (Result(True, deferred=True), SAY_OFF, "queued_off"),
    (Result(True, deferred=True, reason="queued_on_held"), SAY_ON, "queued_on_held"),
    (Result(True, deferred=True), SAY_HDMI, "queued_input"),
    (Result(True, deferred=True, reason="restarting"), SAY_ON, "restarting"),
    (Result(True, reason="restart_failed"), SAY_OFF, "restart_failed"),
    (Result(False, "ENDPOINT_UNREACHABLE", "plug off", reason="plug_off"), SAY_ON, "plug_off"),
    (Result(False, "BRIDGE_UNREACHABLE", "refused"), SAY_OFF, "bridge_down"),
])
def test_the_spoken_replies_are_left_alone(tmp_path, result, say, reply):
    assert heard(result, say, at(make_greetings(tmp_path), dice=ALWAYS)) == [reply]


def test_with_the_real_bridge_and_a_simulated_projector(tmp_path):
    """A hello for "on", and "Righto..." for an "off" that has to wait after the start. A goodbye once it needn't.
    "Righto..." too for an input asked for in standby. Once it's on, a thank-you, but not if the projector says no."""
    greetings = at(make_greetings(tmp_path), "22:00")
    with MockServer(warmup=1.2, cooldown=0.4, quirks=True) as srv:
        core = bridge(srv, start_hold_seconds=3.0)
        try:
            with LocalApi(core, "127.0.0.1:0", TOKEN, timeout=8) as api:
                client = BridgeClient(api.url, TOKEN, timeout=10)

                def say(word):
                    rig = Rig(dispatch=lambda phrase: client.command(phrase.ops))
                    rig.listener.greetings = greetings
                    rig.play(SIL, SIL, WAKE, SIL, PRO, word, SIL)
                    return rig.chimes.played

                assert say(SAY_ON) == ["evening.wav"]
                assert say(SAY_OFF) == ["queued_off"]
                assert wait_for(lambda: core.state.power.value == "OFF", limit=10)
                assert say(SAY_OFF) == ["good-night.wav"]
                assert say(SAY_HDMI) == ["queued_input"]
                assert wait_for(lambda: srv.state.source == 0x07, limit=8)
                assert say(SAY_HDMI) == ["thank-you.wav"]
                with srv.state.lock:
                    del srv.state.sources[0x07]
                assert say(SAY_HDMI) == ["refused"]
        finally:
            core.stop()


def test_the_log_names_it(tmp_path):
    rig = Rig()
    rig.listener.greetings = at(make_greetings(tmp_path), "21:30")
    rig.chimes.sound_for = lambda reply: "spoken"
    rig.play(SIL, SIL, WAKE, SIL, PRO, SAY_ON, SIL)
    assert lmain.describe(rig.events[-1]).endswith('; said "Good evening" (evening.wav)')
    rig.chimes.sound_for = lambda reply: f"the {chime_for(reply)} chime"
    rig.play(*[SIL] * 30, WAKE, SIL, PRO, SAY_OFF, SIL)
    assert lmain.describe(rig.events[-1]).endswith("; played the ok chime (for good-night.wav)")
    rig.chimes.sound_for = lambda reply: "spoken"
    rig.play(*[SIL] * 30, WAKE, SIL, PRO, SAY_HDMI, SIL)
    assert lmain.describe(rig.events[-1]).endswith('; said "Thank you" (thank-you.wav)')


# ---------------------------------------------------------------------------- their sound


def test_without_its_clip_it_plays_the_rising_notes_not_the_falling_ones():
    tones = {k: tone(k, 16000) for k in CHIMES}
    sound = np.ones(100, dtype=np.float32)
    assert pick_sound("evening.wav", {"evening.wav": sound}, tones) is sound
    assert pick_sound("evening.wav", {}, tones) is tones["ok"]


def test_they_all_sound_as_loud_as_each_other_and_no_peak_goes_over(tmp_path):
    folder = make_greetings(tmp_path)
    spikes = dict(zip(CLIPS, (1, 2, 3, 4, 5, 2, 1)))  # "see you tomorrow" the spikiest
    for name, times in spikes.items():
        _write_wav(str(folder / name), 48000, clip(times) * (0.5 if name == "morning.wav" else 1))
    for peak in (0.6, 0.2):
        clips = at(folder).load(48000, peak)
        loud = [float(np.sqrt(np.mean(x ** 2))) for x in clips.values()]
        assert set(clips) == set(CLIPS) and max(loud) == pytest.approx(min(loud), rel=0.001)
        peaks = {name: float(np.max(np.abs(x))) for name, x in clips.items()}
        assert max(peaks.values()) == peaks["see-you-tomorrow.wav"] == pytest.approx(peak)
    assert len(at(folder).load(16000, 0.6)["morning.wav"]) == 8000  # half a second, at the speaker's rate


# ---------------------------------------------------------------------------- when something's wrong


def test_without_the_folder_its_the_rising_notes_and_no_fuss(tmp_path):
    greetings = at(tmp_path / "greetings")
    assert greetings.pick(ON) is None and greetings.load(48000, 0.6) == {} and greetings.problems == []


def test_a_folder_without_its_csv_is_mentioned(tmp_path):
    folder = make_greetings(tmp_path)
    (folder / "greetings.csv").unlink()
    assert at(folder).all == [] and "there's no greetings.csv" in at(folder).problems[0]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can read anything")
@pytest.mark.parametrize("shut", ["folder", "csv", "clip"])
def test_files_only_their_owner_can_read_are_mentioned(tmp_path, shut):
    """Copied to the Pi as they are on the Mac (0600), the listener's own user couldn't read them."""
    folder = make_greetings(tmp_path)
    path = {"folder": folder, "csv": folder / "greetings.csv", "clip": folder / "evening.wav"}[shut]
    path.chmod(0)
    try:
        greetings = at(folder)
        clips = greetings.load(48000, 0.6)
    finally:
        path.chmod(0o700)
    assert len(greetings.problems) == 1 and "Permission denied" in greetings.problems[0]
    assert len(clips) == (len(CLIPS) - 1 if shut == "clip" else 0)


def test_a_bad_row_or_clip_is_mentioned_and_the_rest_still_play(tmp_path):
    folder = make_greetings(tmp_path, CSV + "lunch.wav,Lunch,greeting,noon\n,,,\nx.mp3,X,goodbye,06:00\n"
                                            "tea.wav,Tea,farewell,16:00\nlate.wav,Late,goodbye,24:00\n")
    (folder / "afternoon.wav").unlink()
    (folder / "morning.wav").write_bytes(b"")                       # a copy that was cut off
    (folder / "good-night.wav").write_bytes(b"not a WAV file at all")
    _write_wav(str(folder / "thank-you.wav"), 48000, np.zeros(4800))
    with wave.open(str(folder / "evening.wav"), "wb") as w:
        w.setparams((2, 2, 48000, 0, "NONE", ""))
        w.writeframes(b"\0\1" * 9600)
    greetings = at(folder, "15:00")
    assert set(greetings.load(48000, 0.6)) == {"have-a-good-day.wav", "see-you-tomorrow.wav"}
    said = "\n".join(greetings.problems)
    for problem in ("line 9: play_from must be a time such as 05:00, or any (got 'noon')",
                    "line 10: filename must be a .wav file (got '')",
                    "line 11: filename must be a .wav file (got 'x.mp3')",
                    "line 12: type must be greeting, goodbye or either (got 'farewell')",
                    "line 13: play_from must be a time such as 05:00, or any (got '24:00')",
                    "can't play afternoon.wav:", "can't play morning.wav: it's cut short",
                    "can't play good-night.wav:", "can't play evening.wav: not 16-bit mono",
                    "can't play thank-you.wav: there's nothing in it"):
        assert problem in said
    assert len(greetings.problems) == 10
    # The afternoon's is missing, so it's the rising notes: not the morning's again.
    assert greetings.pick(ON).name == "afternoon.wav" and chime_for("afternoon.wav") == "ok"


def test_a_csv_saved_by_a_spreadsheet_still_reads(tmp_path):
    folder = make_greetings(tmp_path)
    text = CSV.replace("05:00", "5:00").replace("greeting,", "Greeting,").replace(",any", ", Any ")
    (folder / "greetings.csv").write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode())
    greetings = at(folder, "05:00")
    assert greetings.problems == [] and len(greetings.all) == len(CLIPS)
    assert greetings.pick(ON).name == "morning.wav" and greetings.for_any_time("OFF")[0].name == "thank-you.wav"
    (folder / "greetings.csv").write_text(CSV.replace(",", ";"))
    assert at(folder).all == [] and "has no column called filename or type or play_from" in at(folder).problems[0]


# ---------------------------------------------------------------------------- the program


def test_the_service_plays_it(tmp_path, monkeypatch, caplog):
    """x100-listener as systemd runs it, but for the mic, the engines, the bridge and the speaker."""
    folder = make_greetings(tmp_path, "filename,english_translation,type,play_from\nhello.wav,Hello,greeting,00:00\n",
                            ["hello.wav"])
    jabra = JabraOnAPi()

    class Mic:
        def frames(self):
            for m in (SIL, SIL, WAKE, SIL, PRO, SAY_ON, SIL):
                yield frame(m)
            assert jabra.done.wait(5)

        overruns = 0

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "sounddevice", jabra)
    monkeypatch.setattr(lmain, "wait_for_mic", lambda open_mic, stop: Mic())
    monkeypatch.setattr(lmain, "load_engines", lambda cfg: (FakeWake(), FakeSpotter()))
    monkeypatch.setattr(BridgeClient, "health", lambda self: {})
    monkeypatch.setattr(BridgeClient, "command", lambda self, ops: Result(True, seconds=0.05))
    monkeypatch.setattr(lmain.signal, "signal", lambda *args: None)
    with caplog.at_level(logging.INFO, logger="x100.listener"):
        assert lmain.run_service(ListenerConfig(mic_device="Jabra", models_dir=str(tmp_path), command_gain=False)) == 0
    assert f"greetings: 1 in {folder}" in caplog.text and 'said "Hello" (hello.wav)' in caplog.text
    sound = Greetings(str(folder)).load(48000, 0.6)["hello.wav"]  # CHIME_VOLUME 0.3, and twice that for speech
    assert np.allclose(jabra.heard[:len(sound)], sound, atol=1e-6) and not np.any(jabra.heard[len(sound):])


def test_the_service_says_whats_wrong_as_it_starts(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "sounddevice", JabraOnAPi())
    cfg = ListenerConfig(mic_device="Jabra", models_dir=str(tmp_path))
    with caplog.at_level(logging.INFO, logger="x100.listener"):
        lmain.make_chimes(cfg, lmain.greetings_for(cfg))
        assert "greetings: none in" in caplog.text and "so two rising notes for on and off" in caplog.text
        make_greetings(tmp_path, clips=CLIPS[1:])
        caplog.clear()
        lmain.make_chimes(cfg, lmain.greetings_for(cfg))
    assert "greetings: can't play morning.wav" in caplog.text and "greetings: 6 in" in caplog.text


def test_beeps_only_means_no_greetings(tmp_path):
    make_greetings(tmp_path)
    assert lmain.greetings_for(ListenerConfig(models_dir=str(tmp_path), replies="chimes")) is None
    assert len(lmain.greetings_for(ListenerConfig(models_dir=str(tmp_path))).all) == len(CLIPS)


def test_check_says_what_would_play_now(tmp_path, capsys):
    problems = []
    lmain.check_greetings(at(make_greetings(tmp_path), "12:00"), problems.append)
    out = capsys.readouterr().out
    assert "Greetings: 7 in" in out and "now, at 12:00 by this machine's clock:" in out and problems == []
    assert "on: Good afternoon, or 33% of the time Thank you\n" in out
    assert "off: See you tomorrow, or 33% of the time Thank you\n" in out
    assert "input: Thank you\n" in out
    lmain.check_greetings(at(tmp_path / "elsewhere"), problems.append)
    assert "Greetings: none in" in capsys.readouterr().out and problems == []
    (tmp_path / "greetings" / "evening.wav").unlink()
    lmain.check_greetings(at(tmp_path / "greetings"), problems.append)
    assert len(problems) == 1 and "can't play evening.wav" in problems[0]
    make_greetings(tmp_path / "timed", CSV.replace("either,any", "either,05:00"))
    capsys.readouterr()
    lmain.check_greetings(at(tmp_path / "timed" / "greetings"), problems.append)
    assert "input: two rising notes\n" in capsys.readouterr().out


def test_play_replies_plays_them_too(tmp_path, monkeypatch, capsys):
    make_greetings(tmp_path)
    played = []

    class Speaker:
        def play(self, kind):
            played.append(kind)

        def busy(self):
            return False

    monkeypatch.setattr(lmain, "make_chimes", lambda cfg, greetings=None: Speaker())
    monkeypatch.setattr(lmain.time, "sleep", lambda seconds: None)
    assert lmain.play_replies(ListenerConfig(models_dir=str(tmp_path))) == 0
    assert played[-7:] == CLIPS and played[0] == "queued_off"
    assert "thank-you.wav: Thank you" in capsys.readouterr().out
