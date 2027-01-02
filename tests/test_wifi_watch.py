"""deploy/x100-wifi-watch.sh, which keeps the Pi on the Wi-Fi, run for real against stand-ins: nmcli, which answers as
the Pi's did (1.52.1, 17 and 30 December 2026), its settings in /etc/netplan, and the Wi-Fi chip's driver in /sys."""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "x100-wifi-watch.sh"
HOME, OLD = "0a1b2c3d-0000-4000-8000-000000000001", "0a1b2c3d-0000-4000-8000-000000000002"
WIFI, WIRED = "90-NM-0a1b2c3d.yaml", "90-NM-4d3c2b1a.yaml"  # a file for each saved network
SETTINGS = {WIFI: 'network:\n  wifis:\n    wlan0:\n      access-points:\n        "Home":\n          password: "sesame-1"\n',
            WIRED: "network:\n  ethernets:\n    eth0:\n      dhcp4: true\n"}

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
    [ ! -e "$FAKE/root/sys/class/net/wlan0" ] || echo "wlan0:wifi:$(cat "$FAKE/wifi")"
    echo "eth0:ethernet:unavailable" ;;
  "-t -f DEVICE,TYPE device")
    echo "lo:loopback"
    [ ! -e "$FAKE/root/sys/class/net/wlan0" ] || echo "wlan0:wifi" ;;
  "-t -f TIMESTAMP,TYPE,AUTOCONNECT,UUID connection show") cat "$FAKE/saved" ;;
  "--wait 45 connection up uuid "*" ifname wlan0")
    if [ "$6" = "$(cat "$FAKE/works")" ]; then echo connected > "$FAKE/wifi"; echo "Connection successfully activated"
    else
      echo "Error: Connection activation failed: $(cat "$FAKE/fault")"
      echo "Hint: use 'journalctl -xe NM_CONNECTION=$6 + NM_DEVICE=wlan0' to get more details."
      exit 4
    fi ;;
  "connection reload")  # reads the settings again, and joins a network that's new to it by itself
    if grep -qs "wifis:" "$FAKE"/root/etc/netplan/*.yaml; then
      echo "1797496163:802-11-wireless:yes:$(cat "$FAKE/works")" > "$FAKE/saved"
      echo connected > "$FAKE/wifi"
    fi ;;
  *) echo "unexpected: nmcli $*" >&2; exit 99 ;;
esac
"""

# The kernel's part, done whenever the script sleeps: the driver lets go of the chip, or takes it again. On a Pi 3
# the chip is two devices, and wlan0 comes and goes with them. Whole seconds go by at once.
SLEEP = """#!/bin/bash
driver="$FAKE/root/sys/bus/sdio/drivers/brcmfmac" net="$FAKE/root/sys/class/net/wlan0"
for act in unbind bind; do
  while read -r part; do
    echo "$act $part" >> "$FAKE/chip"
    if [ "$act" = unbind ]; then
      [ -e "$FAKE/held" ] || rm -f "$driver/$part" "$net"
    else
      ln -sfn "$FAKE/root/sys/devices/$part" "$driver/$part"
      if [ -e "$driver/mmc1:0001:1" ] && [ -e "$driver/mmc1:0001:2" ] && [ ! -e "$FAKE/dead" ]; then
        ln -sfn "$FAKE/root/sys/devices/net" "$net"
        if [ -e "$FAKE/stuck" ]; then rm "$FAKE/stuck"; cat "$FAKE/saved-network" > "$FAKE/works"; echo connected > "$FAKE/wifi"; fi
      fi
    fi
  done < "$driver/$act"
  : > "$driver/$act"
done
if [ -e "$FAKE/hang-up" ]; then rm "$FAKE/hang-up"; kill -HUP "$PPID"; kill -TERM "$PPID"; fi
case "$1" in *.*) exec /bin/sleep "$1" ;; esac
"""
# Takes files to write out, as the Pi's does. The Mac's own takes none.
SYNC = """#!/bin/bash
root="$FAKE/root"
echo "sync ${*//$root/}" >> "$FAKE/calls"
[ "$(uname)" != Linux ] || exec /bin/sync "$@"
"""
# NetworkManager takes a file away before it writes it afresh, and the script may be copying it just then.
INSTALL = """#!/bin/bash
if [ -e "$FAKE/vanish" ]; then rm "$FAKE/vanish" "$3"; fi
exec /usr/bin/install "$@"
"""


class Watch:
    def __init__(self, folder):
        self.folder, self.process = folder, None
        for name, text in (("nmcli", NMCLI), ("sleep", SLEEP), ("sync", SYNC), ("install", INSTALL)):
            (folder / name).write_text(text)
            (folder / name).chmod(0o755)
        self.root = folder / "root"
        self.settings, self.spare = self.root / "etc/netplan", self.root / "var/lib/x100-wifi-watch"
        driver, net = self.root / "sys/bus/sdio/drivers/brcmfmac", self.root / "sys/devices/net"
        for path in (self.settings, self.spare, driver, net, self.root / "sys/class/net"):
            path.mkdir(parents=True)
        for name in ("bind", "unbind"):
            (driver / name).touch()
        for part in ("mmc1:0001:1", "mmc1:0001:2"):
            (self.root / "sys/devices" / part).mkdir()
            (driver / part).symlink_to(self.root / "sys/devices" / part)
            (self.root / "sys/devices" / part / "driver").symlink_to(driver)
        (driver / "module").symlink_to(self.root / "sys/devices")  # there too, and not part of the chip
        (net / "device").symlink_to(self.root / "sys/devices/mmc1:0001:1")
        (self.root / "sys/class/net/wlan0").symlink_to(net)
        self.put("wifi", "connected")
        self.put("works", HOME)
        self.put("fault", "Secrets were required, but not provided")
        self.put("saved", f"1797496163:802-11-wireless:yes:{HOME}\n1797496156:loopback:no:0a1b2c3d-0000-4000-8000-000000000003\n"
                          "0:802-3-ethernet:yes:0a1b2c3d-0000-4000-8000-000000000004")
        self.env = dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}", FAKE=str(folder),
                        X100_WIFI_CHECK_SECONDS="0.05", X100_WIFI_ROOT=str(self.root))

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
            self.process = None

    def save(self, **changes):
        """Write the network settings, as NetworkManager does at every start."""
        for name, text in dict(SETTINGS, **changes).items():
            (self.settings / name).write_text(text)
            (self.settings / name).chmod(0o600)

    def spares(self):
        return {path.name: path.read_text() for path in self.spare.glob("*.yaml")}

    def power_cut(self):
        """One in the half minute after they were written: both files are left empty, so there's no network to join."""
        self.stop()
        for name in SETTINGS:
            (self.settings / name).write_text("")
        self.put("saved", "0:802-3-ethernet:yes:0a1b2c3d-0000-4000-8000-000000000005")
        self.put("wifi", "disconnected")

    def stick(self):
        """The chip sticks: nothing joins until it's restarted."""
        self.put("saved-network", HOME)
        self.put("works", "nothing")
        self.put("fault", "The Wi-Fi network could not be found")
        self.put("stuck", "")
        self.put("wifi", "disconnected")

    def chip(self):
        path = self.folder / "chip"
        return path.read_text().splitlines() if path.exists() else []

    def calls(self):
        path = self.folder / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def looks(self):
        return sum("STATE device" in call for call in self.calls())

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
        return [call.split()[5] for call in self.calls() if " connection up " in call]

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
    watch.until(lambda: len([line for line in watch.log() if "there's no saved Wi-Fi network that joins by itself" in line]) == 3)
    assert watch.joins() == [] and watch.chip() == []


