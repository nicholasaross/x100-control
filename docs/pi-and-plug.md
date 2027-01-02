# The Pi and the plug in Nick's house

All dates are in 2026, unless they say otherwise.

## The Pi

- A Raspberry Pi 3 (`x100-pi.local`, 64-bit Raspberry Pi OS Lite) runs both services:
  - **`x100-bridge`** is the only thing that talks to the projector. It uses RS-232 through an FTDI
    USB adapter (`/dev/serial/by-id/usb-FTDI_USB_Serial_Converter_FTF4MRDZ-if00-port0`), and
    serves the local HTTP API on 127.0.0.1:8661.
  - **`x100-listener`** hears "Hey Jarvis" (openWakeWord), then "projector on/off" (a sherpa-onnx
    keyword spotter), and posts the command to the bridge. The mic is a Jabra Speak 510 (16 kHz
    mono), whose speaker plays the chimes. The listener finds it by name: it was `hw:2,0`, and
    `hw:1,0` after a reboot on 18 October.
- Nick logs in as `x100-controller`; the services run as `x100`.
- `deploy/install.sh` puts the code in `/opt/x100-control`, with a Python 3.11 venv in `.venv`.
- Settings live in `/opt/x100-control/bridge.env` and `listener.env`. They hold the API token, so
  they never go in the repo, and neither do certs/, models/, clips/, greetings/ or config/inputs.json.

- Only one program can have the serial port at a time. To use `x100ctl` on the Pi, first run
  `sudo systemctl stop x100-bridge`, then from `/opt/x100-control`:
  `sudo -u x100 .venv/bin/x100ctl --env-file bridge.env <command>`.
- The optional Alexa route (`alexa/`) is off and unused. Its tests still run.

## Its logs

- Logs: `journalctl -u x100-bridge -u x100-listener -f` on the Pi. Every reading from the plug is in
  `journalctl -u x100-plug-recorder` (below).
  - Since 18 October they survive reboots, through `/etc/systemd/journald.conf.d/50-persistent.conf`
    (`Storage=persistent`, `SystemMaxUse=200M`). Raspberry Pi OS otherwise keeps them in memory only,
    which is how the logs of a crash between 16 and 18 October were lost.
  - The Pi has had its official power supply since 18 October. Before that it logged undervoltage
    many times an hour.
  - The Pi has no clock battery. After a boot its log carries the time it shut down until the
    network corrects the clock, so the first lines of a boot can be days out.

## Its Wi-Fi

