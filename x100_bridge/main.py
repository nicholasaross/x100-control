"""x100-bridge: the one program that talks to the ViewSonic X100-4K.

Local mode (the default): voice commands arrive from the listener on your LAN
through the bridge's HTTP API (LOCAL_API_BIND, LOCAL_API_TOKEN). Nothing leaves
the house.

Optional Alexa mode: set AWS_IOT_ENDPOINT (see alexa/README.md) and the bridge
also keeps one outbound MQTT-over-TLS connection to AWS IoT Core. It needs the
``aws`` extra: pip install 'x100-control[aws]'.

    x100-bridge --env-file bridge.env           # run
    x100-bridge --env-file bridge.env --check   # test the projector and the API, then exit
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from x100 import version_line
from x100.envfile import load_env_file
from x100.inputs import InputMap
from x100.pjlink import PJLink, PJLinkError
from x100.projector import ProjectorError, projector_from_env
from x100.protocol import PowerState

from .core import BridgeCore, Config, system_uptime
from .local_api import ApiConfigError, LocalApi, check_settings
from .plug import PlugSwitch, PlugWatcher, record

log = logging.getLogger("x100.bridge")


class MqttLink:
    """The optional AWS IoT link used by the Alexa skill (see alexa/README.md)."""

    def __init__(self, cfg: Config, on_command: Callable[[bytes], None], on_connected: Callable[[], None]):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise SystemExit("AWS_IOT_ENDPOINT is set but paho-mqtt isn't installed: "
                             "pip install 'x100-control[aws]'") from exc

        self.cfg = cfg
        self.on_command = on_command
        self.on_connected = on_connected
        self.connected = threading.Event()
        self._mqtt = mqtt
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cfg.thing_name,
                                  clean_session=True, protocol=mqtt.MQTTv311)
        if cfg.mqtt_tls:
            cafile = cfg.ca_file if cfg.ca_file and os.path.exists(cfg.ca_file) else None
            ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
            ctx.load_cert_chain(cfg.cert_file, cfg.key_file)
            if cfg.iot_port == 443:
                ctx.set_alpn_protocols(["x-amzn-mqtt-ca"])
            self.client.tls_set_context(ctx)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            log.error("AWS IoT refused the connection: %s (check certificate, policy and endpoint)", reason_code)
            return
        log.info("connected to %s:%d as %s", self.cfg.iot_endpoint, self.cfg.iot_port, self.cfg.thing_name)
        client.subscribe(self.cfg.cmd_topic, qos=1)
        client.subscribe(self.cfg.shadow_update_topic + "/rejected", qos=0)
        self.connected.set()
        self.on_connected()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None) -> None:
        self.connected.clear()
        if reason_code != 0:
            log.warning("disconnected from AWS IoT (%s); reconnecting", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        if msg.topic == self.cfg.cmd_topic:
            self.on_command(msg.payload)
        elif msg.topic.endswith("/rejected"):
            log.warning("shadow update rejected: %s", msg.payload[:300])

    def publish_reported(self, reported: Dict[str, Any]):
        payload = json.dumps({"state": {"reported": reported}}, separators=(",", ":"))
        return self.client.publish(self.cfg.shadow_update_topic, payload, qos=1)

    def start(self) -> None:
        self.client.connect_async(self.cfg.iot_endpoint, self.cfg.iot_port, keepalive=60)
        self.client.loop_start()

    def stop(self, final: Optional[Dict[str, Any]] = None) -> None:
        if final is not None and self.connected.is_set():
            try:
                self.publish_reported(final).wait_for_publish(timeout=3)
            except Exception:  # pragma: no cover
                pass
        self.client.disconnect()
        self.client.loop_stop()


def check_config(cfg: Config) -> list:
    problems = []
    if not (os.environ.get("X100_HOST") or os.environ.get("X100_SERIAL")):
        problems.append("set X100_HOST (projector CONTROL-port IP) or X100_SERIAL")
    if cfg.local_api_enabled:
        try:
            check_settings(cfg.local_api_bind, cfg.local_api_token)
        except ApiConfigError as exc:
            problems.append(str(exc))
    if cfg.aws_enabled and cfg.mqtt_tls:
        for label, path in (("CERT_FILE", cfg.cert_file), ("KEY_FILE", cfg.key_file)):
            if not os.path.exists(path):
                problems.append(f"{label} {path} not found")
        if cfg.ca_file and not os.path.exists(cfg.ca_file):
            log.info("CA_FILE %s not found; using the system trust store", cfg.ca_file)
    if not cfg.aws_enabled and not cfg.local_api_enabled:
        problems.append("nothing to do: LOCAL_API_BIND is off and AWS_IOT_ENDPOINT isn't set")
    if cfg.plug_state and not 0 <= cfg.plug_standby_watts < cfg.plug_on_watts:
        problems.append(f"X100_PLUG_STANDBY_WATTS ({cfg.plug_standby_watts:g}) must be less than X100_PLUG_ON_WATTS "
                        f"({cfg.plug_on_watts:g})")
    return problems


def check_plug_state(cfg: Config) -> None:
    """X100_PLUG_STATE needs the plug: without it, the bridge carries on as usual, and says so."""
    if cfg.plug_state and not cfg.plug_enabled:
        log.error("X100_PLUG_STATE is set, but X100_PLUG_MQTT isn't: carrying on without the plug's watts")
        cfg.plug_state = False


def make_plug_switch(cfg: Config) -> Optional[PlugSwitch]:
    """What switches the plug, for the backstop (X100_PLUG_BACKSTOP), if it's on and has what it needs. If it
    hasn't, that's logged, and the bridge carries on without the backstop: it never restarts the projector."""
    if not cfg.plug_backstop:
        return None
    if not cfg.plug_enabled:
        log.error("X100_PLUG_BACKSTOP is set, but X100_PLUG_MQTT isn't: carrying on without the backstop")
        return None
    if not cfg.plug_control_user:
        log.error("X100_PLUG_BACKSTOP is set, but X100_PLUG_CONTROL_USER isn't: the bridge needs a broker login to "
                  "switch the plug, so it's carrying on without the backstop")
        return None
    try:
        return PlugSwitch(cfg.plug_mqtt, cfg.plug_prefix, cfg.plug_control_user, cfg.plug_control_password)
    except ImportError:
        log.error("X100_PLUG_BACKSTOP is set, but paho-mqtt isn't installed: carrying on without the backstop")
    except ValueError as exc:
        log.error("%s: carrying on without the backstop", exc)
    return None


def _get_json(url: str, token: str = "", timeout: float = 3.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def make_plug_watcher(cfg: Config, core: BridgeCore) -> Optional[PlugWatcher]:
    """The plug on the projector's mains, if X100_PLUG_MQTT names its broker. A problem with its settings
    is logged, and the bridge carries on without it: it's an extra, so it mustn't stop the bridge."""
    if not cfg.plug_enabled:
        return None
    try:
        return PlugWatcher(cfg.plug_mqtt, cfg.plug_prefix, on_status=core.plug_status,
                           on_reconnected=core.plug_reconnected)
    except ImportError:
        log.error("X100_PLUG_MQTT is set, but paho-mqtt isn't installed: carrying on without the plug")
    except ValueError as exc:
        log.error("%s: carrying on without the plug", exc)
    return None


def check_projector(core: BridgeCore) -> Tuple[bool, str]:
    """Whether it can be reached, and its power, or why not. It's asked nothing but its power: it may be booting after
    a power cut, when any other question hangs an X100-4K, or in standby, when one may."""
    if core.cfg.one_way:
        core.poll()  # which asks it nothing, only PJLink if that's set up
        return core.state.connected, core.state.power.value if core.state.connected else ""
    try:
        power = core.proj.power()
    except ProjectorError as exc:
        return False, f" ({exc})"
    return True, power.value + (" (an X100-4K says so in standby too)" if power == PowerState.ON else "")


def run_check(cfg: Config, core: BridgeCore, api: Optional[LocalApi], link: Optional[MqttLink],
              plug: Optional[PlugWatcher] = None, switch: Optional[PlugSwitch] = None) -> int:
    ok = True
    print(version_line())
    print(f"Projector link: {core.proj.transport.describe()} ({'one-way' if cfg.one_way else 'two-way'})")
    reachable, said = check_projector(core)
    if reachable:
        print(f"  reachable -- power {said}")
    else:
        ok = False
        print(f"  NOT reachable{said} -- run `x100ctl probe`")
    if core.pjlink is not None:
        try:
            print(f"  PJLink power: {core.pjlink.power().value}")
        except PJLinkError as exc:
            print(f"  PJLink: {exc}")
    named = [d["name"] for d in core.inputs.discovery_inputs()]
    print(f"Inputs with known codes: {', '.join(named) or 'none'}")

    if api is not None:
        print(f"Local API: {api.url} ({'token required' if api.token else 'no token: this machine only'})")
        api.start()
        try:
            _get_json(api.local_url + "/healthz")
            _get_json(api.local_url + "/state", api.token)
            print("  answering, and the token works")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            ok = False
            print(f"  not answering on {api.local_url}: {exc}")
        finally:
            api.stop()
    else:
        print("Local API: off (LOCAL_API_BIND=off)")

    if plug is not None:
        print(f"The projector's plug: {plug.describe()}")
        plug.start()
        if plug.connected.wait(timeout=5):
            time.sleep(1.0)  # for the broker's note of whether the plug is connected
            state = {True: "the plug is connected", False: "but the plug isn't connected to it"}
            print(f"  reading it, {state.get(plug.plug_online, 'and the plug has said nothing yet')}")
            if cfg.plug_state:
                print(f"  telling on from standby by its watts (X100_PLUG_STATE): standby at "
                      f"{cfg.plug_standby_watts:g} W or less, on at {cfg.plug_on_watts:g} W or more")
        else:
            ok = False
            print("  can't reach the broker -- check X100_PLUG_MQTT")
        plug.stop()
    elif cfg.plug_enabled:
        ok = False
        print("The projector's plug: not read (see the error above)")

    if switch is not None:
        print(f"Switching the plug, for the backstop: {switch.describe()}")
        switch.start()  # it signs in, and sends nothing
        if switch.ready.wait(timeout=5):
            print("  signed in. Whether its login may switch the plug shows only when it does")
        else:
            ok = False
            print("  can't sign in to the broker -- check X100_PLUG_CONTROL_USER and X100_PLUG_CONTROL_PASSWORD")
        switch.stop()
    elif cfg.plug_backstop:
        ok = False
        print("Switching the plug, for the backstop: not possible (see the error above)")

    if link is not None:
        print(f"AWS IoT: {cfg.iot_endpoint}:{cfg.iot_port} as {cfg.thing_name}")
        link.start()
        if link.connected.wait(timeout=15):
            info = link.publish_reported({"bridge": {"lastCheck": int(time.time())}})
            info.wait_for_publish(timeout=5)
            print("  connected and published to the device shadow" if info.is_published()
                  else "  publish not confirmed")
            ok = ok and info.is_published()
        else:
            ok = False
            print("  could not connect -- check AWS_IOT_ENDPOINT, the certificate files, and outbound port "
                  f"{cfg.iot_port}")
        link.stop()
    print("All good." if ok else "Problems found (see above).")
    return 0 if ok else 1


def record_plug(cfg: Config) -> int:
    """``--record-plug``: a line for every message from the plug, on standard output, until stopped. Run as the
    x100-plug-recorder service, it goes into the journal: ``journalctl -u x100-plug-recorder``."""
    if not cfg.plug_enabled:
        print("no plug to record: X100_PLUG_MQTT isn't set", flush=True)
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda signum, frame: stop.set())
    try:
        record(cfg.plug_mqtt, cfg.plug_prefix, lambda line: print(line, flush=True), stop)
    except ValueError as exc:
        print(f"can't record the plug: {exc}", flush=True)
        return 2
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="x100-bridge", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file", help="load settings from a KEY=VALUE file (e.g. bridge.env)")
    ap.add_argument("--check", action="store_true", help="test the projector and the API, then exit")
    ap.add_argument("--record-plug", action="store_true",
                    help="print every message from the projector's plug until stopped (it only reads)")
    ap.add_argument("--version", action="version", version=version_line(),
                    help="show which release is installed, then exit")
    args = ap.parse_args(argv)
    if args.env_file:
        load_env_file(args.env_file)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = Config.from_env()
    except ValueError as exc:
        log.error("bad setting: %s", exc)
        return 2
    if args.record_plug:
        return record_plug(cfg)
    check_plug_state(cfg)
    problems = check_config(cfg)
    if problems:
        for p in problems:
            log.error(p)
        return 2

    projector = projector_from_env(one_way=cfg.one_way)
    try:
        inputs = InputMap.load(cfg.inputs_file)
    except (ValueError, KeyError) as exc:
        log.error("bad inputs file %s: %s", cfg.inputs_file, exc)
        return 2
    pjlink = PJLink(cfg.pjlink_host, cfg.pjlink_port, cfg.pjlink_password) if cfg.pjlink_host else None

    link_holder: Dict[str, MqttLink] = {}

    def publish(doc: Dict[str, Any]) -> None:
        link = link_holder.get("link")
        if link is not None:  # local-only mode has nowhere to publish to
            link.publish_reported(doc)

    switch = make_plug_switch(cfg)
    core = BridgeCore(cfg, projector, inputs, publish=publish, pjlink=pjlink, uptime=system_uptime, plug_switch=switch)
    link = MqttLink(cfg, on_command=core.submit, on_connected=core.request_full_publish) if cfg.aws_enabled else None
    if link is not None:
        link_holder["link"] = link
    api: Optional[LocalApi] = None
    if cfg.local_api_enabled:
        try:
            api = LocalApi(core, cfg.local_api_bind, cfg.local_api_token, timeout=cfg.local_api_timeout)
        except OSError as exc:
            log.error("can't listen on %s: %s (is another bridge already running?)", cfg.local_api_bind, exc)
            return 2

    plug = make_plug_watcher(cfg, core)
    if args.check:
        return run_check(cfg, core, api, link, plug, switch)

    stop = threading.Event()

    def _signal(signum, _frame):
        log.info("signal %d received, shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)
    mode = " + ".join(m for m, on in (("local API", api is not None), ("AWS IoT", link is not None)) if on)
    log.info("x100-bridge starting (%s): projector %s, %d inputs with known codes", mode,
             projector.transport.describe(), len(inputs.discovery_inputs()))
    log.info("running %s", version_line())
    core.start()
    if api is not None:
        api.start()
        log.info("local API listening on %s%s", api.url, "" if api.token else " (loopback only, no token)")
    if link is not None:
        link.start()
    if plug is not None:
        plug.start()
    if switch is not None:
        switch.start()
    try:
        while not stop.wait(1.0):
            pass
    finally:
        if switch is not None:
            switch.stop()
        if plug is not None:
            plug.stop()
        if api is not None:
            api.stop()
        core.stop()
        if link is not None:
            link.stop(final=core.offline_document())
        projector.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
