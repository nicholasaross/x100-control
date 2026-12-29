"""Spoken replies (x100_listener/replies.py): the bridge says in a word why it refused, the listener picks
what to say, and the clips are made, named, loaded and played. A stand-in voice is used here: the real one
is only fetched by --make-replies. Needs numpy and scipy, as the listener does.
"""

import hashlib
import io
import logging
import os
import re
import sys
import tarfile
import threading
import time

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from x100.mock import MockServer  # noqa: E402
from x100_bridge.core import BridgeError  # noqa: E402
from x100_bridge.local_api import LocalApi  # noqa: E402
from x100_listener import main as lmain  # noqa: E402
from x100_listener import models  # noqa: E402
from x100_listener import replies  # noqa: E402
from x100_listener.chimes import CHIMES, chime_for, pick_sound, tone  # noqa: E402
from x100_listener.client import BridgeClient, Result  # noqa: E402
from x100_listener.config import ListenerConfig  # noqa: E402
from x100_listener.models import VOICE_MODEL, VOICE_NAME, ModelError, ModelPaths, download_voice  # noqa: E402
from x100_listener.replies import GRUFF, LINES, clip_name, gruffen, load_clips, make_replies, reply_for  # noqa: E402

from .test_power_quirks import ON, POWER_CUT, bridge, wait_for  # noqa: E402

OFF = [{"op": "power", "value": "OFF"}]
TOKEN = "0123456789abcdef0123456789abcdef"
RATE = 22050
HDMI = [{"op": "input", "value": "HDMI 2"}]


def stand_in(text, speed, f0=120.0):
    """A stand-in voice: a buzz at f0, 50 ms per character at speed 1."""
    t = np.arange(int(RATE * 0.05 * len(text) / speed)) / RATE
    return RATE, (0.3 * sum(np.sin(2 * np.pi * f0 * h * t) / h for h in (1, 2, 3))).astype(np.float32)


def main_pitch(audio, rate):
    spectrum = np.abs(np.fft.rfft(audio))
    freqs = np.fft.rfftfreq(len(audio), 1 / rate)
    band = (freqs > 50) & (freqs < 400)
    return float(freqs[band][np.argmax(spectrum[band])])


# ---------------------------------------------------------------------------- what to say


def test_the_bridge_says_in_a_word_why_it_refused():
    with MockServer(warmup=1.2, cooldown=0.4, quirks=True) as srv:
        core = bridge(srv, **POWER_CUT)
        try:
            core.plug_status(False, 0.0, "button")
            assert core.submit_and_wait(ON)["reason"] == "plug_off"
            core.plug_status(True, 12.0, "button")
            assert wait_for(core._quiet)
            assert core.submit_and_wait(ON)["reason"] == "booting_minute"  # a wait of 1.5 s here
            assert wait_for(lambda: not core._quiet() and core.state.connected, limit=4)
            with srv.state.lock:
                srv.state.hung = True
            with LocalApi(core, "127.0.0.1:0", TOKEN, timeout=8) as api:
                result = BridgeClient(api.url, TOKEN, timeout=10).command(ON)
            assert not result.ok and result.reason == "not_started"
            assert reply_for(result, ON) == "not_started"
        finally:
            core.stop()


