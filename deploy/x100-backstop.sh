#!/bin/bash
# Turning on the bridge's backstop, which restarts a hung projector at the wall through its plug
# (docs/plug-backstop.md). 5 December 2026. Run with sudo from the unpacked release folder, after
# sudo deploy/x100-mqtt-setup.sh, and with the plug's "MQTT control" on.
#
#   sudo deploy/x100-backstop.sh check   Stops the bridge. Then checks that a client without a login
#                                        can't switch the plug, and that the bridge's login can: off for
#                                        30 s and back on, as the backstop does. That's a power cut for
#                                        the projector.
#   sudo deploy/x100-backstop.sh on      5 minutes after the check: X100_PLUG_BACKSTOP=true in
#                                        bridge.env, and starts the bridge.
#   sudo deploy/x100-backstop.sh off     X100_PLUG_BACKSTOP=false, and restarts the bridge.
#
# A copy of the old bridge.env is kept beside it each time. It never prints the file, which holds the
# API token and the bridge's broker password.
set -euo pipefail

dir=/opt/x100-control
env=$dir/bridge.env
stamp=/run/x100-backstop-power-back  # when the check last saw the plug's power come back
quiet=300                            # how long to leave the projector after that
setup="$(dirname "$0")/x100-mqtt-setup.sh"  # beside this one