def test_it_waits_out_a_restart_of_networkmanager(watch):
    watch.start()
    watch.put("nm-down", "")
    watch.checks(4)
    assert watch.joins() == [] and len(watch.log()) == 1
    (watch.folder / "nm-down").unlink()
    watch.put("wifi", "disconnected")
    watch.until(lambda: watch.joins() == [HOME])


RESTARTED = ["unbind mmc1:0001:2", "unbind mmc1:0001:1", "bind mmc1:0001:1", "bind mmc1:0001:2"]


def test_a_power_cut_that_wipes_the_settings_is_put_right_at_the_next_start(watch):
    """30 December 2026: a second power cut, just after NetworkManager had written its saved networks afresh, left the
    files empty. The Pi was off the Wi-Fi for 3 days, and the projector hung."""
    watch.save()
    watch.start()
    watch.until(lambda: watch.spares() == SETTINGS)
    watch.power_cut()
    watch.start()
    watch.until(lambda: (watch.folder / "wifi").read_text() == "connected\n")
    for name, text in SETTINGS.items():
        assert (watch.settings / name).read_text() == text and (watch.settings / name).stat().st_mode & 0o777 == 0o600
    watch.checks(3)
    assert watch.calls().count("connection reload") == 1 and watch.joins() == []  # it joined by itself
    assert "put 2 back from the spare copy" in "\n".join(watch.log())
    assert "sesame" not in "\n".join(watch.log() + watch.calls())