@pytest.mark.parametrize("result, ops, said", [
    (Result(True), ON, "ok"),
    (Result(True, deferred=True), OFF, "queued_off"),
    (Result(True, deferred=True), ON, "queued_on"),
    (Result(True, deferred=True, reason="queued_on_held"), ON, "queued_on_held"),
    (Result(True), HDMI, "ok"),
    (Result(True, deferred=True), HDMI, "queued_input"),
    (Result(True, deferred=True), ON + HDMI, "queued_input"),  # one phrase for both: the input waits longest
    (Result(True, deferred=True, reason="queued_on_held"), HDMI, "queued_on_held"),  # it isn't coming on yet
    (Result(False, "NOT_IN_OPERATION", "restarting", reason="restart_busy"), HDMI, "restart_busy"),
    (Result(True, deferred=True), [{"op": "volume", "value": 10}], "queued"),
    (Result(False, "ENDPOINT_UNREACHABLE", "plug off", reason="plug_off"), ON, "plug_off"),
    (Result(False, "ENDPOINT_UNREACHABLE", "an older bridge"), ON, "unreachable"),
    (Result(False, "BRIDGE_UNREACHABLE", "refused"), ON, "bridge_down"),
    (Result(False, "NOT_IN_OPERATION", "a newer bridge", reason="something_new"), ON, "fail"),
    (Result(False, "UNAUTHORIZED", "wrong token"), ON, "fail"),
    # The backstop: an answer that's ok can say what's happening too.
    (Result(True, deferred=True, reason="restarting"), ON, "restarting"),
    (Result(True, deferred=True, reason="restart"), [{"op": "restart"}], "restart"),
    (Result(True, deferred=True, reason="restarting_soon"), ON, "restarting_soon"),
    (Result(True, deferred=True, reason="restart_soon"), [{"op": "restart"}], "restart_soon"),
    (Result(True, reason="restart_failed"), OFF, "restart_failed"),
    (Result(True, deferred=True, reason="something_new"), OFF, "queued_off"),
    (Result(False, "NOT_IN_OPERATION", "restarting", reason="restart_busy"), ON, "restart_busy"),
    (Result(False, "NOT_IN_OPERATION", "it's on", reason="restart_on"), [{"op": "restart"}], "restart_on"),
])
def test_what_the_listener_says_for_each_answer(result, ops, said):
    assert reply_for(result, ops) == said


def test_an_input_asked_for_in_standby_is_answered_out_loud_as_it_waits():
    """The projector comes on first, and takes no commands for most of a minute. Once it's on, an input is switched
    there and then, and gets the two rising notes, or a thank-you (test_greetings.py)."""
    assert LINES["queued_input"] == "Righto. It'll switch over in about a minute."
    with MockServer(warmup=1.2, cooldown=0.4, quirks=True) as srv:
        core = bridge(srv)
        try:
            with LocalApi(core, "127.0.0.1:0", TOKEN, timeout=8) as api:
                client = BridgeClient(api.url, TOKEN, timeout=10)
                assert reply_for(client.command(HDMI), HDMI) == "queued_input"
                assert srv.state.source == 0x03
                assert wait_for(lambda: srv.state.source == 0x07, limit=8)
                assert reply_for(client.command(HDMI), HDMI) == "ok"
        finally:
            core.stop()


def test_a_long_wait_after_a_power_cut_gets_a_few_minutes_and_its_last_90_s_a_minute():
    """With the 60 s wait Nick chose on 17 November, "Give it a few minutes" was wrong."""
    with MockServer(warmup=1.2, cooldown=0.4, quirks=True) as srv:
        core = bridge(srv, **dict(POWER_CUT, power_up_quiet_seconds=91.0))
        try:
            core.plug_status(False, 0.0, "button")
            refused = core.submit_and_wait(ON)
            assert refused["reason"] == "plug_off" and "for 2 min while it boots" in refused["message"]
            core.plug_status(True, 12.0, "button")
            assert wait_for(core._quiet)
            assert core.submit_and_wait(ON)["reason"] == "booting"  # 91 s to go
            assert wait_for(lambda: core._quiet_until - time.monotonic() <= 89.5, limit=3)
            assert core.submit_and_wait(ON)["reason"] == "booting_minute"
            assert reply_for(Result(False, "NOT_IN_OPERATION", "", reason="booting_minute"), ON) == "booting_minute"
            assert LINES["booting_minute"] == "The power's only just come back. Give it a minute."
        finally:
            core.stop()


def test_every_reason_the_bridge_gives_has_a_line():
    named = set(re.findall(r'"(\w+)"', BridgeError.__doc__))
    assert named and named <= set(LINES)


