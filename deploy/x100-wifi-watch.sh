#!/bin/bash
# Keeps the Pi on the Wi-Fi where NetworkManager alone would leave it off. The x100-wifi-watch service runs it all
# the time. Without the Wi-Fi, voice control still works, but the bridge can't read or switch the projector's plug.
#
# NetworkManager rejoins by itself after most drops, and this leaves it to that. It puts right three faults, each
# of which kept a Pi off the network until someone stepped in:
#
# - NetworkManager gives up. If an access point turns it away at the password step, it takes the saved password for
#   wrong, and never tries again (15 December 2026: 47 hours). So once a minute this asks it what the Wi-Fi is
#   doing. Not joined, and not trying to join, twice in a row: it tries the saved Wi-Fi networks that join by
#   themselves, last used first, and goes on once a minute until one works.
# - The Wi-Fi chip sticks, and every try fails (30 December 2026). After the second failed try, and about once an
#   hour from then on, it has the chip's driver let go of it and take it again. That starts the chip afresh.
# - A power cut wipes the saved networks. NetworkManager writes them afresh at every start, and they reach the card
#   half a minute later. A cut in between leaves the files empty (30 December 2026: 3 days). So this starts by
#   having them written to the card, and by putting back any that are empty, from the copy it keeps while the Wi-Fi
#   is joined. Like them, the copy has the Wi-Fi password in it: only root can read it, and this never prints it.
#
#   deploy/x100-wifi-watch.sh --check               says what it sees now, and changes nothing (no sudo needed)
#   sudo deploy/x100-wifi-watch.sh --restart-chip   restarts the Wi-Fi chip now: the Wi-Fi is off for some seconds
#   journalctl -u x100-wifi-watch                   each time the Wi-Fi was off, for how long, and what was put right
#
# To keep the Wi-Fi off on purpose: sudo nmcli radio wifi off. This leaves that alone.
set -uo pipefail
export LC_ALL=C  # nmcli's words for each state, untranslated

every="${X100_WIFI_CHECK_SECONDS:-60}"
root="${X100_WIFI_ROOT:-}"  # for the tests
settings="$root/etc/netplan"  # the saved networks, as Raspberry Pi OS keeps them
spare="${STATE_DIRECTORY:-$root/var/lib/x100-wifi-watch}"  # the copy of them. The service makes the folder
sys="$root/sys"

shopt -s nullglob  # no files, no words

off_since="" off_checks=0 tries=0 copy_failed=""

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

put_file() {  # $1 to $2: for root alone, whole or not at all, and on the card before this returns
  install -m 600 "$1" "$2.new" && sync "$2.new" && mv -f "$2.new" "$2" && sync "${2%/*}"
}

# At the start only, as that's when a power cut shows. And only over an empty file: one that was changed on purpose
# isn't empty, and one that was removed isn't there.
put_back_settings() {
  local file files=("$settings"/*.yaml) put=0
  [ "${#files[@]}" -gt 0 ] || return 0
  sync "${files[@]}"
  for file in "${files[@]}"; do
    if [ ! -s "$file" ] && [ -s "$spare/${file##*/}" ]; then
      put_file "$spare/${file##*/}" "$file" && put=$((put + 1))
    fi
  done
  [ "$put" -gt 0 ] || return 0
  echo "a power cut had wiped the network settings: put $put back from the spare copy"
  nmcli connection reload  # reads them again, and joins
}

copy_settings() {  # while the Wi-Fi is joined, as they're known to be good then
  local file error copied=""
  [ -d "$spare" ] || return 0
  for file in "$settings"/*.yaml; do
    if [ ! -s "$file" ] || cmp -s "$file" "$spare/${file##*/}"; then continue; fi
    if error="$(put_file "$file" "$spare/${file##*/}" 2>&1)"; then
      copied=1 copy_failed=""
    elif [ -s "$file" ] && [ -z "$copy_failed" ]; then  # said once. Gone, it was just being written afresh
      echo "couldn't keep a spare copy of the network settings, so a power cut could still wipe them: $error"
      copy_failed=1
    fi
  done
  for file in "$spare"/*.yaml; do  # of a network that has been removed since
    [ -e "$settings/${file##*/}" ] || rm -f "$file"
  done
  [ -z "$copied" ] || echo "took a spare copy of the network settings, in case a power cut wipes them"
}

# Its driver lets go of the chip and takes it again, which loads the chip's firmware afresh. To the driver, the
# chip on a Pi 3 is two devices: let go of in turn from the last, and taken from the first, as at a start.
restart_chip() {  # $1: the device, such as wlan0
  local driver link parts=() part i try waited held=""
  if driver="$(cd -P "$sys/class/net/$1/device/driver" 2>/dev/null && pwd)"; then
    for link in "$driver"/*; do
      if [ -L "$link" ] && [ "${link##*/}" != module ]; then parts+=("${link##*/}"); fi
    done
  fi
  if [ "${#parts[@]}" -eq 0 ]; then
    echo "can't restart the Wi-Fi chip: can't tell what drives $1"
    return 1
  fi
  echo "restarting the Wi-Fi chip (${driver##*/}), in case it's stuck"
  for try in 1 2 3; do
    trap '' HUP INT TERM  # never stop halfway. By hand over SSH, the connection goes with the Wi-Fi
    for ((i = ${#parts[@]} - 1; i >= 0; i--)); do
      [ ! -e "$driver/${parts[i]}" ] || echo "${parts[i]}" >> "$driver/unbind"
    done
    sleep 2
    if [ -e "$sys/class/net/$1" ]; then
      held=1
    else
      for part in "${parts[@]}"; do echo "$part" >> "$driver/bind"; done
    fi
    trap - HUP INT TERM
    if [ -n "$held" ]; then
      echo "couldn't restart the Wi-Fi chip: its driver hasn't let go of it"
      return 1
    fi
    for ((waited = 1; waited <= 20; waited++)); do
      sleep 1
      if [ -e "$sys/class/net/$1" ]; then
        echo "the Wi-Fi chip is back, after $waited s. NetworkManager should join with it now"
        return 0
      fi
    done
  done
  echo "the Wi-Fi chip hasn't come back, after $try tries: unplug the Pi for 10 s, then leave it on for 2 minutes"
  return 1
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
  if [[ $tries = [125] || $((tries % 60)) -eq 0 ]]; then  # the first two, the fifth, then about once an hour
    answer="$(grep -v "^Hint: " <<< "$answer" | tail -n 1)"
    echo "couldn't rejoin the Wi-Fi ($1) at try $tries: ${answer%.}. Trying again every $every s"
  fi
  if [ -n "$networks" ] && [ $((tries % 60)) -eq 2 ]; then
    restart_chip "$1"
  fi
}

check() {
  local state device
  state="$(wifi_state)"
  case "$state" in
    joined)
      if [ "$tries" -gt 0 ]; then  # NetworkManager got there first
        echo "the Wi-Fi is back, after about $(span $(($(uptime_seconds) - off_since))) off"
      fi
      off_since="" off_checks=0 tries=0
      copy_settings ;;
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
  --restart-chip)
    device="$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2 == "wifi" { print $1; exit }')"
    [ -n "$device" ] || { echo "There's no Wi-Fi device to restart."; exit 1; }
    restart_chip "$device"
    exit ;;
  *) echo "usage: $0 [--check | --restart-chip]" >&2; exit 2 ;;
esac

put_back_settings
echo "watching the Wi-Fi: rejoining it if NetworkManager gives up (a check every $every s)"
while true; do
  check
  sleep "$every"
done
