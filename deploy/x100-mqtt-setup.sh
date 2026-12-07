#!/bin/bash
# Mosquitto on the Pi, so the projector's Shelly plug can publish its status here. Nothing leaves the
# house. Run with sudo, from the unpacked release folder: sudo deploy/x100-mqtt-setup.sh. Safe to run again.
# The bridge then reads the plug at X100_PLUG_MQTT=127.0.0.1:1884, with no password.
#
# - From the home network (port 1883): only the plug, signed in. The first time, this asks for a
#   password for the plug's MQTT sign-in (type it twice). That's the password you then enter in the
#   plug's web page.
# - On the Pi itself (port 1884): anyone may read the plug's status, with no password.
# - Also on the Pi itself, for the bridge's backstop (5 December 2026): a login of the bridge's own,
#   x100-bridge, that may send to x100-plug/command/switch:0 and nothing else, not even read. Its
#   password is made up here and goes straight into bridge.env, so nobody types it or sees it. A copy
#   of the old bridge.env is kept beside it. --new-bridge-password makes a new one.
set -euo pipefail

env=/opt/x100-control/bridge.env
new_password=false
case "${1:-}" in
  "") ;;
  --new-bridge-password) new_password=true ;;
  *) echo "usage: sudo $0 [--new-bridge-password]" >&2; exit 2 ;;
esac
[ "$(id -u)" = 0 ] || { echo "Run it with sudo." >&2; exit 1; }
[ -f "$env" ] || { echo "There's no $env: install the bridge first." >&2; exit 1; }

apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq mosquitto mosquitto-clients >/dev/null

cat > /etc/mosquitto/conf.d/x100.conf <<'CONF'
# The projector's Shelly plug publishes its status here, under x100-plug/. Nothing leaves the house.
per_listener_settings true

# From the home network: only the plug, signed in.
listener 1883
allow_anonymous false
password_file /etc/mosquitto/x100-passwd
acl_file /etc/mosquitto/x100-acl-plug

# On the Pi itself: reading the plug's status, with no password. Switching the plug, for the
# bridge's backstop: the bridge's own login only.
listener 1884 127.0.0.1
allow_anonymous true
password_file /etc/mosquitto/x100-passwd-local
acl_file /etc/mosquitto/x100-acl-local
CONF
printf 'user x100-plug\ntopic readwrite x100-plug/#\n' > /etc/mosquitto/x100-acl-plug
# The lines before the first "user" are for clients that don't sign in.
printf 'topic read x100-plug/#\n\nuser x100-bridge\ntopic write x100-plug/command/switch:0\n' \
  > /etc/mosquitto/x100-acl-local

if [ ! -s /etc/mosquitto/x100-passwd ]; then
  echo
  echo "Choose a password for the plug's MQTT sign-in (user x100-plug). You'll type it twice now,"
  echo "then once more in the plug's web page. It isn't your plug admin password or your Pi password."
  mosquitto_passwd -c /etc/mosquitto/x100-passwd x100-plug
fi

# The bridge's login. A new password only if asked, or if the broker or bridge.env hasn't got it.
set_key() {
  if grep -q "^$1=" "$env"; then
    sed -i "s|^$1=.*|$1=$2|" "$env"
  else
    printf '%s=%s\n' "$1" "$2" >> "$env"
  fi
}
in_env=$(sed -n 's/^X100_PLUG_CONTROL_PASSWORD=//p' "$env" | tail -n 1)
if $new_password || [ -z "$in_env" ] \
    || ! grep -q '^x100-bridge:' /etc/mosquitto/x100-passwd-local 2>/dev/null; then
  pw=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  [ ${#pw} = 48 ] || { echo "Couldn't make a password." >&2; exit 1; }
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  ( umask 077; printf 'x100-bridge:%s\n' "$pw" > "$tmp/passwd" )
  mosquitto_passwd -U "$tmp/passwd"  # hashes it in place
  install -o root -g mosquitto -m 640 "$tmp/passwd" /etc/mosquitto/x100-passwd-local
  backup="$env.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$env" "$backup"
  [ -z "$(tail -c 1 "$env")" ] || echo >> "$env"  # end on a newline before adding lines
  set_key X100_PLUG_CONTROL_USER x100-bridge
  set_key X100_PLUG_CONTROL_PASSWORD "$pw"
  unset pw
  chown root:x100 "$env"
  chmod 640 "$env"
  echo "Made the bridge's broker login, x100-bridge, and put it in bridge.env (old copy: $backup)."
else
  echo "The bridge's broker login, x100-bridge, was already set up: kept as it was."
fi
chown root:mosquitto /etc/mosquitto/x100-passwd /etc/mosquitto/x100-passwd-local \
  /etc/mosquitto/x100-acl-plug /etc/mosquitto/x100-acl-local
chmod 640 /etc/mosquitto/x100-passwd /etc/mosquitto/x100-passwd-local \
  /etc/mosquitto/x100-acl-plug /etc/mosquitto/x100-acl-local

systemctl enable mosquitto >/dev/null 2>&1
systemctl restart mosquitto
sleep 2
echo
echo "mosquitto: $(systemctl is-active mosquitto)"
ss -ltn | grep -E ':(1883|1884) ' || echo "warning: not listening on 1883 and 1884"
echo "Reading the plug on the Pi, with no password: online $(mosquitto_sub -h 127.0.0.1 -p 1884 \
  -t x100-plug/online -C 1 -W 10 2>/dev/null || echo '(nothing yet: the plug reconnects within a minute)')"
echo "The backstop stays off until X100_PLUG_BACKSTOP=true (sudo $(dirname "$0")/x100-backstop.sh on)."
echo "For the plug's MQTT server, enter: $(hostname -I | awk '{print $1}'):1883"
