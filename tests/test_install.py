"""deploy/install.sh needs root, the network and systemd, so it isn't run here. But two parts of it are, as they
stand in the script: what an upgrade keeps, and what the installer tells you to do next."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
INSTALL = (DEPLOY / "install.sh").read_text()


def run(script, **variables):
    out = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True, timeout=20,
                         env=dict({"PATH": "/usr/bin:/bin"}, **{k: str(v) for k, v in variables.items()}))
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout


# ---------------------------------------------------------------------------- what an upgrade keeps


@pytest.mark.skipif(not shutil.which("rsync", path="/usr/bin:/bin"), reason="needs rsync")
def test_an_upgrade_keeps_the_settings_and_the_copies_the_plugs_scripts_made(tmp_path):
    """Each script that changes bridge.env first makes a copy beside it. The next install used to delete those."""
    copying = re.search(r"^  rsync -a --delete .*?\"\$PREFIX\"/$", INSTALL, re.S | re.M).group()
    new, installed = tmp_path / "x100-control", tmp_path / "opt"
    for folder in (new / "x100", installed / "x100", installed / "models", installed / "config"):
        folder.mkdir(parents=True)
    copies = []
    for script in ("x100-backstop.sh", "x100-mqtt-setup.sh"):
        naming = re.search(r"^ *(backup=.*)$", (DEPLOY / script).read_text(), re.M).group(1)
        copies.append(Path(run(f'{naming}; echo "$backup"', env=installed / "bridge.env").strip()))
    kept = [installed / "bridge.env", *copies, installed / "listener.env", installed / "models" / "hey_jarvis.onnx",
            installed / "config" / "inputs.json"]
    for path in kept:
        path.write_text(path.name)
    (installed / "x100" / "gone_since.py").write_text("")
    (new / "x100" / "core.py").write_text("the new code")

    run(copying, SRC=new, PREFIX=installed)
    assert [path.read_text() for path in kept] == [path.name for path in kept]
    assert [path.name for path in (installed / "x100").iterdir()] == ["core.py"]  # the code is the release's, no more


# ---------------------------------------------------------------------------- what it tells you to do next


def ending(tmp_path, token="0123456789abcdef", **variables):
    """What install.sh says last, from where it has installed everything."""
    (tmp_path / "listener.env").write_text(f"BRIDGE_TOKEN={token}\n")
    said = dict(PREFIX=tmp_path, SERVICE_USER="x100", bridge=1, listener=1, local_bridge=1, alexa=0, bridge_ready=1,
                new_bridge=0, new_listener=0)
    start = INSTALL.index("# What to do next: only when setting it up.")
    return run(INSTALL[start:], **dict(said, **variables))


def test_after_an_upgrade_theres_nothing_to_run(tmp_path):
    """It used to suggest `x100ctl probe` each time. That asked the projector everything, which hangs it if it's booting
    (test_power_quirks.py)."""
    assert ending(tmp_path) == "Your settings were kept, and there's nothing more to do.\n"
    assert ending(tmp_path, alexa=1) == ""  # unless the Alexa link has just been added: alexa/README.md has its steps


def test_a_first_install_says_how_to_check_the_projector_safely(tmp_path):
    said = ending(tmp_path, new_bridge=1, new_listener=1)
    assert "leave it for 5 minutes first: while it boots, anything but probe hangs it" in said
    assert said.index("5 minutes") < said.index("x100ctl --env-file bridge.env probe") < said.index("learn-inputs")
    assert "x100-listener --env-file listener.env --test-mic" in said and "nothing more to do" not in said


def test_a_set_up_that_isnt_finished_gets_its_steps_again(tmp_path):
    said = ending(tmp_path, bridge_ready=0)
    assert "first set X100_SERIAL or X100_HOST" in said and "--test-mic" not in said
    said = ending(tmp_path, token="", bridge=0, local_bridge=0)  # a listener whose bridge is on another machine
    assert "Point the listener at the bridge first" in said and "--test-mic" in said and "x100ctl" not in said
