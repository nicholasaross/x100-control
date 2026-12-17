"""deploy/x100-wifi-watch.sh, which rejoins the Wi-Fi when NetworkManager has given up on it, run for real
against a stand-in nmcli. The stand-in answers as the Pi's did (nmcli 1.52.1, 17 December 2026)."""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "x100-wifi-watch.sh"
HOME, OLD = "0a1b2c3d-0000-4000-8000-000000000001", "0a1b2c3d-0000-4000-8000-000000000002"

NMCLI = """#!/bin/bash
echo "$*" >> "$FAKE/calls"
case "$*" in
  "-t -f DEVICE,TYPE,STATE device")
    [ ! -e "$FAKE/nm-down" ] || { echo "Error: NetworkManager is not running." >&2; exit 8; }
    echo "lo:loopback:connected (externally)"
    echo "p2p-dev-wlan0:wifi-p2p:disconnected"
    if [ -s "$FAKE/script" ]; then  # one state for each check, in order
      head -n 1 "$FAKE/script" > "$FAKE/wifi"
      tail -n +2 "$FAKE/script" > "$FAKE/rest"; mv "$FAKE/rest" "$FAKE/script"
    fi
    echo "wlan0:wifi:$(cat "$FAKE/wifi")"
    echo "eth0:ethernet:unavailable" ;;
  "-t -f TIMESTAMP,TYPE,AUTOCONNECT,UUID connection show") cat "$FAKE/saved" ;;
  "--wait 45 connection up uuid "*" ifname wlan0")
    if [ "$6" = "$(cat "$FAKE/works")" ]; then echo connected > "$FAKE/wifi"; echo "Connection successfully activated"
    else echo "Error: Connection activation failed: Secrets were required, but not provided"; exit 4; fi ;;
  *) echo "unexpected: nmcli $*" >&2; exit 99 ;;
esac
"""


class Watch:
    def __init__(self, folder):
        self.folder, self.process = folder, None
        (folder / "nmcli").write_text(NMCLI)
        (folder / "nmcli").chmod(0o755)
        self.put("wifi", "connected")
        self.put("works", HOME)
        self.put("saved", f"1797496163:802-11-wireless:yes:{HOME}\n1797496156:loopback:no:0a1b2c3d-0000-4000-8000-000000000003\n"
                          "0:802-3-ethernet:yes:0a1b2c3d-0000-4000-8000-000000000004")
        self.env = dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}", FAKE=str(folder),
                        X100_WIFI_CHECK_SECONDS="0.05")

    def put(self, name, text):  # at once, as the script may be reading it
        (self.folder / "new").write_text(text + "\n")
        (self.folder / "new").rename(self.folder / name)

    def start(self):
        self.out = open(self.folder / "log", "w")
        self.process = subprocess.Popen(["/bin/bash", str(SCRIPT)], env=self.env, stdout=self.out,
                                        stderr=subprocess.STDOUT, start_new_session=True)
        self.checks(2)
        return self

    def stop(self):
        if self.process is not None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
            self.out.close()

    def calls(self):
        path = self.folder / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def looks(self):
        return sum("device" in call for call in self.calls())

    def checks(self, more):
        """Wait for this many more checks to finish."""
        target = self.looks() + more + 1
        self.until(lambda: self.looks() >= target)

    def until(self, predicate, limit=10.0):
        deadline = time.monotonic() + limit
        while not predicate():
            assert self.process.poll() is None, f"it stopped: {self.log()}"
            assert time.monotonic() < deadline, f"nothing after {limit} s: {self.log()}"
            time.sleep(0.01)

    def joins(self):
        return [call.split()[5] for call in self.calls() if " up " in call]

    def log(self):
        return (self.folder / "log").read_text().splitlines()


@pytest.fixture
def watch(tmp_path):
    w = Watch(tmp_path)
    yield w
    w.stop()


def test_it_rejoins_once_networkmanager_has_given_up(watch):
    """15 December 2026: turned away at the password step, NetworkManager left the Wi-Fi off for 47 hours."""
    watch.start()
    assert watch.joins() == []  # joined: nothing to do
    watch.put("wifi", "disconnected")
    watch.until(lambda: watch.joins())
    watch.checks(3)
    assert watch.joins() == [HOME]  # once was enough
    assert len(watch.log()) == 3 and "isn't trying to rejoin it: rejoining it" in watch.log()[1]
    assert watch.log()[2].startswith("rejoined the Wi-Fi (wlan0) at try 1, after about ")
    watch.put("wifi", "disconnected")  # and again, another day
    watch.until(lambda: len(watch.joins()) == 2)


