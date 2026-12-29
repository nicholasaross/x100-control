"""x100ctl learn-inputs, against the simulated projector: each input is chosen on its remote, and its code read back."""

import pytest

from x100 import cli
from x100.inputs import InputMap, default_inputs
from x100.mock import MockServer
from x100.protocol import PowerState


@pytest.fixture
def learn(tmp_path, monkeypatch, capsys):
    """Runs it from HDMI 1, with a (code, typed) for each time it asks: the input the remote chose by then, if any,
    and what was typed. Returns the codes it saved ({} if it saved nothing), and what it printed."""
    def run(only, *steps):
        with MockServer() as srv:
            srv.state.power, srv.state.source = PowerState.ON, 0x03
            todo = iter(steps)

            def answer(prompt):
                print(prompt)
                code, typed = next(todo)
                srv.state.source = srv.state.source if code is None else code
                return typed

            monkeypatch.setattr("builtins.input", answer)
            saved = tmp_path / "inputs.json"
            assert cli.main(["--yes", "--host", "127.0.0.1", "--port", str(srv.port), "--inputs", str(saved),
                             "learn-inputs", "--settle", "0", "--only", *only]) == 0
            assert next(todo, None) is None  # it asked as often as expected
        codes = {d.alexa: d.code for d in InputMap.load(str(saved)).defs} if saved.exists() else {}
        return codes, capsys.readouterr().out
    return run


def test_the_x100_4ks_own_hdmi_codes_are_built_in():
    """Read from Nick's on 29 December 2026, chosen with its remote."""
    assert {d.alexa: d.code for d in default_inputs() if d.alexa.startswith("HDMI")} == \
        {"HDMI 1": 0x03, "HDMI 2": 0x07, "HDMI 3": 0x09, "HDMI 4": 0x0E}


def test_it_reads_each_inputs_code(learn):
    codes, said = learn(["INPUT 1", "MEDIA PLAYER"], (0x00, ""), (0x1A, ""))
    assert (codes["INPUT 1"], codes["MEDIA PLAYER"], codes["HDMI 1"]) == (0x00, 0x1A, 0x03)
    assert "INPUT 1 = 0x00" in said and "MEDIA PLAYER = 0x1A" in said


def test_an_input_that_hasnt_switched_yet_doesnt_lose_its_code(learn):
    """Enter too soon, or the projector went back to an input with a picture: that took HDMI 1's code away from it."""
    codes, said = learn(["INPUT 1"], (None, ""), (0x00, ""))
    assert "it says it's on HDMI 1 (0x03)" in said
    assert (codes["HDMI 1"], codes["INPUT 1"]) == (0x03, 0x00)


def test_giving_up_on_one_saves_nothing(learn):
    assert learn(["INPUT 1"], (None, ""), (None, "s"))[0] == {}


def test_a_code_can_be_moved_if_the_map_is_wrong(learn):
    codes, _ = learn(["HDMI 3"], (0x07, ""), (None, "m"))
    assert (codes["HDMI 2"], codes["HDMI 3"]) == (None, 0x07)