def test_without_its_clip_a_reply_plays_the_chime_it_stands_in_for():
    tones = {k: tone(k, 16000) for k in CHIMES}
    clip = np.ones(100, dtype=np.float32)
    assert pick_sound("plug_off", {"plug_off": clip}, tones) is clip
    assert pick_sound("plug_off", {}, tones) is tones["fail"]
    assert pick_sound("queued_off", {}, tones) is tones["queued"]
    assert pick_sound("queued_on_held", {}, tones) is tones["queued"]
    assert pick_sound("queued_input", {}, tones) is tones["queued"]
    assert pick_sound("ok", {"plug_off": clip}, tones) is tones["ok"]
    assert chime_for("unclear") == "unclear" and chime_for("anything_else") == "fail"
    # A restart under way is accepted, and waits: the level notes. One that can't be done: the falling notes.
    assert chime_for("restarting") == chime_for("restart") == "queued"
    assert chime_for("restarting_soon") == chime_for("restart_soon") == "queued"
    assert chime_for("restart_on") == chime_for("restart_failed") == chime_for("hung_again") == "fail"
    assert chime_for("restart_wait") == "fail"  # this one doesn't promise a restart


def test_the_setting(monkeypatch):
    assert ListenerConfig.from_env().replies == "voice"
    monkeypatch.setenv("REPLIES", "Chimes")
    assert ListenerConfig.from_env().replies == "chimes" and not ListenerConfig.from_env().problems()
    monkeypatch.setenv("REPLIES", "kazoo")
    assert any("REPLIES" in p for p in ListenerConfig.from_env().problems())


# ---------------------------------------------------------------------------- the clips


def test_gruff_is_lower_at_much_the_same_pace():
    rate, plain = stand_in("x" * 40, 1.0)
    rate, gruff = gruffen(stand_in, "x" * 40)
    assert len(gruff) / rate == pytest.approx(len(plain) / rate / GRUFF.tempo, rel=0.02)
    assert main_pitch(gruff, rate) == pytest.approx(120 / 2 ** (GRUFF.semitones / 12), rel=0.03)
    assert np.max(np.abs(gruff)) == pytest.approx(0.9, abs=0.01)
    with pytest.raises(ValueError):
        gruffen(lambda text, speed: (RATE, np.zeros(10, dtype=np.float32)), "silence")


def test_the_clips_are_made_once_and_remade_when_a_line_changes(tmp_path, monkeypatch):
    paths = ModelPaths(str(tmp_path))
    said = []

    def voice(text, speed):
        said.append(text)
        return stand_in(text, speed)

    assert make_replies(paths, voice, report=None) == len(LINES) == len(said)
    assert sorted(os.listdir(paths.replies_dir)) == sorted(clip_name(k) for k in LINES)
    assert make_replies(paths, voice, report=None) == 0 and len(said) == len(LINES)  # all there already
    stale = os.path.join(paths.replies_dir, "fail-0000000000.wav")
    open(stale, "wb").close()
    monkeypatch.setitem(replies.LINES, "fail", "Nope.")
    assert make_replies(paths, voice, report=None) == 1 and said[-1] == "Nope."
    assert sorted(os.listdir(paths.replies_dir)) == sorted(clip_name(k) for k in LINES)  # old ones gone


def test_the_clips_play_at_the_speakers_rate_and_volume(tmp_path):
    paths = ModelPaths(str(tmp_path))
    make_replies(paths, stand_in, report=None)
    clips = load_clips(paths, 48000, peak=0.6)
    assert set(clips) == set(LINES)
    for kind, clip in clips.items():
        rate, made = gruffen(stand_in, LINES[kind])
        assert len(clip) == pytest.approx(len(made) * 48000 / rate, abs=2)
        assert np.max(np.abs(clip)) == pytest.approx(0.6, abs=0.001)
    os.unlink(os.path.join(paths.replies_dir, clip_name("plug_off")))
    assert "plug_off" not in load_clips(paths, 16000, peak=0.6) and replies.missing(paths) == ["plug_off"]


