"""The X100-4K's power query says "on" in standby too. These tests run against the simulator in its
quirks mode, which does what the real projector did in traces over RS-232:

* standby: the power query says ON; volume and mute answer; input and "off" get no answer at all;
* starting up (about a minute on the real one): only the power query answers at first, then volume,
  then everything, with a moment that looks like standby again before it settles;
* "off" takes effect at once: it looks like standby straight away. An "on" 5 s later worked;
* but an "off" 66 s after "on", just after its picture appeared, hung it: from then on it
  acknowledged "on" without starting, even from its remote, until it was unplugged
  (MockState.hang_if_off_within);
* and it hung the same way every time it was asked things while booting after a power cut (the
  bridge polling it, or x100ctl trace asking once a second), whether it had been on or in standby;
  left alone, it started fine. It answers the power query throughout (MockState.boot_seconds,
  hang_if_asked_while_booting).
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from x100 import protocol as p
from x100.mock import MockServer
from x100.projector import Projector, Unreachable
from x100.protocol import PowerState
from x100.transport import TcpTransport
from x100_bridge.core import BridgeCore, Config

from .test_bridge import make_inputs

ROOT = Path(__file__).resolve().parents[1]


def wait_for(predicate, limit=5.0):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def x100():
    with MockServer(warmup=1.2, cooldown=0.4, quirks=True) as srv:
        yield srv


def driver(srv):
    return Projector(TcpTransport("127.0.0.1", srv.port, timeout=0.5, min_gap=0), probe_timeout=0.15)


SCALED = dict(poll_interval=30, fast_poll_interval=0.1, heartbeat_interval=600, defer_timeout=10,
              warmup_seconds=5, cooldown_seconds=0.6, settle_seconds=0.5, start_check_seconds=0.3,
              volume_step_delay=0, pending_check_interval=0.05, power_check_wait=0.15,
              standby_confirm_seconds=0.3, confirm_input_wait=0.3, start_answers_seconds=1)


def bridge(srv, expect=PowerState.OFF, plug_switch=None, **overrides):
    core = BridgeCore(Config(**dict(SCALED, **overrides)), driver(srv), make_inputs(), publish=lambda doc: None,
                      plug_switch=plug_switch)
    core.start()
    assert wait_for(lambda: core.state.connected and core.state.power == expect)
    return core


POWER_CUT = dict(outage_probe_seconds=0.3, power_up_quiet_seconds=1.5, poll_interval=0.2,  # scaled down
                 power_check_seconds=0.2, power_check_wait=0.15)
ON = [{"op": "power", "value": "ON"}]


def switch_off_at_the_wall(srv, core, off_for=0.8, then_quiet=True):
    """Power cut and back, as the bridge sees it: no answers at all, then the power query answers."""
    with srv.state.lock:
        srv.state.power_cut()
    assert wait_for(lambda: core._lost_since is not None, limit=5)
    time.sleep(off_for)
    with srv.state.lock:
        srv.state.power_restored()
    if then_quiet:
        assert wait_for(core._quiet, limit=3)


def mock_power(srv):
    with srv.state.lock:
        srv.state.tick()  # the simulator moves on as it's asked things; nothing else is asking here
        return srv.state.power


def writes(srv, prefix):
    return [entry for entry in srv.state.log if entry.startswith(prefix)]


# ---------------------------------------------------------------------------- the driver


def test_the_reading_tells_standby_start_up_and_on_apart(x100):
    proj = driver(x100)
    standby = proj.power_reading()
    assert (standby.state, standby.reported, standby.quirky) == (PowerState.OFF, PowerState.ON, True)
    assert (standby.volume, standby.muted) == (20, False) and "standby" in standby.describe()
    proj.power_on()
    starting = proj.power_reading()
    assert (starting.state, starting.quirky) == (PowerState.WARMING, True)
    assert wait_for(lambda: proj.power_state() == PowerState.ON)
    assert wait_for(lambda: mock_power(x100) == PowerState.ON)  # past the last start-up hiccup
    on = proj.power_reading()
    assert (on.state, on.quirky) == (PowerState.ON, False) and on.source is not None
    proj.power_off()
    assert proj.power_state() == PowerState.OFF  # standby at once, as the real one does


def test_a_by_the_book_projector_costs_one_query():
    with MockServer(warmup=0.3, cooldown=0.2) as srv:
        proj = driver(srv)
        assert proj.power_reading().state == PowerState.OFF
        assert srv.state.log == ["R 11 00"]


# ---------------------------------------------------------------------------- the bridge's rules


class FakeProjector:
    """For the rules alone: it must never be asked anything except to switch on."""

    def __init__(self):
        self.ons = 0
        self.sent_at = 0.0
        self.transport = self

    def describe(self):
        return "fake"

    def power_on(self):
        self.ons += 1
        self.sent_at = time.monotonic()

    def power_reading(self):
        raise AssertionError("not expected to read the projector here")


def rules(**overrides):
    settings = dict(warmup_seconds=60, cooldown_seconds=5, start_check_seconds=2)
    settings.update(overrides)
    fake = FakeProjector()
    core = BridgeCore(Config(**settings), fake, make_inputs(), publish=lambda doc: None)
    core._power_query_lies = True
    return core, fake


def test_start_up_hiccups_dont_count_as_standby():
    core, fake = rules()
    core._sent_on = time.monotonic() - 30
    core.state.set_power(PowerState.WARMING)
    assert core._settle_power(PowerState.WARMING) == PowerState.WARMING
    assert core._settle_power(PowerState.OFF) == PowerState.WARMING  # looks like standby mid start-up
    assert core._settle_power(PowerState.ON) == PowerState.ON
    assert core._settle_power(PowerState.OFF) == PowerState.ON  # a gap after it first answered
    core._sent_on = time.monotonic() - 61  # past the start-up window: believe it again...
    assert core._settle_power(PowerState.ON) == PowerState.ON
    assert core._settle_power(PowerState.OFF) == PowerState.ON  # ...once a second reading agrees
    assert core._settle_power(PowerState.OFF) == PowerState.OFF
    assert fake.ons == 0


def test_after_our_off_it_counts_as_cooling_without_asking():
    core, _ = rules()
    core._sent_off = time.monotonic()
    core.state.set_power(PowerState.COOLING)
    assert core._current_power() == PowerState.COOLING  # FakeProjector would fail if read
    assert core._settle_power(PowerState.OFF) == PowerState.COOLING
    assert core._settle_power(PowerState.ON) == PowerState.ON  # the off didn't take after all
    core._sent_off = time.monotonic() - 6
    assert core._settle_power(PowerState.OFF) == PowerState.OFF


def test_the_bridge_never_sends_an_on_by_itself():
    """It used to send a second "on" if the projector still looked like standby 2 s after the first.
    After a wall power-cycle that second "on" may be what hung the real one, so it no longer does."""
    core, fake = rules()
    for age in (1, 3, 10, 30):
        core._sent_on = time.monotonic() - age
        assert core._settle_power(PowerState.OFF) == PowerState.WARMING
    assert fake.ons == 0


def test_an_off_just_after_start_up_waits_for_it_to_settle():
    core, _ = rules(settle_seconds=15)
    core.state.set_power(PowerState.ON)  # it has only just started answering
    assert core._settling()
    core.state.power_since -= 16
    assert not core._settling()
    core._power_query_lies = False
    core.state.power_since += 16
    assert not core._settling()  # by-the-book projectors needn't wait


def test_power_commands_are_held_for_a_while_after_any_start():
    core, _ = rules(start_hold_seconds=120)
    assert not core._start_held()
    core.state.set_power(PowerState.OFF)
    core._settle_power(PowerState.WARMING)  # out of standby without us: the remote, say
    assert core._start_held()
    core._settle_power(PowerState.OFF)  # looks like standby again within the hold: keep holding
    assert core._start_held()
    core._started_at -= 121
    assert not core._start_held()
    core._settle_power(PowerState.OFF)
    assert core._started_at is None
    # A bridge that starts while the projector is already on can't know when it started: no hold.
    fresh, _ = rules(start_hold_seconds=120)
    fresh._settle_power(PowerState.ON)
    assert not fresh._start_held()
    # ...but one that finds it starting up holds from then.
    starting, _ = rules(start_hold_seconds=120)
    starting._settle_power(PowerState.WARMING)
    assert starting._start_held()
    starting._power_query_lies = False
    assert not starting._start_held()  # by-the-book projectors needn't wait
    # ...and so does one found starting when it had looked on: its standby after a power cut can look like that.
    cold, _ = rules(start_hold_seconds=120)
    cold.state.set_power(PowerState.ON)
    cold._settle_power(PowerState.WARMING)
    assert cold._start_held()


def test_a_start_the_bridge_didnt_ask_for_is_logged(caplog):
    """Only the power query answering looks the same whether its remote started it or it's booting after
    a power blip. Saying so in the log shows afterwards what the projector looked like before a hang."""
    with caplog.at_level(logging.INFO, logger="x100.bridge"):
        core, _ = rules()
        core.state.set_power(PowerState.OFF)
        for seen in (PowerState.WARMING, PowerState.WARMING, PowerState.ON):
            core._settle_power(seen)
        on, _ = rules()
        on.state.set_power(PowerState.OFF)
        on._settle_power(PowerState.ON)  # it was already showing a picture by the time the bridge asked
        ours, _ = rules()
        ours.state.set_power(PowerState.WARMING)
        ours._sent_on = ours._started_at = time.monotonic()  # as after the bridge's own "on"
        ours._settle_power(PowerState.WARMING)
    said = [r.getMessage() for r in caplog.records if not r.getMessage().startswith("projector: ")]
    assert len(said) == 2  # once per start, and not for its own
    assert "only the projector's power query answers" in said[0] and "booting after a power blip" in said[0]
    assert said[1].startswith("the projector is on, and the bridge didn't start it")


def test_by_the_book_projectors_are_taken_at_their_word():
    core, _ = rules()
    core._power_query_lies = False
    core._sent_off = time.monotonic()
    assert core._settle_power(PowerState.OFF) == PowerState.OFF


# ---------------------------------------------------------------------------- the bridge, end to end


def power_changes(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("projector: ")]


def test_each_change_in_power_is_logged_with_what_it_answered(x100, caplog):
    """So that after an incident the log shows what the projector looked like, and when."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, start_hold_seconds=0)  # the simulator doesn't mind an early "off" here
    try:
        assert power_changes(caplog) == []  # the first reading has its own line ("projector reachable")
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON)
        assert wait_for(lambda: not core._settling())
        assert core.submit_and_wait([{"op": "power", "value": "OFF"}])["ok"]
        assert wait_for(lambda: core.state.power == PowerState.OFF)
        said = power_changes(caplog)
        assert said[0] == "projector: OFF -> WARMING (the bridge sent 'on')"
        assert "projector: WARMING -> ON (reading ON)" in said
        assert "projector: ON -> COOLING (the bridge sent 'off')" in said
        assert said[-1] == ("projector: COOLING -> OFF (reading OFF (standby: its power query says ON, but it "
                            "doesn't answer about its input))")
    finally:
        core.stop()


def test_a_reading_the_bridge_takes_as_something_else_says_why(caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, _ = rules()
    core.state.set_power(PowerState.OFF)
    core._sent_on = time.monotonic() - 10
    core._settle_power(PowerState.OFF)  # it looks like standby, but it was only switched on 10 s ago
    assert power_changes(caplog) == [
        "projector: OFF -> WARMING (reading OFF, taken as WARMING: the bridge sent 'on' 10 s ago)"]


def test_on_from_standby_goes_straight_out_and_is_ok_once_it_has_started(x100):
    core = bridge(x100)
    try:
        before = len(x100.state.log)
        started = time.monotonic()
        result = core.submit_and_wait([{"op": "power", "value": "ON"}])
        took = time.monotonic() - started
        assert result["ok"] and result["state"]["power"] == "WARMING"
        assert x100.state.log[before] == "W 11 00 00"  # no questions first
        # Then the "ok" waits until it has stopped answering about its volume: it really started.
        assert x100.state.log[before + 1] == "R 14 03 (silent)"
        assert 0.3 <= took < 1.0
        assert wait_for(lambda: core.state.power == PowerState.ON)
        assert x100.state.power in (PowerState.WARMING, PowerState.ON)
    finally:
        core.stop()


def test_an_off_soon_after_start_up_used_to_hang_the_projector(x100):
    """What happened to the real one, in the simulator: with the old 'settled' rule alone, an "off"
    shortly after start-up went out, and from then on it acknowledged "on" without starting."""
    x100.state.hang_if_off_within = 2.5
    core = bridge(x100, start_hold_seconds=0, **POWER_CUT)
    try:
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON and not core._settling())
        assert core.submit_and_wait([{"op": "power", "value": "OFF"}])["ok"]
        assert x100.state.hung
        time.sleep(0.7)  # past the cool-down
        stuck = core.submit_and_wait([{"op": "power", "value": "ON"}])
        assert not stuck["ok"] and "hasn't started" in stuck["message"]  # said so, rather than chiming "ok"
        switch_off_at_the_wall(x100, core)
        assert wait_for(lambda: not core._quiet(), limit=3)  # it was left alone while it booted
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_an_off_soon_after_start_up_is_held_until_its_safe(x100):
    x100.state.hang_if_off_within = 2.5
    core = bridge(x100, start_hold_seconds=3.0)
    try:
        on = core.submit_and_wait([{"op": "power", "value": "ON"}])
        sent_on = core._sent_on  # when "on" went out: its ack comes later, once it's seen to have started
        assert on["ok"] and wait_for(lambda: core.state.power == PowerState.ON)
        off = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        assert off["ok"] and off["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=6)
        assert time.monotonic() - sent_on >= 3.0  # not before the hold
        assert not x100.state.hung
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(0.7)  # past the cool-down
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["ok"]  # and it starts again
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_an_off_is_held_after_the_remote_starts_it_too(x100):
    """In standby the bridge asks only about power, so it first sees the remote's start when a command
    comes. It holds an "off" from then, not knowing how long ago it started."""
    x100.state.hang_if_off_within = 2.5
    core = bridge(x100, start_hold_seconds=3.0, poll_interval=0.2, power_check_seconds=0.2)
    try:
        with x100.state.lock:
            x100.state.turn_on()  # the remote's power button
        started = time.monotonic()
        assert wait_for(lambda: mock_power(x100) == PowerState.ON)
        asked = time.monotonic()
        assert core.submit_and_wait([{"op": "power", "value": "OFF"}])["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=6)
        assert time.monotonic() - asked >= 3.0 - 0.05 and not x100.state.hung
        assert time.monotonic() - started >= 3.0 + 1.2  # later than it need have been: the price of not asking
    finally:
        core.stop()


def press_remote(srv):
    """The remote's power button: the other way from whatever it's doing."""
    with srv.state.lock:
        srv.state.tick()
        if srv.state.power == PowerState.ON:
            srv.state.turn_off()
        else:
            srv.state.turn_on()


def test_an_off_still_waiting_is_dropped_once_it_has_gone_off(x100, caplog):
    """17 December 2026: an "off" waited out the hold after a start, and meanwhile the projector went off and, a
    minute later, on again, neither by the bridge. The "off" was still waiting, and its hold still ran from the
    first start: it could have gone out just after the second, which can hang it (MockState.hang_if_off_within).
    It had what it asked for when the projector went off."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, start_hold_seconds=3.0, poll_interval=0.2, power_check_seconds=0.2)
    try:
        press_remote(x100)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON)
        assert core.submit_and_wait(OFF)["deferred"]
        press_remote(x100)
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=2)
        time.sleep(1.0)  # well past a start's dips (standby_confirm_seconds), and a check or two: it really is off
        x100.state.hang_if_off_within = 2.9
        press_remote(x100)
        time.sleep(4.0)  # past the first start's hold, and the second's
        assert not writes(x100, "W 11 01") and not x100.state.hung
        assert mock_power(x100) == PowerState.ON and not core.pending
        assert any(m.startswith("dropping the waiting 'off'") for m in said(caplog))
    finally:
        core.stop()


def test_off_and_on_again_too_quickly_to_be_sure_the_hold_starts_again(x100):
    """The same, but off for so short a time that the bridge can't tell it from a start's dips: the "off" still
    goes, as it was asked for, but only once the hold has passed since the second start."""
    core = bridge(x100, start_hold_seconds=3.0, poll_interval=0.2, power_check_seconds=0.2,
                  standby_confirm_seconds=1.5)
    try:
        press_remote(x100)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON)
        assert core.submit_and_wait(OFF)["deferred"]
        time.sleep(0.3)
        press_remote(x100)
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF)
        x100.state.hang_if_off_within = 2.9
        press_remote(x100)
        started = time.monotonic()
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=8)
        assert time.monotonic() - started >= 2.9 and not x100.state.hung
    finally:
        core.stop()


def test_a_restart_between_two_polls_is_held_too():
    """On for hours, then off and on again with its remote between two polls: all the bridge sees is on, then
    only the power query answering. That's a start, so an "off" is held from then."""
    core, _ = rules(start_hold_seconds=120)
    core.state.set_power(PowerState.ON)
    core._started_at = time.monotonic() - 7200  # its last start
    assert not core._start_held()
    core._settle_power(PowerState.WARMING)
    assert core._start_held()


def test_an_on_straight_after_an_off_waits_until_the_projector_can_take_it(x100):
    x100.state.power = PowerState.ON
    core = bridge(x100, expect=PowerState.ON, poll_interval=0.2)
    try:
        off = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        sent_off = time.monotonic()
        on = core.submit_and_wait([{"op": "power", "value": "ON"}])
        assert off["ok"] and off["state"]["power"] == "COOLING"
        assert on["ok"] and on["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 00"), limit=3)
        waited = time.monotonic() - sent_off
        assert waited >= 0.6, f"sent 'on' only {waited:.2f}s after 'off'"
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
        assert wait_for(lambda: core.state.power == PowerState.ON)
    finally:
        core.stop()


def test_off_in_standby_does_nothing_and_says_so_quickly(x100):
    core = bridge(x100)
    try:
        started = time.monotonic()
        result = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        assert result["ok"] and not result["deferred"] and result["state"]["power"] == "OFF"
        assert time.monotonic() - started < 1.0
        assert not writes(x100, "W 11 01")  # it wouldn't have answered
    finally:
        core.stop()


def test_an_on_the_projector_ignores_is_reported_and_not_repeated(x100):
    """What the hung X100-4K did: it acknowledged "on" and stayed in standby. The success chime used to
    say otherwise; and a second "on" (the bridge's, or a repeat) is held back, as it can hang it."""
    x100.state.drop_power_on = 1
    core = bridge(x100, start_hold_seconds=1.5, warmup_seconds=1.5)
    try:
        result = core.submit_and_wait([{"op": "power", "value": "ON"}])
        assert not result["ok"] and result["code"] == "NOT_IN_OPERATION"
        assert "hasn't started" in result["message"] and "switch it off at the wall" in result["message"]
        repeat = core.submit_and_wait([{"op": "power", "value": "ON"}])
        assert not repeat["ok"] and "another 'on' this soon can hang it" in repeat["message"]
        assert len(writes(x100, "W 11 00")) == 1  # one "on", nothing more
        time.sleep(1.5)  # past the hold
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["ok"]  # the projector takes this one
        assert len(writes(x100, "W 11 00")) == 2
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_an_input_waits_for_start_up_and_a_moment_more(x100):
    core = bridge(x100)
    try:
        result = core.submit_and_wait([{"op": "power", "value": "ON"}, {"op": "input", "value": "HDMI 2"}])
        assert result["ok"] and result["deferred"]
        assert wait_for(lambda: x100.state.source == 0x07, limit=5)
        assert not [e for e in x100.state.log if e.startswith("W 13 01") and "silent" in e]  # never too early
    finally:
        core.stop()


def test_in_standby_the_remote_is_noticed_at_the_next_command(x100):
    """The price of asking only about power in standby: a start by its remote goes unseen until a command
    comes. Once it's on, the usual polls notice the remote switching it off."""
    core = bridge(x100, poll_interval=0.2, power_check_seconds=0.2)
    try:
        with x100.state.lock:
            x100.state.turn_on()  # the remote's power button
        assert wait_for(lambda: mock_power(x100) == PowerState.ON)
        assert core.state.power == PowerState.OFF  # unseen
        assert core.submit_and_wait([{"op": "volume", "value": 12}])["ok"]
        assert core.state.power == PowerState.ON and x100.state.volume == 12
        with x100.state.lock:
            x100.state.turn_off()
        assert wait_for(lambda: core.state.power == PowerState.OFF)
        assert not writes(x100, "W 11")  # and the bridge sent no power command of its own
    finally:
        core.stop()


def test_the_remote_is_noticed_on_and_off_when_standby_polls_ask_everything(x100):
    core = bridge(x100, poll_interval=0.2, power_check_seconds=0)
    try:
        seen = []

        def record():
            while not done.is_set():
                if not seen or seen[-1] != core.state.power:
                    seen.append(core.state.power)
                time.sleep(0.01)

        done = threading.Event()
        recorder = threading.Thread(target=record, daemon=True)
        recorder.start()
        with x100.state.lock:
            x100.state.turn_on()  # the remote's power button
        assert wait_for(lambda: core.state.power == PowerState.ON and x100.state.power == PowerState.ON)
        with x100.state.lock:
            x100.state.turn_off()
        assert wait_for(lambda: core.state.power == PowerState.OFF)
        done.set()
        recorder.join()
        assert PowerState.WARMING in seen and PowerState.ON in seen
    finally:
        core.stop()


# ---------------------------------------------------------------------------- x100ctl


def run_x100ctl(*args, module="x100", stdin=subprocess.DEVNULL, **settings):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("X100_", "AWS_IOT", "LOCAL_API"))}
    return subprocess.run([sys.executable, "-m", module, *args], cwd=ROOT, stdin=stdin, capture_output=True, text=True,
                          timeout=60, env=dict(env, **settings))


