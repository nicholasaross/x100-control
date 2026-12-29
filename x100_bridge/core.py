"""Bridge logic: turns command messages into projector actions and reports state.

Nothing in here knows about HTTP or MQTT. Commands arrive through ``submit``
(the optional AWS link) or ``submit_and_wait`` (the local API, which blocks
until the command is acknowledged). State goes out through a ``publish``
callable that receives the "reported" document; in local-only mode it is a
no-op. That keeps the logic testable with the simulated projector.

Command message (local API, or Lambda -> bridge on ``x100/<thing>/cmd``)::

    {"id": "<uuid>", "ts": <epoch ms>, "ops": [{"op": "power", "value": "ON"}]}

    op            value
    power         "ON" | "OFF"
    input         Alexa input name ("HDMI 2") or a friendly name
    volume        0-50 (absolute, OSD scale)
    volume_delta  signed int
    mute          true | false
    key           remote key code (int)
    restart       (none): power-cycle it through its plug, then "on" (the backstop: see Config)

Every command is answered by an ack that echoes the command id, together with
the projector state after the command. The ack goes out as soon as the
projector accepts the write; reading the full state back comes afterwards.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import socket
import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from x100 import __version__
from x100.inputs import InputMap
from x100.pjlink import PJLink, PJLinkError
from x100.projector import (
    FunctionDisabled,
    NotSupported,
    PowerReading,
    Projector,
    ProjectorError,
    UnexpectedReply,
    Unreachable,
)
from x100.protocol import POWER_FROM_VALUE, VOLUME_MAX, PowerState
from x100.transport import TcpTransport

from .plugwatch import PlugEvent, PlugWatch

log = logging.getLogger("x100.bridge")

# In standby, an answered power check gets a line in the log ("serial (power check): ...") when checks are
# this far apart or more: once an hour, say, but not every 2 s (43,000 a day). Unanswered ones always do.
SERIAL_CHECKS_LOGGED_FROM = 60.0

# While it's left alone after a power cut, a command is refused with "booting" ("Give it a few minutes"),
# or with this much of the wait left or less, "booting_minute" ("Give it a minute"): all of a 60 s wait.
BOOTING_MINUTE_SECONDS = 90.0

OP_KINDS = ("power", "input", "volume", "volume_delta", "mute", "key", "restart")

# What the bridge keeps in state_dir, for one restarted in the middle of something: its timers (_keep_timers), and
# the backstop's note (_note).
TIMERS_FILE, NOTE_FILE = "timers.json", "backstop.json"

STATE_WORDS = {PowerState.OFF: "in standby", PowerState.ON: "on", PowerState.WARMING: "starting up",
               PowerState.COOLING: "going off"}


def system_uptime() -> Optional[float]:
    """Seconds since this computer started (Linux), or None if that can't be told."""
    try:
        with open("/proc/uptime") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


@dataclass
class Config:
    thing_name: str = "x100-projector"
    iot_endpoint: str = ""
    iot_port: int = 8883
    cert_file: str = "certs/bridge.crt"
    key_file: str = "certs/bridge.key"
    ca_file: str = "certs/AmazonRootCA1.pem"
    mqtt_tls: bool = True
    inputs_file: str = "inputs.json"
    one_way: bool = False
    pjlink_host: Optional[str] = None
    pjlink_port: int = 4352
    pjlink_password: Optional[str] = None
    poll_interval: float = 30.0
    fast_poll_interval: float = 2.0
    fast_poll_window: float = 60.0
    heartbeat_interval: float = 60.0
    cmd_max_age: float = 60.0
    defer_timeout: float = 120.0
    auto_power_on: bool = True
    # How long the projector takes to start up and to shut down. One-way mode assumes these; with a
    # projector whose power query says "on" even in standby (the X100-4K), the bridge holds back an
    # "on" for cooldown_seconds after its own "off" (5 s tested fine on a real X100-4K), allows
    # warmup_seconds for start-up (a real one took about a minute), and lets the projector settle for
    # settle_seconds once on before running commands that were waiting for it.
    # A real X100-4K hangs if it's asked things while its main processor boots after a power cut:
    # every time the bridge (or x100ctl trace) polled it as it powered up, it ended in a standby it
    # wouldn't start from, even with its remote, until it was unplugged; left alone, it started fine.
    # It answers the power query throughout, so once it stops answering the bridge asks only that,
    # every outage_probe_seconds, and when it answers again sends nothing at all for
    # power_up_quiet_seconds. The same after this computer starts up, in case the mains went off.
    # It also hung after an "off" 66 s after "on", so for start_hold_seconds after it starts, by any
    # means, no power command goes to it: an "off" waits, and a repeated "on" isn't sent. If it goes off
    # meanwhile, some other way, a waiting "off" is dropped, as it has what it asked for, and an "on" waits
    # for the rest of the time, then goes out (until 17 December 2026 it got "ok", and nothing was sent).
    # A power cut short enough to fall between two polls goes unseen, and booting looks just like
    # starting up, so the next poll's questions would hang it. So in standby the bridge asks only the
    # power query, every power_check_seconds, and asks the rest only when a command comes. Once it's on,
    # the same check runs between the usual polls. Any cut longer than this gets the quiet time above.
    # The price: in standby, it doesn't notice the remote starting it until a command comes. 0: off.
    power_check_seconds: float = 2.0
    # It misses a reply to the power query now and then (about once a day at one check every 2 s, from
    # 21 October), so a check waits power_check_wait for its answer, and silence counts as a cut only
    # after power_check_tries tries in a row.
    power_check_wait: float = 2.0
    power_check_tries: int = 2
    # Once, 31 s after its picture appeared, it didn't answer about its input in time while on (busy, perhaps
    # with its menu open), and so looked like standby. As standby means power checks only, that stuck. So a
    # standby reading straight after it was on is believed only once a second reading, standby_confirm_seconds
    # later and waiting confirm_input_wait for the answer about its input, agrees. 0: believe it at once.
    standby_confirm_seconds: float = 15.0
    confirm_input_wait: float = 2.0
    # Otherwise the bridge learns all this from the first reading that shows it: standby, or a start.
    # After a power cut that can be a while, as its standby then sometimes answers like on.
    x100_quirks: bool = False       # this is an X100-4K: the rules above apply from the start
    # A smart plug on the projector's mains sees every cut, however short (see plug.py). While it reports its
    # output off, nothing is sent; once it's back on, the quiet below. A plug that reconnects to its broker
    # may have restarted, which cuts the power too: the bridge sends nothing until the plug's next reading,
    # for up to plug_check_seconds. It takes it as a cut unless that reading shows the plug kept running:
    # last switched by something other than its start-up ("init"), and switched on no more times than
    # before. Nick's plug dropped out like that, without restarting, 4 times from 8 to 16 November 2026.
    # Whatever the reading, if the projector is drawing plug_on_watts or more, it's on, which it can't be so
    # soon after a cut. And a reading at any time that shows more switch-ons than the last one means the
    # plug switched off and on unseen: that's a cut too.
    plug_mqtt: str = ""             # the plug's MQTT broker, host:port; "" for none
    plug_prefix: str = ""           # the plug's MQTT prefix
    plug_check_seconds: float = 10.0
    plug_on_watts: float = 50.0     # an X100-4K draws about 150 W on, and about 12 W in standby
    # With the plug's power on, a reading at or below this means the projector has none: it's been
    # unplugged from the plug, say, as on 17 November 2026. The bridge then sends it nothing, and once it
    # draws power again, gives it the same quiet as after any cut. Its standby has never read below 11.5 W,
    # and the dip as it starts never below 5.6 W.
    plug_unplugged_watts: float = 3.0
    # Telling on from standby by the plug's watts (plug_state, X100_PLUG_STATE; the X100-4K's rules then apply
    # from the start). While the plug's readings are fresh, the bridge asks the projector nothing except what a
    # command needs: no polls, no power checks, and no reading before "on", nor in standby when the bridge starts or
    # its power comes back (until 28 December 2026 there was one full reading then). It still checks once, just after
    # "on", that the projector has stopped answering about its volume, so that a hang gets an answer at once.
    # At or below plug_standby_watts it's in standby, at plug_on_watts or more it's on, and in between it's
    # starting up or going off, whichever way it was heading. In between for longer than plug_follow_seconds,
    # it's on (a dim picture, say), unless the bridge switched it off. The plug sends a reading about once a
    # minute and on any change: with none for plug_stale_seconds, the bridge asks the projector as usual until
    # they're back, starting with the power query alone. Before that, with none for plug_overdue_seconds, one has
    # gone missing: the plug is out of touch, and something may have switched the projector since. So no command is
    # answered by it from then on (_make_sure): until 28 December 2026, "on" could get "ok" with nothing sent. The
    # backstop won't cut the power by it either. The bridge doesn't start its own questions that soon, as those are
    # the risk. Until 17 November 2026, in every standby period, hung or not, the bridge asked it everything
    # just after it went off (the poll that saw the standby, and the check after it), and 9 of 28 hung. Going by
    # the watts, 2 of about 35 did to 17 December. So the questions matter, but they aren't the only cause.
    plug_state: bool = False
    plug_standby_watts: float = 25.0
    plug_follow_seconds: float = 90.0
    plug_stale_seconds: float = 180.0
    plug_overdue_seconds: float = 90.0
    # The backstop (plug_backstop, X100_PLUG_BACKSTOP; off by default; docs/plug-backstop.md): power-cycling a hung
    # projector through its plug. When the bridge's own "on" hasn't started it 2 s later (volume still answers),
    # and the plug's readings show no change at all in its draw by plug_cause_seconds after the "on", it's hung. The
    # bridge then switches the plug off, and back on backstop_off_seconds later (the plug's own auto_on is the net:
    # 2 minutes after it went off, on Nick's), leaves the projector alone as after any cut, and sends "on" again once
    # its plug shows it in standby. Also when asked ("restart the projector"), and then "on" afterwards too.
    # Never while it draws more than plug_standby_watts, or has in the last backstop_calm_seconds, or while its draw
    # is changing, or within start_hold_seconds of a start or an "off" its draw showed: a restart that comes too soon
    # for that is promised, and done once it may be, unless the projector starts, or "off" is asked, or its power is
    # cut some other way meanwhile, and never more than backstop_wait_seconds after it was promised. (Until 17 December
    # 2026 it was refused, and had to be asked for again.) Never without fresh readings from the plug, or a way to
    # switch it (a broker login, plug_control_user). By itself, at most once per hang: if the "on" after it hangs too,
    # it stops, and doesn't again until the projector has next started. Asking still works. A plug that doesn't report
    # the switch within backstop_switch_seconds is given up on, and its "on" is sent again every
    # backstop_switch_seconds until its power is back, for up to backstop_power_back_seconds. What it's doing is noted
    # in state_dir, so that a bridge restarted in the middle of it finishes it, and still leaves the booting projector
    # alone (one that was only waiting is forgotten: nothing has been cut yet).
    plug_backstop: bool = False
    plug_control_user: str = ""
    plug_control_password: str = ""
    plug_cause_seconds: float = 10.0  # also how soon a start or an "off" counts as the bridge's (plugwatch.py)
    backstop_off_seconds: float = 30.0
    backstop_calm_seconds: float = 30.0
    backstop_switch_seconds: float = 10.0
    backstop_power_back_seconds: float = 180.0
    backstop_wait_seconds: float = 180.0
    # Where the bridge keeps what one restarted in the middle of something has to know: its timers (the hold after a
    # start, the quiet after a cut: timers.json), and the backstop's note. "" is nowhere: then it starts afresh.
    state_dir: str = ""
    warmup_seconds: float = 90.0
    cooldown_seconds: float = 5.0
    settle_seconds: float = 15.0
    start_answers_seconds: float = 45.0  # by when it usually answers about its input after a start (from 40 to 43 s)
    start_hold_seconds: float = 120.0
    power_up_quiet_seconds: float = 300.0
    outage_probe_seconds: float = 30.0
    start_check_seconds: float = 2.0   # after "on", when to check it started (it stops answering volume)
    off_check_seconds: float = 4.0     # after an "off" it didn't answer, how long its draw has to show it went off
    volume_step_delay: float = 0.05
    pending_check_interval: float = 1.0
    summary_seconds: float = 86400.0          # how often to log what was asked and missed, and for how long
    scenes: Dict[str, int] = field(default_factory=dict)  # Alexa scene name -> remote key code
    shadow_topic_prefix: str = "$aws/things"  # only changed for tests against a local broker
    local_api_bind: str = "127.0.0.1:8661"    # "off" disables the local API
    local_api_token: str = ""
    # How long a local command waits for the bridge to get to it before it's dropped, and then to be carried out
    local_api_timeout: float = 10.0

    @property
    def aws_enabled(self) -> bool:
        return bool(self.iot_endpoint)

    @property
    def plug_enabled(self) -> bool:
        return bool(self.plug_mqtt.strip())

    @property
    def local_api_enabled(self) -> bool:
        return self.local_api_bind.strip().lower() not in ("", "off", "none", "false", "0")

    @property
    def cmd_topic(self) -> str:
        return f"x100/{self.thing_name}/cmd"

    @property
    def shadow_update_topic(self) -> str:
        return f"{self.shadow_topic_prefix}/{self.thing_name}/shadow/update"

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(
            thing_name=e("THING_NAME", "x100-projector"),
            iot_endpoint=e("AWS_IOT_ENDPOINT", ""),
            iot_port=int(e("AWS_IOT_PORT", "8883")),
            cert_file=e("CERT_FILE", "certs/bridge.crt"),
            key_file=e("KEY_FILE", "certs/bridge.key"),
            ca_file=e("CA_FILE", "certs/AmazonRootCA1.pem"),
            mqtt_tls=_env_bool("MQTT_TLS", True),
            inputs_file=e("X100_INPUTS_FILE", "inputs.json"),
            one_way=_env_bool("X100_ONE_WAY", False),
            pjlink_host=e("X100_PJLINK_HOST") or None,
            pjlink_port=int(e("X100_PJLINK_PORT", "4352")),
            pjlink_password=e("X100_PJLINK_PASSWORD") or None,
            poll_interval=_env_float("POLL_INTERVAL", 30.0),
            heartbeat_interval=_env_float("HEARTBEAT_INTERVAL", 60.0),
            cmd_max_age=_env_float("CMD_MAX_AGE", 60.0),
            auto_power_on=_env_bool("AUTO_POWER_ON", True),
            warmup_seconds=_env_float("X100_WARMUP_SECONDS", 90.0),
            cooldown_seconds=_env_float("X100_COOLDOWN_SECONDS", 5.0),
            settle_seconds=_env_float("X100_SETTLE_SECONDS", 15.0),
            start_hold_seconds=_env_float("X100_START_HOLD_SECONDS", 120.0),
            power_up_quiet_seconds=_env_float("X100_POWER_UP_QUIET_SECONDS", 300.0),
            outage_probe_seconds=_env_float("X100_OUTAGE_PROBE_SECONDS", 30.0),
            power_check_seconds=_env_float("X100_POWER_CHECK_SECONDS", 2.0),
            x100_quirks=_env_bool("X100_QUIRKS", False),
            plug_mqtt=e("X100_PLUG_MQTT", ""),
            plug_prefix=e("X100_PLUG_PREFIX", "").strip().strip("/"),
            plug_state=_env_bool("X100_PLUG_STATE", False),
            plug_standby_watts=_env_float("X100_PLUG_STANDBY_WATTS", 25.0),
            plug_on_watts=_env_float("X100_PLUG_ON_WATTS", 50.0),
            plug_unplugged_watts=_env_float("X100_PLUG_UNPLUGGED_WATTS", 3.0),
            plug_backstop=_env_bool("X100_PLUG_BACKSTOP", False),
            plug_control_user=e("X100_PLUG_CONTROL_USER", "").strip(),
            plug_control_password=e("X100_PLUG_CONTROL_PASSWORD", ""),
            backstop_off_seconds=_env_float("X100_BACKSTOP_OFF_SECONDS", 30.0),
            # systemd's StateDirectory= (deploy/x100-bridge.service) sets STATE_DIRECTORY
            state_dir=e("X100_STATE_DIR", "") or e("STATE_DIRECTORY", "").split(":")[0],
            scenes=parse_scenes(e("X100_SCENES", "")),
            shadow_topic_prefix=e("SHADOW_TOPIC_PREFIX", "$aws/things"),
            local_api_bind=e("LOCAL_API_BIND", "127.0.0.1:8661"),
            local_api_token=e("LOCAL_API_TOKEN", ""),
            local_api_timeout=_env_float("LOCAL_API_TIMEOUT", 10.0),
        )