die() { echo "$*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "Run it with sudo."
[ -f "$env" ] || die "There's no $env."

set_key() {
  if grep -q "^$1=" "$env"; then
    sed -i "s|^$1=.*|$1=$2|" "$env"
  else
    printf '%s=%s\n' "$1" "$2" >> "$env"
  fi
}

set_backstop() {
  local backup
  backup="$env.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$env" "$backup"
  [ -z "$(tail -c 1 "$env")" ] || echo >> "$env"
  set_key X100_PLUG_BACKSTOP "$1"
  chown root:x100 "$env"
  chmod 640 "$env"
  echo "bridge.env: X100_PLUG_BACKSTOP=$1 (old copy: $backup)"
}

start_bridge() {
  local since
  since=$(date '+%Y-%m-%d %H:%M:%S')
  systemctl restart x100-bridge
  echo "Started the bridge. Its first lines:"
  sleep 10
  journalctl -u x100-bridge --since "$since" -o cat --no-pager \
    | grep -E "running x100-control|X100_PLUG_BACKSTOP|backstop|able to switch|sign in|projector reachable|the projector is [a-z ]* \(the plug|reading the projector's plug|telling on from standby|ERROR|WARNING" \
    | sed -E 's/^[0-9-]+ [0-9:,]+ //' || true
}

need_login() {
  if ! { grep -q '^X100_PLUG_CONTROL_USER=.' "$env" && grep -q '^X100_PLUG_CONTROL_PASSWORD=.' "$env"; }; then
    die "bridge.env has no broker login for the bridge yet: run sudo $setup first."
  fi
  if ! { grep -q '^X100_PLUG_MQTT=.' "$env" && grep -q '^X100_PLUG_PREFIX=.' "$env"; }; then
    die "bridge.env doesn't read the plug (X100_PLUG_MQTT, X100_PLUG_PREFIX)."
  fi
}

check() {
  need_login
  if systemctl is-active --quiet x100-bridge; then
    echo "Stopping the bridge, so it leaves the projector and the plug alone while this runs."
    systemctl stop x100-bridge
  fi
  rm -f "$stamp"
  local rc=0
  cd /
  sudo -u x100 "$dir/.venv/bin/python" -P -u - "$env" "$setup" <<'PY' || rc=$?
import logging
import os
import sys
import threading
import time
import uuid

from x100.envfile import load_env_file

load_env_file(sys.argv[1])
setup = sys.argv[2]  # the broker setup script, for the hint below
logging.basicConfig(level=logging.WARNING, format="  (%(message)s)")

import paho.mqtt.client as mqtt  # noqa: E402

from x100_bridge.plug import PlugSwitch, parse_broker, parse_switch_status  # noqa: E402

# The same settings the bridge reads (Config.from_env in x100_bridge/core.py).
broker = os.environ.get("X100_PLUG_MQTT", "")
prefix = os.environ.get("X100_PLUG_PREFIX", "").strip().strip("/")
user = os.environ.get("X100_PLUG_CONTROL_USER", "").strip()
password = os.environ.get("X100_PLUG_CONTROL_PASSWORD", "")
host, port = parse_broker(broker)
command_topic = f"{prefix}/command/switch:0"

readings = []  # (when, PlugStatus), in the order they came
changed = threading.Condition()
subscribed = threading.Event()


def on_connect(client, userdata, flags, reason_code, properties=None):
    if not reason_code.is_failure:
        client.subscribe(f"{prefix}/status/switch:0", qos=1)


def on_subscribe(client, userdata, mid, reason_codes, properties=None):
    subscribed.set()


def on_message(client, userdata, msg):
    status = parse_switch_status(msg.payload)
    if status is not None:
        with changed:
            readings.append((time.monotonic(), status))
            changed.notify_all()


def next_reading(after, limit, wanted=lambda s: True):
    """The first reading after the first `after` readings that is `wanted`, within `limit` seconds."""
    end = time.monotonic() + limit
    with changed:
        while True:
            for _, status in readings[after:]:
                if wanted(status):
                    return status
            left = end - time.monotonic()
            if left <= 0:
                return None
            changed.wait(left)


def clock(seconds_from_now=0.0):
    return time.strftime("%H:%M:%S", time.localtime(time.time() + seconds_from_now))


# Reads the plug's status, and also sends the test "off" without a login.
anon = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="x100-backstop-check-" + uuid.uuid4().hex[:8],
                   clean_session=True, protocol=mqtt.MQTTv311)
anon.on_connect, anon.on_subscribe, anon.on_message = on_connect, on_subscribe, on_message
try:
    anon.connect(host, port, keepalive=60)
except OSError as exc:
    print(f"Can't reach the broker at {host}:{port} ({exc}). Is mosquitto running?")
    sys.exit(1)
anon.loop_start()
if not subscribed.wait(10):
    print(f"Couldn't subscribe to the plug's status at {host}:{port}.")
    sys.exit(1)

print(f"{clock()}  Waiting for the plug's next reading: it sends one about once a minute.")
status = next_reading(0, 90)
if status is None:
    print("Nothing from the plug in 90 s. Is it connected? Nothing was switched.")
    sys.exit(1)
if not status.output:
    print("The plug's output is off. Nothing was switched.")
    sys.exit(1)
if status.watts is None or status.watts <= 3:
    print(f"The projector draws {status.watts} W: no power, unplugged from the plug? Nothing was switched.")
    sys.exit(1)
if status.watts > 25:
    print(f"The projector draws {status.watts:g} W, so it's on or starting. Switch it off, leave it 2 minutes,"
          " and run this again. Nothing was switched.")
    sys.exit(1)
ons_before = status.switch_ons
print(f"{clock()}  The plug is on and the projector is in standby ({status.watts:g} W).")

print(f"{clock()}  1. Sending 'off' without a login. It should take no notice.")
seen = len(readings)
anon.publish(command_topic, "off", qos=1).wait_for_publish(5)
went_off = next_reading(seen, 10, lambda s: not s.output)
if went_off is not None:
    print(f"{clock()}  PROBLEM: the plug switched off for a client without a login, so anything on the Pi can"
          " switch it. Don't turn the backstop on: the broker's access list isn't right. Waiting for the plug's"
          " timer to switch it back on, 2 minutes after the off.")
    back = next_reading(seen, 130, lambda s: s.output)
    if back is None:
        print(f"{clock()}  The plug is still off. Press its button once to switch it back on.")
        sys.exit(3)
    print(f"{clock()}     It's back on (source {back.source!r}).")
    sys.exit(2)
print(f"{clock()}     Good: it took no notice for 10 s.")

switch = PlugSwitch(broker, prefix, user, password)
switch.start()
if not switch.ready.wait(10):
    switch.stop()
    print(f"2. Can't sign in to the broker as {user}. Nothing was switched. Make a new password with"
          f" sudo {setup} --new-bridge-password, then run this again.")
    sys.exit(1)
print(f"{clock()}  2. Signed in as {user}. Switching the plug off: the projector loses its power now, for 30 s.")
seen = len(readings)
switch.switch(False)
off = next_reading(seen, 10, lambda s: not s.output)
if off is None:
    switch.stop()
    print("   The plug took no notice in 10 s, and the projector still has power. Check its MQTT control is on"
          " (its web page, MQTT settings). Then run this again.")
    sys.exit(1)
off_at = time.monotonic()
print(f"{clock()}     It switched off (source {off.source!r}). Back on at {clock(30)}.")
time.sleep(max(0.0, off_at + 30 - time.monotonic()))

seen = len(readings)
switch.switch(True)
on = next_reading(seen, 10, lambda s: s.output)
if on is not None and on.source != "timer":  # its own timer, not the bridge's "on"
    switch.stop()
    print(f"{clock()}     It switched back on (source {on.source!r}; switched on {on.switch_ons} times now,"
          f" {ons_before} before).")
    print(f"{clock()}  All good: only the bridge's login can switch the plug.")
    sys.exit(0)
switch.stop()
print(f"{clock()}     It didn't switch back on when told. Its own timer should, 2 minutes after the off."
      " Waiting for it.")
if on is None:
    on = next_reading(seen, max(0.0, off_at + 130 - time.monotonic()), lambda s: s.output)
if on is not None:
    print(f"{clock()}     Its timer switched it back on (source {on.source!r}). Don't turn the backstop on yet:"
          " the plug took the bridge's 'off' but not its 'on'.")
    sys.exit(2)
print(f"{clock()}  The plug is still off. Press its button once to switch it back on.")
sys.exit(3)
PY
  case $rc in
    0|2)
      date +%s > "$stamp"
      echo
      echo "The projector is booting. Leave it alone for 5 minutes, until $(date -d "@$(( $(cat "$stamp") + quiet ))" +%H:%M:%S)."
      [ "$rc" = 0 ] && echo "Then run: sudo $0 on"
      ;;
    1) echo; echo "The bridge is stopped. To start it as it was: sudo systemctl start x100-bridge" ;;
    *) echo; echo "The bridge is stopped. Once the plug is back on, leave the projector 5 minutes, then: sudo systemctl start x100-bridge" ;;
  esac
  return "$rc"
}

turn_on() {
  need_login
  if [ -f "$stamp" ]; then
    local back left
    back=$(cat "$stamp")
    left=$(( back + quiet - $(date +%s) ))
    [ "$left" -le 0 ] || die "The projector's power came back $(( quiet - left )) s ago. Leave it alone until $(date -d "@$(( back + quiet ))" +%H:%M:%S), then run this again."
  fi
  set_backstop true
  start_bridge
}

turn_off() {
  set_backstop false
  start_bridge
}

case "${1:-}" in
  check) check ;;
  on) turn_on ;;
  off) turn_off ;;
  *) die "usage: sudo $0 check|on|off" ;;
esac