def test_x100ctl_status_and_trace_on_an_x100():
    pytest.importorskip("serial")
    if not hasattr(os, "openpty"):
        pytest.skip("needs pseudo-terminals")
    from x100.mock import MockSerial

    with MockSerial(warmup=3.0, cooldown=0.3, quirks=True) as m:
        status = run_x100ctl("--serial", m.path, "--timeout", "0.5", "--yes", "status")
        assert status.returncode == 0, status.stdout + status.stderr
        assert "power:   OFF (standby: its power query says ON" in status.stdout
        assert "light source hours: only while it's on" in status.stdout
        on = run_x100ctl("--serial", m.path, "--timeout", "0.5", "--yes", "trace", "on", "--interval", "0.2",
                         "--settle", "1")
        assert on.returncode == 0, on.stdout + on.stderr
        assert on.stdout.splitlines()[0].startswith("before    standby   power ON")
        assert "  looks like:    starting t+" in on.stdout and "settled" in on.stdout
        off = run_x100ctl("--serial", m.path, "--timeout", "0.5", "--yes", "trace", "off", "--interval", "0.2",
                          "--settle", "1")
        assert off.returncode == 0, off.stdout + off.stderr
        assert "  looks like:    standby t+" in off.stdout and "settled" in off.stdout
        assert "  power query:   ON t+" in off.stdout


def test_x100ctl_listen_sends_nothing_and_trace_can_ask_only_about_power():
    """The two safe ways to watch it power up: listen says nothing at all; trace --power-only asks only
    the question it answers while booting."""
    pytest.importorskip("serial")
    if not hasattr(os, "openpty"):
        pytest.skip("needs pseudo-terminals")
    from x100.mock import MockSerial

    with MockSerial(warmup=3.0, cooldown=0.3, quirks=True) as m:
        listen = run_x100ctl("--serial", m.path, "--timeout", "0.5", "listen", "--seconds", "1")
        assert listen.returncode == 0, listen.stdout + listen.stderr
        assert "Nothing is sent to the projector" in listen.stdout
        assert "0 bytes received: nothing at all" in listen.stdout and m.state.log == []
        trace = run_x100ctl("--serial", m.path, "--timeout", "0.5", "trace", "--power-only", "--seconds", "1.5",
                            "--interval", "0.5")
        assert trace.returncode == 0, trace.stdout + trace.stderr
        assert "answers   power ON        input not asked" in trace.stdout
        assert set(m.state.log) == {"R 11 00"}


@pytest.fixture
def booting():
    """An X100-4K on RS-232 whose mains power has just come back: anything but the power query hangs it."""
    pytest.importorskip("serial")
    if not hasattr(os, "openpty"):
        pytest.skip("needs pseudo-terminals")
    from x100.mock import MockSerial

    with MockSerial(warmup=1.2, cooldown=0.4, quirks=True) as m:
        m.state.hang_if_asked_while_booting, m.state.boot_seconds = True, 60
        m.state.unplug()
        yield m


def test_x100ctl_status_while_it_boots_hangs_it(booting):
    """The hazard, for whoever says that it has had power for 5 minutes when it hasn't. Up to December 2026 nothing asked
    them, and `probe` and `x100-bridge --check` did the same. install.sh suggested `probe` after every install."""
    status = run_x100ctl("--serial", booting.path, "--timeout", "0.5", "--yes", "status")
    assert status.returncode == 0 and booting.state.hung


def test_probe_and_the_bridges_check_are_safe_while_it_boots(booting):
    """What's run to see whether it answers at all asks only about its power."""
    probe = run_x100ctl("--serial", booting.path, "probe")
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "two-way OK -- power is ON, which an X100-4K says in standby too" in probe.stdout
    check = run_x100ctl("--check", module="x100_bridge", X100_SERIAL=booting.path, LOCAL_API_BIND="127.0.0.1:0")
    assert check.returncode == 0, check.stdout + check.stderr
    assert "reachable -- power ON (an X100-4K says so in standby too)" in check.stdout
    assert booting.state.log == ["R 11 00 (booting)"] * 2 and not booting.state.hung


@pytest.mark.parametrize("command", [
    "status", "watch", "trace", "trace on --power-only", "on", "off --wait", "input HDMI1", "volume +1", "mute on",
    "key 0x92", "learn-inputs", "raw 07140005003400001100", "probe --scan-baud"])
def test_x100ctl_sends_nothing_more_until_told_it_has_had_power_a_while(booting, command):
    out = run_x100ctl("--serial", booting.path, *command.split())
    assert out.returncode == 2 and out.stdout == "", out.stdout + out.stderr
    assert "Careful: this sends the projector more than its power query" in out.stderr
    assert f"before the command: x100ctl --yes {command.split()[0]}\n" in out.stderr
    assert booting.state.log == [] and not booting.state.hung


@pytest.mark.parametrize("typed, goes_ahead", [("y", True), ("Yes", True), ("n", False), ("", False)])
def test_x100ctl_asks_whoever_is_at_the_terminal(typed, goes_ahead):
    pytest.importorskip("serial")
    if not hasattr(os, "openpty"):
        pytest.skip("needs pseudo-terminals")
    from x100.mock import MockSerial

    keyboard, terminal = os.openpty()
    try:
        os.write(keyboard, typed.encode() + b"\n")
        with MockSerial(warmup=1.2, cooldown=0.4, quirks=True) as m:
            out = run_x100ctl("--serial", m.path, "--timeout", "0.5", "status", stdin=terminal)
            assert "Has it had mains power for 5 minutes or more? [y/N] " in out.stderr
            assert out.returncode == (0 if goes_ahead else 2) and bool(m.state.log) == goes_ahead
            assert ("power:   OFF (standby" in out.stdout) == goes_ahead
            assert ("Nothing sent. Meanwhile `x100ctl listen`" in out.stderr) != goes_ahead
    finally:
        os.close(keyboard)
        os.close(terminal)


# ---------------------------------------------------------------------------- changes of mind


def test_the_latest_power_command_wins(x100):
    """Off while it's still settling after start-up is queued; an on after it must cancel it."""
    core = bridge(x100, settle_seconds=1.5)
    try:
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON)
        off = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        assert off["ok"] and off["deferred"]  # it has only just come on
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["ok"]
        time.sleep(2.0)  # past the settle time: a queued off would have run by now
        assert not writes(x100, "W 11 01") and core.state.power == PowerState.ON
    finally:
        core.stop()


def test_off_cancels_an_on_still_waiting_for_the_last_off(x100):
    x100.state.power = PowerState.ON
    core = bridge(x100, expect=PowerState.ON)
    try:
        assert core.submit_and_wait([{"op": "power", "value": "OFF"}])["ok"]
        assert core.submit_and_wait([{"op": "power", "value": "ON"}])["deferred"]
        assert core.submit_and_wait([{"op": "power", "value": "OFF"}])["ok"]
        time.sleep(1.0)  # past the cool-down: a queued on would have gone out
        assert not writes(x100, "W 11 00") and core.state.power in (PowerState.COOLING, PowerState.OFF)
    finally:
        core.stop()


# ---------------------------------------------------------------------------- after a power cut


def booting_x100(srv):
    """As the real one does after a power cut: only the power query answers while it boots, and any
    other question then hangs it (twice traced, with x100ctl asking once a second)."""
    srv.state.boot_seconds, srv.state.hang_if_asked_while_booting = 1.2, True


def test_after_a_power_cut_it_asks_only_about_power_then_leaves_it_alone(x100):
    booting_x100(x100)
    core = bridge(x100, **POWER_CUT)
    try:
        switch_off_at_the_wall(x100, core)
        heard = len(x100.state.log)
        time.sleep(1.2)  # well into the quiet period
        assert len(x100.state.log) == heard  # not a word
        assert wait_for(lambda: not core._quiet())
        assert [e for e in x100.state.log if "(booting)" in e] == ["R 11 00 (booting)"]  # the probe alone
        assert not x100.state.hung
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_without_the_quiet_the_questions_hang_it_as_they_did_the_real_one(x100):
    booting_x100(x100)
    core = bridge(x100, **dict(POWER_CUT, power_up_quiet_seconds=0, power_check_seconds=0))  # as it was
    try:
        switch_off_at_the_wall(x100, core, then_quiet=False)
        assert wait_for(lambda: x100.state.hung, limit=3)
        time.sleep(1.3)  # its boot is over: from standby, an "on" would normally start it
        result = core.submit_and_wait(ON)
        assert not result["ok"] and "hasn't started" in result["message"]
    finally:
        core.stop()


def test_a_blip_between_standby_polls_used_to_hang_it(x100, caplog):
    """Perhaps what hung the real one on 2026-10-14: the power went off and came back between two standby
    polls, so the bridge never heard silence. The next poll took the boot for a normal start-up, and its
    question about the input hung it. That was before standby polls asked only about power."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    x100.state.boot_seconds = 2.0  # the bridge loop can poll up to 0.25 s late: keep the poll inside the boot
    core = bridge(x100, poll_interval=2.0, fast_poll_window=0, power_check_seconds=0)
    try:
        with x100.state.lock:
            x100.state.power_cut()  # just after a standby poll
        time.sleep(1.0)
        with x100.state.lock:
            x100.state.power_restored()  # and back before the next one
        assert wait_for(lambda: "R 13 01 (booting)" in x100.state.log, limit=3)
        assert x100.state.hung and core._lost_since is None and not core._quiet()  # it never saw the cut
        assert wait_for(lambda: any("booting after a power blip" in r.getMessage() for r in caplog.records))
        assert wait_for(lambda: not x100.state.booting() and core.state.power == PowerState.OFF, limit=4)
        result = core.submit_and_wait(ON)
        assert not result["ok"] and "looks like it's in standby" in result["message"]
    finally:
        core.stop()


def test_in_standby_a_blip_too_short_to_see_does_no_harm(x100):
    """The same blip now: in standby the bridge asks only the power query, which it answers while it boots."""
    booting_x100(x100)
    x100.state.boot_seconds = 2.0
    core = bridge(x100, poll_interval=2.0, fast_poll_window=0, power_check_seconds=1.0)
    try:
        asked = len(x100.state.log)
        assert wait_for(lambda: len(x100.state.log) > asked, limit=2)  # a check: cut the power just after it
        with x100.state.lock:
            x100.state.power_cut()
        time.sleep(0.3)
        with x100.state.lock:
            x100.state.power_restored()  # back before the next check, so the bridge can't tell
        assert wait_for(lambda: "R 11 00 (booting)" in x100.state.log, limit=2)
        assert wait_for(lambda: not x100.state.booting(), limit=3)
        assert set(x100.state.log[asked:]) == {"R 11 00", "R 11 00 (booting)"}  # only ever the power query
        assert not x100.state.hung and core._lost_since is None and core.state.power == PowerState.OFF
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_in_standby_a_short_cut_is_seen_and_it_is_left_alone(x100):
    """Longer than the gap between checks, a cut is seen long before the next full poll would come."""
    booting_x100(x100)
    core = bridge(x100, **dict(POWER_CUT, poll_interval=30))
    try:
        switch_off_at_the_wall(x100, core, off_for=0.5)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert [e for e in x100.state.log if "(booting)" in e] == ["R 11 00 (booting)"]  # the probe alone
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_when_its_on_a_cut_between_polls_is_seen_too(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, fast_poll_window=0, **dict(POWER_CUT, poll_interval=30))  # it learns its ways in standby
    try:
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
        assert wait_for(lambda: core._next_full_poll - time.monotonic() > 20)  # the next full poll is a way off
        switch_off_at_the_wall(x100, core, off_for=0.5)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert [e for e in x100.state.log if "(booting)" in e] == ["R 11 00 (booting)"]
        assert not x100.state.hung and core.state.power == PowerState.OFF  # it comes back in standby
        assert "projector: ON -> OFF (answering again after a cut: it comes back in standby)" in power_changes(caplog)
    finally:
        core.stop()


def test_told_its_an_x100_the_bridge_needs_no_standby_to_learn_it(x100, monkeypatch):
    """A bridge that starts while the projector is on, or in the standby that looks on, can't tell what it is
    until it sees a standby or a start, and until then none of these rules apply. X100_QUIRKS says so."""
    x100.state.power = PowerState.ON
    booting_x100(x100)
    unsure = bridge(x100, expect=PowerState.ON, **dict(POWER_CUT, poll_interval=30))
    try:
        assert not unsure._power_query_lies and not unsure._checking_power()  # it would miss a cut
    finally:
        unsure.stop()
    monkeypatch.setenv("X100_QUIRKS", "true")
    assert Config.from_env().x100_quirks
    core = bridge(x100, expect=PowerState.ON, x100_quirks=True, fast_poll_window=0, **dict(POWER_CUT, poll_interval=30))
    try:
        assert core._checking_power()
        switch_off_at_the_wall(x100, core, off_for=0.5)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert [e for e in x100.state.log if "(booting)" in e] == ["R 11 00 (booting)"] and not x100.state.hung
    finally:
        core.stop()


def test_after_a_power_cut_a_standby_that_looks_on_gets_an_honest_answer(x100):
    """After one power-up of two on 15 October, its standby answered everything as if it were on, until it was
    started. A voice "on" then got "ok" and did nothing. Now the bridge says so, and sends nothing, until it
    has seen it in standby or starting. And a start by the remote from there is held like any other."""
    booting_x100(x100)
    x100.state.cold_standby_after_power_up = True
    x100.state.hang_if_off_within = 2.5
    core = bridge(x100, start_hold_seconds=3.0, **POWER_CUT)
    try:
        switch_off_at_the_wall(x100, core)
        assert wait_for(lambda: not core._quiet(), limit=3)
        looks = driver(x100).power_reading()
        assert looks.state == PowerState.ON and mock_power(x100) == PowerState.OFF  # it's in standby, honestly
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "after a power cut its standby can look just the same" in refused["message"]
        assert "its remote this once" in refused["message"]
        hdmi = core.submit_and_wait([{"op": "input", "value": "HDMI 2"}])
        assert not hdmi["ok"] and "after a power cut" in hdmi["message"]
        assert not writes(x100, "W 11 00") and not writes(x100, "W 13 01")  # nothing sent
        with x100.state.lock:
            x100.state.turn_on()  # its remote, this once
        assert wait_for(lambda: not core._doubt_on, limit=3)  # seen starting: it can tell again
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
        off = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        assert off["ok"] and off["deferred"]  # it has only just started
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=6) and not x100.state.hung
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(0.7)  # past the cool-down: a normal standby now
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_after_this_computer_starts_a_standby_that_looks_on_isnt_believed_either(x100):
    """A mains cut takes the Pi and the projector together, so the same goes once the Pi is back."""
    booting_x100(x100)
    x100.state.cold_standby_after_power_up = True
    with x100.state.lock:
        x100.state.power_restored()  # the mains has just come back
    core = BridgeCore(Config(poll_interval=0.2, fast_poll_interval=0.1, heartbeat_interval=600, defer_timeout=10,
                             warmup_seconds=5, cooldown_seconds=0.6, settle_seconds=0.5, start_check_seconds=0.3,
                             pending_check_interval=0.05, power_up_quiet_seconds=1.5, x100_quirks=True),
                      driver(x100), make_inputs(), publish=lambda doc: None, uptime=lambda: 0.2)
    core.start()
    try:
        assert wait_for(lambda: core.state.connected and core.state.power == PowerState.ON, limit=4)
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "after a power cut" in refused["message"]
        assert not writes(x100, "W 11 00") and not x100.state.hung
    finally:
        core.stop()


def test_a_restarted_bridge_doesnt_believe_a_standby_that_looks_on(x100):
    """On 18 October the bridge was restarted (a new build) while the projector sat in the standby that looks
    on, hours after a wall power-cycle. It took that for on, so a voice "on" would have got "ok" and sent
    nothing. Now any start of the bridge counts like a power cut, until it sees a standby or a start."""
    with x100.state.lock:
        x100.state.cold = True  # that standby, from a power-up long before the bridge started
    fooled = bridge(x100, expect=PowerState.ON, x100_quirks=True)
    try:
        fooled._doubt_on = ""  # as it was: only a power cut, or this computer starting, made it doubt "on"
        result = fooled.submit_and_wait(ON)
        assert result["ok"] and not writes(x100, "W 11 00") and mock_power(x100) == PowerState.OFF  # nothing
    finally:
        fooled.stop()
    core = bridge(x100, expect=PowerState.ON, x100_quirks=True)
    try:
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "since the bridge started" in refused["message"]
        assert "its remote this once" in refused["message"] and not writes(x100, "W 11 00")
        with x100.state.lock:
            x100.state.turn_on()  # its remote, this once
        assert wait_for(lambda: not core._doubt_on, limit=3)  # seen starting: it can tell again
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
        assert core.submit_and_wait(ON)["ok"]  # on, and believed now
    finally:
        core.stop()


def test_after_a_restart_on_is_doubted_even_when_it_is_on_but_off_still_works(x100):
    """The price: a bridge started while the projector really is on can't tell that from the standby that
    looks on, so "on" gets the honest answer instead of "ok". "Off" goes out as usual."""
    x100.state.power = PowerState.ON
    core = bridge(x100, expect=PowerState.ON, x100_quirks=True)
    try:
        assert not core.submit_and_wait(ON)["ok"] and not writes(x100, "W 11 00")
        time.sleep(0.6)  # past settle_seconds: an "off" isn't held for that
        off = core.submit_and_wait([{"op": "power", "value": "OFF"}])
        assert off["ok"] and not off["deferred"] and writes(x100, "W 11 01")
        assert wait_for(lambda: core.state.power == PowerState.OFF and not core._doubt_on, limit=3)
    finally:
        core.stop()


def on_and_settled(core, x100):
    """Switch it on and wait until the bridge is only checking power between full polls a long way off."""
    assert core.submit_and_wait(ON)["ok"]
    assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
    assert wait_for(lambda: core._next_full_poll - time.monotonic() > 20)


def test_one_missed_reply_used_to_be_taken_for_a_power_cut(x100):
    """From 21 October the projector missed a reply to the 2 s power check about once a day. The bridge took
    each for a power cut: 5 minutes refusing commands, and three times, with it on, it then took it for
    standby until the next command."""
    core = bridge(x100, fast_poll_window=0, power_check_tries=1, **dict(POWER_CUT, poll_interval=30))
    try:
        on_and_settled(core, x100)
        with x100.state.lock:
            x100.state.drop_replies = 1
        assert wait_for(core._quiet, limit=3)  # one missed reply: a "cut"
        core._full_reading_due = False  # as it was: after the quiet, it went on believing standby
        assert wait_for(lambda: not core._quiet(), limit=3)
        time.sleep(0.5)
        assert core.state.power == PowerState.OFF and mock_power(x100) == PowerState.ON  # wrong
    finally:
        core.stop()


def test_one_missed_reply_is_not_a_power_cut(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, fast_poll_window=0, **dict(POWER_CUT, poll_interval=30))
    try:
        on_and_settled(core, x100)
        with x100.state.lock:
            x100.state.drop_replies = 1
        assert wait_for(lambda: any("missed 1 reply to the power check, then answered" in r.getMessage()
                                    for r in caplog.records), limit=3)
        assert not core._quiet() and core._lost_since is None and core.state.power == PowerState.ON
    finally:
        core.stop()


def test_after_the_quiet_it_finds_out_whether_it_really_went_to_standby(x100):
    """Several missed replies in a row still look like a cut. Once the quiet is over, one full reading now
    shows whether it really is in standby, rather than taking that for granted."""
    core = bridge(x100, fast_poll_window=0, **dict(POWER_CUT, poll_interval=30))
    try:
        on_and_settled(core, x100)
        with x100.state.lock:
            x100.state.drop_replies = 3  # both tries, then the first probe
        assert wait_for(core._quiet, limit=3)
        assert core.state.power == PowerState.OFF  # for now, as after a real cut
        assert wait_for(lambda: not core._quiet() and core.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_a_hang_says_how_long_it_was_in_standby_and_what_was_asked(x100, caplog):
    """So that the log of a hang shows what came before it: how and when it went to standby, and how much the
    bridge asked it meanwhile."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    x100.state.power = PowerState.ON
    core = bridge(x100, expect=PowerState.ON, x100_quirks=True, **POWER_CUT)
    try:
        with x100.state.lock:
            x100.state.turn_off()  # its remote
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(0.8)  # in standby: power checks only
        with x100.state.lock:
            x100.state.drop_power_on = 1  # it acknowledges "on" and stays in standby, as a hung one does
        assert not core.submit_and_wait(ON)["ok"]
        said = [r.getMessage() for r in caplog.records]
        hang = next(m for m in said if m.startswith("the projector acknowledged power on but hasn't started"))
        assert "It had been in standby for 0.0 h, since " in hang
        assert "(its remote, or the projector itself, switched it off)" in hang
        checks = re.search(r"made (\d+) power checks \(0 unanswered\), (\d+) full readings", hang)
        assert checks and int(checks.group(1)) >= 2
    finally:
        core.stop()