# ---------------------------------------------------------------------------- playing them


class JabraOnAPi:
    """Stands in for sounddevice with a Jabra Speak 510 on a Pi, as measured on 27 December 2026.

    Its default rate is its mic's, 16 kHz, as PortAudio asks the mic first. But whatever rate its speaker is
    opened at, Linux sends it 48 samples a millisecond, because it asks for full USB packets: 2 s of sound at
    16 kHz took 0.65 s. And PortAudio drops what's still in a stream's buffer when the stream stops."""

    SENT = 48000  # samples a second, at any rate

    def __init__(self, rates=(8000, 16000, 48000), default=16000):
        self.rates, self.default = rates, default
        self.heard, self.done = np.zeros(0, dtype=np.float32), threading.Event()

    def query_devices(self, device=None, kind=None):
        info = {"name": "Jabra SPEAK 510 USB: Audio (hw:1,0)", "max_input_channels": 1, "max_output_channels": 2,
                "default_samplerate": float(self.default)}
        return [info] if device is None else info

    def check_output_settings(self, device=None, channels=None, dtype=None, latency=None, samplerate=None):
        if samplerate not in self.rates:
            raise ValueError("Invalid sample rate [PaErrorCode -9997]")

    def OutputStream(self, samplerate, latency=0.1, **settings):
        self.check_output_settings(samplerate=samplerate)
        jabra, buffered = self, int(1.3 * latency * samplerate)  # what was asked for, and a period more

        class Stream:
            def start(self):
                self.sound = np.zeros(0, dtype=np.float32)

            def write(self, data):  # returns once the last of it is in the buffer
                time.sleep(max(0, len(data) - buffered) / jabra.SENT)
                self.sound = np.concatenate([self.sound, data[:, 0]])

            def stop(self):
                self.sound = self.sound[:-buffered]

            def close(self):
                jabra.heard = self.sound
                jabra.done.set()

        return Stream()


def player_on(speaker, tmp_path, monkeypatch):
    """The chime player just as the listener makes it, with the stand-in voice's clips."""
    make_replies(ModelPaths(str(tmp_path)), stand_in, report=None)
    monkeypatch.setitem(sys.modules, "sounddevice", speaker)
    return lmain.make_chimes(ListenerConfig(mic_device="Jabra", models_dir=str(tmp_path)))


def test_the_voice_plays_at_its_own_pace_on_a_jabra(tmp_path, monkeypatch, caplog):
    """It played three times too fast, and as much too high, until December 2026: at the Jabra's default rate."""
    jabra = JabraOnAPi()
    with caplog.at_level(logging.INFO, logger="x100.listener"):
        player = player_on(jabra, tmp_path, monkeypatch)
        player.play("refused")
        assert jabra.done.wait(5)
    rate, made = gruffen(stand_in, LINES["refused"])
    voiced = jabra.heard[:np.flatnonzero(np.abs(jabra.heard) > 1e-3)[-1] + 1]
    assert len(voiced) / jabra.SENT == pytest.approx(len(made) / rate, abs=0.01)
    assert main_pitch(jabra.heard, jabra.SENT) == pytest.approx(main_pitch(made, rate), rel=0.03)
    assert "at 48000 Hz" in caplog.text and "too fast" not in caplog.text


def test_the_end_of_a_sound_isnt_cut_off(tmp_path, monkeypatch):
    jabra = JabraOnAPi()
    player = player_on(jabra, tmp_path, monkeypatch)
    player.play("ok")
    assert jabra.done.wait(5)
    chime = tone("ok", jabra.SENT)
    assert len(jabra.heard) >= len(chime) and np.allclose(jabra.heard[:len(chime)], chime, atol=1e-6)
    assert not np.any(jabra.heard[len(chime):])


