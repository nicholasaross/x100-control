#!/bin/bash
# Rejoins the Wi-Fi when the Pi has given up on it. The x100-wifi-watch service runs it all the time.
#
# NetworkManager rejoins the Wi-Fi by itself after most drops, and this leaves it to that. But if an access
# point turns it away at the password step, it takes the saved password for wrong, and never tries again.
# On 15 December 2026 that left the Pi off the network for 47 hours, until it was power-cycled, though the
# password was right. Voice control still worked, but the bridge couldn't read or switch the projector's plug.
#
# Once a minute, it asks NetworkManager what the Wi-Fi is doing. Not joined, and not trying to join, twice
# in a row: it tries the saved Wi-Fi networks that join by themselves, last used first, and goes on once a
# minute until one works. It changes no settings, and reads no passwords.
#
#   deploy/x100-wifi-watch.sh --check      says what it sees now, and changes nothing (no sudo needed)
#   journalctl -u x100-wifi-watch          each time the Wi-Fi was off, and for how long
#
# To keep the Wi-Fi off on purpose: sudo nmcli radio wifi off. This leaves that alone.
set -uo pipefail
export LC_ALL=C  # nmcli's words for each state, untranslated

every="${X100_WIFI_CHECK_SECONDS:-60}"

off_since="" off_checks=0 tries=0

# Not the clock: without a battery for it, the Pi's jumps when the network comes back.
uptime_seconds() {
  local up
  if read -r up _ 2>/dev/null < /proc/uptime; then echo "${up%%.*}"; else date +%s; fi
}

span() {  # 90 -> "1 min", 7300 -> "2 h 1 min"
  if [ "$1" -lt 60 ]; then echo "$1 s"
  elif [ "$1" -lt 3600 ]; then echo "$(($1 / 60)) min"
  else echo "$(($1 / 3600)) h $(($1 % 3600 / 60)) min"; fi
}

# "joined", "off <device>" (it has given up), "busy" (it's trying, or can't: the radio is off, say), or
# nothing when NetworkManager isn't answering.
wifi_state() {
  local devices
  devices="$(nmcli -t -f DEVICE,TYPE,STATE device 2>/dev/null)" || return 0
  awk -F: '$2 == "wifi" { if ($3 ~ /^connected/) joined = 1; else if ($3 == "disconnected" && !off) off = $1 }
           END { if (joined) print "joined"; else if (off) print "off " off; else print "busy" }' <<< "$devices"
}

saved_networks() {  # the UUIDs of the Wi-Fi networks that join by themselves, last used first
  nmcli -t -f TIMESTAMP,TYPE,AUTOCONNECT,UUID connection show 2>/dev/null \
    | awk -F: '$2 == "802-11-wireless" && $3 == "yes" { print $1, $4 }' | sort -rn | cut -d' ' -f2
}

rejoin() {  # $1: the device
  local uuid answer="" networks
  tries=$((tries + 1))
  networks="$(saved_networks)"
  if [ -z "$networks" ]; then
    answer="there's no saved Wi-Fi network that joins by itself (nmcli connection show)"
  fi
  for uuid in $networks; do
    if answer="$(nmcli --wait 45 connection up uuid "$uuid" ifname "$1" 2>&1)"; then
      echo "rejoined the Wi-Fi ($1) at try $tries, after about $(span $(($(uptime_seconds) - off_since))) off"
      off_since="" off_checks=0 tries=0
      return 0
    fi
  done
  case "$tries" in
    1 | 2 | 5) ;;
    *) [ $((tries % 60)) -eq 0 ] || return 0 ;;  # about once an hour from then on
  esac
  echo "couldn't rejoin the Wi-Fi ($1) at try $tries: $(tail -n 1 <<< "$answer"). Trying again every $every s"
}

check() {
  local state device
  state="$(wifi_state)"
  case "$state" in
    joined)
      if [ "$tries" -gt 0 ]; then  # NetworkManager got there first
        echo "the Wi-Fi is back, after about $(span $(($(uptime_seconds) - off_since))) off"
      fi
      off_since="" off_checks=0 tries=0 ;;
    off\ *)
      device="${state#off }"
      [ -n "$off_since" ] || off_since="$(uptime_seconds)"
      off_checks=$((off_checks + 1))
      [ "$off_checks" -ge 2 ] || return 0  # it may be between two tries of its own
      if [ "$tries" -eq 0 ]; then
        echo "the Wi-Fi ($device) is off, and NetworkManager isn't trying to rejoin it: rejoining it"
      fi
      rejoin "$device" ;;
    *) off_checks=0 ;;
  esac
}

case "${1:-}" in
  "") ;;
  --check)
    command -v nmcli >/dev/null || { echo "This computer doesn't use NetworkManager (no nmcli)."; exit 1; }
    case "$(wifi_state)" in
      joined) echo "The Wi-Fi is joined." ;;
      off\ *) echo "The Wi-Fi is off, and NetworkManager isn't trying to rejoin it." ;;
      busy) echo "NetworkManager is joining the Wi-Fi now, or can't: its radio is off, say." ;;
      *) echo "NetworkManager isn't answering." ;;
    esac
    echo "Saved Wi-Fi networks that join by themselves: $(saved_networks | grep -c .)"
    exit 0 ;;
  *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

echo "watching the Wi-Fi: rejoining it if NetworkManager gives up (a check every $every s)"
while true; do
  check
  sleep "$every"
done