def test_once_a_day_it_says_what_it_asked(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, summary_seconds=0.6, **POWER_CUT)
    try:
        assert wait_for(lambda: any(r.getMessage().startswith("in the last ") for r in caplog.records), limit=3)
        line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("in the last "))
        assert re.search(r"\d+ power checks \(0 unanswered\), \d+ full readings, 0 commands, 0 outages", line)
    finally:
        core.stop()


def started_and_settled(core, x100):
    assert core.submit_and_wait(ON)["ok"]
    assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
    time.sleep(0.7)  # past settle_seconds and the start hold


def test_one_slow_answer_about_its_input_used_to_stick_as_standby(x100):
    """On 2 November, 31 s after its picture appeared, it didn't answer about its input in time (busy, perhaps
    with its menu open) and the bridge took it for standby. As standby means power checks only, that stuck."""
    core = bridge(x100, fast_poll_window=0, start_hold_seconds=0.5, poll_interval=0.3, power_check_seconds=30,
                  standby_confirm_seconds=0)  # as it was: believed at once
    try:
        started_and_settled(core, x100)
        with x100.state.lock:
            x100.state.drop_input_replies = 1
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(1.0)
        assert core.state.power == PowerState.OFF and mock_power(x100) == PowerState.ON  # wrong, and it stuck
    finally:
        core.stop()


def test_a_standby_reading_straight_after_on_is_checked_again(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, fast_poll_window=0, start_hold_seconds=0.5, poll_interval=0.3, power_check_seconds=30,
                  standby_confirm_seconds=0.6)
    try:
        started_and_settled(core, x100)
        with x100.state.lock:
            x100.state.drop_input_replies = 1
        said = lambda: [r.getMessage() for r in caplog.records]  # noqa: E731
        assert wait_for(lambda: any("looks like standby, but it was on" in m for m in said()), limit=3)
        assert wait_for(lambda: any("answered about its input this time" in m for m in said()), limit=3)
        assert core.state.power == PowerState.ON and not any("ON -> OFF" in m for m in power_changes(caplog))
        with x100.state.lock:
            x100.state.turn_off()  # its remote: a real standby is still believed, once a second reading agrees
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=4)
        assert "R 13 01 (busy)" in x100.state.log
    finally:
        core.stop()


def test_a_command_meanwhile_counts_as_the_second_reading(x100, caplog):
    """Switched off by its remote, then "on" by voice before the bridge has looked again: the command's own
    reading confirms the standby, and the "on" goes out."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, fast_poll_window=0, start_hold_seconds=0.5, poll_interval=0.3, power_check_seconds=30,
                  standby_confirm_seconds=10)
    try:
        started_and_settled(core, x100)
        with x100.state.lock:
            x100.state.turn_off()  # its remote
        assert wait_for(lambda: any("looks like standby, but it was on" in r.getMessage() for r in caplog.records),
                        limit=3)
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF, limit=2)  # past its cool-down
        assert core.state.power == PowerState.ON  # not believed yet
        before = len(writes(x100, "W 11 00"))
        assert core.submit_and_wait(ON)["ok"]
        assert len(writes(x100, "W 11 00")) == before + 1  # believed now, and sent
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_commands_get_an_answer_and_the_projector_hears_nothing(x100):
    core = bridge(x100, **dict(POWER_CUT, power_up_quiet_seconds=2.0))
    try:
        with x100.state.lock:
            x100.state.power_cut()
        assert wait_for(lambda: core._lost_since is not None, limit=5)
        off = core.submit_and_wait(ON)
        assert not off["ok"] and off["code"] == "ENDPOINT_UNREACHABLE"
        assert "switched off at the wall" in off["message"]
        with x100.state.lock:
            x100.state.power_restored()
        assert wait_for(core._quiet, limit=3)
        heard = len(x100.state.log)
        booting = core.submit_and_wait(ON)
        assert not booting["ok"] and booting["code"] == "NOT_IN_OPERATION"
        assert "may still be booting" in booting["message"] and "remote" in booting["message"]
        time.sleep(0.5)
        assert len(x100.state.log) == heard  # not even the "on"
    finally:
        core.stop()


def test_even_a_moments_silence_gets_it_left_alone(x100):
    """A missed reply looks the same as a power blip it's booting after, so it gets the same care."""
    booting_x100(x100)
    core = bridge(x100, **POWER_CUT)
    try:
        with x100.state.lock:
            x100.state.drop_replies = 2  # one reading goes unanswered (it's tried twice)
        assert wait_for(core._quiet, limit=4)
        assert [e for e in x100.state.log if "(booting)" in e] == []
        assert wait_for(lambda: not core._quiet() and core.state.connected, limit=4)
        assert core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


def test_a_bridge_started_while_the_projector_is_unplugged_waits_for_its_boot(x100):
    booting_x100(x100)
    with x100.state.lock:
        x100.state.power_cut()
    core = BridgeCore(Config(fast_poll_interval=0.1, heartbeat_interval=600, defer_timeout=10, warmup_seconds=5,
                             cooldown_seconds=0.6, settle_seconds=0.5, start_check_seconds=0.3,
                             pending_check_interval=0.05, **POWER_CUT),
                      driver(x100), make_inputs(), publish=lambda doc: None)
    core.start()
    try:
        assert wait_for(lambda: core._lost_since is not None, limit=5)
        with x100.state.lock:
            x100.state.power_restored()
        assert wait_for(core._quiet, limit=3)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


def test_a_bridge_starting_with_this_computer_leaves_the_projector_alone_at_first(x100):
    """A mains cut takes the Pi and the projector together: when the Pi is back, the projector may
    still be booting, so the bridge says nothing until the quiet time after the Pi started is up."""
    booting_x100(x100)
    with x100.state.lock:
        x100.state.power_restored()  # the mains has just come back
    core = BridgeCore(Config(poll_interval=0.2, fast_poll_interval=0.1, heartbeat_interval=600, defer_timeout=10,
                             warmup_seconds=5, cooldown_seconds=0.6, settle_seconds=0.5, start_check_seconds=0.3,
                             pending_check_interval=0.05, power_up_quiet_seconds=1.5),
                      driver(x100), make_inputs(), publish=lambda doc: None, uptime=lambda: 0.2)
    core.start()
    try:
        time.sleep(0.6)
        assert x100.state.log == []  # not a word while it boots
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "may still be booting" in refused["message"]
        assert wait_for(lambda: core.state.connected and core.state.power == PowerState.OFF, limit=4)
        assert not x100.state.hung
    finally:
        core.stop()


def test_a_bridge_on_a_computer_thats_been_up_a_while_starts_straight_away(x100):
    core = BridgeCore(Config(poll_interval=0.2, fast_poll_interval=0.1, heartbeat_interval=600,
                             power_up_quiet_seconds=1.5),
                      driver(x100), make_inputs(), publish=lambda doc: None, uptime=lambda: 4000.0)
    core.start()
    try:
        assert wait_for(lambda: core.state.connected, limit=2) and not core._quiet()
    finally:
        core.stop()


# ---------------------------------------------------------------------------- the projector's plug


HOURLY = dict(POWER_CUT, power_check_seconds=3600, plug_check_seconds=1.0)  # in standby, "power?" once an hour


def hourly_checks_under_way(core):
    """In standby, the bridge has settled into asking only "power?", and not again for an hour."""
    assert wait_for(lambda: core._next_poll - time.monotonic() > 60, limit=3)


def plug_cycle(srv, core=None, off_for=0.3):
    """The plug switched off and on again, too quickly for the bridge's own checks to see. With ``core``,
    the plug reports it, as it does over MQTT."""
    with srv.state.lock:
        srv.state.power_cut()
    if core is not None:
        core.plug_status(False, 0.0, "button")
    time.sleep(off_for)
    with srv.state.lock:
        srv.state.power_restored()
    if core is not None:
        core.plug_status(True, 12.0, "button")  # as it read a second after its power came back, 9 November


def test_a_plug_cycle_between_hourly_checks_used_to_hang_it(x100):
    """On 7 November 2026 the projector hung in standby, and was power-cycled with its plug's button. With
    checks once an hour, the bridge saw nothing, so an "on" while it booted went straight to it."""
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        plug_cycle(x100)
        assert core._quiet_until == 0.0 and core._lost_since is None  # it never knew
        core.submit_and_wait(ON)
        assert "W 11 00 (booting)" in x100.state.log and x100.state.hung
    finally:
        core.stop()


def test_a_plug_cycle_the_plug_reports_gets_it_left_alone(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        heard = len(x100.state.log)
        plug_cycle(x100, core)
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and refused["code"] == "NOT_IN_OPERATION"
        assert "may still be booting" in refused["message"]
        time.sleep(1.0)  # well into the quiet
        assert len(x100.state.log) == heard  # not a word while it boots, not even the "on"
        assert any("plug has switched its power back on (button)" in r.getMessage() for r in caplog.records)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_while_the_plug_is_off_commands_get_an_answer_and_the_projector_hears_nothing(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, **POWER_CUT)  # a power check every 0.2 s
    try:
        with x100.state.lock:
            x100.state.power_cut()
        core.plug_status(False, 0.0, "button")
        off = core.submit_and_wait(ON)
        assert not off["ok"] and off["code"] == "ENDPOINT_UNREACHABLE"
        assert "plug has switched its power off" in off["message"]
        time.sleep(0.6)
        assert core._lost_since is None and not core._quiet()  # it knows why: no checks, no probes
        with x100.state.lock:
            x100.state.power_restored()
        core.plug_status(True, 12.0, "timer")  # its auto_on, 2 minutes later
        assert wait_for(core._quiet, limit=2)
        assert wait_for(lambda: not core._quiet() and core.state.connected, limit=4)
        assert [e for e in x100.state.log if "(booting)" in e] == []
        with x100.state.lock:
            x100.state.hung = True  # say it hangs in standby anyway: the log says what came before
        assert not core.submit_and_wait(ON)["ok"]
        assert any("(the plug switched its power off and on)" in r.getMessage() for r in caplog.records)
    finally:
        core.stop()


def test_a_plug_restart_is_taken_for_a_cut_unless_the_projector_is_drawing_full_power(x100):
    """A restart of the plug cuts the projector's power too (one for a settings change went unseen on 2
    November). The plug says so only by reconnecting to the broker, so the bridge waits for its reading."""
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        heard = len(x100.state.log)
        plug_cycle(x100)
        core.plug_reconnected()
        checking = core.submit_and_wait(ON)
        assert not checking["ok"] and "checking" in checking["message"]
        core.plug_status(True, 12.1, "init")  # standby power: it may well have been cut
        assert wait_for(core._quiet, limit=2)
        assert not core.submit_and_wait(ON)["ok"]
        assert len(x100.state.log) == heard
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


def test_a_plug_that_reconnects_and_says_nothing_is_taken_to_have_restarted(x100):
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        core.plug_reconnected()
        assert wait_for(lambda: core._plug_check_until is not None, limit=1)
        assert not core._quiet()
        assert wait_for(core._quiet, limit=3)  # after plug_check_seconds
    finally:
        core.stop()


def test_a_plug_that_reconnects_while_the_projector_is_on_didnt_cut_it(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, **HOURLY)
    try:
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
        core.plug_reconnected()
        core.plug_status(True, 150.3, "init")
        assert wait_for(lambda: any("its power wasn't cut" in r.getMessage() for r in caplog.records), limit=2)
        assert not core._quiet() and core._plug_check_until is None and core._doubt_on == ""
        assert core.state.power == PowerState.ON and core._start_held()  # an "off" still waits as usual
    finally:
        core.stop()


def plug_reading_as_usual(core, switch_ons=4):
    """The plug's reading about once a minute, as Nick's sent them from 9 November 2026: last switched by its
    auto_on timer, after a press of its button."""
    core.plug_status(True, 12.1, "timer", switch_ons)
    assert wait_for(lambda: core._plug_switch_ons == switch_ons, limit=1)


def test_a_plug_that_drops_off_its_broker_for_a_moment_didnt_cut_the_power(x100, caplog):
    """From 8 to 16 November 2026 Nick's plug dropped off its broker and back within 3 s four times, all in
    standby. Its output stayed on, last switched by its timer, and switched on no more times than before.
    Taken for restarts, each would have refused commands for 5 minutes."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        plug_reading_as_usual(core)
        core.plug_reconnected()
        core.plug_status(True, 12.0, "timer", 4)  # straight after, as it does
        assert wait_for(lambda: any("didn't restart" in r.getMessage() for r in caplog.records), limit=2)
        assert not core._quiet() and core._plug_check_until is None and core._lost_since is None
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4) and not x100.state.hung
    finally:
        core.stop()


@pytest.mark.parametrize("source, switch_ons, before", [
    ("init", 4, 4),      # its start-up: it restarted, whatever the count
    ("", 4, 4),          # it doesn't say what last switched it
    ("timer", None, 4),  # it doesn't say how many times it has been switched on
    ("timer", 4, None),  # nothing earlier to compare with
])
def test_a_plug_that_reconnects_is_taken_to_have_restarted_unless_its_reading_shows_otherwise(
        x100, caplog, source, switch_ons, before):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        if before is not None:
            plug_reading_as_usual(core, before)
        heard = len(x100.state.log)
        plug_cycle(x100)  # say it did restart
        core.plug_reconnected()
        core.plug_status(True, 12.1, source, switch_ons)
        assert wait_for(core._quiet, limit=2)
        assert any("plug cut the projector's power" in r.getMessage() for r in caplog.records)
        assert not core.submit_and_wait(ON)["ok"] and len(x100.state.log) == heard
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


@pytest.mark.parametrize("reconnected", [True, False])
def test_an_off_and_on_the_plug_couldnt_report_is_still_taken_for_a_cut(x100, caplog, reconnected):
    """Say someone presses the plug's button while it's out of touch with its broker: it comes back on by its
    timer 2 minutes later, and then reconnects, last switched by its timer, like a moment out of touch. Asked
    anything then, the booting projector hangs, as in test_a_plug_cycle_between_hourly_checks_used_to_hang_it.
    But its count of switch-ons has gone up. Without the reconnect, the bridge itself may have been out of touch
    with the broker."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        plug_reading_as_usual(core, 4)
        heard = len(x100.state.log)
        plug_cycle(x100)  # not reported
        if reconnected:
            core.plug_reconnected()
        core.plug_status(True, 12.4, "timer", 5)
        assert wait_for(core._quiet, limit=2)
        assert any("switched off and on unseen" in r.getMessage() for r in caplog.records)
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "may still be booting" in refused["message"]
        assert len(x100.state.log) == heard
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


@pytest.mark.parametrize("unplugged_watts, hangs", [(-1.0, True), (3.0, False)])
def test_a_projector_unplugged_from_its_plug_is_a_cut(x100, caplog, unplugged_watts, hangs):
    """On 17 November 2026 the projector was unplugged from its plug for about 1 s, and then about 9 s. The
    plug's own power stayed on, and it read 0 W. The bridge didn't see the first, and 34 s into the boot it
    asked the projector everything. With no draw taken for nothing (-1 W), the simulator hangs."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core = bridge(x100, **dict(HOURLY, plug_unplugged_watts=unplugged_watts))
    try:
        hourly_checks_under_way(core)
        plug_reading_as_usual(core)
        heard = len(x100.state.log)
        with x100.state.lock:
            x100.state.power_cut()
        core.plug_status(True, 0.0, "timer", 4)  # unplugged: the plug's power is still on
        if not hangs:
            assert wait_for(lambda: core._plug_holding(), limit=1)
            unplugged = core.submit_and_wait(ON)
            assert not unplugged["ok"] and unplugged["code"] == "ENDPOINT_UNREACHABLE"
            assert unplugged["reason"] == "unreachable" and "drawing no power" in unplugged["message"]
        time.sleep(0.3)
        with x100.state.lock:
            x100.state.power_restored()
        core.plug_status(True, 1.9, "timer", 4)  # plugged in again, as the plug read it: 1.9 W, 9.4 W, 11.5 W
        core.plug_status(True, 9.4, "timer", 4)
        if hangs:
            time.sleep(0.2)
            core.submit_and_wait(ON)
            assert x100.state.hung
            return
        assert wait_for(core._quiet, limit=2)
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and "may still be booting" in refused["message"]
        assert len(x100.state.log) == heard  # not a word while it had no power, nor while it boots
        assert any("drawing power from its plug again" in r.getMessage() for r in caplog.records)
        assert wait_for(lambda: not core._quiet(), limit=3)
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
    finally:
        core.stop()


def test_the_quiet_after_the_plug_switches_back_on_starts_once_the_projector_draws_power(x100):
    """On 9 November 2026 the plug's first readings after it switched its power back on were 0.0 W and 0.1 W,
    and 12.0 W a second later."""
    booting_x100(x100)
    core = bridge(x100, **HOURLY)
    try:
        hourly_checks_under_way(core)
        plug_reading_as_usual(core)
        core.plug_status(False, 0.0, "button", 4)
        core.plug_status(True, 0.0, "timer", 5)
        core.plug_status(True, 0.1, "timer", 5)
        assert wait_for(lambda: core._plug_switch_ons == 5, limit=1)
        assert core._plug_holding() and not core._quiet()  # waiting for it to draw power
        core.plug_status(True, 12.0, "timer", 5)
        assert wait_for(core._quiet, limit=1) and not core._plug_holding()
        assert core._today["outages"] == 1
    finally:
        core.stop()


def test_a_dip_as_it_starts_isnt_taken_for_unplugging(x100):
    """As it starts, by a serial "on" or its remote, its draw dips to 5.6-9.4 W for a second (11 to 17
    November 2026)."""
    core = bridge(x100, **HOURLY)
    try:
        plug_reading_as_usual(core)
        core.plug_status(True, 5.6, "timer", 4)
        core.plug_status(True, 30.3, "timer", 4)
        time.sleep(0.2)
        assert not core._plug_holding() and not core._quiet()
    finally:
        core.stop()


def test_more_switch_ons_while_the_projector_is_drawing_full_power_arent_a_cut(x100, caplog):
    """It was switched off and on unseen some time ago, and has been started since: it's past booting."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, **HOURLY)
    try:
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON, limit=4)
        core.plug_status(True, 150.3, "timer", 4)
        core.plug_status(True, 150.1, "timer", 5)
        assert wait_for(lambda: any("past booting" in r.getMessage() for r in caplog.records), limit=2)
        assert not core._quiet() and core.state.power == PowerState.ON
    finally:
        core.stop()