def parse_scenes(text: str) -> Dict[str, int]:
    """X100_SCENES='{"Projector Focus": "0x92"}' -> {"Projector Focus": 146}."""
    if not text or not text.strip():
        return {}
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("X100_SCENES must be a JSON object of name -> key code")
    scenes: Dict[str, int] = {}
    for name, code in raw.items():
        value = int(code, 0) if isinstance(code, str) else int(code)
        if not 0 <= value <= 0xFF:
            raise ValueError(f"scene {name!r}: key code must be a byte")
        if not name.strip() or len(name) > 128:
            raise ValueError(f"scene name {name!r} must be 1-128 characters")
        scenes[name.strip()] = value
    return scenes


class BridgeError(Exception):
    """An error with an Alexa ErrorResponse type attached. ``reason``, where there is one, says in a word what
    went wrong, for the listener to say so out loud (x100_listener/replies.py): "plug_off", "plug_checking",
    "booting", "booting_minute", "unreachable", "not_started", "just_started", "looks_on", "projector_off",
    "refused", and from the backstop, "restart_busy", "restart_on", "restart_wait", "restart_unable",
    "restart_failed" or "hung_again". An answer that's ok can carry one too (see _ack): "restarting" (it was hung,
    and is being restarted at the wall) or "restart" (as asked), "restarting_soon" or "restart_soon" (the same, but
    not for a minute or two, as it's only just been switched), and after a restart, the news of how it went. Or
    "queued_on_held": it will be switched on, but not until the hold after its last start is over."""

    def __init__(self, code: str, message: str, reason: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason


@dataclass
class Pending:
    op: Dict[str, Any]
    wait_for: PowerState
    deadline: float
    cmd_id: str


@dataclass
class _Waiter:
    """A local-API caller blocked in ``submit_and_wait``."""
    event: threading.Event = field(default_factory=threading.Event)
    result: Optional[Dict[str, Any]] = None
    asked: float = field(default_factory=time.monotonic)
    begun: bool = False    # the loop has got to its command, and is carrying it out
    dropped: bool = False  # it gave up before that, so the loop won't


@dataclass
class State:
    power: PowerState = PowerState.UNKNOWN
    power_since: float = field(default_factory=time.monotonic)
    input: Optional[str] = None
    input_code: Optional[int] = None
    volume: Optional[int] = None
    muted: Optional[bool] = None
    connected: bool = False

    def set_power(self, power: PowerState) -> None:
        if power != self.power:
            self.power = power
            self.power_since = time.monotonic()


class BridgeCore:
    def __init__(self, cfg: Config, projector: Projector, inputs: InputMap,
                 publish: Callable[[Dict[str, Any]], None], pjlink: Optional[PJLink] = None,
                 clock: Callable[[], float] = time.time, uptime: Optional[Callable[[], Optional[float]]] = None,
                 plug_switch: Optional[Any] = None):
        """``uptime``: how long this computer has been running (see system_uptime), so that a bridge
        starting with the computer, perhaps after a mains cut, leaves a booting projector alone.
        ``plug_switch``: for the backstop, what switches the plug (plug.PlugSwitch): ``can_switch()``, and
        ``switch(on)``, which says whether it could send it."""
        self.cfg = cfg
        self.proj = projector
        self.inputs = inputs
        self.publish = publish
        self.pjlink = pjlink
        self.clock = clock
        self.state = State()
        self.pending: Deque[Pending] = deque()
        self.queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.seen_ids: Deque[str] = deque(maxlen=128)
        self._last_published: Optional[Dict[str, Any]] = None
        self._next_poll = 0.0
        self._next_full_poll = 0.0              # between full polls, just the power query (see Config)
        self._next_heartbeat = 0.0
        self._fast_until = 0.0
        self._next_pending_check = 0.0
        self._full_publish = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._waiters: Dict[str, _Waiter] = {}
        self._waiters_lock = threading.Lock()
        # For projectors whose power query says "on" in standby too (see Projector.power_reading):
        self._power_query_lies = cfg.x100_quirks or cfg.plug_state
        self._sent_on: Optional[float] = None   # when we last switched it on / off (monotonic)
        self._sent_off: Optional[float] = None
        self._confirmed_at = 0.0                # when a reading last confirmed the power state
        self._started_at: Optional[float] = None  # when it last came out of standby, if we know
        self._seen = PowerState.UNKNOWN         # the latest reading, before _settle_power's adjustments
        self._last_reading: Optional[PowerReading] = None  # what it answered, for the log
        self._start_confirmed = False           # our last "on" was seen to start it
        self._on_answered = True                # ...and acknowledged
        self._answered_at: Optional[float] = None  # since when it has answered about its input in this start, and when
        self._silent_at: Optional[float] = None    # it was last asked and didn't (see _takes_commands)
        self._came_on_at: Optional[float] = None  # when the bridge last took it as on, however it got there
        # The link: it stopped answering (power queries only, now and then), or it has just started
        # answering again and may be booting (silence).
        self._lost_since: Optional[float] = None
        self._lost_said = False                 # logged that it isn't answering
        self._quiet_until = 0.0
        self._keeping = False                   # its timers, in state_dir: see _keep_timers
        self._kept: Optional[Dict[str, Any]] = None  # as last written
        self._keep_failed = False
        # After a power cut its standby can answer just like on, for hours. So since a cut, or since the
        # bridge started (it can't know what happened before), until it's seen in standby or starting, a
        # reading that says "on" may be wrong. Holds what it's been doubted since, or "" once it can tell.
        self._doubt_on = ""
        self._looked_on = False                 # and a reading has said "on" since: one of the two
        self._start_doubted = False             # the hold now running began with such a reading, so it may be no start
        self._full_reading_due = False          # as the bridge starts, or its power is back: learn what it's doing
        self._confirm_standby_at: Optional[float] = None  # a standby reading after on, to be checked again
        # For the log, so that a hang, and a week of watching, explain themselves: what was asked and
        # missed since it last went to standby, and since the last daily summary, and time in each state.
        self._off_at: Optional[float] = None    # when it last went to standby (wall clock), and how
        self._off_how = ""
        self._since_off: "Counter[str]" = Counter()
        self._today: "Counter[str]" = Counter()
        self._time_in: Dict[str, float] = {}
        self._time_mark = time.monotonic()
        self._next_summary = time.monotonic() + cfg.summary_seconds
        self._uptime = uptime
        # The plug on its mains, if any (see Config): what it last said about its output and its count of
        # switch-ons, and when, after it reconnects, its silence counts as a restart. Its reports arrive from
        # another thread.
        self._plug_news: "queue.Queue[tuple]" = queue.Queue()
        self._plug_output: Optional[bool] = None
        self._plug_unpowered = ""  # its output is on, but the projector draws nothing: how it lost its power
        self._plug_switch_ons: Optional[int] = None
        self._plug_check_until: Optional[float] = None
        # With plug_state: its latest watts, and when, and whether the bridge is going by them (see Config).
        self._plug_watts: Optional[float] = None
        self._plug_read_at: Optional[float] = None
        self._plug_band = ""                    # "standby", "between" or "on", as last acted on
        self._watts_dropped = False             # a command needed to know, and the last one was overdue (_make_sure)
        self._by_watts = False
        self._watts_wait_from: Optional[float] = None  # when the bridge started waiting for the plug's first reading
        self._watts_said_missing = False
        # For the log: the bridge's exchanges with the projector since the last line about them, in words, and
        # what they were for (see _serial_said). Only the bridge's own thread talks to the projector.
        self._serial_heard: List[str] = []
        self._serial_for = ""
        projector.on_exchange = self._heard_serial
        # What the projector's draw says it did (plugwatch.py), and the standby period now running: its start,
        # how it began and what the plug saw then, and when the full readings came (see _period_ended).
        self._plug_watch = PlugWatch(cfg.plug_unplugged_watts, cfg.plug_standby_watts, cfg.plug_on_watts, self._stamp,
                                     cfg.plug_cause_seconds)
        self._period_open = False
        self._period_cut = False                # it began with a power cut
        self._off_mono: Optional[float] = None  # when it began (time.monotonic)
        self._off_fell = ""                     # "its draw fell at 10:53:58"
        self._period_readings: List[float] = []  # seconds into the period of its first few full readings
        # From the plug's readings, for the backstop's rules: since when the projector has drawn no more than in
        # standby (None while it draws more), the last start and "off" its draw showed, and the bridge's last "on"
        # that its draw showed no reaction to, or that there were no readings to tell.
        self._plug_calm_since: Optional[float] = None
        self._plug_start_at: Optional[float] = None
        self._plug_off_at: Optional[float] = None
        self._plug_ignored_on: Optional[float] = None
        self._plug_unread_on: Optional[float] = None
        # The backstop (see Config), which restarts a hung projector at the wall, through its plug.
        self._switch = plug_switch
        self._bs_state = ""            # "" (nothing doing), "verdict" (waiting for its draw to confirm a hang),
        # "waiting" (until it may cut its power, as it went off a moment ago, say), "off_sent", "off", "on_sent" (the
        # plug told to switch), "booting", "starting" (its "on" after), or "resume" (a bridge restarted in the middle
        # of one, waiting for the plug's first reading)
        self._bs_since = 0.0           # when it got there (time.monotonic)
        self._bs_found = ""            # how this one began: "a hang", or "asked"
        self._bs_found_at = 0.0        # and when (time.monotonic)
        self._bs_on_at: Optional[float] = None  # the bridge's "on" that found the hang
        self._bs_then_on = True        # "on" once it has restarted (not if "off" is asked meanwhile)
        self._bs_sent_at = 0.0         # when it last told the plug to switch
        self._bs_cut_at = 0.0          # when it told the plug to switch off, and when its power came back (wall
        self._bs_back_at: Optional[float] = None  # clock), for its note (see _note)
        self._bs_paused = ""           # it won't restart it by itself again until it has started: why
        self._bs_news = ""             # how the last restart went, for the next command: "restart_failed", say
        self._reply_reason = ""        # for the command being answered, when it's ok: "restarting", say

    # ------------------------------------------------------------------ intake
    def submit(self, payload: Any) -> None:
        """Called from the MQTT thread. Validates and queues; never blocks."""
        try:
            msg = json.loads(payload) if isinstance(payload, (bytes, str)) else dict(payload)
        except (ValueError, TypeError):
            log.warning("ignoring non-JSON command: %r", payload[:200] if payload else payload)
            return
        if not isinstance(msg, dict):
            log.warning("ignoring command that isn't an object: %r", msg)
            return
        self.queue.put(msg)

    def submit_and_wait(self, ops: List[Dict[str, Any]], timeout: float = 10.0) -> Dict[str, Any]:
        """Queue a command and block until the bridge loop acknowledges it.

        Used by the local API, from its own threads. Returns ``ok``, ``deferred``,
        ``code``/``message`` on failure, and the projector ``state`` straight
        after the command.

        If the loop doesn't get to it within ``timeout`` (it's busy, or isn't
        running), the command is dropped, and ``TimeoutError`` says so: its caller
        may now do something else about it, so it mustn't go out later. Once begun,
        it has as long again to finish, so that its caller hears what came of it.
        """
        cmd_id = uuid.uuid4().hex
        waiter = _Waiter()
        with self._waiters_lock:
            self._waiters[cmd_id] = waiter
        self.queue.put({"id": cmd_id, "ops": ops})  # no "ts", as this is its time limit
        answered = waiter.event.wait(timeout)
        if not answered:
            with self._waiters_lock:
                waiter.dropped = not waiter.begun
            if waiter.dropped:  # it stays in _waiters, which tells the loop: see _still_wanted
                raise TimeoutError(f"the bridge didn't get to it within {timeout:g} s, so it has dropped it: "
                                   "nothing was sent")
            answered = waiter.event.wait(timeout)
        with self._waiters_lock:
            self._waiters.pop(cmd_id, None)
        if not answered:
            raise TimeoutError(f"the bridge had begun on it, but hadn't finished {timeout:g} s later: it may still "
                               "go through")
        assert waiter.result is not None
        return waiter.result

    def _still_wanted(self, cmd_id: str, ops: Any) -> bool:
        """As the loop gets to a command: whether to carry it out. Not if its caller has given up on it. One from
        MQTT has no caller waiting here, only its age (Config.cmd_max_age)."""
        with self._waiters_lock:
            waiter = self._waiters.get(cmd_id)
            if waiter is None:
                return True
            if not waiter.dropped:
                waiter.begun = True
                return True
            del self._waiters[cmd_id]
        log.warning("dropping command %s: the bridge got to it after %.0f s, and its caller had given up by then",
                    ops, time.monotonic() - waiter.asked)
        return False

    def request_full_publish(self) -> None:
        """Called after (re)connecting to AWS: push the whole state again."""
        self._full_publish.set()

    def plug_status(self, output: bool, watts: Optional[float] = None, source: str = "",
                    switch_ons: Optional[int] = None) -> None:
        """Called from the plug's MQTT thread with each reading: whether its output is on, the watts the
        projector draws, what last switched it ("button", "init" for its start-up, ...), and how many times
        its output has been switched on."""
        self._plug_news.put(("status", output, watts, source, switch_ons, time.monotonic()))

    def plug_reconnected(self) -> None:
        """Called from the plug's MQTT thread when the plug reconnects to its broker: it may have restarted."""
        self._plug_news.put(("reconnected",))

    # ------------------------------------------------------------------ loop
    def start(self) -> None:
        if self._power_query_lies:
            self._say_quirky("X100_QUIRKS is set" if self.cfg.x100_quirks else "X100_PLUG_STATE is set")
        if self.cfg.plug_state:
            self._watts_wait_from = time.monotonic()
            self._full_reading_due = True  # if it's on, for its input and volume: see _go_by_watts
            log.info("X100_PLUG_STATE is set: while the plug's readings are fresh, telling on from standby by what "
                     "the projector draws (standby at %g W or less, on at %g W or more), and asking it nothing but "
                     "what a command needs", self.cfg.plug_standby_watts, self.cfg.plug_on_watts)
        self._doubt("the bridge started")
        self._recall_timers()
        up = self._uptime() if self._uptime is not None else None
        if up is not None and up < self.cfg.power_up_quiet_seconds:
            self._quiet_for(self.cfg.power_up_quiet_seconds - up)
            self._doubt("this computer started")
            log.info("this computer started %.0f s ago, perhaps with the projector after a power cut: leaving the "
                     "projector alone until %s, as questions while it boots can hang it", up, self._quiet_end())
        if self.cfg.plug_backstop:
            if self._switch is None:
                log.warning("X100_PLUG_BACKSTOP is set, but the bridge has no way to switch the projector's plug (it "
                            "needs X100_PLUG_MQTT, X100_PLUG_PREFIX and X100_PLUG_CONTROL_USER): it won't restart the "
                            "projector at the wall")
            else:
                log.info("X100_PLUG_BACKSTOP is set: a hung projector is restarted at the wall through its plug (off "
                         "for %s), by itself at most once per hang, and when asked", self._span(self.cfg.backstop_off_seconds))
        self._resume_backstop()
        self._thread = threading.Thread(target=self._run, name="bridge-core", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.step(timeout=0.25)
            except Exception:  # pragma: no cover - keep the bridge alive
                log.exception("unexpected error in bridge loop")
                time.sleep(1)

    def step(self, timeout: float = 0.0) -> None:
        """One iteration: handle a command if one arrives, otherwise housekeeping."""
        self._take_plug_news()
        try:
            msg = self.queue.get(timeout=timeout) if timeout else self.queue.get_nowait()
        except queue.Empty:
            msg = None
        if msg is not None:
            self._take_plug_news()  # what the plug said while the bridge waited counts first
            self._handle(msg)
        if self._bs_state:
            self._backstop_step()
        now = time.monotonic()
        if self.pending and now >= self._next_pending_check:
            self._next_pending_check = now + self.cfg.pending_check_interval
            self._run_pending()
        if now >= self._next_poll:
            self.poll()
        if now >= self._next_summary:
            self._summarise()
        self._keep_timers()
        if self._full_publish.is_set() or now >= self._next_heartbeat:
            self._full_publish.clear()
            self._publish_state(force=True)

    # ------------------------------------------------------------------ commands
    def _handle(self, msg: Dict[str, Any]) -> None:
        cmd_id = msg.get("id")
        if not isinstance(cmd_id, str) or not cmd_id:
            log.warning("ignoring command without id: %s", msg)
            return
        if cmd_id in self.seen_ids:
            log.info("duplicate delivery of %s ignored", cmd_id)
            return
        self.seen_ids.append(cmd_id)
        if not self._still_wanted(cmd_id, msg.get("ops")):
            return
        ts = msg.get("ts")
        if isinstance(ts, (int, float)) and self.cfg.cmd_max_age > 0:
            age = self.clock() - ts / 1000.0
            if age > self.cfg.cmd_max_age:
                log.warning("dropping %s: %.0fs old (check the bridge clock if this repeats)", cmd_id, age)
                return
            if age < -5:
                log.warning("command %s is from %.0fs in the future -- is this machine's clock right?", cmd_id, -age)
        ops = msg.get("ops")
        if not isinstance(ops, list) or not ops:
            self._ack(cmd_id, BridgeError("INVALID_DIRECTIVE", "no ops"))
            return
        if not all(isinstance(op, dict) for op in ops):
            self._ack(cmd_id, BridgeError("INVALID_DIRECTIVE", "each op must be an object"))
            return
        log.info("command %s: %s", cmd_id, ops)
        self._count("commands")
        error: Optional[BridgeError] = None
        deferred = False
        self._reply_reason = ""
        self._serial_begin(f"command {describe_ops(ops)}")
        try:
            for op in ops:
                deferred = self._apply(op, cmd_id) or deferred
        except BridgeError as exc:
            error = exc
        except Unreachable as exc:
            self._link_failed()
            error = BridgeError("ENDPOINT_UNREACHABLE", f"projector unreachable: {exc}", "unreachable")
        except FunctionDisabled as exc:
            error = BridgeError("NOT_IN_OPERATION", f"projector refused the command: {exc}", "refused")
        except (ProjectorError, ValueError) as exc:
            error = BridgeError("INTERNAL_ERROR", str(exc))
        self._serial_said()
        if not self._on_held():
            self._fast_poll()
        reason = self._reply_reason
        if self._bs_news and not self._bs_state:  # how the last restart went, with the next answer it fits
            if error is None and not reason:
                reason, self._bs_news = self._bs_news, ""
            elif error is not None and error.reason in ("not_started", "just_started"):
                error.reason, self._bs_news = self._bs_news, ""  # "just_started": by the restart, which didn't help
        # Answer first. The state in the ack already reflects the write (_apply
        # records it), and reading everything back costs several round trips.
        self._ack(cmd_id, error, deferred=deferred, reason=reason)
        if error is None and not deferred and not self.cfg.one_way and not self._by_watts and not self._hands_off():
            self._refresh_quietly()
            self._publish_state()

    def _current_power(self) -> PowerState:
        if self.cfg.one_way:
            return self._optimistic_power()
        if self._go_by_watts():
            return self._power_from_watts()  # not a word to the projector
        if self._in_cooldown():
            return self.state.power  # nothing a reading could add: it already looks like standby
        return self._settle_power(self._read_power().state)

    def _read_power(self) -> PowerReading:
        self._count("full readings")
        if self._period_open and self._off_mono is not None and len(self._period_readings) < 5:
            self._period_readings.append(time.monotonic() - self._off_mono)
        self._full_reading_due = False  # whatever asked for this one, it's the reading that was due
        try:
            if self._confirm_standby_at is None:
                reading = self.proj.power_reading()
            else:  # checking a standby reading again: give it time to answer about its input
                reading = self.proj.power_reading(input_wait=self.cfg.confirm_input_wait)
        except Unreachable:
            self._link_failed()
            raise
        self.state.connected = True
        if reading.quirky and not self._power_query_lies:
            self._power_query_lies = True
            self._say_quirky("this projector answers 'on' to the power query in standby too")
        s = self.state
        if reading.source is not None:
            s.input_code = reading.source
            s.input = self.inputs.name_for_code(reading.source)
        if reading.volume is not None:
            s.volume = reading.volume
        if reading.muted is not None:
            s.muted = reading.muted
        self._last_reading = reading
        return reading

    def _doubt(self, since: str) -> None:
        """From now on a reading of on may be wrong (see _doubt_on). Not once it has been seen in standby, or
        starting: then ``since`` is ""."""
        self._doubt_on, self._looked_on = since, False

    def _say_quirky(self, why: str) -> None:
        log.info("%s: telling standby, start-up and on apart from its other answers", why)
        if self.cfg.power_check_seconds > 0:
            log.info("in standby, only asking it whether it has power, every %g s, as other questions "
                     "hang it if it's booting after a power blip: the rest waits for a command",
                     self.cfg.power_check_seconds)

    def _in_cooldown(self) -> bool:
        return (self._power_query_lies and self._sent_off is not None
                and time.monotonic() - self._sent_off < self.cfg.cooldown_seconds)

    def _settle_power(self, seen: PowerState) -> PowerState:
        """The state the bridge acts on: a reading, adjusted for our own recent power commands.

        Only for a projector whose power query can't be trusted (the X100-4K). Straight after
        "off" it already looks like standby, but needs a moment before it takes an "on". While it
        starts up its answers are patchy, sometimes looking like standby for a few seconds, so
        within warmup_seconds of our "on" only an answer about its input counts.
        """
        now = time.monotonic()
        self._seen = seen
        power = seen
        adjusted = ""  # why the bridge takes it as something other than the reading, for the log
        if self._power_query_lies:
            if seen in (PowerState.OFF, PowerState.WARMING):
                self._doubt("")  # a standby, or a start, that can't be mistaken for on
            elif seen == PowerState.ON and self._doubt_on:
                self._looked_on = True
            if self._in_cooldown():
                power = PowerState.ON if seen == PowerState.ON else PowerState.COOLING
                adjusted = "the bridge has just sent 'off'"
            elif self._sent_on is not None and now - self._sent_on < self.cfg.warmup_seconds:
                adjusted = f"the bridge sent 'on' {now - self._sent_on:.0f} s ago"
                if seen == PowerState.ON:
                    power = PowerState.ON
                elif self.state.power == PowerState.ON:
                    # Just after it first answers, a gap is a start-up hiccup; later, believe it.
                    settling = now - self.state.power_since < self.cfg.settle_seconds
                    power = PowerState.ON if settling else seen
                elif (self.state.power == PowerState.OFF and self._came_on_at is not None
                      and self._came_on_at >= self._sent_on):
                    adjusted = ""  # it has been on since, and gone off again (its remote, say): not still starting
                else:
                    power = PowerState.WARMING  # never resent: a second "on" while it starts can hang it
        prev = self.state.power
        if (self._power_query_lies and self.cfg.standby_confirm_seconds > 0 and prev == PowerState.ON
                and self._sent_off is None):  # after the bridge's "off", standby is what it expects
            if power == PowerState.OFF and self._confirm_standby_at is None:
                self._confirm_standby_at = now + self.cfg.standby_confirm_seconds
                log.info("the projector looks like standby, but it was on: checking again in %.0f s before "
                         "believing it", self.cfg.standby_confirm_seconds)
                self._seen, self._confirmed_at = seen, now
                return PowerState.ON  # for now
            if power != PowerState.OFF and self._confirm_standby_at is not None:
                log.info("the projector answered about its input this time: it's still on")
        self._confirm_standby_at = None  # a second reading agreed, or it isn't standby after all
        if power == PowerState.OFF:
            if not self._start_held():
                self._started_at = None
        elif ((power == PowerState.WARMING and prev != PowerState.WARMING)  # from on too: see _doubt_on
                or (power == PowerState.ON and prev in (PowerState.OFF, PowerState.COOLING))):
            # Out of standby without us: its remote, or its own button. The hold runs from here, even if one was
            # running already: it may have gone off and on again since. A dip in its answers as it starts looks the
            # same, so that makes the hold longer, never shorter.
            held = self._start_held()
            self._started_at = now
            self._start_doubted = bool(self._doubt_on) and not held
            if held:
                pass  # the change of state has its own line
            elif power == PowerState.WARMING and self._power_query_lies:
                # As it looks while it boots after a power cut, too: then the log can tell which it was.
                log.info("only the projector's power query answers, and the bridge didn't start it: its remote or "
                         "its own button did, or it's booting after a power blip")
            elif self._power_query_lies and self._doubt_on:  # without the plug's watts, it can't tell which
                log.info("the projector answers as if it were on, and the bridge didn't start it: its remote or its "
                         "own button did, or it's the standby that answers as if it were on, after a power cut")
            else:
                log.info("the projector is %s, and the bridge didn't start it: its remote or its own button did",
                         "starting up" if power == PowerState.WARMING else "on")
        reading = self._last_reading
        looked = reading.describe() if reading is not None and reading.state == seen else seen.value
        self._set_power(power, f"reading {looked}" + (f", taken as {power.value}: {adjusted}" if power != seen else ""))
        self._confirmed_at = now
        return power

    def _set_power(self, power: PowerState, why: str, how: str = "") -> None:
        """Every change in the power state the bridge acts on goes through here, and into the log: after an
        incident, that shows what the projector looked like and when. ``how``: it's in standby because of a
        power cut, which starts a new standby period even if it was in standby already."""
        old = self.state.power
        if power != old:
            self._serial_said()  # what it answered, before what the bridge makes of it
        if power != old and old != PowerState.UNKNOWN:  # the first reading has its own line
            log.info("projector: %s -> %s (%s)", old.value, power.value, why)
        if power != old:
            self._tally_time()
        standby = (PowerState.OFF, PowerState.COOLING)
        if power in standby and (old not in standby or how):
            if how:
                self._period_began(how, cut=True)
            elif old == PowerState.UNKNOWN:
                self._period_began("it was already in standby when the bridge started")
            elif why == "the bridge sent 'off'":
                self._period_began("the bridge switched it off")
            elif (old == PowerState.WARMING and self._power_query_lies and self._sent_on is not None
                  and not self._start_confirmed):
                pass  # the bridge's "on" didn't start it: the same standby goes on (see _confirm_start)
            else:
                self._period_began("its remote, or the projector itself, switched it off")
        elif old in standby and power in (PowerState.WARMING, PowerState.ON) and why != "the bridge sent 'on'":
            if power == PowerState.ON and self._power_query_lies and self._doubt_on:
                self._period_ended("a reading of on the bridge didn't cause (its remote, or its own button, or the "
                                   "standby that answers as if it were on, after a power cut)")
            else:
                self._period_ended("a start the bridge didn't send (its remote, or its own button)")
        if power == PowerState.ON and old != PowerState.ON:
            self._came_on_at = time.monotonic()
        self.state.set_power(power)

    def _count(self, what: str) -> None:
        self._since_off[what] += 1
        self._today[what] += 1

    def _tally_time(self) -> None:
        now = time.monotonic()
        key = self.state.power.value
        self._time_in[key] = self._time_in.get(key, 0.0) + now - self._time_mark
        self._time_mark = now

    @staticmethod
    def _counts_text(counts: "Counter[str]", readings_at: str = "") -> str:
        checks, unanswered = counts["power checks"], counts["unanswered"]
        text = f"{checks} power checks ({unanswered} unanswered), {counts['full readings']} full readings"
        if readings_at:
            text += f" (at {readings_at})"
        if counts["outage probes"]:
            text += f", {counts['outage probes']} probes while it wasn't answering"
        if counts["plug readings"]:
            text += f", {counts['plug readings']} readings from the plug"
        return text

    @staticmethod
    def _plug_counts_text(counts: "Counter[str]") -> str:
        """For the daily line: what the plug saw, where it saw anything."""
        parts = []
        for kind, label in (("start", "starts"), ("off", "offs")):
            if counts[f"plug {kind}"]:
                parts.append(f"{counts[f'plug {kind}']} {label} ({counts[f'plug {kind} by the bridge']} by the bridge)")
        for key, label in (("plug press", "presses that didn't start it"), ("plug step", "steps in its standby draw"),
                           ("plug no_reaction", "'on's it ignored"),
                           ("plug no_off", "'off's it ignored"), ("plug boot", "boots"),
                           ("unplugged", "times unplugged"), ("plug offs", "plug offs"),
                           ("plug drop-outs", "plug drop-outs")):
            if counts[key]:
                parts.append(f"{counts[key]} {label}")
        return "; the plug saw " + ", ".join(parts) if parts else ""

    def _since_off_text(self) -> str:
        """For a hang: how long it had been in standby, how it got there, and what was asked meanwhile."""
        if self._off_at is None or self.state.power not in (PowerState.WARMING, PowerState.OFF):
            return ""
        hours = (self.clock() - self._off_at) / 3600
        when = time.strftime("%H:%M on %d %b", time.localtime(self._off_at))
        return (f". It had been in standby for {hours:.1f} h, since {when} ({self._off_how}). Meanwhile the "
                f"bridge made {self._counts_text(self._since_off)}")

    def _summarise(self) -> None:
        """Once a day: what was asked and missed, and how long it spent in each state."""
        self._tally_time()
        times = ", ".join(f"{state} {seconds / 3600:.1f} h" for state, seconds in sorted(self._time_in.items())
                          if seconds >= 36)
        restarts = (f", {self._today['restarts']} restarts at the wall ({self._today['restarts that worked']} worked)"
                    if self._today["restarts"] else "")
        log.info("in the last %.0f h: %s, %d commands, %d outages, %d hangs%s%s; %s", self.cfg.summary_seconds / 3600,
                 self._counts_text(self._today), self._today["commands"], self._today["outages"],
                 self._today["hangs"], restarts, self._plug_counts_text(self._today), times or "-")
        self._today, self._time_in = Counter(), {}
        self._next_summary = time.monotonic() + self.cfg.summary_seconds

    def _settling(self) -> bool:
        """Only just on after starting up: the X100-4K's answers keep changing for a few seconds."""
        s = self.state
        return (self._power_query_lies and s.power == PowerState.ON
                and time.monotonic() - s.power_since < self.cfg.settle_seconds)

    def _takes_commands(self) -> bool:
        """It's on: whether it takes anything but a power command yet. Without the plug, it does: "on" then means that
        it has answered about its input. But by its plug's watts it's on about 17 s after it starts, when it answers
        nothing but its power query for another half a minute, or longer. What's sent then is lost, and as it got no
        answer, it was taken for a power cut too. So while a command waits, the bridge asks about its input, every
        fast_poll_interval, until it answers. (That does no harm as it starts: without the plug, the bridge asks all
        the time.) Then it has settle_seconds to settle, as without the plug."""
        now, started = time.monotonic(), self._started_at
        if not self._by_watts or started is None or now - started >= self.cfg.warmup_seconds:
            return True
        if self._settling():
            return False  # it has only just begun to draw as much as when on: too soon to ask
        if self._answered_at is None or self._answered_at < started:
            silent = self._silent_at is not None and self._silent_at >= started
            if silent and now - (self._silent_at or 0.0) < self.cfg.fast_poll_interval:
                return False
            if not self.proj.answers_input():
                self._silent_at = now
                return False
            # If it answers the first time it's asked, it may have been doing so for a while.
            self._answered_at = now if silent else min(now, started + self.cfg.start_answers_seconds)
        return now - self._answered_at >= self.cfg.settle_seconds

    def _start_held(self) -> bool:
        """Within start_hold_seconds of it starting: no power command goes to an X100-4K (see Config)."""
        return (self._power_query_lies and self._started_at is not None
                and time.monotonic() - self._started_at < self.cfg.start_hold_seconds)

    def _gone_off_since(self, power: PowerState) -> bool:
        """Within the hold after a start, and in standby again: its remote, say, switched it off. Not a start whose
        answers dip, nor an "on" that didn't take: it has been on since, or at least the bridge's "on" was seen to
        start it."""
        been_on = (self._came_on_at is not None and self._started_at is not None
                   and self._came_on_at >= self._started_at)
        return (power in (PowerState.OFF, PowerState.COOLING) and self._start_held()
                and (been_on or self._start_confirmed))

    def _on_held(self) -> bool:
        """An "on" is waiting out the hold after a start. There's nothing to ask the projector until that's over:
        questions soon after it goes off may be what hangs it in standby."""
        return bool(self.pending) and self.pending[0].wait_for == PowerState.OFF and self._start_held()

    def _confirm_start(self) -> bool:
        """Only say "ok" to an "on" once the X100-4K has started: hung, it acknowledges "on" and stays
        in standby. Starting from standby, it stops answering about its volume at once, so a couple of
        seconds tell. If it hasn't, say so, but don't send another "on": that can hang it. Unless the
        backstop takes the hang on (see _hang_answer): then False, and it will restart it at the wall."""
        left = self.cfg.start_check_seconds - (time.monotonic() - (self._sent_on or 0.0))
        if left > 0:  # waiting for an answer to the "on" that never came can have taken as long
            time.sleep(left)
        if not self.proj.answers_volume():
            self._start_confirmed = True
            self._doubt("")
            self._bs_started()
            self._period_ended("the bridge's 'on': it started")
            return True
        self._serial_said()
        if not self._on_answered:
            # That's no hang, when it does acknowledge the "on". So nothing for the backstop, and it may be asked again.
            self._set_power(PowerState.OFF, "it didn't answer 'on', and hasn't started")
            self._sent_on = self._started_at = None
            raise BridgeError("NOT_IN_OPERATION", "the projector didn't answer 'on', and hasn't started: the command "
                              "was lost on its way, most likely. Ask again")
        self._count("hangs")
        log.warning("the projector acknowledged power on but hasn't started%s", self._since_off_text())
        self._period_ended("the bridge's 'on': it was acknowledged, but the projector didn't start")
        answer = self._hang_answer()
        if answer is not None:
            raise answer
        return False

    def _believed_off(self) -> bool:
        """Off by a recent reading: an "on" can go straight out without asking first. Not while a reading of on is
        doubted (see _doubt_on): then only its plug's watts have shown it in standby, and they have just stopped."""
        s = self.state
        return (not self.cfg.one_way and not self._by_watts and not (self._power_query_lies and self._doubt_on)
                and s.connected and s.power == PowerState.OFF
                and time.monotonic() - self._confirmed_at < self.cfg.poll_interval + 5)

    def _optimistic_power(self) -> PowerState:
        if self.pjlink is not None:
            try:
                power = self.pjlink.power()
                self._set_power(power, "PJLink says so")
                self.state.connected = True
                return power
            except PJLinkError as exc:
                log.debug("PJLink power read failed: %s", exc)
        s = self.state
        elapsed = time.monotonic() - s.power_since
        if s.power == PowerState.WARMING and elapsed >= self.cfg.warmup_seconds:
            self._set_power(PowerState.ON, "one-way: its warm-up time has passed")
        elif s.power == PowerState.COOLING and elapsed >= self.cfg.cooldown_seconds:
            self._set_power(PowerState.OFF, "one-way: its cool-down time has passed")
        return s.power

    def _defer(self, op: Dict[str, Any], wait_for: PowerState, cmd_id: str) -> bool:
        deadline = time.monotonic() + self.cfg.defer_timeout
        held = op.get("op") == "power" and self._start_held()
        if held and self._started_at is not None:  # it may wait out the whole hold, then expire as usual
            deadline = max(deadline, self._started_at + self.cfg.start_hold_seconds + self.cfg.defer_timeout)
        self.pending.append(Pending(op, wait_for, deadline, cmd_id))
        if held:
            log.info("deferring %s until %.0f s after the projector started (sooner, it can hang)",
                     op, self.cfg.start_hold_seconds)
        elif wait_for == PowerState.ON and self.state.power == PowerState.ON:
            log.info("deferring %s until the projector has settled (it has only just come on)", op)
        else:
            log.info("deferring %s until projector is %s", op, wait_for.value)
        return True

    def _defer_on(self, op: Dict[str, Any], cmd_id: str) -> bool:
        """An "on" that can't go out yet: it's only just going off, or it has gone off within the hold after a start,
        or it may have gone off and a second reading will tell. If it turns out to be on, it's dropped."""
        if self._start_held():
            self._reply_reason = "queued_on_held"  # a minute or two, not a few seconds
        return self._defer(op, PowerState.OFF, cmd_id)

    def _power_on_pending(self) -> bool:
        return any(p.op.get("op") == "power" and p.op.get("value") == "ON" for p in self.pending)

    def _apply(self, op: Dict[str, Any], cmd_id: str, from_pending: bool = False) -> bool:
        """Run (or defer) one op. Returns True if it was deferred.

        ``from_pending`` is set when the op is being replayed from the deferred
        queue, so it must not queue itself behind ops that came after it.
        """
        kind = op.get("op")
        value = op.get("value")
        if kind not in OP_KINDS:  # before touching the projector, so a typo isn't reported as "unreachable"
            raise BridgeError("INVALID_DIRECTIVE", f"unknown op {kind!r}")
        if self._bs_state:
            answer = self._while_restarting(kind, value)
            if answer is not None:
                return answer
        if not self.cfg.one_way:
            self._check_link()
        if kind == "restart":
            return self._restart_asked()
        self._make_sure(op)
        if kind == "power" and str(value).upper() == "ON" and self._believed_off():
            power = PowerState.OFF  # just switch it on: asking first would only add a delay
        else:
            power = self._current_power()
        queued = bool(self.pending) and not from_pending

        if kind == "power":
            want = str(value).upper()
            if want not in ("ON", "OFF"):
                raise BridgeError("INVALID_VALUE", f"power must be ON or OFF, not {value!r}")
            if not from_pending:  # the latest power command wins over any still waiting
                waiting = [p for p in self.pending if p.op.get("op") == "power"]
                if waiting:
                    self.pending = deque(p for p in self.pending if p.op.get("op") != "power")
                    log.info("dropping queued %s: superseded by power %s", [p.op for p in waiting], want)
            if want == "ON":
                if power == PowerState.ON:
                    self._check_not_cold(power)
                    if self._confirm_standby_at is None:
                        return False
                    return self._defer_on(op, cmd_id)  # it looked like standby just now: see _settle_power
                if self._gone_off_since(power):
                    return self._defer_on(op, cmd_id)
                if power == PowerState.WARMING or self._start_held():
                    if self._seen == PowerState.OFF and not self._start_confirmed:
                        # Started (or asked to) but it looks like standby: another "on" this soon can hang it.
                        since = self._started_at or self._sent_on
                        ago = f" {time.monotonic() - since:.0f} s ago" if since is not None else ""
                        raise BridgeError("NOT_IN_OPERATION", f"the projector was started{ago} but looks like "
                                          "it's in standby, and another 'on' this soon can hang it. If it hasn't "
                                          "started in a minute or two, switch it off at the wall for 30 seconds",
                                          "just_started")
                    return False  # it's starting up
                if power == PowerState.COOLING:
                    return self._defer_on(op, cmd_id)
                self._check_not_cold(power)
                self._send_on()
                # If it's hung, and the backstop has it, it's deferred: the "on" goes again once it has restarted.
                return self._power_query_lies and not self._confirm_start()
            if power in (PowerState.OFF, PowerState.COOLING):
                return False
            if power == PowerState.WARMING or self._settling() or self._start_held():
                return self._defer(op, PowerState.ON, cmd_id)
            self.pending.clear()  # nothing queued should run after we turn off
            sent_at, answered = self._send_power("off")
            if not answered and not self._went_off(sent_at):
                raise BridgeError("NOT_IN_OPERATION", "the projector didn't answer 'off', and it's still on: the "
                                  "command was lost on its way, most likely. Ask again")
            self._plug_watch.sent("off", sent_at)
            self._set_power(PowerState.COOLING, "the bridge sent 'off'")
            self._sent_off, self._sent_on, self._started_at = sent_at, None, None
            self._keep_timers()
            return False

        if kind == "input":
            d = self.inputs.find(str(value))
            if d is None or d.code is None:
                raise BridgeError("INVALID_VALUE", f"input {value!r} isn't configured")
            if power in (PowerState.OFF, PowerState.COOLING):
                if not self.cfg.auto_power_on:
                    raise BridgeError("NOT_IN_OPERATION", "projector is off", "projector_off")
                self._apply({"op": "power", "value": "ON"}, cmd_id)
                return self._defer({"op": "input", "value": d.alexa}, PowerState.ON, cmd_id)
            if power == PowerState.WARMING or queued:
                return self._defer({"op": "input", "value": d.alexa}, PowerState.ON, cmd_id)
            self._check_not_cold(power)
            if not self._takes_commands():
                return self._defer({"op": "input", "value": d.alexa}, PowerState.ON, cmd_id)
            self._select_input(d.alexa)
            return False

        if kind in ("volume", "volume_delta", "mute", "key"):
            self._validate(kind, value)
            if power == PowerState.WARMING or (queued and power != PowerState.OFF) or \
                    (power in (PowerState.OFF, PowerState.COOLING) and self._power_on_pending()):
                return self._defer(op, PowerState.ON, cmd_id)
            if power in (PowerState.OFF, PowerState.COOLING):
                raise BridgeError("NOT_IN_OPERATION", "projector is off", "projector_off")
            if not self._takes_commands():
                return self._defer(op, PowerState.ON, cmd_id)
            self._run_simple(kind, value)
            return False

        raise BridgeError("INVALID_DIRECTIVE", f"unknown op {kind!r}")

    def _send_on(self) -> None:
        sent_at, self._on_answered = self._send_power("on")
        self._plug_watch.sent("on", sent_at)
        self._set_power(PowerState.WARMING, "the bridge sent 'on'")
        if not self._power_query_lies:  # nothing more to learn: a projector that says what it's doing
            self._period_ended("the bridge's 'on'")
        self._sent_on, self._sent_off, self._start_confirmed = sent_at, None, False
        self._started_at, self._start_doubted = sent_at, False
        self._keep_timers()  # at once: the check that it started takes 2 s

    def _send_power(self, value: str) -> Tuple[float, bool]:
        """Sends "on" or "off", once, and says when it went out and whether it was answered. If it wasn't, the answer
        was lost, or the command was, or the projector has no power. The power query tells the last from the others: it
        answers that whatever it's doing. What it does next tells the first two apart (_confirm_start, _went_off)."""
        before = self.proj.sent_at
        try:
            (self.proj.power_on if value == "on" else self.proj.power_off)()
            return self.proj.sent_at, True
        except (Unreachable, UnexpectedReply) as exc:
            sent_at = self.proj.sent_at
            if sent_at == before:
                raise  # it never went out: the link is down
            lost = exc
        try:
            now = POWER_FROM_VALUE.get(self.proj.power_probe(timeout=self.cfg.power_check_wait))
        except Unreachable:
            raise  # no power, perhaps: then only the power query, until it's back (_link_failed)
        except ProjectorError:
            now = None  # an answer, all the same
        log.warning("no answer to '%s', but the projector answers its power query, so its power is on: going by what it "
                    "does now, not sending '%s' again (%s)", value, value, lost)
        if self._power_query_lies:
            return sent_at, False
        if now not in ((PowerState.WARMING, PowerState.ON) if value == "on" else (PowerState.COOLING, PowerState.OFF)):
            raise BridgeError("NOT_IN_OPERATION", f"the projector didn't answer '{value}', and hasn't done it: the "
                              "command was lost on its way, most likely. Ask again")
        return sent_at, True

    def _went_off(self, sent_at: float) -> bool:
        """After an "off" it didn't answer: whether it's going off all the same. Its draw falls within a second or two,
        and its plug says so at once. If the plug says nothing, it's asked about its input, once: it answers only while
        on, when the question does no harm."""
        while self._watch_watts() and time.monotonic() - sent_at < self.cfg.off_check_seconds:
            with self._plug_news.mutex:  # a look, no more: they're acted on afterwards, as after any "off"
                news = [n for n in self._plug_news.queue if n[0] == "status" and n[-1] >= sent_at]
            if any(not output or (watts is not None and watts < self.cfg.plug_on_watts) for _, output, watts, *_ in news):
                return True
            time.sleep(0.1)
        return not self.proj.answers_input()

    def _check_not_cold(self, power: PowerState) -> None:
        """After a power cut, the X100-4K's standby can answer just like on (see _doubt_on): until a reading
        has shown it in standby or starting, "on" isn't believed, and nothing is sent that would need it on.
        Its plug's watts can tell that standby from on (_standby_watts): then it's in standby, and "on" goes as
        from any other. A serial "on" started it from that standby all three times it was traced (6 and 7
        December 2026, once 61 s after its power came back, as the backstop would send it)."""
        if not (self._power_query_lies and self._doubt_on):
            return
        if power == PowerState.ON:
            raise BridgeError("NOT_IN_OPERATION", "the projector looks on, but after a power cut its standby can "
                              "look just the same, and it hasn't been seen in standby or starting since "
                              f"{self._doubt_on}, so the bridge has sent nothing. If it isn't on, start it with "
                              "its remote this once: after that the bridge can tell again", "looks_on")
        if power != PowerState.OFF:
            return
        # Standby while it's doubted: only the plug's watts say so, as a reading of standby would clear the doubt.
        watts = self._standby_watts()
        if watts is None:  # its readings have just gone stale: what they said may no longer hold
            raise BridgeError("NOT_IN_OPERATION", "after a power cut the projector's standby can answer just as if it "
                              "were on, and there are no recent readings from its plug to tell which it is, so the "
                              "bridge has sent nothing. If it isn't on, start it with its remote this once: after that "
                              "the bridge can tell again", "looks_on")
        if self._looked_on:
            log.info("sending 'on' from the standby that answers as if it were on, after a power cut: its plug shows "
                     "standby power (%.0f W)", watts)
        else:
            log.info("sending 'on' by its plug, which shows standby power (%.0f W): the projector itself hasn't been "
                     "asked since %s", watts, self._doubt_on)

    def _standby_watts(self) -> Optional[float]:
        """While a reading of on is doubted (see _doubt_on), what the projector draws, if its plug's fresh readings
        show standby power: then it's the standby that answers as if it were on, as on draws about 150 W. None if
        they don't, or there are none."""
        if not (self._power_query_lies and self._doubt_on and self.cfg.plug_state and self._watts_fresh()):
            return None
        watts = self._plug_watts
        return watts if watts is not None and watts <= self.cfg.plug_standby_watts else None

    @staticmethod
    def _validate(kind: str, value: Any) -> None:
        if kind == "volume" and (not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= VOLUME_MAX):
            raise BridgeError("VALUE_OUT_OF_RANGE", f"volume must be 0-{VOLUME_MAX}")
        if kind == "volume_delta" and (not isinstance(value, int) or isinstance(value, bool)):
            raise BridgeError("INVALID_VALUE", "volume_delta must be an integer")
        if kind == "mute" and not isinstance(value, bool):
            raise BridgeError("INVALID_VALUE", "mute must be true or false")
        if kind == "key" and (not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFF):
            raise BridgeError("INVALID_VALUE", "key must be a byte")

    def _select_input(self, alexa_name: str) -> None:
        d = self.inputs.find(alexa_name)
        assert d is not None and d.code is not None
        self.proj.select_source(d.code)
        self.state.input, self.state.input_code = d.alexa, d.code
        if self.cfg.one_way:
            self.state.muted = False

    def _run_simple(self, kind: str, value: Any) -> None:
        s = self.state
        if kind == "mute":
            self.proj.set_mute(bool(value))
            s.muted = bool(value)
        elif kind == "key":
            self.proj.key(int(value))
        elif kind == "volume":
            self._set_volume(int(value))
        elif kind == "volume_delta":
            delta = int(value)
            if self.cfg.one_way:
                for _ in range(min(abs(delta), VOLUME_MAX)):
                    (self.proj.volume_up if delta > 0 else self.proj.volume_down)()
                    time.sleep(self.cfg.volume_step_delay)
                if s.volume is not None:
                    s.volume = max(0, min(VOLUME_MAX, s.volume + delta))
            else:
                current = self.proj.volume()
                self._set_volume(max(0, min(VOLUME_MAX, current + delta)), current=current)

    def _set_volume(self, target: int, current: Optional[int] = None) -> None:
        try:
            self.proj.set_volume(target)
        except FunctionDisabled:
            # Some firmware may not take absolute volume: step there instead.
            if self.cfg.one_way:
                raise
            if current is None:
                current = self.proj.volume()
            delta = target - current
            log.info("absolute volume refused; stepping %+d", delta)
            for _ in range(abs(delta)):
                (self.proj.volume_up if delta > 0 else self.proj.volume_down)()
                time.sleep(self.cfg.volume_step_delay)
        self.state.volume = target

    def _run_pending(self) -> None:
        """Run deferred ops in order once the projector reaches the state they need."""
        if self._hands_off():
            return  # nothing may be asked: they wait (and expire as usual)
        self._serial_begin("a deferred command")
        try:
            self._run_pending_now()
        finally:
            self._serial_said()

    def _run_pending_now(self) -> None:
        while self.pending:
            head = self.pending[0]
            # Its time runs from the bridge's "on", if that came later: after a restart at the wall, say.
            if time.monotonic() > max(head.deadline, (self._sent_on or 0.0) + self.cfg.defer_timeout):
                log.warning("giving up on deferred %s (projector never became %s)", head.op, head.wait_for.value)
                self.pending.popleft()
                continue
            held_on = self._on_held()
            if not held_on:
                self._make_sure(head.op)
            try:
                power = self.state.power if held_on else self._current_power()
            except Unreachable:
                return
            if power == PowerState.OFF and self._drop_waiting_off():
                continue
            if power == PowerState.ON and self._confirm_standby_at is None and self._drop_waiting(
                    "ON", "the projector is on already"):
                continue  # its remote, say: left waiting, it would switch it on again after its next "off"
            if power != head.wait_for or held_on:
                return
            is_power = head.op.get("op") == "power"
            if power == PowerState.ON and (self._settling() or (
                    self._start_held() if is_power else not self._takes_commands())):
                return  # just started: give its input and settings a few seconds to settle, and an "off" longer
            self.pending.popleft()
            try:
                self._apply(head.op, head.cmd_id, from_pending=True)
                log.info("ran deferred %s", head.op)
            except (BridgeError, ProjectorError) as exc:
                log.warning("deferred %s failed: %s", head.op, exc)
            self._fast_poll()
            self._publish_state()

    def _drop_waiting_off(self) -> bool:
        """An "off" waiting out the hold after a start has what it asked for once the projector goes off some other
        way (its remote, say). Left waiting, it would switch the projector off again after its next start, and on
        17 December 2026 it could have done so too soon after it. As it starts, the projector's answers look like
        standby for a few seconds at a time, so without the plug's watts it has to stay that way a while first."""
        if not self._by_watts and time.monotonic() - self.state.power_since < self.cfg.standby_confirm_seconds:
            return False
        return self._drop_waiting("OFF", "the projector is in standby already")

    def _drop_waiting(self, value: str, why: str) -> bool:
        """Drops an "on" or "off" that's waiting, if there is one."""
        waiting = [p for p in self.pending if p.op.get("op") == "power" and str(p.op.get("value")).upper() == value]
        if not waiting:
            return False
        self.pending = deque(p for p in self.pending if p not in waiting)
        log.info("dropping the waiting '%s': %s", value.lower(), why)
        return True

    # ------------------------------------------------------------------ polling
    def _fast_poll(self) -> None:
        self._fast_until = time.monotonic() + self.cfg.fast_poll_window
        self._next_full_poll = min(self._next_full_poll, time.monotonic() + self.cfg.fast_poll_interval)
        self._next_poll = min(self._next_poll, self._next_full_poll)

    def poll(self) -> None:
        if self.cfg.one_way:
            self._poll_one_way()
            self._schedule_poll()
        elif self._plug_holding():
            self._next_poll = time.monotonic() + 1.0  # no power, or perhaps a cut: not a word until the plug says
        elif self._quiet():
            self._next_poll = self._quiet_until  # it has only just got power back: not a word
        elif self._link_down():
            self._probe_link()
        elif self._go_by_watts() or self._awaiting_watts():
            self._next_poll = time.monotonic() + 1.0  # not a word to the projector: the plug tells
            if self._by_watts:
                self._power_from_watts()  # for what time alone changes, as when its cool-down is over
        elif self._checking_power() and not self._full_reading_due and (
                self._in_standby() or time.monotonic() < self._next_full_poll):
            self._check_power()
        else:
            self._full_reading_due = False  # after a cut it may not be in standby: one missed reply looks the same
            self._refresh_quietly()
            if self._link_down():  # unanswered: check again shortly, asking only about power
                self._next_poll = time.monotonic() + self.cfg.fast_poll_interval
            else:
                self._schedule_poll()
        self._publish_state()

    def _schedule_poll(self) -> None:
        # From the *new* state, so a warm-up started with the remote is followed closely too.
        now = time.monotonic()
        waiting = self.pending and not self._on_held()
        busy = waiting or self.state.power in (PowerState.WARMING, PowerState.COOLING)
        fast = busy or now < self._fast_until
        self._next_full_poll = now + (self.cfg.fast_poll_interval if fast else self.cfg.poll_interval)
        if self._confirm_standby_at is not None:  # a standby reading to check again
            self._next_full_poll = min(self._next_full_poll, self._confirm_standby_at)
        self._next_poll = self._next_full_poll
        if self._checking_power():
            self._next_poll = min(self._next_poll, now + self.cfg.power_check_seconds)

    def _checking_power(self) -> bool:
        """An X100-4K: in standby, only the power query; when it's on, that between full polls (see Config)."""
        return self._power_query_lies and self.state.connected and self.cfg.power_check_seconds > 0

    def _in_standby(self) -> bool:
        """As far as the bridge can tell, and not just seen starting: its answers dip as it starts."""
        return self.state.power == PowerState.OFF and not self._start_held()

    def _check_power(self) -> None:
        """Just the power query, which the X100-4K answers even while it boots. If it goes unanswered, it
        may have lost power, however briefly: from then on it's treated as after a power cut. It misses a
        reply now and then, so that takes power_check_tries unanswered tries in a row."""
        tries = max(1, self.cfg.power_check_tries)
        self._serial_begin("power check")
        for attempt in range(1, tries + 1):
            self._count("power checks")
            try:
                self.proj.power_probe(timeout=self.cfg.power_check_wait)
            except ProjectorError as exc:
                self._count("unanswered")
                if attempt < tries:
                    continue
                self._serial_said()
                log.warning("projector unreachable: %s", exc)
                self._link_failed()
                self._next_poll = time.monotonic() + self.cfg.fast_poll_interval  # soon, still only about power
                return
            self._serial_said(routine=attempt == 1 and (
                self._routine() or self.cfg.power_check_seconds < SERIAL_CHECKS_LOGGED_FROM))
            if attempt > 1:
                log.info("the projector missed %d %s to the power check, then answered: not a power cut",
                         attempt - 1, "reply" if attempt == 2 else "replies")
            break
        self._next_poll = time.monotonic() + self.cfg.power_check_seconds
        if not self._in_standby():
            self._next_poll = min(self._next_poll, self._next_full_poll)

    # ------------------------------------------------------------------ the link to the projector
    def _quiet(self) -> bool:
        return time.monotonic() < self._quiet_until

    def _quiet_for(self, seconds: float) -> None:
        self._quiet_until = max(self._quiet_until, time.monotonic() + seconds)  # never less than is left already
        self._next_poll = self._quiet_until

    def _quiet_end(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.clock() + self._quiet_until - time.monotonic()))

    def _link_down(self) -> bool:
        return self._lost_since is not None

    def _link_failed(self) -> None:
        """It didn't answer. Until it answers the power query again, only that is asked: soon, then every
        outage_probe_seconds. Even a moment's silence counts, as it may have restarted."""
        self.state.connected = False
        if self._lost_since is None:
            self._lost_since, self._lost_said = time.monotonic(), False
            self._next_poll = min(self._next_poll, self._lost_since + self.cfg.fast_poll_interval)

    def _check_link(self) -> None:
        """Before anything is sent: not a word to a projector that's booting, or isn't answering."""
        wait = self._span(self.cfg.power_up_quiet_seconds)
        if self._plug_output is False:
            raise BridgeError("ENDPOINT_UNREACHABLE", "the projector's plug has switched its power off. Once it's "
                              f"back on, the bridge leaves the projector alone for {wait} while it boots", "plug_off")
        if self._plug_unpowered:
            raise BridgeError("ENDPOINT_UNREACHABLE", "the projector is drawing no power from its plug: it may have "
                              f"been unplugged. Once it draws power again, the bridge leaves it alone for {wait} "
                              "while it boots", "unreachable")
        if self._plug_check_until is not None:
            raise BridgeError("NOT_IN_OPERATION", "the projector's plug has just reconnected, and may have restarted, "
                              "which cuts the projector's power. The bridge is checking: try again in a few seconds",
                              "plug_checking")
        if self._quiet():
            left = self._quiet_until - time.monotonic()
            raise BridgeError("NOT_IN_OPERATION", f"the projector may still be booting after a power cut, so it's "
                              f"being left alone until {self._quiet_end()}: questions while it boots can hang it. "
                              "Its remote works sooner, once it has started up",
                              "booting_minute" if left <= BOOTING_MINUTE_SECONDS else "booting")
        if self._link_down():
            raise BridgeError("ENDPOINT_UNREACHABLE", "the projector isn't answering (switched off at the wall?). "
                              f"Once it's back, the bridge leaves it alone for {wait} while it boots", "unreachable")

    def _probe_link(self) -> None:
        """While it isn't answering, ask only the power query: the X100-4K answers that even while
        booting, when any other question can hang it."""
        now = time.monotonic()
        self._count("outage probes")
        self._serial_begin("power probe while it isn't answering")
        try:
            self.proj.power_probe(timeout=self.cfg.power_check_wait)
        except (Unreachable, ProjectorError):
            self._serial_said()
            if not self._lost_said:
                self._lost_said = True
                log.warning("the projector isn't answering (switched off at the wall?): until it does, only "
                            "asking whether it has power, every %.0f s", self.cfg.outage_probe_seconds)
            self._next_poll = now + self.cfg.outage_probe_seconds
            return
        # Answering again, and perhaps booting (a power cut, or a restart): whatever it was doing is over.
        self._serial_said()
        assert self._lost_since is not None
        self.state.connected = True
        log.info("the projector is answering again after %.0f s: leaving it alone until %s in case it's "
                 "booting (questions then can hang it)", now - self._lost_since,
                 time.strftime("%H:%M:%S", time.localtime(self.clock() + self.cfg.power_up_quiet_seconds)))
        self._after_cut("answering again after a cut: it comes back in standby",
                        "after a power cut, or a missed reply taken for one")

    def _after_cut(self, why: str, how: str) -> None:
        """The power is back after a cut, and the projector may be booting: forget what it was doing, send it
        nothing for power_up_quiet_seconds, then find out what it's doing: by its plug's watts, or a full reading."""
        self._lost_since = None
        self._sent_on = self._sent_off = self._started_at = None
        self._start_confirmed = False
        self._confirm_standby_at = None
        self._doubt("a power cut")
        self._confirmed_at = 0.0  # no reading from before the cut counts now
        self._set_power(PowerState.OFF, why, how)
        self._count("outages")
        self._full_reading_due = True  # once the quiet is over: if it was only a missed reply, it's still on
        self._quiet_for(self.cfg.power_up_quiet_seconds)
        if self._bs_state in ("off_sent", "off", "on_sent", "resume"):
            self._bs_to("booting")  # its power is back: the quiet, then "on" from standby (see _backstop_step)
            self._bs_back_at = self.clock()
            self._note_cycle()
        elif not self._bs_state:
            self._bs_news = ""  # its power has been cut since the last restart: what came of it is old news

    # ------------------------------------------------------------------ across a restart of the bridge
    def _save(self, name: str, fields: Dict[str, Any]) -> None:
        """Keep ``fields`` in a file in state_dir, whole or not at all. With none, the file goes."""
        path = os.path.join(self.cfg.state_dir, name)
        if not fields:
            if os.path.exists(path):
                os.remove(path)
            return
        os.makedirs(self.cfg.state_dir, exist_ok=True)
        with open(path + ".tmp", "w") as fh:
            json.dump(fields, fh)
        os.replace(path + ".tmp", path)

    def _keep_timers(self) -> None:
        """What a bridge that started now would have to know, in a file in state_dir: the waits now running, and what
        goes with them. The projector takes no notice of a bridge that restarts: an "off" too soon after a start hangs
        it whoever sends it, and so does a question while it boots. Commands that are waiting aren't kept."""
        if not self._keeping:
            return  # there's nowhere to, or the bridge hasn't been started (x100-bridge --check)
        now, power = time.monotonic(), self.state.power
        keep: Dict[str, Any] = {}
        if self._quiet():
            keep["quiet_until"] = self._quiet_until
        elif self._link_down() or self._plug_output is False or self._plug_unpowered:
            keep["no_power"] = True
        if self._start_held():
            keep.update(started_at=self._started_at, start_doubted=self._start_doubted, sent_on=self._sent_on,
                        start_confirmed=self._start_confirmed, came_on_at=self._came_on_at)
        if self._in_cooldown():
            keep["sent_off"] = self._sent_off
        for name, at in (("plug_start_at", self._plug_start_at), ("plug_off_at", self._plug_off_at)):
            if at is not None and now - at < self.cfg.start_hold_seconds:
                keep[name] = at  # the backstop's rules go by these: see _bs_refusal
        if self._plug_switch_ons is not None:
            keep["plug_switch_ons"] = self._plug_switch_ons
        if power in (PowerState.OFF, PowerState.COOLING) or self._start_held():
            keep["power"] = power.value  # found on after standby, it has been started meanwhile: the hold is due
        if keep == self._kept:
            return
        self._kept = keep  # if it can't be written, it's tried again when it next changes
        try:
            self._save(TIMERS_FILE, dict(keep, saved_at=now) if keep else {})
        except OSError as exc:
            if not self._keep_failed:
                self._keep_failed = True
                log.warning("can't keep its timers in %s (%s): a bridge restarted soon after the projector has started, "
                            "or its power has come back, won't know of it", self.cfg.state_dir, exc)

    def _recall_timers(self) -> None:
        """At start-up: carry on with the waits that were running when the bridge stopped (see _keep_timers)."""
        if not self.cfg.state_dir or self.cfg.one_way:
            return
        self._keeping = True
        path = os.path.join(self.cfg.state_dir, TIMERS_FILE)
        if not os.path.exists(path):
            return
        now = time.monotonic()
        try:
            with open(path) as fh:
                kept = json.load(fh)
            saved_at, power = float(kept["saved_at"]), PowerState(kept.get("power", PowerState.UNKNOWN.value))
            # The clock starts again with this computer. Then only the time before it stopped, and since it started,
            # is known to have passed, so a wait can only come out longer than it need be.
            shift = saved_at if saved_at > now else 0.0
            times = {name: float(kept[name]) - shift for name in (
                "quiet_until", "started_at", "sent_on", "came_on_at", "sent_off", "plug_start_at", "plug_off_at")
                if kept.get(name) is not None}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning("ignoring the bridge's timers in %s, which can't be read (%s)", path, exc)
            return

        def since(name: str, limit: float) -> Optional[float]:
            at = times.get(name)
            return min(at, now) if at is not None and now - at < limit else None

        said, hold = [], self.cfg.start_hold_seconds
        left = min(times.get("quiet_until", 0.0) - now, self.cfg.power_up_quiet_seconds)
        if left > 0:
            self._quiet_for(left)
            self._doubt("a power cut")
            said.append(f"the projector's power had just come back, so it's being left alone until {self._quiet_end()}")
        elif kept.get("no_power"):
            self._lost_since = now
            said.append("the projector had no power, or wasn't answering, so until it does it's asked only about that")
        self._started_at = since("started_at", hold)
        if self._started_at is not None:
            self._power_query_lies = True  # it was found to: there's no hold for any other
            self._sent_on, self._start_doubted = since("sent_on", hold), bool(kept.get("start_doubted"))
            self._start_confirmed = bool(kept.get("start_confirmed"))
            said.append(f"the projector started {now - self._started_at:.0f} s ago, so power commands wait until "
                        f"{self._stamp(self._started_at + hold)}")
        self._sent_off = since("sent_off", self.cfg.cooldown_seconds)
        if self._sent_off is not None:
            self._power_query_lies = True
        elif power == PowerState.COOLING:
            power = PowerState.OFF
        self._plug_start_at, self._plug_off_at = since("plug_start_at", hold), since("plug_off_at", hold)
        if isinstance(kept.get("plug_switch_ons"), int):
            self._plug_switch_ons = kept["plug_switch_ons"]
        if power in (PowerState.OFF, PowerState.COOLING) or (power != PowerState.UNKNOWN and self._start_held()):
            self._set_power(power, "as the bridge left it")
            self._full_reading_due = True  # it may have changed since
            self._came_on_at = since("came_on_at", hold)
        if said:
            log.info("carrying on from before the bridge restarted: %s", "; ".join(said))

    # ------------------------------------------------------------------ for the log
    def _stamp(self, mono: float) -> str:
        """A time.monotonic() time as a clock time."""
        return time.strftime("%H:%M:%S", time.localtime(self.clock() - (time.monotonic() - mono)))

    @staticmethod
    def _span(seconds: float) -> str:
        if seconds >= 3600:
            return f"{seconds / 3600:.1f} h"
        if seconds >= 60:
            return f"{seconds / 60:.0f} min"
        return f"{seconds:.0f} s"

    def _heard_serial(self, what: str, answer: str, seconds: float) -> None:
        """Called by the projector driver after each exchange (Projector.on_exchange)."""
        self._serial_heard.append(f"{what} {answer} ({seconds * 1000:.0f} ms)")

    def _serial_begin(self, purpose: str) -> None:
        """What the exchanges from here are for, in the log. Any heard before go out first, under their own."""
        self._serial_said()
        self._serial_for = purpose

    def _serial_said(self, routine: bool = False) -> None:
        """One line for the exchanges since the last: "serial (power check): power? on (35 ms)". Not for routine
        ones (see _routine): a poll every 30 s while it's on would add 3,000 lines a day that say nothing."""
        heard, self._serial_heard = self._serial_heard, []
        if heard and not routine:
            log.info("serial (%s): %s", self._serial_for or "other", " · ".join(heard))

    def _routine(self) -> bool:
        """What was just asked adds nothing to the log: it's on, and has been a while, and nothing has just been
        asked of it or happened to it."""
        return (self.state.power == PowerState.ON and time.monotonic() >= self._fast_until and not self._settling()
                and not self._start_held() and self._confirm_standby_at is None)

    def _plug_event(self, event: PlugEvent) -> None:
        """What the projector's draw says it did (plugwatch.py): a line in the log, a count for the daily line, and
        for the standby periods, their start, if the bridge didn't see it, and what the plug saw as they began."""
        log.info("plug: %s", event.text)
        self._count(f"plug {event.kind}")
        if event.by_bridge:
            self._count(f"plug {event.kind} by the bridge")
        if event.kind == "start":
            self._plug_start_at = event.at
            self._bs_started()
        elif event.kind == "off":
            self._plug_off_at = event.at
        elif event.kind == "no_reaction":
            self._plug_ignored_on = event.at
        elif event.kind == "no_readings":
            self._plug_unread_on = event.at
        if event.kind == "off":
            how = "the bridge switched it off" if event.by_bridge else "its remote, or the projector itself, switched it off"
            self._period_began(how, at=event.at, fell=f"its draw fell at {self._stamp(event.at)}")
        elif event.kind == "start" and not event.by_bridge:
            self._period_ended(f"a start the bridge didn't send (its remote, or its own button), seen by the plug at "
                               f"{self._stamp(event.at)}")

    def _period_began(self, how: str, cut: bool = False, at: Optional[float] = None, fell: str = "") -> None:
        """A standby period begins: when, how, and from now, what's asked of it, until _period_ended says how it
        ended. The plug and a reading can both see one begin: within a minute, that's the same one."""
        now = time.monotonic()
        at = now if at is None else at
        if self._period_open and self._off_mono is not None:
            if cut and self._period_cut:
                self._off_how = how  # its power back after the cut that began this one: the same standby
                return
            if not cut and now - self._off_mono < 60:
                self._off_fell = fell or self._off_fell
                return
            self._period_ended(f"a power cut ({how})" if cut else f"a fresh standby ({how})")
        self._off_at, self._off_mono, self._off_how, self._off_fell = self.clock() - (now - at), at, how, fell
        self._period_cut, self._since_off, self._period_readings, self._period_open = cut, Counter(), [], True

    def _period_ended(self, outcome: str) -> None:
        """One line for each standby period, as it ends: how long, how it began, what was asked meanwhile, and how
        it ended. A hang ends one, though the projector stays in standby: the line tells how that standby went."""
        if not self._period_open or self._off_at is None or self._off_mono is None:
            return
        self._period_open = False
        began = time.strftime("%H:%M:%S on %d %b", time.localtime(self._off_at))
        how = self._off_how + (f"; {self._off_fell}" if self._off_fell else "")
        readings = ", ".join(f"+{self._span(t)}" for t in self._period_readings)
        log.info("standby period: %s from %s (%s); meanwhile %s, %d commands%s; ended by %s",
                 self._span(time.monotonic() - self._off_mono), began, how,
                 self._counts_text(self._since_off, readings), self._since_off["commands"],
                 self._plug_counts_text(self._since_off), outcome)

    # ------------------------------------------------------------------ the plug on its mains
    def _plug_holding(self) -> bool:
        """The plug says its power is off, or the projector draws none, or the plug has just reconnected and may
        have cut it, or the backstop has told it to switch off, or a bridge restarted in the middle of a restart is
        waiting to hear from it: send nothing."""
        return (self._plug_output is False or bool(self._plug_unpowered) or self._plug_check_until is not None
                or self._bs_state in ("off_sent", "resume"))

    def _hands_off(self) -> bool:
        """Nothing may be asked of the projector but what a command or the backstop needs, and often not even that:
        it may be booting, or has no power, or isn't answering, or is being restarted."""
        return self._quiet() or self._link_down() or self._plug_holding() or bool(self._bs_state)

    def _take_plug_news(self) -> None:
        news_came = False
        while True:
            try:
                news = self._plug_news.get_nowait()
            except queue.Empty:
                break
            news_came = True
            if news[0] == "reconnected":
                self._plug_reconnected()
            else:
                self._plug_says(*news[1:])
        if self._plug_check_until is not None and time.monotonic() >= self._plug_check_until:
            self._plug_check_until = None
            self._plug_cut(f"there was no reading from it within {self.cfg.plug_check_seconds:.0f} s")
        for event in self._plug_watch.tick(time.monotonic()):
            self._plug_event(event)
        if news_came and self._watch_watts() and not (self._quiet() or self._plug_holding() or self._link_down()):
            self._power_from_watts()

    def _plug_reconnected(self) -> None:
        self._count("plug drop-outs")
        if self._plug_output is False or self._plug_unpowered:
            return  # the projector has no power anyway: the plug's next reading says whether it's back
        self._plug_check_until = time.monotonic() + self.cfg.plug_check_seconds
        log.warning("the projector's plug has reconnected, and may have restarted, which cuts the projector's "
                    "power: sending the projector nothing until the plug says what it's drawing")

    def _plug_says(self, output: bool, watts: Optional[float], source: str, switch_ons: Optional[int] = None,
                   at: Optional[float] = None) -> None:
        """``at``: when the reading arrived, as the bridge may have been busy with a command meanwhile."""
        for event in self._plug_watch.reading(at if at is not None else time.monotonic(), output, watts):
            self._plug_event(event)
        began = self._plug_watch.starting_since
        if began is not None and self._started_at is not None and began > self._started_at:
            # The hold after a start runs from the start itself: after an "on" it didn't take, from its remote's.
            self._started_at = began
        was, self._plug_output = self._plug_output, output
        counted = self._plug_switch_ons
        if switch_ons is not None:
            self._plug_switch_ons = switch_ons
        same_count = counted is not None and switch_ons is not None and switch_ons <= counted
        # Its first reading since the bridge started counts too: the count was kept (see _keep_timers).
        unseen_cycle = was is not False and output and counted is not None and switch_ons is not None and \
            switch_ons > counted
        if watts is not None:
            self._plug_watts = watts if output else 0.0
            self._plug_read_at, self._watts_dropped = at if at is not None else time.monotonic(), False
            self._count("plug readings")
            if self._plug_watts > self.cfg.plug_standby_watts:
                self._plug_calm_since = None
                if self._plug_watts >= self.cfg.plug_on_watts and (self._bs_paused or self._bs_news):
                    self._bs_started()  # it's on, whatever got it there: not hung
            elif self._plug_calm_since is None:
                self._plug_calm_since = self._plug_read_at
        by = f" ({source})" if source else ""
        no_draw = output and watts is not None and watts <= self.cfg.plug_unplugged_watts
        ours = self._bs_state in ("off_sent", "off", "on_sent")  # the backstop switched it
        if not output:
            self._plug_unpowered = ""  # the plug's own off says it all
            if was is not False:
                self._plug_check_until = None
                self._count("plug offs")
                log.warning("the projector's plug has switched its power off%s: sending the projector nothing until "
                            "it's back", by)
                self.state.connected = False
                self._set_power(PowerState.OFF, "the plug switched its power off",
                                "the bridge's backstop switched its plug off" if ours else "the plug switched its power off")
            return
        if was is False:
            self._plug_check_until = None
            cycled = ("the bridge's backstop switched its plug off and on" if ours
                      else "the plug switched its power off and on")
            if no_draw:  # its first readings can be 0 W, a second before the projector draws power
                self._plug_unpowered = cycled
                log.warning("the projector's plug has switched its power back on%s, but the projector isn't drawing "
                            "any yet: sending it nothing until it does", by)
                return
            self._after_cut("the plug switched its power back on: it comes back in standby", cycled)
            log.warning("the projector's plug has switched its power back on%s: leaving the projector alone until "
                        "%s, as questions while it boots can hang it", by, self._quiet_end())
            return
        if self._plug_unpowered:
            if no_draw:
                return
            how, self._plug_unpowered = self._plug_unpowered, ""
            self._plug_check_until = None
            self._after_cut("it's drawing power from its plug again: it comes back in standby", how)
            log.warning("the projector is drawing power from its plug again (%s): leaving it alone until %s, as "
                        "questions while it boots can hang it", f"{watts:.0f} W", self._quiet_end())
            return
        if no_draw:
            self._plug_unpowered = "it was unplugged from its plug, perhaps, which cuts its power"
            self._plug_check_until = None
            self._count("unplugged")
            log.warning("the projector is drawing no power from its plug (%.1f W), though the plug's power is on: "
                        "it may have been unplugged. Sending it nothing until it draws power again", watts)
            self.state.connected = False
            self._set_power(PowerState.OFF, "it's drawing no power from its plug", self._plug_unpowered)
            return
        if self._plug_check_until is None and not unseen_cycle:
            return
        self._plug_check_until = None
        drawing = f"{watts:.0f} W" if watts is not None else "an unknown power"
        if watts is not None and watts >= self.cfg.plug_on_watts:
            if unseen_cycle:
                log.info("the projector's plug has switched off and on unseen, but the projector is drawing %s, so "
                         "it's on, and past booting", drawing)
            else:
                log.info("the projector's plug is back, and the projector is drawing %s, so it's on: its power "
                         "wasn't cut", drawing)
        elif unseen_cycle:
            more = switch_ons - counted
            self._plug_cut(f"it has been switched on {more} more time{'' if more == 1 else 's'} since its last "
                           f"reading, so it switched off and on unseen, and the projector is drawing {drawing}")
        elif source and source != "init" and same_count:
            log.info("the projector's plug is back, and didn't restart: it was last switched by %r, not by its "
                     "start-up, and no more times than before", source)
        else:
            if source == "init":
                doubt = "it was last switched by its start-up"
            elif not source:
                doubt = "it doesn't say what last switched it"
            elif switch_ons is None:
                doubt = "it doesn't say how many times it has been switched on"
            else:
                doubt = "there's no earlier count of its switch-ons to go by"
            self._plug_cut(f"{doubt}, and the projector is drawing {drawing}")

    def _plug_cut(self, why: str) -> None:
        """The plug reconnected, or was switched on unseen, and nothing shows the projector kept its power: take
        it as a cut."""
        self.state.connected = False
        self._after_cut("the plug may have cut its power: it comes back in standby",
                        "the plug restarted, perhaps, or switched off and on unseen, which cuts its power")
        log.warning("taking it that the plug cut the projector's power (%s): leaving the projector alone until %s, "
                    "as questions while it boots can hang it", why, self._quiet_end())

    # ------------------------------------------------------------------ the backstop: a restart at the wall
    def _bs_to(self, state: str) -> None:
        self._bs_state, self._bs_since = state, time.monotonic()

    def _bs_begin(self, found: str, on_at: Optional[float] = None) -> None:
        self._bs_found, self._bs_found_at, self._bs_on_at = found, time.monotonic(), on_at
        self._bs_then_on, self._bs_back_at, self._bs_news = True, None, ""  # a new one: the last one's news is moot
        self._drop_waiting("ON", "the restart will switch the projector on")
        self._bs_to("verdict")

    def _bs_end(self, outcome: str, news: str = "", warn: bool = False) -> None:
        (log.warning if warn else log.info)("backstop: %s (%s after it began)", outcome,
                                            self._span(time.monotonic() - self._bs_found_at))
        if news:
            self._bs_news = news
        self._bs_state, self._bs_on_at = "", None
        self._note()

    def _bs_started(self) -> None:
        """It has started: the backstop may restart it by itself again, and the news of the last restart is old."""
        if self._bs_paused:
            log.info("backstop: the projector has started, so if it hangs again, the bridge may restart it at the wall")
        self._bs_paused = self._bs_news = ""

    def _bs_refusal(self, now: float) -> Tuple[str, str]:
        """Why the backstop may not cut the projector's power now, if it may not (see Config): a reason, for the
        listener, and words for the log. ("", "") if it may. "restart_soon" passes with time alone, so the restart
        waits for it (_bs_wait). "restart_wait" may too, but most likely the projector is starting."""
        cfg = self.cfg
        if not cfg.plug_backstop:
            return "restart_unable", "the backstop is off (X100_PLUG_BACKSTOP)"
        if self._switch is None or not self._switch.can_switch():
            return "restart_unable", "the bridge can't switch the plug (no broker login for it, or not signed in)"
        if not (self._watts_fresh() and self._watts_age() < cfg.plug_overdue_seconds and self._plug_watch.fresh(now)):
            return "restart_unable", "there are no recent readings from the plug"
        if self._plug_holding():
            return "restart_unable", "the plug's power is off, or the bridge is checking whether the plug restarted"
        watts = self._plug_watts or 0.0
        if watts > cfg.plug_standby_watts or self._plug_calm_since is None:
            return "restart_on", f"it's drawing {watts:.0f} W, more than in standby"
        if self._plug_watch.phase == "starting":
            return "restart_wait", "its draw is changing: something has just reached it (its remote, say)"
        for at, what in ((self._plug_off_at, "went off"), (self._plug_start_at, "started")):
            if at is not None and now - at < cfg.start_hold_seconds:
                return "restart_soon", f"its draw showed it {what} {now - at:.0f} s ago"
        if now - self._plug_calm_since < cfg.backstop_calm_seconds:
            return "restart_soon", f"it drew more than in standby until {now - self._plug_calm_since:.0f} s ago"
        return "", ""

    def _bs_wait(self) -> str:
        """Too soon to cut its power ("restart_soon"): wait until it may be (see _backstop_step). Returns when that
        should be, for the log."""
        ends = [at + self.cfg.start_hold_seconds for at in (self._plug_off_at, self._plug_start_at) if at is not None]
        if self._plug_calm_since is not None:
            ends.append(self._plug_calm_since + self.cfg.backstop_calm_seconds)
        self._bs_to("waiting")
        return self._stamp(max(ends, default=time.monotonic()))

    def _hang_answer(self) -> Optional[BridgeError]:
        """A hung "on" (see _confirm_start): the answer to raise, or None if the backstop takes it on."""
        if self._bs_state == "starting":  # the backstop's own "on", after its restart
            began = time.localtime(self.clock() - (time.monotonic() - self._bs_found_at))
            self._bs_paused = f"the restart at {time.strftime('%H:%M', began)} didn't help"
            self._bs_news = "restart_failed"
            return BridgeError("NOT_IN_OPERATION", "the projector was restarted at the wall, but still didn't start. "
                               "Switch it off at the wall for 2 minutes", "restart_failed")
        today = BridgeError("NOT_IN_OPERATION", "the projector acknowledged 'on' but hasn't started. If it was "
                            "switched on at the wall in the last few minutes it may still start; if not, and its "
                            "remote can't start it either, switch it off at the wall for 30 seconds", "not_started")
        if not self.cfg.plug_backstop:
            return today
        if self._bs_paused:
            reason, self._bs_news = self._bs_news or "hung_again", ""  # how the last one went, the first time
            log.info("backstop: not restarting it by itself: %s, and it hasn't started since", self._bs_paused)
            return BridgeError("NOT_IN_OPERATION", f"the projector is hung again, and {self._bs_paused}, so the bridge "
                               "won't restart it by itself until it has started. Switch it off at the wall for 2 "
                               "minutes", reason)
        reason, refusal = self._bs_refusal(time.monotonic())
        soon = reason == "restart_soon"
        if refusal and not soon:
            log.info("backstop: not restarting it: %s", refusal)
            return today
        self._bs_begin("a hang", on_at=self._sent_on)
        self._reply_reason = "restarting_soon" if soon else "restarting"
        log.info("backstop: volume still answered %s after the bridge's 'on'. If its draw shows no change by %s after "
                 "the 'on', it's hung, and the bridge will restart it at the wall%s", self._span(self.cfg.start_check_seconds),
                 self._span(self.cfg.plug_cause_seconds), f", but not yet: {refusal}" if soon else "")
        return None

    def _restart_asked(self) -> bool:
        """"Restart the projector": the same rules, but no hang to wait for. Deferred: it comes on afterwards."""
        reason, refusal = self._bs_refusal(time.monotonic())
        if reason == "restart_soon":
            self._bs_begin("asked")
            log.info("backstop: asked to restart the projector, but %s: waiting until %s, then restarting it at the "
                     "wall", refusal, self._bs_wait())
            self._reply_reason = reason
            return True
        if refusal:
            log.info("backstop: not restarting it, as asked: %s", refusal)
            raise BridgeError("NOT_IN_OPERATION", f"the bridge won't restart the projector at the wall now: {refusal}",
                              reason)
        self._bs_begin("asked")
        log.warning("backstop: asked to restart the projector: switching its plug off for %s",
                    self._span(self.cfg.backstop_off_seconds))
        if not self._bs_cut():
            self._bs_end("gave up: it couldn't tell the plug to switch off", warn=True)
            raise BridgeError("NOT_IN_OPERATION", "the bridge couldn't tell the projector's plug to switch off",
                              "restart_unable")
        self._reply_reason = "restart"
        return True

    def _while_restarting(self, kind: Any, value: Any) -> Optional[bool]:
        """A command while the backstop is at work. What _apply should answer (whether it's deferred), or None to carry
        on with the command. "Off" before the cut calls the restart off; after it, the restart goes on, but with no
        "on" at the end. "On" while the restart waits gets the same answer again: it comes on after the restart, and
        an "on" now could be one too many. Anything else is turned away until it's over."""
        want = str(value).upper() if kind == "power" else ""
        if self._bs_state == "waiting" and (want == "ON" or kind == "restart"):
            self._reply_reason = "restarting_soon" if self._bs_on_at is not None else "restart_soon"
            return True
        if want == "OFF":
            if self._bs_state in ("verdict", "waiting"):
                self._bs_end("'off' asked: not cutting its power")
                return None  # and on to the "off" itself, as after any hang
            if self._bs_then_on:
                log.info("backstop: 'off' asked: once its power is back, the bridge won't switch it on")
                self._bs_then_on = False
                self._note_cycle()
            return False
        if want == "ON" and not self._bs_then_on:
            log.info("backstop: 'on' asked again: once its power is back, the bridge will switch it on after all")
            self._bs_then_on = True
            self._note_cycle()
        raise BridgeError("NOT_IN_OPERATION", "the bridge is restarting the projector at the wall, through its plug. "
                          "Give it a couple of minutes", "restart_busy")

    def _bs_switch(self, on: bool) -> bool:
        self._bs_sent_at = time.monotonic()
        if self._switch is not None and self._switch.switch(on):
            return True
        log.warning("backstop: couldn't tell the plug to switch %s: the bridge isn't signed in to its broker",
                    "on" if on else "off")
        return False

    def _bs_cut(self) -> bool:
        self._bs_cut_at, self._bs_back_at = self.clock(), None
        self._note_cycle()  # first: a bridge restarted from here on must leave the projector alone
        if not self._bs_switch(False):
            return False
        self._bs_to("off_sent")
        return True

    def _backstop_step(self) -> None:
        """Moves a restart on, as what it's waiting for comes (see Config, and _bs_state)."""
        now = time.monotonic()
        state, lasted = self._bs_state, now - self._bs_since
        if state == "verdict":
            if self._plug_holding():
                self._bs_end("its power was cut meanwhile, by something else: not cutting it again")
            elif self._plug_watch.phase == "starting" or (self._plug_watts or 0.0) > self.cfg.plug_standby_watts:
                self._bs_end("its draw changed after the bridge's 'on' after all: not cutting its power")
            elif self._plug_unread_on is not None and self._plug_unread_on == self._bs_on_at:
                self._bs_end("there are no recent readings from the plug, so its draw can't show the hang: not cutting "
                             "its power", news="restart_unable")
            elif self._plug_ignored_on is not None and self._plug_ignored_on == self._bs_on_at:
                reason, refusal = self._bs_refusal(now)
                hung = (f"the projector is hung (volume still answered {self._span(self.cfg.start_check_seconds)} after "
                        f"the bridge's 'on', and its draw showed no change by {self._span(self.cfg.plug_cause_seconds)})")
                if reason == "restart_soon":
                    log.warning("backstop: %s, but %s: waiting until %s, then restarting it at the wall", hung, refusal,
                                self._bs_wait())
                    return
                if refusal:
                    self._bs_end(f"not cutting its power after all: {refusal}",
                                 news="restart_unable" if reason == "restart_unable" else "")
                    return
                log.warning("backstop: %s: switching its plug off for %s", hung, self._span(self.cfg.backstop_off_seconds))
                if not self._bs_cut():
                    self._bs_end("gave up: it couldn't tell the plug to switch off", news="restart_unable", warn=True)
            elif self._bs_on_at is None or now - self._bs_on_at > 2 * self.cfg.plug_cause_seconds:
                self._bs_end("its draw changed after the bridge's 'on' after all: not cutting its power")
        elif state == "waiting":
            reason, refusal = self._bs_refusal(now)
            if self._plug_output is False or self._plug_unpowered or self._quiet():
                self._bs_end("its power was cut meanwhile, by something else: not cutting it again")
            elif reason == "restart_on" or (self._plug_start_at or 0.0) > self._bs_found_at:
                self._bs_end("it has started meanwhile, so there's nothing to restart: not cutting its power")
            elif now - self._bs_found_at >= self.cfg.backstop_wait_seconds:  # long after it was asked for
                self._bs_end(f"gave up waiting to restart it: {refusal or 'it took too long'}", news="restart_unable",
                             warn=True)
            elif not refusal and not self._link_down():
                log.warning("backstop: the wait is over: switching its plug off for %s",
                            self._span(self.cfg.backstop_off_seconds))
                if not self._bs_cut():
                    self._bs_end("gave up: it couldn't tell the plug to switch off", news="restart_unable", warn=True)
        elif state == "off_sent":
            if self._plug_output is False:
                self._count("restarts")
                self._bs_to("off")
            elif lasted >= self.cfg.backstop_switch_seconds:
                topic = getattr(self._switch, "topic", "its command topic")
                self._bs_paused = f"the plug didn't switch off when told, at {self._stamp(self._bs_sent_at)[:5]}"
                self._bs_end(f"gave up: the plug didn't switch off within {self._span(lasted)} of being told. Is its "
                             f"MQTT control on, and may the bridge's login publish to {topic}?",
                             news="restart_unable", warn=True)
        elif state == "off":
            if lasted >= self.cfg.backstop_off_seconds:
                log.info("backstop: switching its plug back on")
                self._bs_switch(True)
                self._bs_to("on_sent")
        elif state == "on_sent":
            if lasted >= self.cfg.backstop_power_back_seconds:
                self._bs_paused = f"the plug didn't switch back on when told, at {self._stamp(self._bs_since)[:5]}"
                self._bs_end(f"gave up: the plug hasn't switched back on in {self._span(lasted)}. Its own timer "
                             "(auto_on) should", news="restart_unable", warn=True)
            elif (now - self._bs_sent_at >= self.cfg.backstop_switch_seconds and self._switch is not None
                  and self._switch.can_switch()):
                log.warning("backstop: the plug hasn't switched back on yet: telling it again")
                self._bs_switch(True)
        elif state == "resume":
            if self._plug_output is None:
                if lasted >= self.cfg.plug_stale_seconds:
                    self._bs_end("no reading from the plug since the bridge started, so the restart can't be finished",
                                 news="restart_unable", warn=True)
            elif self._plug_output is False:
                log.info("backstop: the plug's power is still off: switching it back on")
                self._bs_switch(True)
                self._bs_to("on_sent")
            else:
                self._bs_to("booting")  # back on already: the quiet since the bridge started covers its boot
        elif state == "booting" and not self._quiet() and not self._plug_holding() and not self._link_down():
            if self._bs_then_on:
                self._bs_start_it()
            else:
                self._bs_end("done: its power is back, and it has had time to boot. As 'off' was asked meanwhile, the "
                             "bridge sent no 'on'")

    def _bs_start_it(self) -> None:
        """Its power is back, and the quiet is over: "on" from standby, by the plug's watts. That may be the standby
        that answers as if it were on (see _check_not_cold)."""
        self._bs_to("starting")
        self._serial_begin("backstop")
        outcome, warn = "", False
        try:
            power = self._current_power()
            if power == PowerState.OFF:
                self._check_not_cold(power)
                self._send_on()
                if self._power_query_lies:
                    self._confirm_start()  # raises if it didn't start: see _hang_answer
                self._count("restarts that worked")
                outcome = "done: the projector has started"
            elif power == PowerState.ON and self._doubt_on:
                outcome = ("no 'on': after the restart its standby answers as if it were on, as after some power cuts. "
                           "Start it with its remote this once")
            else:
                outcome = f"no 'on' needed: after the restart, it reads as {power.value}"
        except BridgeError as exc:
            if exc.reason == "restart_failed":
                outcome, warn = ("the 'on' after the restart didn't start it either. Giving up: the bridge won't restart "
                                 "it by itself again until it has started, but asking still works"), True
            elif exc.reason == "looks_on":
                outcome = ("no 'on': after the restart its standby answers as if it were on, as after some power cuts. "
                           "Start it with its remote this once")
            else:
                outcome, warn = f"no 'on': {exc.message}", True
        except ProjectorError as exc:
            if isinstance(exc, Unreachable):
                self._link_failed()
            outcome, warn = f"no 'on': the projector didn't answer ({exc})", True
        finally:
            self._serial_said()
        self._bs_end(outcome, warn=warn)
        self._fast_poll()
        self._publish_state()

    def _note_cycle(self) -> None:
        self._note(cut_at=self._bs_cut_at, back_at=self._bs_back_at, then_on=self._bs_then_on, found=self._bs_found)

    def _note(self, **fields: Any) -> None:
        """What the backstop is doing, in a file in state_dir, for a bridge restarted in the middle of it (see
        _resume_backstop). With nothing given, it's over: the file goes."""
        if not self.cfg.state_dir:
            return
        try:
            self._save(NOTE_FILE, fields)
        except OSError as exc:
            log.warning("backstop: can't keep its note in %s (%s): a bridge restarted in the middle of a restart won't "
                        "know of it", self.cfg.state_dir, exc)

    def _resume_backstop(self) -> None:
        """At start-up: was a restart under way when the bridge stopped? Then its power may be off, or the projector
        booting: leave it alone, as after any cut, and finish the restart once the plug says how things stand."""
        path = os.path.join(self.cfg.state_dir, NOTE_FILE)
        if not self.cfg.state_dir or not os.path.exists(path):
            return
        try:
            with open(path) as fh:
                note = json.load(fh)
            cut_at = float(note["cut_at"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("backstop: ignoring its note in %s, which can't be read (%s)", path, exc)
            self._note()
            return
        ago = self.clock() - cut_at
        if not 0 <= ago < 3600:
            self._note()  # long over, whatever came of it
            return
        self._bs_found, self._bs_found_at = str(note.get("found") or "a hang"), time.monotonic() - ago
        self._bs_then_on, self._bs_cut_at = bool(note.get("then_on", True)), cut_at
        self._bs_back_at = note.get("back_at") if isinstance(note.get("back_at"), (int, float)) else None
        self._bs_to("resume")
        self._doubt("a power cut")
        self._full_reading_due = True
        self._lost_since = None  # it's silent because the plug is off: the quiet covers it once it's back on
        self._quiet_for(self.cfg.power_up_quiet_seconds)
        log.warning("backstop: the bridge was restarting the projector at the wall when it stopped (it switched the "
                    "plug off %s ago): leaving the projector alone until %s, and finishing the restart once the plug "
                    "says how things stand", self._span(ago), self._quiet_end())

    # ------------------------------------------------------------------ on or standby, by the plug's watts
    def _watts_age(self) -> float:
        """How old the plug's last reading is, in seconds."""
        return time.monotonic() - self._plug_read_at if self._plug_read_at is not None else float("inf")

    def _watts_fresh(self) -> bool:
        return self._watts_age() < self.cfg.plug_stale_seconds and not self._watts_dropped

    def _make_sure(self, op: Dict[str, Any]) -> None:
        """Before a command that the plug's watts would answer: if its next reading is overdue, they won't do, and the
        projector is asked instead, until there is one. Not before an "on" from standby or an "off" from on, which goes
        straight out whatever they say, nor for an "off" while it's going off, when questions are the worst of all."""
        if not self._by_watts or self._watts_age() < self.cfg.plug_overdue_seconds:
            return
        kind = op.get("op")
        want = str(op.get("value")).upper() if kind == "power" else "ON" if kind == "input" else ""
        needs_none = {"ON": (PowerState.OFF,), "OFF": (PowerState.ON, PowerState.COOLING)}.get(want, ())
        if self.state.power not in needs_none:
            self._watts_dropped = True

    def _awaiting_watts(self) -> bool:
        """Just started, with plug_state: the plug sends a reading about once a minute, so wait for one."""
        return (self.cfg.plug_state and self._plug_read_at is None and self._watts_wait_from is not None
                and time.monotonic() - self._watts_wait_from < self.cfg.plug_stale_seconds)

    def _watch_watts(self) -> bool:
        """Whether the bridge goes by the plug's watts now (see Config), saying so in the log when that changes."""
        if not self.cfg.plug_state:
            return False
        fresh, now = self._watts_fresh(), time.monotonic()
        if fresh != self._by_watts:
            self._by_watts = fresh
            if fresh:
                self._confirm_standby_at = None
                self._next_poll = min(self._next_poll, now + 1.0)  # from here on, a look each second: see poll()
                log.info("telling on from standby by what the projector draws (%.0f W now), and asking it nothing "
                         "but what a command needs", self._plug_watts or 0.0)
            else:
                log.warning("no reading from the projector's plug for %.0f s: asking the projector itself again, as "
                            "without the plug, until its readings are back", self._watts_age())
                # The plug may have lost its power, and the projector with it. If that's just back, the projector is
                # booting. So at first it's asked only its power query, and the rest once it has had time to boot.
                self._next_full_poll = max(self._next_full_poll, now + self.cfg.power_up_quiet_seconds)
                self._next_poll = min(self._next_poll, now)
        elif not fresh and not self._awaiting_watts() and not self._watts_said_missing \
                and self._plug_read_at is None and self._watts_wait_from is not None:
            self._watts_said_missing = True
            log.warning("no reading from the projector's plug in the %.0f s since the bridge started: asking the "
                        "projector itself, as without the plug, until there is one", self.cfg.plug_stale_seconds)
        return fresh

    def _go_by_watts(self) -> bool:
        """Whether what the projector draws answers for it now, so that it needn't be asked anything. The exception: a
        full reading is due as the bridge starts, and after a cut. Once it's on, and past the hold after a start, that's
        taken, for its input and volume: it does no harm then. In standby, where questions are what seem to hang it, or
        do while it boots, its watts have said all there is to know (_power_from_watts drops it)."""
        if not self._watch_watts():
            return False
        on = (self._plug_watts or 0.0) >= self.cfg.plug_on_watts
        return not (self._full_reading_due and on and not self._start_held())

    def _power_from_watts(self) -> PowerState:
        """The power state the bridge acts on, from what the projector draws and the bridge's own commands, whose
        effect the watts take a while to show. Standby at or below plug_standby_watts, on at plug_on_watts or
        more. In between, it's on its way up or down, whichever way it was heading (see Config)."""
        now = time.monotonic()
        watts = self._plug_watts or 0.0
        prev = self.state.power
        lasted = now - self.state.power_since
        # With nothing from the plug since the bridge's own "on" or "off", its last reading can't say what came of that.
        ours = self._sent_off if self._sent_off is not None else self._sent_on
        unseen = ours is not None and (self._plug_read_at or 0.0) < ours
        ours_off = self._sent_off is not None and (unseen or now - self._sent_off < self.cfg.plug_follow_seconds)
        why = f"the plug: {watts:.0f} W"
        power = prev
        band = ("on" if watts >= self.cfg.plug_on_watts else
                "standby" if watts <= self.cfg.plug_standby_watts else "between")
        fell, self._plug_band = self._plug_band == "on" and band == "between", band
        if band == "on":
            self._seen = PowerState.ON
            if prev == PowerState.COOLING and self._sent_off is not None:
                if not ours_off:  # still on, long after the bridge's "off"
                    power = PowerState.ON
                    why += f", {now - self._sent_off:.0f} s after the bridge's 'off': it didn't go off"
            else:
                power = PowerState.ON
        elif band == "standby":
            self._seen, self._full_reading_due = PowerState.OFF, False  # nothing more to ask it: see _go_by_watts
            held = prev == PowerState.WARMING and (unseen or self._start_held())  # its draw hasn't risen yet
            if not held and not (prev == PowerState.COOLING and self._in_cooldown()):
                power = PowerState.OFF
                if prev == PowerState.ON and self._looked_on:  # a reading said on, but it's drawing standby power
                    why += ": the standby that answers as if it were on, after a power cut"
        else:  # in between: on its way up from standby, or down from on
            self._seen = PowerState.WARMING
            if prev in (PowerState.OFF, PowerState.UNKNOWN):
                power = PowerState.WARMING
            elif prev == PowerState.ON:
                if fell:
                    power = PowerState.COOLING
            elif lasted >= self.cfg.plug_follow_seconds:  # no further after all
                after_off = prev == PowerState.COOLING and self._sent_off is not None
                power = PowerState.OFF if after_off else PowerState.ON
                why += f", in between for {lasted:.0f} s: taken as " + (
                    "standby after the bridge's 'off'" if after_off else "on")
        if power in (PowerState.OFF, PowerState.COOLING):
            if not self._start_held() or self._start_doubted:  # what looked like a start was that standby
                self._started_at = None
        elif (self._started_at is None or prev == PowerState.OFF) and power != prev and (
                power == PowerState.WARMING or prev in (PowerState.OFF, PowerState.COOLING)):
            self._started_at, self._start_doubted = now, False  # out of standby without us: its remote, or its button
            if prev == PowerState.COOLING:  # it never got as low as standby: held all the same, in case
                log.info("the projector is drawing as much as when on again: a dim picture, perhaps, or its remote "
                         "started it again. Holding power commands as after a start")
            else:
                log.info("the projector is %s, and the bridge didn't start it: its remote or its own button did",
                         "drawing more than in standby" if power == PowerState.WARMING else "on")
        if watts > self.cfg.plug_standby_watts:
            self._doubt("")  # more than any standby draws: whatever it is, it isn't the standby that looks on
        self._confirm_standby_at = None
        if not self.state.connected:  # as "projector reachable", when it's asked
            log.info("the projector is %s (%s)", STATE_WORDS.get(power, power.value), why)
        self.state.connected = True
        self._set_power(power, why)
        self._confirmed_at = now
        return power

    def _refresh_quietly(self) -> None:
        if self._in_cooldown():
            return  # it looks like standby straight away; there's nothing to learn until it can restart
        self._serial_begin("reading")
        try:
            self._refresh_now()
        finally:
            self._serial_said(routine=self._routine())

    def _refresh_now(self) -> None:
        s = self.state
        was_connected = s.connected
        try:
            reading = self._read_power()
        except Unreachable as exc:
            if was_connected:
                log.warning("projector unreachable: %s", exc)
            return
        except ProjectorError as exc:
            log.warning("power read failed: %s", exc)
            return
        power = self._settle_power(reading.state)
        if not was_connected:
            taken = f", taken as {power.value}" if power != reading.state else ""
            log.info("projector reachable (power %s%s)", reading.describe(), taken)
        if power != PowerState.ON:
            return
        getters = [("volume", self.proj.volume), ("muted", self.proj.muted)]
        if reading.source is None:
            getters.insert(0, ("input_code", self.proj.source))
        for name, getter in getters:
            if not self.queue.empty():
                return  # a command is waiting: let it go first, the next poll finishes the job
            try:
                setattr(s, name, getter())
            except FunctionDisabled:
                # e.g. mute/volume unavailable with no signal: leave last value
                pass
            except (Unreachable, ProjectorError, NotSupported) as exc:
                log.debug("%s read failed: %s", name, exc)
        s.input = self.inputs.name_for_code(s.input_code)

    def _poll_one_way(self) -> None:
        s = self.state
        self._optimistic_power()
        if self.pjlink is not None and s.connected:
            return
        transport = self.proj.transport
        if isinstance(transport, TcpTransport):
            try:
                with socket.create_connection((transport.host, transport.port), timeout=2.0):
                    s.connected = True
            except OSError:
                s.connected = False
        else:
            s.connected = True

    # ------------------------------------------------------------------ publishing
    def snapshot(self) -> Dict[str, Any]:
        s = self.state
        return {
            "connected": s.connected,
            "power": s.power.value,
            "input": s.input,
            "volume": s.volume,
            "muted": s.muted,
            "inputs": self.inputs.discovery_inputs(),
            "scenes": [{"name": n, "key": k} for n, k in sorted(self.cfg.scenes.items())],
        }

    def _publish_state(self, force: bool = False, extra: Optional[Dict[str, Any]] = None) -> None:
        snap = self.snapshot()
        if not force and extra is None and snap == self._last_published:
            return
        doc = dict(snap)
        if force or extra is not None:
            doc["bridge"] = {
                "heartbeat": int(self.clock()),
                "online": True,
                "version": __version__,
                "mode": "one-way" if self.cfg.one_way else "two-way",
                "link": self.proj.transport.describe(),
            }
            self._next_heartbeat = time.monotonic() + self.cfg.heartbeat_interval
        if extra:
            doc.update(extra)
        try:
            self.publish(doc)
            self._last_published = snap
        except Exception as exc:  # pragma: no cover - publish failures are retried by the next update
            log.warning("publish failed: %s", exc)

    def compact_state(self) -> Dict[str, Any]:
        s = self.state
        return {"connected": s.connected, "power": s.power.value, "input": s.input,
                "volume": s.volume, "muted": s.muted}

    def _ack(self, cmd_id: str, error: Optional[BridgeError], deferred: bool = False, reason: str = "") -> None:
        """``reason``, for an answer that's ok: what's happening, in a word ("restarting", say: see BridgeError)."""
        ack: Dict[str, Any] = {"id": cmd_id, "ok": error is None, "ts": int(self.clock() * 1000)}
        if deferred:
            ack["deferred"] = True
        if error is not None:
            ack["code"], ack["message"] = error.code, error.message
            log.warning("command %s failed: %s %s", cmd_id, error.code, error.message)
        with self._waiters_lock:
            waiter = self._waiters.get(cmd_id)
        if waiter is not None:  # a local-API caller is blocked on this command
            waiter.result = {"id": cmd_id, "ok": ack["ok"], "deferred": deferred,
                             "state": self.compact_state()}
            if error is not None:
                waiter.result["code"], waiter.result["message"] = error.code, error.message
                if error.reason:
                    waiter.result["reason"] = error.reason
            elif reason:
                waiter.result["reason"] = reason
            waiter.event.set()
        self._publish_state(extra={"ack": ack})

    def offline_document(self) -> Dict[str, Any]:
        return {"bridge": {"heartbeat": int(self.clock()), "online": False, "version": __version__}}


def describe_ops(ops: List[Dict[str, Any]]) -> str:
    return ", ".join(f"{o.get('op')}" if o.get("value") is None else f"{o.get('op')}={o.get('value')}" for o in ops)