def test_a_speaker_without_48_khz_plays_at_its_default_rate(tmp_path, monkeypatch):
    player = player_on(JabraOnAPi(rates=(44100,), default=44100), tmp_path, monkeypatch)
    assert player.rate == 44100
    assert len(player._clips["refused"]) == pytest.approx(
        len(gruffen(stand_in, LINES["refused"])[1]) * 44100 / RATE, abs=2)


def test_the_log_says_when_the_voice_plays_too_fast(tmp_path, monkeypatch, caplog):
    jabra = JabraOnAPi(rates=(16000,))  # nothing better to play it at
    player = player_on(jabra, tmp_path, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="x100.listener"):
        for _ in range(2):
            jabra.done.clear()
            player.play("refused")
            assert jabra.done.wait(5)
            assert wait_for(lambda: "too fast" in caplog.text)
        time.sleep(0.1)  # for a second warning, if there were one
    assert caplog.text.count("too fast") == 1 and "at 16000 Hz" in caplog.text  # once is enough


# ---------------------------------------------------------------------------- fetching the voice


def voice_archive(*entries):
    """A tar.bz2 like the voice's. Each entry: (name, bytes) for a file, (name, None) for a folder, or a
    TarInfo of some other type."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tar:
        for entry in entries:
            if isinstance(entry, tarfile.TarInfo):
                tar.addfile(entry)
                continue
            name, data = entry
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


GOOD = [(VOICE_NAME, None), (f"{VOICE_NAME}/{VOICE_MODEL}", b"model"), (f"{VOICE_NAME}/tokens.txt", b"tokens"),
        (f"{VOICE_NAME}/espeak-ng-data", None), (f"{VOICE_NAME}/espeak-ng-data/en_dict", b"dict")]


@pytest.fixture
def fake_voice(monkeypatch):
    monkeypatch.setattr(models, "VOICE_FILES", {VOICE_MODEL: hashlib.sha256(b"model").hexdigest(),
                                                "tokens.txt": hashlib.sha256(b"tokens").hexdigest()})

    def serve(data):
        monkeypatch.setattr(models, "VOICE_SHA256", hashlib.sha256(data).hexdigest())
        return lambda url, out: out.write(data)

    return serve


def test_the_voice_is_checked_and_unpacked_once(tmp_path, fake_voice):
    paths = ModelPaths(str(tmp_path))
    download_voice(paths, fake_voice(voice_archive(*GOOD)), report=None)
    with open(paths.voice("espeak-ng-data/en_dict"), "rb") as fh:
        assert fh.read() == b"dict"
    assert models.have_voice(paths) and os.listdir(tmp_path) == ["voice"]  # nothing left lying about

    def no_fetching(url, out):
        raise AssertionError("it had the voice already")

    download_voice(paths, no_fetching, report=None)


def test_a_voice_that_doesnt_match_its_checksum_is_refused(tmp_path, fake_voice):
    paths = ModelPaths(str(tmp_path))
    fetch = fake_voice(voice_archive(*GOOD))
    models.VOICE_SHA256 = "0" * 64  # monkeypatched by fake_voice, so put back afterwards
    with pytest.raises(ModelError, match="checksum"):
        download_voice(paths, fetch, report=None)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("bad", [
    (f"{VOICE_NAME}/../escaped", b"x"),
    ("elsewhere/file", b"x"),
    "link",
])
def test_an_archive_that_reaches_outside_its_folder_is_refused(tmp_path, fake_voice, bad):
    if bad == "link":
        bad = tarfile.TarInfo(f"{VOICE_NAME}/espeak-ng-data/link")
        bad.type, bad.linkname = tarfile.SYMTYPE, "/etc/passwd"
    paths = ModelPaths(str(tmp_path / "models"))
    with pytest.raises(ModelError, match="unexpected entry"):
        download_voice(paths, fake_voice(voice_archive(*GOOD, bad)), report=None)
    assert os.listdir(tmp_path) == ["models"] and os.listdir(tmp_path / "models") == []