# ---------------------------------------------------------------------------- on or standby, by the plug's watts


WATTS = dict(POWER_CUT, power_check_seconds=3600, start_hold_seconds=1.0, plug_mqtt="test:1883",
             plug_prefix="test-plug", plug_state=True, plug_follow_seconds=2.0, plug_stale_seconds=1.0,
             plug_check_seconds=1.0)
OFF = [{"op": "power", "value": "OFF"}]


class FakePlug:
    """The plug on the simulator's mains, sending what the projector draws, as the real one does over MQTT
    (here every 50 ms). On and standby are as measured on 2 November 2026; starting and stopping are guesses,
    in between the two thresholds."""

    def __init__(self, srv, core, every=0.05):
        self.srv, self.core, self.every = srv, core, every
        self.draw = {PowerState.OFF: 12.1, PowerState.COOLING: 30.0, PowerState.WARMING: 40.0, PowerState.ON: 151.7}
        self.sending = threading.Event()
        self.sending.set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.wait(self.every):
            if self.sending.is_set():
                with self.srv.state.lock:
                    self.srv.state.tick()
                    powered, power = self.srv.state.powered, self.srv.state.power
                self.core.plug_status(powered, self.draw[power] if powered else 0.0, "")


def watts_bridge(srv, expect=PowerState.OFF, plug_switch=None, **overrides):
    """A bridge going by the plug's watts, once the plug has told it how things stand."""
    core = BridgeCore(Config(**dict(SCALED, **dict(WATTS, **overrides))),
                      driver(srv), make_inputs(), publish=lambda doc: None, plug_switch=plug_switch)
    core.start()
    plug = FakePlug(srv, core)
    assert wait_for(lambda: core._by_watts and core.state.connected and core.state.power == expect, limit=3)
    return core, plug


def said(caplog):
    return [r.getMessage() for r in caplog.records]


def test_asked_things_just_after_it_goes_off_the_simulator_hangs(x100):
    """The idea under test (MockState.hang_if_asked_after_off), with the bridge as it is without the plug's watts:
    the reading that sees the standby, and the check after it, come in the first moments of it."""
    x100.state.hang_if_asked_after_off = 3.0
    core = bridge(x100, **dict(POWER_CUT, power_check_seconds=3600, start_hold_seconds=0.5))
    try:
        started_and_settled(core, x100)
        with x100.state.lock:
            x100.state.turn_off()  # its remote
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        assert x100.state.hung and any("(just gone to standby)" in e for e in x100.state.log)
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF)
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"
    finally:
        core.stop()


def test_going_by_the_plugs_watts_it_asks_nothing_as_it_goes_off(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    x100.state.hang_if_asked_after_off = 3.0
    core, plug = watts_bridge(x100)
    try:
        started_and_settled(core, x100)
        heard = len(x100.state.log)
        with x100.state.lock:
            x100.state.turn_off()  # its remote
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        assert x100.state.log[heard:] == [] and not x100.state.hung
        changes = power_changes(caplog)
        assert "projector: ON -> COOLING (the plug: 30 W)" in changes
        assert changes[-1] == "projector: COOLING -> OFF (the plug: 12 W)"
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log[heard:] == ["W 11 00 00", "R 14 03 (silent)"]  # "on", and the check that it started
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_the_projector_hears_only_what_to_do(x100):
    core, plug = watts_bridge(x100)
    try:
        started_and_settled(core, x100)
        time.sleep(0.5)  # well past the start hold
        assert core.submit_and_wait(OFF)["ok"] and core.state.power == PowerState.COOLING
        queued = core.submit_and_wait(ON)
        assert queued["ok"] and queued["deferred"]  # until its draw shows standby, and its cool-down is over
        assert wait_for(lambda: x100.state.power in (PowerState.WARMING, PowerState.ON), limit=4)
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=4)
        time.sleep(0.5)
        assert x100.state.log == ["W 11 00 00", "R 14 03 (silent)", "W 11 01 00", "W 11 00 00", "R 14 03 (silent)"]
        assert core._today["full readings"] == 0 and core._today["power checks"] == 0
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_a_start_by_its_remote_is_seen_and_holds_an_off(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        heard = len(x100.state.log)
        with x100.state.lock:
            x100.state.turn_on()  # its remote
        assert wait_for(lambda: core.state.power == PowerState.WARMING, limit=2)
        assert core._start_held()
        assert core.submit_and_wait(ON)["ok"]  # it's starting: no second "on"
        off = core.submit_and_wait(OFF)
        assert off["ok"] and off["deferred"]
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=3)
        assert x100.state.log[heard:] == []  # nothing yet: the "off" waits out the hold
        assert wait_for(lambda: x100.state.log[heard:] == ["W 11 01 00"], limit=4)
        assert any(m.startswith("the projector is drawing more than in standby, and the bridge didn't start it")
                   for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_an_off_still_waiting_is_dropped_once_it_has_gone_off(x100, caplog):
    """As without the plug (17 December 2026), but its draw shows standby at once, with nothing asked."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100, start_hold_seconds=3.0)
    try:
        heard = len(x100.state.log)
        press_remote(x100)
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=3)
        assert core.submit_and_wait(OFF)["deferred"]
        press_remote(x100)
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=2)
        assert wait_for(lambda: not core.pending, limit=1)
        assert any(m.startswith("dropping the waiting 'off'") for m in said(caplog))
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF)
        x100.state.hang_if_off_within = 2.9
        press_remote(x100)
        time.sleep(3.6)  # past the hold after either start
        assert x100.state.log[heard:] == [] and mock_power(x100) == PowerState.ON
    finally:
        plug.stop()
        core.stop()


def test_after_an_on_it_didnt_take_the_hold_runs_from_its_remote_start(x100):
    """An "off" soon after a start hung it once (MockState.hang_if_off_within). The hold after a start was timed from
    the bridge's "on", even when that "on" didn't take and its remote started it later. An "off" waiting out the hold
    could then go out too soon after the real start. Now the hold runs from the start its draw shows."""
    core, plug = watts_bridge(x100, start_hold_seconds=3.0)
    try:
        x100.state.drop_power_on = 1  # it acknowledges the bridge's "on", but takes no notice
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"
        time.sleep(1.7)
        x100.state.hang_if_off_within = 2.9
        with x100.state.lock:
            x100.state.turn_on()  # its remote, 2 s after the bridge's "on"
        started = time.monotonic()
        off = core.submit_and_wait(OFF)
        assert off["ok"] and off["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 01 00"), limit=6)
        assert time.monotonic() - started >= 2.9 and not x100.state.hung
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_a_hang_still_gets_an_answer_and_says_nothing_was_asked(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        started_and_settled(core, x100)
        with x100.state.lock:
            x100.state.turn_off()  # its remote
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(0.3)
        with x100.state.lock:
            x100.state.hung = True  # say it hangs in standby all the same
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"
        hang = next(m for m in said(caplog) if m.startswith("the projector acknowledged power on but hasn't started"))
        assert "(its remote, or the projector itself, switched it off)" in hang
        assert re.search(r"made 0 power checks \(0 unanswered\), 0 full readings, \d+ readings from the plug", hang)
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_a_dim_moment_isnt_taken_for_standby(x100):
    core, plug = watts_bridge(x100)
    try:
        started_and_settled(core, x100)
        heard = len(x100.state.log)
        plug.draw[PowerState.ON] = 40.0  # a dark scene, say
        assert wait_for(lambda: core.state.power == PowerState.COOLING, limit=2)  # it might be going off...
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=3)  # ...but it stays in between
        assert x100.state.log[heard:] == []
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_an_off_that_doesnt_take_is_noticed(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        started_and_settled(core, x100)
        time.sleep(0.5)  # past the start hold
        plug.draw = dict.fromkeys(plug.draw, 151.7)  # whatever it says, it's drawing full power
        assert core.submit_and_wait(OFF)["ok"] and core.state.power == PowerState.COOLING
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=3)  # after plug_follow_seconds
        assert any(m.endswith("after the bridge's 'off': it didn't go off)") for m in power_changes(caplog))
    finally:
        plug.stop()
        core.stop()


def test_without_fresh_readings_from_the_plug_it_asks_the_projector_as_before(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        heard = len(x100.state.log)
        plug.sending.clear()
        assert wait_for(lambda: not core._by_watts, limit=3)
        assert wait_for(lambda: x100.state.log[heard:] == ["R 11 00"], limit=2)  # a power check, as in standby
        plug.sending.set()
        assert wait_for(lambda: core._by_watts, limit=2)
        assert any(m.startswith("no reading from the projector's plug for ") for m in said(caplog))
        # The flag changes a moment before the line is logged: wait for the line itself.
        assert wait_for(lambda: sum(m.startswith("telling on from standby by what the projector draws")
                                    for m in said(caplog)) == 2, limit=2)
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log[heard + 1] == "W 11 00 00"  # by its watts again: nothing asked first
    finally:
        plug.stop()
        core.stop()


def test_a_bridge_that_hears_nothing_from_the_plug_carries_on_as_without_it(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = BridgeCore(Config(**dict(SCALED, **dict(WATTS, power_check_seconds=0.2))), driver(x100), make_inputs(),
                      publish=lambda doc: None)
    core.start()
    try:
        time.sleep(0.5)
        assert x100.state.log == []  # waiting for the plug's first reading
        assert wait_for(lambda: any("since the bridge started" in m for m in said(caplog)), limit=2)
        assert wait_for(lambda: core.state.connected and core.state.power == PowerState.OFF, limit=2)
        heard = len(x100.state.log)
        assert core._today["full readings"] == 1  # asking the projector itself: a full reading, then power checks
        assert wait_for(lambda: x100.state.log[heard:heard + 2] == ["R 11 00", "R 11 00"], limit=2)
    finally:
        core.stop()


def test_going_by_watts_after_a_plug_cycle_it_is_left_alone_and_asked_nothing(x100):
    booting_x100(x100)
    core, plug = watts_bridge(x100)
    try:
        with x100.state.lock:
            x100.state.power_cut()  # the plug's button
        assert wait_for(lambda: core._plug_output is False, limit=2)
        time.sleep(0.3)
        with x100.state.lock:
            x100.state.power_restored()
        assert wait_for(core._quiet, limit=2)
        assert core.submit_and_wait(ON)["reason"] == "booting_minute"  # a wait of 1.5 s here
        assert wait_for(lambda: not core._quiet() and core._by_watts and not core._full_reading_due, limit=4)
        time.sleep(0.5)
        assert x100.state.log == [] and core.state.power == PowerState.OFF  # its watts say so: it isn't asked
        assert not x100.state.hung and core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: x100.state.power == PowerState.ON, limit=4)
    finally:
        plug.stop()
        core.stop()


def cut_into_the_standby_that_looks_on(srv, core):
    """A power cut at the plug, after which its standby answers as if it were on, and the quiet after it. The bridge
    doesn't ask: the plug's watts say it's in standby."""
    srv.state.cold_standby_after_power_up = True
    with srv.state.lock:
        srv.state.power_cut()
    assert wait_for(lambda: core._plug_output is False, limit=2)
    with srv.state.lock:
        srv.state.power_restored()
    assert wait_for(core._quiet, limit=2)
    assert wait_for(lambda: not core._quiet() and core.state.connected and not core._full_reading_due, limit=5)
    assert core.state.power == PowerState.OFF and core._doubt_on == "a power cut" and srv.state.cold


def test_going_by_watts_after_a_cut_the_standby_that_looks_on_is_told_from_on(x100, caplog):
    """After a power cut its standby can answer as if it were on: after 4 of the 6 power-ups checked by 7 December
    2026. Nothing it answers tells that standby from on, but its plug does: about 14 W against 150. So the bridge goes
    by the plug, and doesn't ask. It used to ask once after the quiet, and until 7 December 2026 it took the answer
    for on, which logged a start by its remote that never happened, and ended the standby period with it."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug = watts_bridge(x100)
    try:
        cut_into_the_standby_that_looks_on(x100, core)
        lines = said(caplog)
        assert not any("the bridge didn't start it" in m for m in lines)
        assert not any("-> ON" in m for m in power_changes(caplog))
        assert not any(m.startswith("standby period: ") and "(the plug switched its power off and on)" in m
                       for m in lines)  # it goes on
        assert lines[-1] == "the projector is in standby (the plug: 12 W)"
        assert not x100.state.hung and x100.state.log == []
    finally:
        plug.stop()
        core.stop()


def test_going_by_watts_after_a_cut_the_standby_that_looks_on_gets_its_on(x100, caplog):
    """A serial "on" started it from that standby all three times it was traced (6 and 7 December 2026), once 61 s
    after its power came back. So with the plug's watts to show it's in standby, the bridge sends "on" from there,
    and checks it started, as from any standby. It used to ask for its remote."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug = watts_bridge(x100)
    try:
        cut_into_the_standby_that_looks_on(x100, core)
        result = core.submit_and_wait(ON)
        assert result["ok"] and not result.get("deferred") and "reason" not in result
        assert x100.state.log[0] == "W 11 00 00"  # by its watts: nothing asked first
        assert core._start_confirmed and core._doubt_on == ""
        assert wait_for(lambda: mock_power(x100) == PowerState.ON and core.state.power == PowerState.ON, limit=4)
        assert not x100.state.hung and not x100.state.cold
        lines = said(caplog)
        assert "sending 'on' by its plug, which shows standby power (12 W): the projector itself hasn't been asked " \
               "since a power cut" in lines
        assert any(m.startswith("standby period: ") and "(the plug switched its power off and on)" in m
                   and m.endswith("ended by the bridge's 'on': it started") for m in lines)
    finally:
        plug.stop()
        core.stop()


def test_from_the_standby_that_looks_on_a_hang_is_still_caught(x100, caplog):
    """The check after "on" works from that standby too: it answers about its volume until it starts."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        cut_into_the_standby_that_looks_on(x100, core)
        hung(x100)
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"  # no backstop here
        assert len(writes(x100, "W 11 00")) == 1 and x100.state.cold  # one "on", and it's still in that standby
        assert any(m.startswith("the projector acknowledged power on but hasn't started") for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def test_without_fresh_readings_from_the_plug_the_standby_that_looks_on_still_gets_no_on(x100, caplog):
    """Without the plug's watts nothing tells that standby from on, and an "on" to a projector that's starting can
    hang it. So then the bridge still sends nothing, and asks for its remote this once."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100)
    try:
        cut_into_the_standby_that_looks_on(x100, core)
        plug.sending.clear()
        assert wait_for(lambda: not core._watts_fresh(), limit=3)
        refused = core.submit_and_wait(ON)  # at once: what the plug said a moment ago may no longer hold
        assert not refused["ok"] and refused["reason"] == "looks_on" and "its remote this once" in refused["message"]
        time.sleep(5.5)  # past the time a reading counts as recent (poll_interval + 5 s): now it asks
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and refused["reason"] == "looks_on" and "its remote this once" in refused["message"]
        assert not writes(x100, "W 11 00") and x100.state.cold
        assert any(m.startswith("the projector answers as if it were on, and the bridge didn't start it: its remote or "
                                "its own button did, or it's the standby that answers as if it were on")
                   for m in said(caplog))
        with x100.state.lock:
            x100.state.turn_on()  # its remote, this once
        plug.sending.set()
        assert wait_for(lambda: core._doubt_on == "" and core.state.power in (PowerState.WARMING, PowerState.ON),
                        limit=3)
    finally:
        plug.stop()
        core.stop()


# ---------------------------------------------------------------------------- the first thing asked


def test_a_bridge_that_starts_as_the_projector_boots_used_to_hang_it(x100):
    """A bridge that starts knows nothing, so it asked the projector everything at once. If that was in the first half
    minute after its power came back, it hung it. A bridge without the plug has nothing else to go by, and still does."""
    booting_x100(x100)
    x100.state.unplug()
    core = bridge(x100, expect=PowerState.WARMING, x100_quirks=True, **POWER_CUT)
    core.stop()
    assert x100.state.hung and "R 13 01 (booting)" in x100.state.log


def test_a_bridge_that_starts_asks_a_sleeping_projector_nothing(x100, caplog):
    """The plug's watts say it's in standby, and "on" goes out by them, so there's nothing a question could add. On
    8 December 2026 the projector hung in a standby during which the bridge had asked it only this, as it started."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    x100.state.unplug()  # and it's booting, so any question would hang it
    core, plug = watts_bridge(x100)
    try:
        time.sleep(1.5)  # past its boot, and several polls
        assert x100.state.log == [] and not x100.state.hung
        assert "the projector is in standby (the plug: 12 W)" in said(caplog)
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log == ["W 11 00 00", "R 14 03 (silent)"]  # "on", and the check that it started
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        plug.stop()
        core.stop()


def test_a_bridge_that_starts_waits_for_the_plugs_first_reading_but_answers_commands(x100):
    """The plug speaks about once a minute, so a bridge that has just started waits for it. A command can't wait: it
    asks the projector itself."""
    core = BridgeCore(Config(**dict(SCALED, **WATTS)), driver(x100), make_inputs(), publish=lambda doc: None)
    core.start()
    try:
        time.sleep(0.5)  # half its patience with the plug (1 s here, 90 s on the Pi)
        assert x100.state.log == [] and core.state.power == PowerState.UNKNOWN
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log[0] == "R 11 00" and writes(x100, "W 11 00")
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_a_bridge_that_starts_while_its_on_reads_it_once(x100):
    """Then the questions do no harm, and tell its input and volume."""
    x100.state.power, x100.state.volume = PowerState.ON, 17
    core, plug = watts_bridge(x100, expect=PowerState.ON)
    try:
        assert wait_for(lambda: core.state.volume == 17 and core.state.input == "HDMI 1"
                        and core.state.muted is not None, limit=2)  # mute is the last thing it asks about
        heard = len(x100.state.log)
        time.sleep(1.5)
        assert x100.state.log[heard:] == [] and core._today["full readings"] == 1
        assert core.submit_and_wait(ON)["ok"]  # its draw says it's on, so there's no doubt about that
    finally:
        plug.stop()
        core.stop()


def test_a_bridge_that_starts_while_it_starts_holds_an_off(x100):
    """Its draw reaches full power long before it's up (17 s, against 45 or so). So the reading as the bridge starts,
    while it's on by its draw, is what shows that it has only just started."""
    x100.state.warmup = 2.5
    press_remote(x100)
    core = BridgeCore(Config(**dict(SCALED, **dict(WATTS, start_hold_seconds=3.0))), driver(x100), make_inputs(),
                      publish=lambda doc: None)
    core.start()
    plug = FakePlug(x100, core)
    plug.draw[PowerState.WARMING] = 151.7
    try:
        assert wait_for(core._start_held, limit=2)
        x100.state.hang_if_off_within = 2.9
        off = core.submit_and_wait(OFF)
        assert off["ok"] and off["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=6) and not x100.state.hung
    finally:
        plug.stop()
        core.stop()


# ---------------------------------------------------------------------------- a bridge that restarts


both = pytest.mark.parametrize("with_plug", [True, False], ids=["with the plug", "without"])


def restarted(srv, core, plug, state_dir, meanwhile=lambda: None, **overrides):
    """The bridge stops, and starts again, as after an install or a crash. With the plug, unless ``plug`` is None."""
    if plug is not None:
        plug.stop()
    core.stop()
    meanwhile()
    settings = dict(WATTS) if plug is not None else dict(POWER_CUT, x100_quirks=True)
    core = BridgeCore(Config(**dict(SCALED, **dict(settings, state_dir=state_dir, **overrides))), driver(srv),
                      make_inputs(), publish=lambda doc: None)
    core.start()
    return core, (FakePlug(srv, core) if plug is not None else None)


def stop(core, plug):
    if plug is not None:
        plug.stop()
    core.stop()


def just_started(srv, with_plug, state_dir, hold=3.0):
    """The bridge has switched it on, it's up, and an "off" within ``hold`` seconds of the start would hang it."""
    srv.state.hang_if_off_within = hold - 0.1
    if with_plug:
        core, plug = watts_bridge(srv, start_hold_seconds=hold, state_dir=state_dir)
    else:
        core, plug = bridge(srv, x100_quirks=True, start_hold_seconds=hold, state_dir=state_dir, **POWER_CUT), None
    assert core.submit_and_wait(ON)["ok"]
    assert wait_for(lambda: mock_power(srv) == PowerState.ON and core.state.power == PowerState.ON, limit=4)
    return core, plug


@both
def test_a_bridge_that_restarts_and_forgets_a_start_hangs_it_with_an_off(x100, tmp_path, with_plug):
    """The hazard: an "off" 66 s after a start hung it (14 October 2026), so the bridge holds one for 120 s. A bridge
    that restarts within that time used to know nothing of the start, and sent the "off" at once."""
    core, plug = just_started(x100, with_plug, str(tmp_path))
    core, plug = restarted(x100, core, plug, "", start_hold_seconds=3.0)  # nowhere to keep anything
    try:
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=2)
        assert core.submit_and_wait(OFF)["ok"]
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=2) and x100.state.hung
    finally:
        stop(core, plug)