- **The Pi is on Wi-Fi only, and the plug needs that:** the plug signs in to the broker at the Pi's Wi-Fi
  address.
  - It drops off every few days as it moves between access points, and is back within seconds. But on 15
    December at 09:21 it failed at the password step. NetworkManager took that for a wrong password, and
    never tried again: no lines from it at all for 47 hours, until Nick power-cycled the Pi.
  - The Pi looked dead from the Mac (no ping, no `x100-pi.local`), but the listener and the bridge ran on.
    So if it doesn't answer, ask what Jarvis says before taking it for dead. "I can't restart it from
    here" means the bridge has lost touch with the plug.
  - Since then, `x100-wifi-watch` (`deploy/x100-wifi-watch.sh`, as root) looks once a minute, and
    rejoins it if NetworkManager has given up. `deploy/x100-wifi-watch.sh --check` only looks, and needs
    no sudo. On the Pi since 11:18 on 17 December.
  - **On 30 December it lost its saved Wi-Fi settings,** and stayed off the network until 2 January 2027. Two faults,
    one after the other:
    - At 09:08, as it moved between access points, its Wi-Fi chip stuck. Every try to join was refused at once
      (`CTRL-EVENT-ASSOC-REJECT … status_code=16`), and then it couldn't look for networks at all (`Failed to initiate
      sched scan`). `x100-wifi-watch` tried every minute and a half for 16 minutes. But then it only asked
      NetworkManager to join again, and that can't free a stuck chip. It hadn't stuck like that since 17 December.
    - Then the mains went off, came back for less than a minute, and went off again. The plug's uptime puts its own
      restart at 09:28, about then. NetworkManager writes its saved networks afresh at every start, 30 to 40 s in
      (`/etc/netplan/90-NM-*.yaml`), and the second cut came before they had reached the memory card. Both files were
      left empty. After that there was no network to rejoin, and the log said so every hour: `there's no saved Wi-Fi
      network that joins by itself`.
    - Jarvis heard and answered all along. But without the plug's readings the projector hung, and the backstop
      couldn't restart it ([x100-4k.md](x100-4k.md)).
  - **So `x100-wifi-watch` now does three more things** (on the Pi since 20:27 on 2 January 2027, in build
    75a1f6d9):
    - As it starts, about 10 s after NetworkManager has written the files, it has them written to the card.
    - While the Wi-Fi is joined it keeps a spare copy of them, in `/var/lib/x100-wifi-watch`, for root alone. At its
      next start it puts back any that are empty: `a power cut had wiped the network settings: put 2 back`. Then it
      has NetworkManager read them again. By hand on 2 January that took 25 s, and it joined by itself at once. One
      that was removed or changed on purpose isn't empty, so it's left alone.
    - After the second failed try to rejoin, about 5 minutes in, and then about once an hour, it restarts the Wi-Fi
      chip: its driver lets go of it and takes it again (`unbind` and `bind` in `/sys`), which loads its firmware
      afresh. Whether that frees a chip that's really stuck isn't known yet. To restart it by hand:
      `sudo bash /opt/x100-control/deploy/x100-wifi-watch.sh --restart-chip`.
    - That was tried once on the Pi, at 20:27:54 that day, with the chip working and under the service's own limits. The
      chip loaded its firmware afresh (`brcmf_fw_alloc_request` in the kernel's log), and NetworkManager joined by
      itself. The Wi-Fi was off for 5 s. The plug's readings paused for 8 s, so the bridge didn't notice. The kernel's
      `bus is down` and `error (-5)` lines are just the driver letting go.
  - **To put the settings back by hand,** if there's no spare copy, connect the Pi to the router with a cable. It still
    has the ones it was set up with, on its boot partition. That file has the Wi-Fi password in it, so copy it without
    printing it:

        sudo install -m 600 /boot/firmware/network-config /etc/netplan/50-cloud-init.yaml
        sudo netplan generate
        sudo nmcli connection reload
        nmcli connection show          # the one of type wifi is the name to use next
        sudo nmcli connection up netplan-wlan0-<network>
        sync

    Done on 2 January 2027. It joined at once, and by itself at its next start. On a cable the Pi has another address,
    so the plug can't reach the broker until the Wi-Fi is back.
  - **After plugging the Pi in, leave it on for 2 minutes** before cutting its power again. A cut sooner than that can
    wipe the settings.
  - SSH to the Pi by name: the Mac knows its host key only as `x100-pi.local`.

## The plug on the projector's mains

- **The projector's mains goes through a Shelly Plus Plug UK** (Gen2, stable firmware 2.0.3), since
  31 October. The bridge has read it (`X100_PLUG_MQTT`) since 17 November, and switches it for the
  backstop since 6 December: [bridge.md](bridge.md) says how.
  - It's set to switch its output on at start-up (`initial_state`), and on again 2 minutes after
    any off (`auto_on`). Its cloud link and its own setup network are off, and an admin password
    is set.
  - It restores the projector's power after a power cut and after an ordinary restart, as tested
    on 2 November. But after its own firmware updates the output stayed off, so don't update it
    without a reason, and check the output after one.
  - Any off or restart of the plug is a power cut for the projector: leave it alone for 5 minutes
    afterwards.
  - It publishes its status over MQTT to Mosquitto on the Pi, under `x100-plug/`. Its MQTT control
    is on since 6 December, for the backstop: it takes `on` and `off` on `x100-plug/command/switch:0`,
    and its `source` is then `mqtt`. On the network, Mosquitto takes only the plug, signed in. On the
    Pi itself, anyone can read, and only the bridge's own login (`x100-bridge`) can write, to that one
    topic. So reading the plug needs no password:
    `mosquitto_sub -h 127.0.0.1 -p 1884 -t x100-plug/status/switch:0 -C 1 -W 90` on the Pi. It
    sends about once a minute, and on any change: `output`, `apower` (watts), `source` (what last
    switched it), `counts.switch_on` (how many times it has been switched on) and more.
  - Now and then it drops off the broker and back within a few seconds, without restarting: 4 times
    from 8 to 16 November. Its `source` and `counts.switch_on` then stay as they were. After a
    restart, its `source` is `init`.
  - Saving its MQTT settings page clears the password it signs in to the broker with, as the page
    shows that box empty. The broker then turns it away ("not authorised" in
    `/var/log/mosquitto/mosquitto.log`, which needs sudo), and the bridge has no readings. So type
    that password again whenever the page is saved. Saving there also restarts the plug, which is a
    power cut for the projector.

## Recordings of the plug

- **Recordings of the plug, on the Pi.** The `x100-plug-recorder` service has recorded every message
  from the plug since 16:53 on 17 November: `journalctl -u x100-plug-recorder`, one line each, and
  it survives restarts. It shows every start and "off", however made, each fan run and each boot.
  - Before it, from 20:11 on 8 November to 16:59 on 17 November, a temporary `mosquitto_sub`
    recorded the same to `~/plug-capture.log` (11.6 MB), the source of most of November's findings.
    It was stopped with Nick's OK. Keep the log: delete it only with his OK.

## The projector's HDMI

- **On its HDMI:** one Roku stick, powered from the projector's USB port, with "1-touch play" (CEC)
  off. A Fire TV stick was removed on 2 November. The projector's "Auto Power On (CEC)" is off.
  The household switches the projector with its own remote.