@pytest.mark.parametrize("state", ["connecting (configuring)", "connecting (need authentication)", "unavailable",
                                   "unmanaged", "deactivating"])
def test_it_leaves_networkmanager_to_it_while_its_trying_and_a_radio_thats_off(watch, state):
    watch.start()
    watch.put("wifi", state)
    watch.checks(5)
    assert watch.joins() == [] and len(watch.log()) == 1


def test_a_moment_between_two_of_its_own_tries_isnt_giving_up(watch):
    watch.put("script", "\n".join(["disconnected", "connecting (prepare)"] * 4 + ["connected"]))
    watch.start()
    watch.checks(9)
    assert (watch.folder / "script").read_text() == ""  # every state was seen
    assert watch.joins() == [] and len(watch.log()) == 1


def test_it_keeps_trying_without_filling_the_log(watch):
    watch.put("works", "nothing")
    watch.put("wifi", "disconnected")
    watch.start()
    watch.until(lambda: len(watch.joins()) >= 12)
    failed = [line for line in watch.log() if line.startswith("couldn't rejoin")]
    assert [line.split(" at try ")[1].split(":")[0] for line in failed] == ["1", "2", "5"]
    assert "Secrets were required, but not provided. Trying again every" in failed[0]
    watch.put("works", HOME)  # the access point takes it again
    watch.until(lambda: "rejoined the Wi-Fi" in watch.log()[-1])


def test_it_says_when_networkmanager_got_there_first(watch):
    watch.put("works", "nothing")
    watch.put("wifi", "disconnected")
    watch.start()
    watch.until(lambda: watch.joins())
    watch.put("wifi", "connected")
    watch.until(lambda: watch.log()[-1].startswith("the Wi-Fi is back, after about "))
    tried = len(watch.joins())
    watch.checks(3)
    assert len(watch.joins()) == tried


def test_it_tries_the_last_used_network_first_and_never_one_that_doesnt_join_by_itself(watch):
    watch.put("saved", f"1700000000:802-11-wireless:yes:{OLD}\n1797496163:802-11-wireless:yes:{HOME}\n"
                       "1797499999:802-11-wireless:no:a-network-joined-by-hand")
    watch.put("works", OLD)
    watch.put("wifi", "disconnected")
    watch.start()
    watch.until(lambda: "rejoined the Wi-Fi" in watch.log()[-1])
    assert watch.joins() == [HOME, OLD]


def test_with_no_saved_network_it_says_so_and_changes_nothing(watch):
    watch.put("saved", "0:802-3-ethernet:yes:0a1b2c3d-0000-4000-8000-000000000004")
    watch.put("wifi", "disconnected")
    watch.start()
    watch.until(lambda: "there's no saved Wi-Fi network that joins by itself" in watch.log()[-1])
    assert watch.joins() == []


def test_it_waits_out_a_restart_of_networkmanager(watch):
    watch.start()
    watch.put("nm-down", "")
    watch.checks(4)
    assert watch.joins() == [] and len(watch.log()) == 1
    (watch.folder / "nm-down").unlink()
    watch.put("wifi", "disconnected")
    watch.until(lambda: watch.joins() == [HOME])


@pytest.mark.parametrize("state, says", [
    ("connected", "The Wi-Fi is joined."),
    ("disconnected", "The Wi-Fi is off, and NetworkManager isn't trying to rejoin it."),
    ("unavailable", "NetworkManager is joining the Wi-Fi now, or can't: its radio is off, say.")])
def test_check_only_looks(watch, state, says):
    watch.put("wifi", state)
    run = subprocess.run(["/bin/bash", str(SCRIPT), "--check"], env=watch.env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0 and run.stdout.splitlines()[0] == says
    assert run.stdout.splitlines()[1] == "Saved Wi-Fi networks that join by themselves: 1"
    assert watch.joins() == [] and not run.stderr


def test_the_installer_and_the_unit_agree_on_where_it_is():
    deploy = SCRIPT.parent
    assert "ExecStart=/bin/bash /opt/x100-control/deploy/x100-wifi-watch.sh\n" in \
        (deploy / "x100-wifi-watch.service").read_text()
    assert "units+=(x100-wifi-watch)" in (deploy / "install.sh").read_text()
    assert os.access(SCRIPT, os.X_OK)