@both
def test_a_bridge_that_restarts_still_holds_an_off_after_a_start(x100, tmp_path, caplog, with_plug):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = just_started(x100, with_plug, str(tmp_path))
    started = x100.state.started
    core, plug = restarted(x100, core, plug, str(tmp_path), start_hold_seconds=3.0)
    try:
        off = core.submit_and_wait(OFF)
        assert off["ok"] and off["deferred"]
        assert wait_for(lambda: writes(x100, "W 11 01"), limit=6)
        assert time.monotonic() - started >= 2.9 and not x100.state.hung
        assert len(writes(x100, "W 11 00")) == 1
        assert any(m.startswith("carrying on from before the bridge restarted: the projector started ")
                   for m in said(caplog))
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF and core.state.power == PowerState.OFF, limit=2)
        assert wait_for(lambda: "started_at" not in json.loads((tmp_path / "timers.json").read_text()), limit=2)
    finally:
        stop(core, plug)


def test_a_bridge_that_restarts_while_it_starts_sends_no_second_on(x100, tmp_path):
    """For the first seconds after "on" it draws no more than in standby: a bridge that had just restarted took it for
    standby, and would have sent another "on". While it starts, that may hang it."""
    x100.state.warmup = 2.5
    core, plug = watts_bridge(x100, start_hold_seconds=3.0, state_dir=str(tmp_path))
    plug.draw[PowerState.WARMING] = 9.0
    assert core.submit_and_wait(ON)["ok"]
    core, plug = restarted(x100, core, plug, str(tmp_path), start_hold_seconds=3.0)
    plug.draw[PowerState.WARMING] = 9.0
    try:
        assert wait_for(lambda: core._by_watts, limit=2)
        assert core.submit_and_wait(ON)["ok"] and mock_power(x100) == PowerState.WARMING
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=4)
        assert len(writes(x100, "W 11 00")) == 1
    finally:
        stop(core, plug)


def test_a_bridge_that_restarts_and_forgets_a_cut_sends_an_on_into_the_boot(x100, tmp_path):
    """The hazard: after its power comes back, anything but the power query hangs it while it boots."""
    booting_x100(x100)
    core, plug = watts_bridge(x100, state_dir=str(tmp_path))
    x100.state.unplug()
    core.plug_status(False, 0.0, "button")
    core, plug = restarted(x100, core, plug, "")
    try:
        assert wait_for(lambda: core._by_watts, limit=2)
        core.submit_and_wait(ON)
        assert x100.state.hung and "W 11 00 (booting)" in x100.state.log
    finally:
        stop(core, plug)


@both
def test_a_bridge_that_restarts_after_a_cut_still_leaves_it_alone(x100, tmp_path, caplog, with_plug):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    if with_plug:
        core, plug = watts_bridge(x100, state_dir=str(tmp_path))
    else:
        core, plug = bridge(x100, x100_quirks=True, state_dir=str(tmp_path), **POWER_CUT), None
    with x100.state.lock:
        x100.state.power_cut()
    assert wait_for(lambda: core._link_down() or core._plug_output is False, limit=3)
    with x100.state.lock:
        x100.state.power_restored()
    assert wait_for(core._quiet, limit=3)
    heard, until = len(x100.state.log), core._quiet_until
    core, plug = restarted(x100, core, plug, str(tmp_path))
    try:
        assert core._quiet_until == pytest.approx(until, abs=0.01)
        refused = core.submit_and_wait(ON)
        assert not refused["ok"] and refused["reason"] == "booting_minute"
        assert x100.state.log[heard:] == [] and not x100.state.hung
        assert any(m.startswith("carrying on from before the bridge restarted: the projector's power had just come back")
                   for m in said(caplog))
        assert wait_for(lambda: not core._quiet() and core.state.connected, limit=4)
        assert core.submit_and_wait(ON)["ok"] and not x100.state.hung
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        stop(core, plug)


def test_a_bridge_that_restarts_while_its_power_is_off_leaves_it_alone_once_its_back(x100, tmp_path):
    """Without the plug, a bridge that knows nothing asks the projector everything as it starts. If the last one knew
    it had no power, this one asks only whether it has, and then leaves it alone while it boots."""
    booting_x100(x100)
    core = bridge(x100, x100_quirks=True, state_dir=str(tmp_path), **POWER_CUT)
    with x100.state.lock:
        x100.state.power_cut()
    assert wait_for(core._link_down, limit=3)

    def power_back():
        with x100.state.lock:
            x100.state.power_restored()

    heard = len(x100.state.log)
    core, plug = restarted(x100, core, None, str(tmp_path), meanwhile=power_back)
    try:
        assert wait_for(core._quiet, limit=2)
        assert wait_for(lambda: not core._quiet() and core.state.power == PowerState.OFF and core.state.connected,
                        limit=4)
        assert set(asked_while_booting(x100)) == {"R 11 00 (booting)"} and not x100.state.hung
        assert x100.state.log[heard] == "R 11 00 (booting)"
    finally:
        stop(core, plug)


def test_a_cut_while_the_bridge_was_stopped_shows_in_the_plugs_count(x100, tmp_path, caplog):
    """The plug counts how often it has been switched on. One more than when the bridge stopped, and the projector may
    be booting. The bridge used to compare only with what it had heard since it started."""
    booting_x100(x100)
    core, plug = watts_bridge(x100, state_dir=str(tmp_path))
    plug.stop()
    core.plug_status(True, 12.1, "timer", 4)
    assert wait_for(lambda: core._plug_switch_ons == 4, limit=2)
    core.stop()
    x100.state.unplug()  # the plug's button, off and on
    core = BridgeCore(Config(**dict(SCALED, **WATTS, state_dir=str(tmp_path))), driver(x100), make_inputs(),
                      publish=lambda doc: None)
    core.start()
    try:
        core.plug_status(True, 12.1, "button", 5)
        assert wait_for(lambda: "it has been switched on 1 more time since its last reading" in caplog.text, limit=2)
        assert core.submit_and_wait(ON)["reason"] == "booting_minute" and x100.state.log == []
    finally:
        core.stop()


def test_a_bridge_that_restarts_waits_out_the_cool_down(x100, tmp_path):
    """Straight after "off" it needs a moment before it takes an "on"."""
    settings = dict(start_hold_seconds=0.5, cooldown_seconds=2.0)
    core, plug = watts_bridge(x100, state_dir=str(tmp_path), **settings)
    started_and_settled(core, x100)
    assert core.submit_and_wait(OFF)["ok"]
    sent = time.monotonic()
    core, plug = restarted(x100, core, plug, str(tmp_path), **settings)
    try:
        assert wait_for(lambda: core._by_watts, limit=2)
        on = core.submit_and_wait(ON)
        assert on["ok"] and on["deferred"]
        assert wait_for(lambda: len(writes(x100, "W 11 00")) == 2, limit=4) and time.monotonic() - sent >= 1.9
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        stop(core, plug)


def kept(state_dir, **fields):
    (state_dir / "timers.json").write_text(json.dumps(fields))


class Clock:
    """Stands in for the time module in the bridge: its time.monotonic() says what the test puts there."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def test_after_this_computer_restarts_a_wait_can_only_get_longer(x100, tmp_path, monkeypatch):
    """The timers go by a clock that starts again with the computer. The time before it stopped counts, and the time
    since it started, but not the time between, which nothing here can tell."""
    clock = Clock(5000.0)
    monkeypatch.setattr("x100_bridge.core.time", clock)

    def recalled(now):
        clock.now = now
        core = BridgeCore(Config(x100_quirks=True, state_dir=str(tmp_path), power_up_quiet_seconds=60), driver(x100),
                          make_inputs(), publish=lambda doc: None)
        core._recall_timers()
        return core

    kept(tmp_path, saved_at=5000, started_at=4960, sent_on=4960, power="WARMING")
    core = recalled(5010.0)  # only the bridge has restarted
    assert core._started_at == 4960 and core.state.power == PowerState.WARMING and core._start_held()
    core = recalled(25.0)  # this computer has, 25 s ago: it started 65 s ago, or longer
    assert core._started_at == -40 and core.state.power == PowerState.WARMING
    clock.now = 79.0
    assert core._start_held()
    clock.now = 81.0
    assert not core._start_held()
    kept(tmp_path, saved_at=5000, quiet_until=5050, power="OFF")
    core = recalled(25.0)
    assert core._quiet_until == 50 and core.state.power == PowerState.OFF and core._doubt_on == "a power cut"
    assert not recalled(5051.0)._quiet()


def test_timers_that_have_run_out_or_make_no_sense_are_left_behind(x100, tmp_path, caplog):
    now = time.monotonic()
    cfg = Config(x100_quirks=True, state_dir=str(tmp_path), power_up_quiet_seconds=60)

    def recalled(**fields):
        if fields:
            kept(tmp_path, **fields)
        core = BridgeCore(cfg, driver(x100), make_inputs(), publish=lambda doc: None)
        core._recall_timers()
        return core

    core = recalled(saved_at=now - 500, started_at=now - 500, sent_on=now - 500, sent_off=now - 300, power="WARMING",
                    quiet_until=now - 200, plug_off_at=now - 300)
    assert not core._start_held() and not core._quiet() and not core._in_cooldown()
    assert core.state.power == PowerState.UNKNOWN and core._sent_on is None and core._plug_off_at is None
    assert recalled(saved_at=now, power="COOLING", sent_off=now - 60).state.power == PowerState.OFF
    far = recalled(saved_at=now, quiet_until=now + 1e9)
    assert far._quiet() and far._quiet_until <= time.monotonic() + 60  # never longer than a fresh cut's
    for junk in ("", "[]", "{}", '{"saved_at": "soon"}', '{"saved_at": 5, "power": "ASLEEP"}'):
        caplog.clear()
        (tmp_path / "timers.json").write_text(junk)
        assert recalled().state.power == PowerState.UNKNOWN
        assert "can't be read" in caplog.text


def test_a_check_by_hand_leaves_the_bridges_timers_alone(x100, tmp_path):
    """`x100-bridge --check` makes a bridge, but doesn't start it."""
    kept(tmp_path, saved_at=time.monotonic(), power="OFF")
    before = (tmp_path / "timers.json").read_text()
    core = BridgeCore(Config(x100_quirks=True, state_dir=str(tmp_path)), driver(x100), make_inputs(),
                      publish=lambda doc: None)
    core.step()
    assert core.state.connected and (tmp_path / "timers.json").read_text() == before


def test_a_bridge_that_cant_keep_its_timers_says_so_once_and_carries_on(x100, tmp_path, caplog):
    (tmp_path / "file").write_text("")
    core = bridge(x100, x100_quirks=True, state_dir=str(tmp_path / "file" / "dir"), **POWER_CUT)
    try:
        started_and_settled(core, x100)
        assert core.submit_and_wait(ON)["ok"]
        assert caplog.text.count("can't keep its timers in") == 1
    finally:
        core.stop()


# ---------------------------------------------------------------------------- a power command's answer goes missing


def test_an_on_sent_again_for_want_of_an_answer_can_hang_it(x100):
    """The hazard. When no answer comes, the driver asks again on a freshly opened link, and a question can be asked
    twice. But an "on" whose answer was lost has started it, and the bridge never sends a second one while it starts, as
    that may hang it (not seen in any trace: MockState.hang_if_on_while_starting). The driver did, without a word."""
    x100.state.hang_if_on_while_starting = True
    proj = driver(x100)
    proj.power()  # a link in use: the driver takes silence on that for a dropped session
    x100.state.lose_acks = 1
    proj.write(p.POWER_ON)  # what power_on() did
    assert len(writes(x100, "W 11 00")) == 2 and x100.state.hung


@pytest.mark.parametrize("fault", ["lose_acks", "garble_acks", "drop_replies"])
def test_the_driver_sends_a_power_command_only_once(x100, fault):
    x100.state.hang_if_on_while_starting = True
    proj = driver(x100)
    heard = []
    proj.on_exchange = lambda what, answer, seconds: heard.append((what, answer))
    received = 0 if fault == "drop_replies" else 1  # that one never gets there
    for send, frame in ((proj.power_on, "W 11 00"), (proj.power_off, "W 11 01")):
        assert proj.power() is not None
        with x100.state.lock:
            setattr(x100.state, fault, 1)
        sent_at = proj.sent_at
        with pytest.raises(Unreachable):
            send()
        assert len(writes(x100, frame)) == received and proj.sent_at > sent_at
        assert heard[-1][1] == ("unreadable reply" if fault == "garble_acks" else "no reply")
        if received and frame == "W 11 00":
            assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=3)
    assert not x100.state.hung


def lossy(srv, with_plug, **overrides):
    """A bridge going by the plug or without it, with the guess about a second "on" in force."""
    srv.state.hang_if_on_while_starting = True
    overrides = dict(dict(start_hold_seconds=0.5, off_check_seconds=0.6), **overrides)
    if with_plug:
        return watts_bridge(srv, **overrides)
    return bridge(srv, x100_quirks=True, power_check_seconds=3600, outage_probe_seconds=0.3,
                  power_up_quiet_seconds=1.5, **overrides), None


def fail_next(srv, fault):
    with srv.state.lock:
        setattr(srv.state, fault, 1)