def test_it_puts_back_only_what_is_empty(watch):
    """A network that was removed stays removed, and one that was changed stays changed."""
    watch.save()
    watch.start()
    watch.until(lambda: watch.spares() == SETTINGS)
    watch.stop()
    (watch.settings / WIFI).unlink()
    (watch.settings / WIRED).write_text("network: {}\n")
    watch.start()
    watch.checks(3)
    assert not (watch.settings / WIFI).exists() and (watch.settings / WIRED).read_text() == "network: {}\n"
    assert "connection reload" not in watch.calls()


def test_the_spare_copy_follows_the_settings_while_the_wifi_is_joined(watch):
    watch.save()
    watch.start()
    watch.until(lambda: watch.spares() == SETTINGS)
    changed = SETTINGS[WIFI].replace("sesame-1", "sesame-2")
    (watch.settings / WIFI).write_text(changed)
    watch.until(lambda: watch.spares() == {WIFI: changed, WIRED: SETTINGS[WIRED]})
    (watch.settings / WIRED).unlink()  # removed
    watch.until(lambda: watch.spares() == {WIFI: changed})
    (watch.settings / WIFI).write_text("")  # never over a good copy
    watch.checks(3)
    assert watch.spares() == {WIFI: changed}
    assert [(path.name, path.stat().st_mode & 0o777) for path in watch.spare.iterdir()] == [(WIFI, 0o600)]
    assert len([line for line in watch.log() if "spare copy" in line]) == 2  # once for each change


def test_a_file_thats_being_written_just_then_is_copied_the_next_time(watch):
    watch.save()
    (watch.folder / "vanish").touch()
    watch.start()
    watch.until(lambda: not (watch.folder / "vanish").exists())
    watch.checks(2)
    watch.save()
    watch.until(lambda: watch.spares() == SETTINGS)
    assert "couldn't" not in "\n".join(watch.log())


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_a_copy_that_cant_be_kept_is_said_once_and_tried_again(watch):
    watch.save()
    watch.spare.chmod(0o500)
    watch.start()
    watch.checks(4)
    said = [line for line in watch.log() if line.startswith("couldn't keep a spare copy of the network settings")]
    assert len(said) == 1 and "ermission denied" in said[0] and len(watch.log()) == 2
    watch.spare.chmod(0o700)
    watch.until(lambda: watch.spares() == SETTINGS)


def test_it_takes_no_copy_while_the_wifi_is_off(watch):
    """What's saved then may be what's wrong."""
    watch.save()
    watch.put("works", "nothing")
    watch.put("wifi", "disconnected")
    watch.start()
    watch.until(lambda: watch.joins())
    assert watch.spares() == {}


def test_the_settings_are_written_to_the_card_as_soon_as_it_starts(watch):
    """NetworkManager leaves them in memory for half a minute, and it has only just written them."""
    watch.save()
    watch.start()
    assert watch.calls()[0] == f"sync /etc/netplan/{WIFI} /etc/netplan/{WIRED}"