@both
@pytest.mark.parametrize("fault", ["lose_acks", "garble_acks"])
def test_an_on_whose_answer_is_lost_still_starts_it_and_says_so(x100, caplog, with_plug, fault):
    """The bridge used to send "on" twice, or, when the answer came with a bit wrong, give no answer at all."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = lossy(x100, with_plug, start_hold_seconds=3.0)
    try:
        fail_next(x100, fault)
        result = core.submit_and_wait(ON)
        assert result["ok"] and not result["deferred"] and "reason" not in result
        assert len(writes(x100, "W 11 00")) == 1 and not x100.state.hung
        assert core._start_confirmed and not core._link_down()
        assert abs(core._started_at - x100.state.started) < 0.1  # the hold runs from when it went out, not from later
        assert wait_for(lambda: mock_power(x100) == PowerState.ON and core.state.power == PowerState.ON, limit=4)
        assert any(m.startswith("no answer to 'on', but the projector answers its power query") for m in said(caplog))
    finally:
        stop(core, plug)


@both
def test_an_on_that_never_arrives_is_no_hang(x100, caplog, with_plug):
    """It didn't answer "on", and it's still in standby: the command was lost. The bridge says so, and may be asked
    again at once. It isn't taken for a hang, so its power stays on."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = lossy(x100, with_plug)
    try:
        fail_next(x100, "drop_replies")
        result = core.submit_and_wait(ON)
        assert not result["ok"] and "reason" not in result and "didn't answer 'on'" in result["message"]
        assert writes(x100, "W 11 00") == [] and core.state.power == PowerState.OFF and not core._start_held()
        assert core._today["hangs"] == 0 and not core._link_down()
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: mock_power(x100) == PowerState.ON and core.state.power == PowerState.ON, limit=4)
        assert len([m for m in said(caplog) if m.startswith("standby period: ")]) == 1  # one standby, and one start
    finally:
        stop(core, plug)


def test_an_on_that_never_arrives_isnt_restarted_at_the_wall(x100):
    core, plug, switch = backstop_bridge(x100)
    try:
        fail_next(x100, "drop_replies")
        result = core.submit_and_wait(ON)
        assert not result["ok"] and "reason" not in result and core._bs_state == ""
        time.sleep(1.5)  # past the time its draw has to show a reaction
        assert switch.sent == [] and core.submit_and_wait(ON)["ok"]
    finally:
        stop(core, plug)


@both
@pytest.mark.parametrize("fault", ["lose_acks", "garble_acks"])
def test_an_off_whose_answer_is_lost_isnt_taken_for_a_power_cut(x100, caplog, with_plug, fault):
    """In standby it doesn't answer "off" at all. So when the first answer was lost, the second "off" got none either:
    the caller heard "unreachable", and the projector was left alone as after a power cut."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = lossy(x100, with_plug)
    try:
        started_and_settled(core, x100)
        fail_next(x100, fault)
        assert core.submit_and_wait(OFF)["ok"] and core.state.power == PowerState.COOLING
        assert len(writes(x100, "W 11 01")) == 1
        assert wait_for(lambda: core.state.power == PowerState.OFF and mock_power(x100) == PowerState.OFF, limit=3)
        assert not core._quiet() and core._today["outages"] == 0
        assert "projector: ON -> COOLING (the bridge sent 'off')" in power_changes(caplog)
        assert core.submit_and_wait(ON)["ok"]
    finally:
        stop(core, plug)


@both
def test_an_off_that_never_arrives_is_told_from_one_that_did(x100, with_plug):
    core, plug = lossy(x100, with_plug)
    try:
        started_and_settled(core, x100)
        fail_next(x100, "drop_replies")
        if with_plug:
            result = core.submit_and_wait(OFF)
        else:  # it asks about its power and input first, so lose the "off" itself
            power_off = core.proj.power_off

            def lost():
                fail_next(x100, "drop_replies")
                power_off()

            x100.state.drop_replies = 0
            core.proj.power_off = lost
            result = core.submit_and_wait(OFF)
            core.proj.power_off = power_off
        assert not result["ok"] and "reason" not in result and "didn't answer 'off'" in result["message"]
        assert core.state.power == PowerState.ON and mock_power(x100) == PowerState.ON and not core._link_down()
        again = core.submit_and_wait(OFF)
        assert again["ok"] and not again["deferred"]
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF, limit=2)
    finally:
        stop(core, plug)


def test_an_off_just_after_its_remote_switched_it_off_is_ok(x100):
    """The plug hasn't said so yet, and it doesn't answer "off" in standby. It's off, as asked."""
    core, plug = lossy(x100, True)
    try:
        started_and_settled(core, x100)
        plug.sending.clear()
        press_remote(x100)
        waiter = threading.Timer(0.3, plug.sending.set)
        waiter.start()
        assert core.submit_and_wait(OFF)["ok"]
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3) and not core._quiet()
    finally:
        stop(core, plug)


def test_a_power_command_to_a_projector_with_no_power_is_still_unreachable(x100):
    """No answer to that, nor to the power query: as before, and then only the power query until it's back."""
    core, plug = lossy(x100, False)
    try:
        with x100.state.lock:
            x100.state.power_cut()
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "unreachable" and core._link_down()
    finally:
        stop(core, plug)


@pytest.mark.parametrize("arrives", [True, False])
def test_a_projector_that_says_what_its_doing_tells_whether_the_command_took(arrives):
    """One that answers by the book, unlike the X100-4K: its power query says whether it started."""
    with MockServer(warmup=0.4, cooldown=0.3) as srv:
        core = bridge(srv)
        try:
            fail_next(srv, "lose_acks" if arrives else "drop_replies")
            result = core.submit_and_wait(ON)
            assert result["ok"] == arrives and not core._link_down()
            assert core.submit_and_wait(ON)["ok"]
            assert wait_for(lambda: mock_power(srv) == PowerState.ON and core.state.power == PowerState.ON, limit=3)
            assert len(writes(srv, "W 11 00")) == 1
        finally:
            core.stop()


# ---------------------------------------------------------------------------- a command while it starts


INPUT = [{"op": "input", "value": "HDMI 2"}]


def slow_to_take_commands(srv, **overrides):
    """A bridge going by a plug that shows it on almost as soon as it starts. The real one draws as much as when on from
    17 s, and takes no commands until 40 s at the soonest."""
    srv.state.warmup = 2.0
    core, plug = watts_bridge(srv, **overrides)
    plug.draw[PowerState.WARMING] = 151.7
    return core, plug


def test_a_command_sent_before_it_takes_any_is_lost(x100):
    """The hazard: it's starting, and drawing as much as when it's on, but answers nothing except its power query."""
    x100.state.warmup = 2.0
    proj = driver(x100)
    proj.power_on()
    with pytest.raises(Unreachable):
        proj.select_source(0x07)
    assert wait_for(lambda: mock_power(x100) == PowerState.ON) and x100.state.source == 0x03


def test_going_by_watts_an_input_from_standby_waits_until_it_takes_commands(x100):
    """It used to go out 15 s after its draw said on, and was lost. Now the bridge asks about its input until it
    answers, gives it time to settle, and sends the command, once."""
    core, plug = slow_to_take_commands(x100)
    try:
        result = core.submit_and_wait(INPUT)
        assert result["ok"] and result["deferred"]
        assert wait_for(lambda: x100.state.source == 0x07, limit=5)
        on, check, *asked, sent = x100.state.log
        assert (on, check, sent) == ("W 11 00 00", "R 14 03 (silent)", "W 13 01 07")
        assert set(asked[:-1]) == {"R 13 01 (silent)"} and asked[-1] == "R 13 01"  # nothing else, and not once it answered
        assert core._today["outages"] == 0
    finally:
        stop(core, plug)


@pytest.mark.parametrize("started_by", ["the bridge", "its remote"])
@pytest.mark.parametrize("op, done", [
    (INPUT[0], lambda s: s.source == 0x07),
    ({"op": "volume", "value": 33}, lambda s: s.volume == 33),
    ({"op": "volume_delta", "value": 5}, lambda s: s.volume == 25),
    ({"op": "mute", "value": True}, lambda s: s.muted),
    ({"op": "key", "value": 0x92}, lambda s: s.keys == [0x92]),
], ids=["input", "volume", "volume_delta", "mute", "key"])
def test_going_by_watts_a_command_while_it_starts_waits_too(x100, op, done, started_by):
    """It used to go straight out, as its draw said on. It was lost, the caller heard "unreachable", and for want of an
    answer the projector was left alone as after a power cut."""
    core, plug = slow_to_take_commands(x100)
    try:
        if started_by == "the bridge":
            assert core.submit_and_wait(ON)["ok"]
        else:
            press_remote(x100)
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=2)
        assert mock_power(x100) == PowerState.WARMING  # but not yet, really
        result = core.submit_and_wait([op])
        assert result["ok"] and result["deferred"]
        assert wait_for(lambda: done(x100.state), limit=5)
        assert core._today["outages"] == 0 and not core._link_down()
    finally:
        stop(core, plug)


@pytest.mark.parametrize("warmup, asked", [(5.0, ["R 13 01"]), (1.5, [])], ids=["within its warm-up", "after it"])
def test_going_by_watts_a_command_once_it_has_been_on_a_while_goes_straight_out(x100, warmup, asked):
    """The first time it's asked, it answers, as it will have for a while: there's nothing to wait for. After its
    longest warm-up (90 s) it isn't even asked."""
    core, plug = watts_bridge(x100, warmup_seconds=warmup)
    try:
        started_and_settled(core, x100)
        heard = len(x100.state.log)
        result = core.submit_and_wait(INPUT)
        assert result["ok"] and not result["deferred"] and x100.state.source == 0x07
        assert core.submit_and_wait([{"op": "volume", "value": 33}])["ok"]
        assert x100.state.log[heard:] == [*asked, "W 13 01 07", "W 13 2A 21"]  # asked once for each start, at most
    finally:
        stop(core, plug)


def test_an_input_asked_of_a_hung_projector_gets_there_after_its_restart(x100, caplog):
    """The restart takes longer than a command normally waits (2 minutes), so the input used to be given up on just as
    the projector came back. Its time now runs from the start it's waiting for."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100, defer_timeout=2.5)
    try:
        hung(x100)
        result = core.submit_and_wait(INPUT)
        assert result["ok"] and result["deferred"] and result["reason"] == "restarting"
        assert wait_for(lambda: x100.state.source == 0x07, limit=9)
        assert switch.sent == ["off", "on"] and not any(m.startswith("giving up on") for m in said(caplog))
    finally:
        stop(core, plug)


def test_an_input_behind_an_on_that_waits_gets_its_time_too(x100, caplog):
    """The same, when the "on" it needs has to wait out the hold after the last start."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100, start_hold_seconds=4.0, defer_timeout=2.5)
    try:
        on_and_off_again(core, x100, "the bridge")
        result = core.submit_and_wait(INPUT)
        assert result["ok"] and result["deferred"] and result["reason"] == "queued_on_held"
        assert wait_for(lambda: x100.state.source == 0x07, limit=8)
        assert len(writes(x100, "W 13 01")) == 1 and not any(m.startswith("giving up on") for m in said(caplog))
    finally:
        stop(core, plug)


@pytest.mark.parametrize("ops", [OFF, INPUT], ids=["off", "input"])
def test_a_command_from_before_a_power_cut_gets_no_more_time(x100, caplog, ops):
    """Only the bridge's own "on" gives it more. After a cut, the standby that answers as if it were on looks like a
    start too: for 2 more minutes the bridge asked it things every second, for an "off" it would never send."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    x100.state.cold_standby_after_power_up = True
    core = bridge(x100, **dict(POWER_CUT, x100_quirks=True, power_check_seconds=3600, start_hold_seconds=1.5,
                               defer_timeout=1.5, power_up_quiet_seconds=3.0))
    try:
        assert core.submit_and_wait(ON + ops)["deferred"]
        with x100.state.lock:
            x100.state.power_cut()
        assert wait_for(core._link_down, limit=3)
        with x100.state.lock:
            x100.state.power_restored()
        assert wait_for(core._quiet, limit=2) and core.state.power == PowerState.OFF
        core._next_pending_check = core._next_poll + 0.1  # it's read first, as it nearly always is on the Pi
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=4)  # by its answers
        assert mock_power(x100) == PowerState.OFF
        assert wait_for(lambda: not core.pending, limit=1)
        assert any(m.startswith("giving up on deferred") for m in said(caplog))
        assert not [w for w in writes(x100, "W ") if w != "W 11 00 00"]
    finally:
        core.stop()


# ---------------------------------------------------------------------------- a plug that has gone quiet


GONE = dict(plug_stale_seconds=4.0, plug_overdue_seconds=0.8)  # 3 minutes, and 90 s


def test_the_plugs_readings_answer_a_command_for_a_minute_and_a_half():
    """It sends one a minute, and any change at once: that's one missed, and half a minute more."""
    assert 60 < Config().plug_overdue_seconds <= 90 < Config().plug_stale_seconds


@pytest.mark.parametrize("overdue, sent", [(4.0, False), (0.8, True)], ids=["believed for 3 minutes", "for 90 s"])
def test_a_plug_that_has_gone_cant_answer_for_the_projector(x100, overdue, sent):
    """The hazard, when the bridge went by the plug's last reading for 3 minutes (4 s here): it says on, but the
    projector's remote has switched it off since. "On" got "ok", and nothing was sent. Now, once the next reading is
    overdue, the projector is asked first."""
    core, plug = watts_bridge(x100, plug_stale_seconds=4.0, plug_overdue_seconds=overdue)
    try:
        started_and_settled(core, x100)
        plug.sending.clear()
        press_remote(x100)
        time.sleep(1.0)
        heard = len(writes(x100, "W 11 00"))
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: len(writes(x100, "W 11 00")) > heard, limit=1.5) == sent
        assert mock_power(x100) == (PowerState.WARMING if sent else PowerState.OFF)
    finally:
        stop(core, plug)


def test_an_off_or_a_volume_is_carried_out_though_the_plug_missed_the_start(x100):
    """The other way round. "Off" got "ok" and it stayed on, and the volume was refused, as "the projector is off"."""
    core, plug = watts_bridge(x100, **GONE)
    try:
        plug.sending.clear()
        press_remote(x100)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON)
        time.sleep(1.0)
        assert core.state.power == PowerState.OFF  # by the plug's last reading
        assert core.submit_and_wait([{"op": "volume", "value": 7}])["ok"]
        assert wait_for(lambda: x100.state.volume == 7, limit=3)
        assert core.submit_and_wait(OFF)["ok"]
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF, limit=3)
    finally:
        stop(core, plug)


def test_the_bridges_own_questions_wait_longer_and_an_on_from_standby_needs_none(x100):
    """Most likely nobody has touched it, and in standby the questions are the risk. So until a command needs an answer
    that only a reading can give, nothing is asked for 3 minutes, as before."""
    core, plug = watts_bridge(x100, **GONE)
    try:
        plug.sending.clear()
        time.sleep(1.6)  # twice as long as it takes to be overdue
        assert core._by_watts and x100.state.log == []
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log == ["W 11 00 00", "R 14 03 (silent)"]
    finally:
        stop(core, plug)


def test_with_the_plug_gone_an_off_said_twice_asks_nothing(x100):
    """Questions just after it goes off are the ones most suspected of hanging it. The plug's last reading, from before
    the "off", says on. For 90 s (2 s here) the bridge went by its own "off", and then by that: "it didn't go off"."""
    x100.state.hang_if_asked_after_off = 3.0
    core, plug = watts_bridge(x100, **GONE)
    try:
        started_and_settled(core, x100)
        plug.sending.clear()
        assert core.submit_and_wait(OFF)["ok"]
        heard, sent_at = len(x100.state.log), core._sent_off
        for after in (1.0, 2.4):
            time.sleep(max(0.0, sent_at + after - time.monotonic()))
            assert core.submit_and_wait(OFF)["ok"] and core.state.power == PowerState.COOLING
        assert x100.state.log[heard:] == [] and not x100.state.hung
    finally:
        stop(core, plug)


def test_with_the_plug_gone_an_on_after_the_bridges_off_starts_it(x100):
    """It waited for the plug to show standby, until the plug's last reading was taken to mean that the projector hadn't
    gone off. Then the "on" was dropped, as it was "on already"."""
    core, plug = watts_bridge(x100, **GONE)
    try:
        started_and_settled(core, x100)
        plug.sending.clear()
        assert core.submit_and_wait(OFF)["ok"]
        heard = len(writes(x100, "W 11 00"))
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: len(writes(x100, "W 11 00")) == heard + 1, limit=2)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=3) and not core.pending
    finally:
        stop(core, plug)


@pytest.mark.parametrize("when", ["while it starts", "once it's on"])
def test_with_the_plug_gone_the_bridges_own_on_still_counts(x100, when):
    """The plug's last reading, from before the bridge's "on", says standby. Once the hold after the start was over,
    the bridge believed that again: an "off" that had waited was dropped, as it was "in standby already", and a new one
    got "ok", with nothing sent. A second "on" went to a projector that was on."""
    core, plug = watts_bridge(x100, **GONE)
    try:
        plug.sending.clear()
        assert core.submit_and_wait(ON)["ok"]
        if when == "once it's on":
            time.sleep(1.4)  # past the hold
            assert mock_power(x100) == PowerState.ON and core.state.power == PowerState.WARMING
            assert core.submit_and_wait(ON)["ok"] and len(writes(x100, "W 11 00")) == 1
        assert core.submit_and_wait(OFF)["ok"]  # it waits: for the hold, or for the few seconds after it's first seen on
        assert wait_for(lambda: writes(x100, "W 11 01") and mock_power(x100) == PowerState.OFF, limit=3)
        assert not x100.state.hung
    finally:
        stop(core, plug)


@pytest.mark.parametrize("fault", ["lose_acks", "drop_replies"], ids=["the answer is lost", "the off is lost"])
def test_with_the_plug_gone_too_an_off_without_an_answer_is_looked_into(x100, fault):
    """No news from the plug doesn't mean it's still on, if the plug is out of touch."""
    core, plug = lossy(x100, True, **GONE)
    try:
        started_and_settled(core, x100)
        plug.sending.clear()
        fail_next(x100, fault)
        went = fault == "lose_acks"
        assert core.submit_and_wait(OFF)["ok"] == went
        assert mock_power(x100) == (PowerState.OFF if went else PowerState.ON)
        assert core.state.power == (PowerState.COOLING if went else PowerState.ON)
        assert x100.state.log[-1] == ("R 13 01 (silent)" if went else "R 13 01")  # asked once about its input
    finally:
        stop(core, plug)


def test_its_power_isnt_cut_by_a_reading_thats_overdue(x100):
    core, plug, switch = backstop_bridge(x100, **GONE)
    try:
        plug.sending.clear()
        time.sleep(1.0)
        assert core._watts_fresh()
        result = core.submit_and_wait(RESTART)
        assert not result["ok"] and result["reason"] == "restart_unable" and "no recent readings" in result["message"]
        assert switch.sent == [] and x100.state.log == []
    finally:
        stop(core, plug)