def test_without_a_folder_for_the_copy_it_carries_on(watch):
    watch.save()
    watch.spare.rmdir()
    watch.start()
    watch.put("wifi", "disconnected")
    watch.until(lambda: watch.joins() == [HOME])
    assert not watch.spare.exists()


def test_a_stuck_chip_is_restarted(watch):
    """30 December 2026: every try failed for 16 minutes, until a power cut restarted the chip with the Pi."""
    watch.start()
    watch.stick()
    watch.until(lambda: watch.log()[-1].startswith("the Wi-Fi is back, after about "))
    assert watch.chip() == RESTARTED and watch.joins() == [HOME] * 2
    assert "at try 2: Error: Connection activation failed: The Wi-Fi network could not be found. Trying" in "\n".join(watch.log())
    assert "restarting the Wi-Fi chip (brcmfmac)" in "\n".join(watch.log())


def test_it_restarts_the_chip_about_once_an_hour_at_most(watch):
    """The router may just be off."""
    watch.put("works", "nothing")
    watch.put("wifi", "disconnected")
    watch.env["X100_WIFI_CHECK_SECONDS"] = "0.001"
    watch.start()
    watch.until(lambda: len(watch.joins()) >= 64, limit=40.0)
    assert watch.chip() == RESTARTED * 2


def test_a_chip_that_doesnt_come_back_is_tried_three_times(watch):
    (watch.folder / "dead").touch()
    watch.start()
    watch.stick()
    watch.until(lambda: "the Wi-Fi chip hasn't come back, after 3 tries" in watch.log()[-1])
    assert watch.chip() == RESTARTED * 3
    watch.checks(3)  # and it carries on


def test_a_driver_that_keeps_hold_of_the_chip_is_said(watch):
    (watch.folder / "held").touch()
    watch.start()
    watch.stick()
    watch.until(lambda: watch.log()[-1] == "couldn't restart the Wi-Fi chip: its driver hasn't let go of it")
    assert watch.chip() == RESTARTED[:2]
    watch.until(lambda: len(watch.joins()) >= 4)  # and it carries on


def test_the_chip_can_be_restarted_by_hand(watch):
    by_hand = ["/bin/bash", str(SCRIPT), "--restart-chip"]
    run = subprocess.run(by_hand, env=watch.env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0 and watch.chip() == RESTARTED and "the Wi-Fi chip is back" in run.stdout
    (watch.root / "sys/devices/net/device").unlink()
    run = subprocess.run(by_hand, env=watch.env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 1 and "can't tell what drives wlan0" in run.stdout and watch.chip() == RESTARTED
    (watch.root / "sys/class/net/wlan0").unlink()
    run = subprocess.run(by_hand, env=watch.env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 1 and "There's no Wi-Fi device" in run.stdout and watch.chip() == RESTARTED


def test_it_never_leaves_the_chip_let_go_of(watch):
    """By hand over SSH, the connection goes with the Wi-Fi, and takes the script with it."""
    (watch.folder / "hang-up").touch()
    subprocess.run(["/bin/bash", str(SCRIPT), "--restart-chip"], env=watch.env, capture_output=True, timeout=20)
    subprocess.run([str(watch.folder / "sleep"), "1"], env=watch.env, timeout=20)  # the kernel's part, if it's left
    assert watch.chip() == RESTARTED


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
    unit = (deploy / "x100-wifi-watch.service").read_text()
    assert "ExecStart=/bin/bash /opt/x100-control/deploy/x100-wifi-watch.sh\n" in unit
    # the spare copy has the Wi-Fi password in it, so its folder is for root alone
    assert "\nStateDirectory=x100-wifi-watch\nStateDirectoryMode=0700\n" in unit
    assert "\nReadWritePaths=-/etc/netplan\n" in unit
    assert "units+=(x100-wifi-watch)" in (deploy / "install.sh").read_text()
    assert os.access(SCRIPT, os.X_OK)