def test_an_on_just_after_the_plug_goes_quiet_asks_the_projector_first(x100):
    """The bridge has gone by the plug since it started, so nothing the projector has said tells its standby from the one
    that answers as if it were on. For a while it had no way to tell, and refused the "on". Now it asks."""
    core, plug = watts_bridge(x100)
    try:
        assert core._doubt_on == "the bridge started" and x100.state.log == []
        plug.sending.clear()
        assert wait_for(lambda: x100.state.log == ["R 11 00"], limit=3)  # it looks once a second, and waits for one
        assert core.submit_and_wait(ON)["ok"]
        assert x100.state.log == ["R 11 00", "R 11 00", "R 13 01 (silent)", "R 14 03", "R 14 00",  # it's in standby
                                  "W 11 00 00", "R 14 03 (silent)"]
    finally:
        stop(core, plug)


def test_a_plug_that_goes_quiet_a_second_time_is_noticed_too(x100):
    """The bridge's next look at the projector could be an hour off (X100_POWER_CHECK_SECONDS) by the time the plug was
    back, and until then nothing noticed that it had gone again."""
    core, plug = watts_bridge(x100)
    try:
        for _ in range(3):
            plug.sending.clear()
            assert wait_for(lambda: not core._by_watts, limit=2.5)
            plug.sending.set()
            assert wait_for(lambda: core._by_watts, limit=1)
    finally:
        stop(core, plug)


@pytest.mark.parametrize("doing", ["on", "in standby"])
def test_a_plug_that_goes_quiet_may_have_lost_its_power_with_the_projector(x100, doing):
    """Switched off at the wall, they both go. If the power is just back as the bridge gives up on the plug's readings,
    the projector is booting, and a full reading hangs it. So the bridge starts with the power query alone."""
    booting_x100(x100)
    x100.state.boot_seconds = 2.0  # it gives up from 1 to 2 s after the last reading, as it looks once a second
    core, plug = watts_bridge(x100, power_up_quiet_seconds=2.5)
    try:
        if doing == "on":
            started_and_settled(core, x100)
        plug.sending.clear()
        time.sleep(0.4)
        with x100.state.lock:
            x100.state.power_cut()
        time.sleep(0.4)
        with x100.state.lock:
            x100.state.power_restored()
        assert wait_for(lambda: not core._by_watts, limit=2)
        assert wait_for(lambda: asked_while_booting(x100), limit=1)
        assert wait_for(lambda: not x100.state.booting(), limit=3)
        assert set(asked_while_booting(x100)) == {"R 11 00 (booting)"} and not x100.state.hung
        if doing == "on":  # and the rest once it has had time to boot, to find out what it's doing now
            assert wait_for(lambda: core.state.power == PowerState.OFF, limit=5) and not x100.state.hung
        assert core.submit_and_wait(ON)["ok"]
    finally:
        stop(core, plug)


# ---------------------------------------------------------------------------- an "on" that has to wait


def on_and_off_again(core, srv, started_by):
    """Started, seen on, and switched off by its remote, all within the hold after the start."""
    if started_by == "the bridge":
        assert core.submit_and_wait(ON)["ok"]
    else:
        press_remote(srv)
    assert wait_for(lambda: core.state.power == PowerState.ON and mock_power(srv) == PowerState.ON, limit=4)
    if not core._by_watts:
        time.sleep(0.6)  # past settle_seconds, when a standby reading may be a hiccup as it starts
    press_remote(srv)
    assert wait_for(lambda: core.state.power == PowerState.OFF and mock_power(srv) == PowerState.OFF, limit=3)
    assert core._start_held()


@pytest.mark.parametrize("started_by", ["the bridge", "its remote"])
def test_an_on_after_it_started_and_went_off_again_waits_and_is_sent(x100, caplog, started_by):
    """Found in the simulator on 17 December 2026: within 2 minutes of a start the bridge took "on" for done, as it was
    "starting up", though its remote had switched it off again. It said "ok", and sent nothing."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100, start_hold_seconds=4.0)
    try:
        on_and_off_again(core, x100, started_by)
        held_until, heard = core._started_at + 4.0, len(x100.state.log)
        result = core.submit_and_wait(ON)
        assert result["ok"] and result["deferred"] and result["reason"] == "queued_on_held"
        time.sleep(max(0.0, held_until - 0.2 - time.monotonic()))
        assert x100.state.log[heard:] == []  # not sent within the hold, and nothing asked meanwhile
        assert wait_for(lambda: x100.state.log[heard:heard + 1] == ["W 11 00 00"], limit=2)
        assert time.monotonic() >= held_until
        assert wait_for(lambda: mock_power(x100) == PowerState.ON and core.state.power == PowerState.ON, limit=4)
        assert not core.pending and x100.state.log[heard:].count("W 11 00 00") == 1
        assert any("until 4 s after the projector started" in m for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def test_without_the_plug_an_on_that_waits_is_sent_too_and_asks_nothing_extra(x100, caplog):
    """Questions just after it goes off are what seemed to hang it in standby, so waiting mustn't add any. And once it
    has been on and gone off, a standby reading soon after the bridge's "on" no longer means it's still starting: that
    began the hold again at each reading, and "on" was taken for done."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, start_hold_seconds=7.0, warmup_seconds=7.0, fast_poll_window=0, poll_interval=0.3)
    try:
        on_and_off_again(core, x100, "the bridge")
        core.cfg.poll_interval = 30  # after one more poll, any question would be the waiting "on"'s doing
        time.sleep(0.8)
        held_until, heard = core._started_at + 7.0, len(x100.state.log)
        result = core.submit_and_wait(ON)
        assert result["ok"] and result["deferred"] and result["reason"] == "queued_on_held"
        asked = len(x100.state.log)  # the command's own reading, if it needed one
        time.sleep(max(0.0, held_until - 0.2 - time.monotonic()))
        assert set(x100.state.log[asked:]) <= {"R 11 00"}  # the power check, as ever in standby, and nothing else
        assert not any("OFF -> WARMING (reading OFF" in m for m in power_changes(caplog))
        assert wait_for(lambda: writes_since(x100, heard) == ["W 11 00 00"], limit=2)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        core.stop()


def writes_since(srv, at):
    return [entry for entry in srv.state.log[at:] if entry.startswith("W ")]


def test_without_the_plug_an_on_before_the_bridge_notices_it_went_off_is_sent_too(x100, caplog):
    """The same fault without the plug, whenever it started: the first standby reading after on isn't believed until a
    second agrees, and until then "on" was taken for done. Now it waits for that second reading."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, start_hold_seconds=0.5, fast_poll_window=0)  # it polls every 30 s
    try:
        started_and_settled(core, x100)
        press_remote(x100)
        assert wait_for(lambda: mock_power(x100) == PowerState.OFF)
        assert core.state.power == PowerState.ON  # it hasn't noticed
        heard = len(x100.state.log)
        result = core.submit_and_wait(ON)
        assert result["ok"] and result["deferred"] and "reason" not in result  # "in a few seconds"
        assert wait_for(lambda: writes_since(x100, heard) == ["W 11 00 00"], limit=2)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
    finally:
        core.stop()


def test_without_the_plug_a_slow_answer_while_its_on_gets_no_on(x100, caplog):
    """The other way round: it's on, and only slow to answer about its input (2 November 2026)."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core = bridge(x100, start_hold_seconds=0.5, fast_poll_window=0)
    try:
        started_and_settled(core, x100)
        heard = len(x100.state.log)
        with x100.state.lock:
            x100.state.drop_input_replies = 1
        assert core.submit_and_wait(ON)["ok"]
        assert wait_for(lambda: not core.pending, limit=2)
        time.sleep(0.5)
        assert not writes_since(x100, heard) and core.state.power == mock_power(x100) == PowerState.ON
        assert any(m.startswith("dropping the waiting 'on': the projector is on already") for m in said(caplog))
    finally:
        core.stop()


def test_an_on_that_waits_is_dropped_once_it_has_come_on(x100, caplog):
    """The hazard of waiting: left in the queue, it would switch the projector on again after its next "off"."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug = watts_bridge(x100, start_hold_seconds=4.0)
    try:
        on_and_off_again(core, x100, "the bridge")
        heard = len(x100.state.log)
        assert core.submit_and_wait(ON)["reason"] == "queued_on_held"
        press_remote(x100)  # on, by its remote, before the wait is over
        assert wait_for(lambda: core.state.power == PowerState.ON, limit=4)
        assert wait_for(lambda: any(m.startswith("dropping the waiting 'on': the projector is on already")
                                    for m in said(caplog)), limit=1)
        assert not core.pending
        press_remote(x100)  # and off again
        assert wait_for(lambda: core.state.power == PowerState.OFF, limit=3)
        time.sleep(max(0.0, core._started_at + 4.5 - time.monotonic()) if core._started_at else 4.5)
        assert not writes_since(x100, heard) and mock_power(x100) == PowerState.OFF
    finally:
        plug.stop()
        core.stop()


def test_off_calls_off_an_on_that_waits(x100):
    core, plug = watts_bridge(x100, start_hold_seconds=3.5)
    try:
        on_and_off_again(core, x100, "the bridge")
        held_until, heard = core._started_at + 3.5, len(x100.state.log)
        assert core.submit_and_wait(ON)["reason"] == "queued_on_held"
        off = core.submit_and_wait(OFF)
        assert off["ok"] and not off["deferred"] and not core.pending
        time.sleep(max(0.0, held_until + 0.5 - time.monotonic()))
        assert not writes_since(x100, heard) and mock_power(x100) == PowerState.OFF
    finally:
        plug.stop()
        core.stop()


# ---------------------------------------------------------------------------- the backstop: a restart at the wall

BACKSTOP = dict(WATTS, plug_backstop=True, plug_cause_seconds=1.0, backstop_off_seconds=0.3, backstop_calm_seconds=0.5,
                backstop_switch_seconds=0.5, backstop_power_back_seconds=3.0, backstop_wait_seconds=4.0)
RESTART = [{"op": "restart"}]


class FakeSwitch:
    """The plug's MQTT control, on the simulator's mains: "off" cuts its power and "on" brings it back, as the real
    plug does. FakePlug then reports it. ``works=False``: a plug that takes no notice (its MQTT control off, say).
    ``after_power_back``: called as its power comes back (to hang it again, say)."""

    def __init__(self, srv, works=True, signed_in=True, after_power_back=None):
        self.srv, self.works, self.signed_in, self.after_power_back = srv, works, signed_in, after_power_back
        self.sent = []

    def can_switch(self):
        return self.signed_in

    def switch(self, on):
        if not self.signed_in:
            return False
        self.sent.append("on" if on else "off")
        if self.works:
            with self.srv.state.lock:
                if not on:
                    self.srv.state.power_cut()
                elif not self.srv.state.powered:
                    self.srv.state.power_restored()
                    if self.after_power_back is not None:
                        self.after_power_back(self.srv.state)
        return True


def backstop_bridge(srv, switch=None, **overrides):
    """A bridge with the backstop, going by the plug's watts, and settled: past the time its rules want the projector's
    draw to have been at standby before they let it cut the power."""
    switch = switch if switch is not None else FakeSwitch(srv)
    core, plug = watts_bridge(srv, plug_switch=switch, **dict(BACKSTOP, **overrides))
    time.sleep(0.6)
    return core, plug, switch


def hung(srv):
    with srv.state.lock:
        srv.state.hung = True  # in standby, it acknowledges "on" without starting


def asked_while_booting(srv):
    return [entry for entry in srv.state.log if entry.endswith("(booting)")]


def test_a_restart_at_the_wall_hangs_it_if_its_asked_things_as_it_boots(x100):
    """The hazard the backstop's wait is for: switched off and on at the wall, as the backstop does, it hangs again
    if it's asked anything but the power query while it boots."""
    booting_x100(x100)
    hung(x100)
    switch = FakeSwitch(x100)
    switch.switch(False)
    switch.switch(True)
    assert not x100.state.hung  # the power-cycle cleared the hang...
    reading = driver(x100).power_reading()  # ...but a reading at once, as a bridge without its wait would take
    assert reading.state == PowerState.WARMING and x100.state.hung and asked_while_booting(x100)


def test_the_backstop_restarts_a_hung_projector_at_the_wall_and_switches_it_on(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        result = core.submit_and_wait(ON)
        assert result["ok"] and result["deferred"] and result["reason"] == "restarting"  # said at once
        assert switch.sent == []  # not yet: its draw must show no change first (1 s here, 10 s on the Pi)
        assert wait_for(lambda: switch.sent == ["off"], limit=3)
        assert wait_for(lambda: switch.sent == ["off", "on"], limit=2)
        assert wait_for(lambda: mock_power(x100) in (PowerState.WARMING, PowerState.ON), limit=5)
        assert wait_for(lambda: core._bs_state == "", limit=2)
        assert not x100.state.hung and asked_while_booting(x100) == []  # nothing asked until the wait was over
        lines = said(caplog)
        assert any(m.startswith("plug: no change in its draw in the 1 s after the bridge's 'on'") for m in lines)
        assert any(m.startswith("backstop: the projector is hung (volume still answered 0 s after the bridge's 'on', "
                                "and its draw showed no change by 1 s): switching its plug off for 0 s") for m in lines)
        assert any(m.startswith("backstop: switching its plug back on") for m in lines)
        assert any(m.startswith("backstop: done: the projector has started") for m in lines)
        assert any(m.startswith("standby period: ") and "(the bridge's backstop switched its plug off and on)" in m
                   and m.endswith("ended by the bridge's 'on': it started") for m in lines)
        assert (core._today["restarts"], core._today["restarts that worked"]) == (1, 1)
        core._summarise()
        assert ", 1 restarts at the wall (1 worked)" in said(caplog)[-1]
    finally:
        plug.stop()
        core.stop()


def test_asked_to_restart_it_in_standby_it_restarts_it_and_switches_it_on(x100):
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100)
    try:
        result = core.submit_and_wait(RESTART)
        assert result["ok"] and result["deferred"] and result["reason"] == "restart"
        assert switch.sent == ["off"]  # at once: there's no hang to wait for
        assert wait_for(lambda: mock_power(x100) in (PowerState.WARMING, PowerState.ON), limit=5)
        assert switch.sent == ["off", "on"] and asked_while_booting(x100) == [] and not x100.state.hung
    finally:
        plug.stop()
        core.stop()


def test_the_plug_can_cut_a_projector_thats_on_so_the_backstop_wont(x100):
    """The plug's "off" reaches the projector whatever it's doing: mid-film, it's the wall switch. So the backstop
    never cuts it while it draws more than standby, or just after a start or an "off" its draw showed."""
    switch = FakeSwitch(x100)
    core, plug, _ = backstop_bridge(x100, switch)
    try:
        started_and_settled(core, x100)
        refused = core.submit_and_wait(RESTART)
        assert not refused["ok"] and refused["reason"] == "restart_on" and "152 W" in refused["message"]
        assert switch.sent == [] and mock_power(x100) == PowerState.ON
        time.sleep(0.5)
        assert core.submit_and_wait(OFF)["ok"]
        assert wait_for(lambda: core._plug_off_at is not None, limit=2)  # its draw showed the "off"
        assert core.submit_and_wait(RESTART)["reason"] == "restart_soon"
        assert switch.sent == []  # not until the 2 minutes after the "off" are up (1 s here): see below
        time.sleep(max(0.0, core._plug_off_at + 0.8 - time.monotonic()))
        assert switch.sent == [] and x100.state.powered
        assert wait_for(lambda: switch.sent == ["off"], limit=2)
        assert not x100.state.powered  # and what that does: the projector loses its power, as it would have mid-film
    finally:
        plug.stop()
        core.stop()


def test_an_on_its_draw_reacted_to_isnt_taken_for_a_hang(x100, caplog):
    """Volume still answering 2 s after "on" isn't enough: a start, or a press of its remote, shows in its draw within
    seconds. If the draw changes before the cut, the backstop leaves it alone."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        plug.draw[PowerState.OFF] = 7.5  # the dip as it starts, though its volume still answers
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: core._bs_state == "", limit=3)
        time.sleep(1.2)  # past when it would have cut
        assert switch.sent == []
        assert any(m.startswith("backstop: its draw changed after the bridge's 'on' after all: not cutting its power")
                   for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def just_gone_off(core, srv):
    """Started, past the hold after its start, and then switched off by its remote, as its draw shows."""
    started_and_settled(core, srv)
    time.sleep(max(0.0, core._plug_start_at + core.cfg.start_hold_seconds + 0.1 - time.monotonic()))
    press_remote(srv)
    assert wait_for(lambda: core._plug_off_at is not None and core.state.power == PowerState.OFF, limit=3)


def test_a_hang_just_after_an_off_is_restarted_once_the_2_minutes_are_up(x100, caplog):
    """On 17 December 2026 an "on" 72 s after an "off" hung it. The backstop may not cut its power within 2 minutes of
    an "off", so it refused, twice, and Nick had to ask a third time. Now it says it will, and waits them out."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.5)
    try:
        just_gone_off(core, x100)
        went_off = core._plug_off_at
        hung(x100)
        result = core.submit_and_wait(ON)
        assert result["ok"] and result["deferred"] and result["reason"] == "restarting_soon"  # said at once
        assert wait_for(lambda: core._bs_state == "waiting", limit=2)  # its draw showed no change: it's hung
        assert switch.sent == []
        assert wait_for(lambda: switch.sent == ["off"], limit=3)
        assert time.monotonic() - went_off >= 2.5  # 2 minutes on the Pi
        assert wait_for(lambda: mock_power(x100) in (PowerState.WARMING, PowerState.ON), limit=5)
        assert wait_for(lambda: core._bs_state == "", limit=2)
        assert switch.sent == ["off", "on"] and not x100.state.hung and asked_while_booting(x100) == []
        lines = said(caplog)
        assert any(m.startswith("backstop: the projector is hung (") and "but its draw showed it went off" in m
                   and "waiting until" in m for m in lines)
        assert any(m.startswith("backstop: the wait is over: switching its plug off") for m in lines)
        assert any(m.startswith("backstop: done: the projector has started") for m in lines)
    finally:
        plug.stop()
        core.stop()


def test_a_restart_that_waits_is_called_off_if_it_starts_meanwhile(x100, caplog):
    """The hazard of waiting: someone gives up and uses the remote. A restart that only watched the clock would cut
    the power of a projector that's on."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.0)
    try:
        just_gone_off(core, x100)
        result = core.submit_and_wait(RESTART)
        assert result["ok"] and result["deferred"] and result["reason"] == "restart_soon"
        press_remote(x100)
        assert wait_for(lambda: core._bs_state == "", limit=1)  # at once, not when the wait is over
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=3)
        time.sleep(max(0.0, core._plug_off_at + 2.5 - time.monotonic()))
        assert switch.sent == [] and mock_power(x100) == PowerState.ON
        assert any(m.startswith("backstop: it has started meanwhile") for m in said(caplog))
        switch.switch(False)  # and what the clock alone would have done
        assert not x100.state.powered
    finally:
        plug.stop()
        core.stop()


def test_while_a_restart_waits_on_gets_the_same_answer_and_off_calls_it_off(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.0)
    try:
        just_gone_off(core, x100)
        ons = len(writes(x100, "W 11 00 00"))
        for ops in (RESTART, ON, RESTART):  # it will come on after the restart anyway, so no "on" goes out now
            result = core.submit_and_wait(ops)
            assert result["ok"] and result["deferred"] and result["reason"] == "restart_soon"
        busy = core.submit_and_wait([{"op": "input", "value": "HDMI 1"}])  # this would switch it on first
        assert not busy["ok"] and busy["reason"] == "restart_busy"
        assert len(writes(x100, "W 11 00 00")) == ons
        off = core.submit_and_wait(OFF)
        assert off["ok"] and not off["deferred"] and "reason" not in off and core._bs_state == ""
        time.sleep(max(0.0, core._plug_off_at + 2.5 - time.monotonic()))
        assert switch.sent == [] and mock_power(x100) == PowerState.OFF
        assert any(m.startswith("backstop: 'off' asked: not cutting its power") for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def test_a_restart_asked_for_takes_over_from_an_on_that_waits(x100):
    """It's switched on after the restart, so an "on" still in the queue would be one too many."""
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=3.0)
    try:
        on_and_off_again(core, x100, "the bridge")
        ons = len(writes(x100, "W 11 00 00"))
        assert core.submit_and_wait(ON)["reason"] == "queued_on_held"
        assert core.submit_and_wait(RESTART)["reason"] == "restart_soon"
        assert not core.pending
        assert wait_for(lambda: switch.sent == ["off", "on"], limit=5)
        assert wait_for(lambda: mock_power(x100) == PowerState.ON and core._bs_state == "", limit=5)
        assert len(writes(x100, "W 11 00 00")) == ons + 1
    finally:
        plug.stop()
        core.stop()


def test_a_restart_that_waits_is_called_off_by_a_power_cut(x100, caplog):
    """Someone presses the plug's button instead. That's the restart done: a second cut would come as it boots."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.0)
    try:
        just_gone_off(core, x100)
        assert core.submit_and_wait(RESTART)["reason"] == "restart_soon"
        with x100.state.lock:
            x100.state.power_cut()
        assert wait_for(lambda: core._bs_state == "", limit=1)
        with x100.state.lock:
            x100.state.power_restored()
        time.sleep(max(0.0, core._plug_off_at + 2.5 - time.monotonic()))
        assert switch.sent == [] and x100.state.powered and asked_while_booting(x100) == []
        assert any(m.startswith("backstop: its power was cut meanwhile, by something else") for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


@pytest.mark.parametrize("back_in_time", [True, False])
def test_a_restart_that_waits_needs_fresh_readings_and_doesnt_wait_for_ever(x100, caplog, back_in_time):
    """The plug drops out of touch now and then, for seconds. If its readings aren't back soon after the 2 minutes, it
    gives up, and says so at the next command: a cut long after it was asked for would take everyone by surprise."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.0, backstop_wait_seconds=3.0)
    try:
        just_gone_off(core, x100)
        assert core.submit_and_wait(RESTART)["reason"] == "restart_soon"
        plug.sending.clear()  # 1 s without one counts as stale here (3 minutes on the Pi)
        time.sleep(max(0.0, core._plug_off_at + 2.4 - time.monotonic()))
        assert switch.sent == [] and core._bs_state == "waiting"  # the wait is over, but it can't see what it draws
        if back_in_time:
            plug.sending.set()
            assert wait_for(lambda: switch.sent == ["off"], limit=1)
            return
        assert wait_for(lambda: core._bs_state == "", limit=2)
        plug.sending.set()
        assert wait_for(core._watts_fresh, limit=2)
        assert any(m.startswith("backstop: gave up waiting to restart it: there are no recent readings from the plug")
                   for m in said(caplog))
        told = core.submit_and_wait(OFF)
        assert told["ok"] and told["reason"] == "restart_unable"
        time.sleep(0.5)
        assert switch.sent == []
    finally:
        plug.stop()
        core.stop()


def test_a_restart_that_waits_holds_off_while_its_draw_is_changing(x100, monkeypatch):
    """A dip may be a start, seconds before its draw rises, so it's no time to cut its power. Some dips come to nothing
    (minutes after 4 of 8 "off"s in November 2026): once it's clear this is one of those, the restart goes ahead."""
    monkeypatch.setattr("x100_bridge.plugwatch.REACTED_SECONDS", 1.5)  # how long that takes: 20 s on the Pi
    core, plug, switch = backstop_bridge(x100, start_hold_seconds=2.0)
    try:
        just_gone_off(core, x100)
        assert core.submit_and_wait(RESTART)["reason"] == "restart_soon"
        time.sleep(max(0.0, core._plug_off_at + 1.5 - time.monotonic()))
        plug.draw[PowerState.OFF] = 9.5
        time.sleep(max(0.0, core._plug_off_at + 2.5 - time.monotonic()))
        assert core._plug_watch.phase == "starting" and core._bs_state == "waiting" and switch.sent == []
        assert wait_for(lambda: switch.sent == ["off"], limit=2)
        assert core._today["plug step"] == 1
    finally:
        plug.stop()
        core.stop()


def test_asked_to_restart_it_while_its_draw_is_changing_it_doesnt_promise_to(x100):
    """Something has just reached it, its remote say: most likely it's starting, so there'd be nothing to restart."""
    core, plug, switch = backstop_bridge(x100)
    try:
        plug.draw[PowerState.OFF] = 7.5  # the dip as it starts
        assert wait_for(lambda: core._plug_watch.phase == "starting", limit=1)
        refused = core.submit_and_wait(RESTART)
        assert not refused["ok"] and refused["reason"] == "restart_wait" and "is changing" in refused["message"]
        assert core._bs_state == "" and switch.sent == []
    finally:
        plug.stop()
        core.stop()


def test_without_fresh_readings_from_the_plug_a_hang_isnt_cut(x100):
    """Without readings, its draw can't show whether it reacted to the "on", or whether it's on."""
    core, plug, switch = backstop_bridge(x100)
    try:
        plug.sending.clear()
        assert wait_for(lambda: not core._watts_fresh(), limit=3)
        hung(x100)
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"
        refused = core.submit_and_wait(RESTART)
        assert not refused["ok"] and refused["reason"] == "restart_unable"
        time.sleep(1.5)
        assert switch.sent == []
    finally:
        plug.stop()
        core.stop()


def test_readings_that_stop_before_the_cut_call_it_off(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        plug.sending.clear()  # 1 s without one counts as stale here (3 minutes on the Pi)
        assert wait_for(lambda: core._bs_state == "", limit=3)
        assert switch.sent == []
        assert any(m.startswith("backstop: not cutting its power after all: there are no recent readings from the plug")
                   for m in said(caplog))
        plug.sending.set()
        assert wait_for(core._watts_fresh, limit=2)
        told = core.submit_and_wait(OFF)  # the next command hears of it
        assert told["ok"] and told["reason"] == "restart_unable"
        time.sleep(1.0)  # past the hold after the bridge's "on" (1 s here, 2 minutes on the Pi)
        assert core.submit_and_wait(ON)["reason"] == "restarting"  # with readings again, this hang may be cut
        assert wait_for(lambda: switch.sent == ["off"], limit=3)
    finally:
        plug.stop()
        core.stop()


def test_a_projector_that_hangs_again_after_a_restart_is_restarted_only_once(x100, caplog):
    """The hazard: a projector whose hang outlasts a power-cycle would be cut again at every "on". The backstop cuts
    it once per hang: if the "on" after the restart hangs too, it stops, and says so."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    switch = FakeSwitch(x100, after_power_back=lambda state: setattr(state, "hung", True))
    core, plug, _ = backstop_bridge(x100, switch)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: switch.sent == ["off", "on"], limit=3)
        assert wait_for(lambda: core._bs_state == "" and core._bs_paused != "", limit=5)  # its "on" hung it again
        assert x100.state.hung and writes(x100, "W 11 00 00")  # the "on" went, after the wait
        assert any(m.startswith("backstop: the 'on' after the restart didn't start it either") for m in said(caplog))
        first = core.submit_and_wait(ON)  # within 2 minutes of its "on" (1 s here): no "on" is sent, but the news
        assert not first["ok"] and first["reason"] == "restart_failed"
        time.sleep(1.0)  # past that hold
        again = core.submit_and_wait(ON)
        assert not again["ok"] and again["reason"] == "hung_again"
        time.sleep(1.5)
        assert switch.sent == ["off", "on"]  # no second restart by itself
        assert core.submit_and_wait(RESTART)["reason"] == "restart"  # asking still works
        assert wait_for(lambda: switch.sent == ["off", "on", "off", "on"], limit=3)
    finally:
        plug.stop()
        core.stop()


def test_the_news_of_a_restart_that_didnt_help_comes_with_the_next_command(x100):
    switch = FakeSwitch(x100, after_power_back=lambda state: setattr(state, "hung", True))
    core, plug, _ = backstop_bridge(x100, switch)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: core._bs_state == "" and core._bs_paused != "", limit=6)
        told = core.submit_and_wait(OFF)  # ok: it's in standby. But the restart didn't help
        assert told["ok"] and told["reason"] == "restart_failed"
        assert "reason" not in core.submit_and_wait(OFF)  # once
        with x100.state.lock:
            x100.state.power_cut()
            x100.state.power_restored()  # its remote, say, after a power-cycle at the wall
            x100.state.turn_on()
        # it has started: it may restart it by itself again. Its draw shows that once its boot is over: 5 s after
        # its power came back, which is all the plug's readings can tell.
        assert wait_for(lambda: core._bs_paused == "", limit=8)
    finally:
        plug.stop()
        core.stop()


def test_after_a_restart_the_standby_that_looks_on_gets_its_on_too(x100, caplog):
    """On 7 December 2026 the first restart asked for ("restart the projector") came back in the standby that
    answers as if it were on, and the backstop sent no "on": it didn't know a serial "on" was safe from there, so
    there was no picture. Three traces since have shown it is, once 61 s after its power came back, as here."""
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    x100.state.cold_standby_after_power_up = True
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: switch.sent == ["off", "on"], limit=3)
        assert wait_for(lambda: core._bs_state == "", limit=5)
        assert len(writes(x100, "W 11 00 00")) == 2  # the one it hung at, and the one after the restart
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=4)
        assert not x100.state.hung and asked_while_booting(x100) == [] and core._doubt_on == ""
        lines = said(caplog)
        assert any(m.startswith("backstop: done: the projector has started (") for m in lines)
        assert not any("the bridge didn't start it" in m for m in lines)  # no start by its remote that never was
        assert any(m.startswith("standby period: ") and "(the bridge's backstop switched its plug off and on)" in m
                   and m.endswith("ended by the bridge's 'on': it started") for m in lines)
        assert (core._today["restarts"], core._today["restarts that worked"]) == (1, 1)
    finally:
        plug.stop()
        core.stop()


def test_asked_to_restart_it_the_standby_that_looks_on_gets_its_on_too(x100):
    """As on 7 December 2026: "restart the projector" in standby, and it came back in that standby."""
    booting_x100(x100)
    x100.state.cold_standby_after_power_up = True
    core, plug, switch = backstop_bridge(x100)
    try:
        result = core.submit_and_wait(RESTART)
        assert result["ok"] and result["deferred"] and result["reason"] == "restart"
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=6)
        assert switch.sent == ["off", "on"] and len(writes(x100, "W 11 00 00")) == 1
        assert not x100.state.hung and asked_while_booting(x100) == []
    finally:
        plug.stop()
        core.stop()


def test_a_plug_that_doesnt_switch_off_when_told_is_given_up_on(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    switch = FakeSwitch(x100, works=False)  # its MQTT control off, say, or the login may not publish
    core, plug, _ = backstop_bridge(x100, switch)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: switch.sent == ["off"], limit=3)
        assert wait_for(lambda: core._bs_state == "", limit=2)  # after 0.5 s here (10 s on the Pi)
        assert any(m.startswith("backstop: gave up: the plug didn't switch off") for m in said(caplog))
        told = core.submit_and_wait(ON)  # still hung: and now it says why there was no restart
        assert not told["ok"] and told["reason"] == "restart_unable"
        time.sleep(1.0)  # past the hold after that "on" (1 s here, 2 minutes on the Pi)
        again = core.submit_and_wait(ON)
        assert not again["ok"] and again["reason"] == "hung_again"  # and it doesn't promise one again
        assert switch.sent == ["off"]
    finally:
        plug.stop()
        core.stop()


def test_while_it_restarts_commands_wait_and_off_means_no_on_afterwards(x100, caplog):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: core._bs_state == "off", limit=3)  # its power is off
        heard = len(x100.state.log)
        busy = core.submit_and_wait(ON)
        assert not busy["ok"] and busy["reason"] == "restart_busy"
        assert core.submit_and_wait(RESTART)["reason"] == "restart_busy"
        off = core.submit_and_wait(OFF)
        assert off["ok"] and not off["deferred"] and "reason" not in off
        assert wait_for(lambda: core._bs_state == "", limit=5)
        time.sleep(0.3)
        assert asked_while_booting(x100) == [] and mock_power(x100) == PowerState.OFF
        assert not any(e.startswith("W 11 00") for e in x100.state.log[heard:])  # no "on", after the wait or before
        assert any(m.startswith("backstop: done: its power is back, and it has had time to boot. As 'off' was asked")
                   for m in said(caplog))
    finally:
        plug.stop()
        core.stop()


def test_without_the_backstop_a_hang_is_left_as_it_was(x100):
    """X100_PLUG_BACKSTOP is off unless it's set: a hang gets today's answer, and "restart" can't be done."""
    switch = FakeSwitch(x100)
    core, plug, _ = backstop_bridge(x100, switch, plug_backstop=False)
    try:
        hung(x100)
        result = core.submit_and_wait(ON)
        assert not result["ok"] and result["reason"] == "not_started"
        refused = core.submit_and_wait(RESTART)
        assert not refused["ok"] and refused["reason"] == "restart_unable"
        time.sleep(1.5)
        assert switch.sent == [] and x100.state.hung
    finally:
        plug.stop()
        core.stop()


def test_a_bridge_restarted_as_the_projector_boots_after_a_restart_used_to_hang_it(x100):
    """The hazard: a bridge that starts afresh while the projector boots reads it at once, which hangs it. One that
    goes by the plug doesn't any more (test_a_bridge_that_starts_asks_a_sleeping_projector_nothing), but one that hears
    nothing from the plug still would."""
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100)
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: core._bs_state == "booting", limit=3)  # its power has just come back
    finally:
        plug.stop()
        core.stop()  # say it's restarted for a new build, or after a crash
    fresh = bridge(x100, expect=PowerState.WARMING, x100_quirks=True, **POWER_CUT)  # it knows nothing of the restart
    fresh.stop()
    assert x100.state.hung and asked_while_booting(x100)


@pytest.mark.parametrize("stopped_while", ["off", "booting"])
def test_a_bridge_restarted_in_the_middle_of_a_restart_finishes_it_safely(x100, tmp_path, caplog, stopped_while):
    caplog.set_level(logging.INFO, logger="x100.bridge")
    booting_x100(x100)
    core, plug, switch = backstop_bridge(x100, state_dir=str(tmp_path))
    try:
        hung(x100)
        assert core.submit_and_wait(ON)["reason"] == "restarting"
        assert wait_for(lambda: core._bs_state == stopped_while, limit=3)
    finally:
        plug.stop()
        core.stop()
    assert (tmp_path / "backstop.json").exists()
    again = BridgeCore(Config(**dict(SCALED, **BACKSTOP, state_dir=str(tmp_path))), driver(x100), make_inputs(),
                       publish=lambda doc: None, plug_switch=switch)
    again.start()
    plug = FakePlug(x100, again)
    try:
        assert wait_for(lambda: mock_power(x100) in (PowerState.WARMING, PowerState.ON), limit=6)
        assert not x100.state.hung and asked_while_booting(x100) == []
        assert switch.sent == ["off", "on"]  # back on once, by whichever bridge
        assert wait_for(lambda: again._bs_state == "" and not (tmp_path / "backstop.json").exists(), limit=2)
        assert any(m.startswith("backstop: the bridge was restarting the projector at the wall when it stopped")
                   for m in said(caplog))
    finally:
        plug.stop()
        again.stop()


# ---------------------------------------------------------------------------- a command whose caller has given up


@contextmanager
def kept_busy(core):
    """The bridge's loop held up in a poll, as by a projector that's slow to answer: it gets to nothing else until
    this is over."""
    held, carry_on = threading.Event(), threading.Event()
    real = core.poll

    def slow():
        held.set()
        carry_on.wait(10)
        core.poll = real
        real()

    core.poll = slow
    for _ in range(100):  # a poll that was under way sets the time of the next one as it ends
        core._next_poll = 0.0
        if held.wait(0.05):
            break
    assert held.is_set()
    try:
        yield
    finally:
        carry_on.set()


def its_remote_starts_it(srv):
    with srv.state.lock:
        srv.state.turn_on()
    assert mock_power(srv) == PowerState.WARMING


def test_an_on_that_goes_out_late_can_hang_it(x100):
    """The hazard. The bridge is busy, so an "on" waits its turn. Its caller is told that it failed, and starts the
    projector with its remote instead. Then the bridge gets to the "on" and sends it, as it last saw the projector in
    standby: a second "on" as it starts, which may hang it (not seen in any trace: MockState.hang_if_on_while_starting).
    So it was for the local API's callers up to December 2026. Here it's sent as from MQTT, which has nobody waiting."""
    x100.state.hang_if_on_while_starting = True
    core = bridge(x100)
    try:
        with kept_busy(core):
            core.submit({"id": "late", "ops": ON})
            its_remote_starts_it(x100)
        assert wait_for(lambda: x100.state.hung, limit=3) and len(writes(x100, "W 11 00")) == 1
    finally:
        core.stop()


@pytest.mark.parametrize("value", ["ON", "OFF"])
def test_a_command_reported_as_failed_never_goes_out_later(x100, caplog, value):
    x100.state.hang_if_on_while_starting = True
    x100.state.power = before = PowerState.OFF if value == "ON" else PowerState.ON
    core = bridge(x100, expect=before)
    try:
        with kept_busy(core):
            with pytest.raises(TimeoutError, match="so it has dropped it: nothing was sent"):
                core.submit_and_wait([{"op": "power", "value": value}], timeout=0.3)
            if value == "ON":
                its_remote_starts_it(x100)
        assert wait_for(lambda: "its caller had given up by then" in caplog.text, limit=3)
        carries_on = core.submit_and_wait([{"op": "input", "value": "no such input"}])
        assert carries_on["code"] == "INVALID_VALUE" and core._waiters == {}
        assert wait_for(lambda: mock_power(x100) == PowerState.ON, limit=3)  # started by its remote, or never off
        assert writes(x100, "W") == [] and not x100.state.hung
    finally:
        core.stop()


def test_a_command_begun_as_its_time_runs_out_is_answered_with_what_came_of_it(x100):
    """It's too late to drop, so its caller waits a little longer, rather than hear that it failed when it hasn't."""
    core = bridge(x100)
    real = core.proj.power_on
    core.proj.power_on = lambda: (time.sleep(1.0), real())
    try:
        started = time.monotonic()
        result = core.submit_and_wait(ON, timeout=0.9)
        assert result["ok"] and time.monotonic() - started > 0.9
        assert mock_power(x100) in (PowerState.WARMING, PowerState.ON) and core._waiters == {}
    finally:
        core.stop()
