"""Driver tests against the simulated projector over real TCP sockets."""

import time

import pytest

from x100 import protocol as p
from x100.mock import MockServer
from x100.pjlink import PJLink, PJLinkAuthError
from x100.projector import FunctionDisabled, NotSupported, Projector, Unreachable
from x100.protocol import PowerState
from x100.transport import SerialTransport, TcpTransport, Transport, TransportError


def wait_power(proj, target, limit=5.0):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if proj.power() == target:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def mock():
    with MockServer(warmup=0.3, cooldown=0.2, pjlink_port=0) as srv:
        yield srv


@pytest.fixture
def proj(mock):
    pr = Projector(TcpTransport("127.0.0.1", mock.port, timeout=1.0, min_gap=0))
    yield pr
    pr.close()


def test_power_cycle(proj):
    assert proj.power() == PowerState.OFF
    proj.power_on()
    assert proj.power() == PowerState.WARMING
    assert wait_power(proj, PowerState.ON)
    proj.power_off()
    assert proj.power() == PowerState.COOLING
    assert wait_power(proj, PowerState.OFF)


def test_standby_refuses_everything_but_power(proj):
    with pytest.raises(FunctionDisabled):
        proj.select_source(0x07)
    with pytest.raises(FunctionDisabled):
        proj.volume()


def test_input_volume_mute(proj):
    proj.power_on()
    assert wait_power(proj, PowerState.ON)
    proj.select_source(0x07)
    assert proj.source() == 0x07
    proj.set_volume(17)
    assert proj.volume() == 17
    proj.volume_up()
    proj.volume_up()
    proj.volume_down()
    assert proj.volume() == 18
    proj.set_mute(True)
    assert proj.muted() is True
    proj.set_mute(False)
    assert proj.muted() is False
    assert proj.light_source_hours() == 1234


def test_invalid_source_is_refused(proj):
    proj.power_on()
    assert wait_power(proj, PowerState.ON)
    with pytest.raises(FunctionDisabled):
        proj.select_source(0x55)


def test_reconnects_when_projector_drops_session():
    with MockServer(warmup=0.1, close_after=1) as srv:
        pr = Projector(TcpTransport("127.0.0.1", srv.port, timeout=1.0, min_gap=0))
        for _ in range(4):  # every exchange needs a fresh connection
            assert pr.power() == PowerState.OFF
        pr.close()


def test_resyncs_past_line_noise():
    with MockServer(junk_prefix=b"\xff\x13\x00") as srv:
        pr = Projector(TcpTransport("127.0.0.1", srv.port, timeout=1.0, min_gap=0))
        assert pr.power() == PowerState.OFF
        pr.power_on()  # ACK after junk
        pr.close()


def test_one_way_link():
    with MockServer(warmup=0.1, one_way=True) as srv:
        two_way = Projector(TcpTransport("127.0.0.1", srv.port, timeout=0.5, min_gap=0))
        with pytest.raises(Unreachable):
            two_way.power()
        two_way.close()
        one_way = Projector(TcpTransport("127.0.0.1", srv.port, timeout=0.5, min_gap=0), one_way=True)
        one_way.power_on()  # fire and forget, doesn't wait
        with pytest.raises(NotSupported):
            one_way.power()
        time.sleep(0.3)
        with srv.state.lock:
            srv.state.tick()
            assert srv.state.power == PowerState.ON  # the command still landed
        one_way.close()


def test_unreachable_host():
    pr = Projector(TcpTransport("127.0.0.1", 1, timeout=0.5, connect_timeout=0.5))
    with pytest.raises(Unreachable):
        pr.power()


def test_pjlink(mock):
    pj = PJLink("127.0.0.1", mock.pjlink_port)
    assert pj.power() == PowerState.OFF
    pj.power_on()
    assert pj.power() == PowerState.WARMING
    info = pj.info()
    assert info["INF2"] == "X100-4K" and info["CLSS"] == "1"


def test_pjlink_password():
    with MockServer(pjlink_port=0, pjlink_password="0000") as srv:
        assert PJLink("127.0.0.1", srv.pjlink_port, password="0000").power() == PowerState.OFF
        with pytest.raises(PJLinkAuthError):
            PJLink("127.0.0.1", srv.pjlink_port).power()
        with pytest.raises(PJLinkAuthError):
            PJLink("127.0.0.1", srv.pjlink_port, password="wrong").power()


def test_raw_exchange_reports_reply(proj):
    frame = proj.exchange(p.parse_hex_bytes("07 14 00 05 00 34 00 00 11 00 5E"))
    assert frame.is_reply and frame.value == 0


# ---------------------------------------------------------------------------- when an answer goes missing


class Wire(Transport):
    """A link in the test's hands: what comes back for each packet, or how sending it fails."""

    def __init__(self, *answers, sessions=False):
        super().__init__(timeout=0.1, min_gap=0)
        self.answers, self.sessions = list(answers), sessions
        self.opened, self.opens, self.sent, self.buffer, self.dead = False, 0, [], b"", False

    def _open(self):
        self.opened, self.dead = True, False
        self.opens += 1

    def _close(self):
        self.opened = False

    def _is_open(self):
        return self.opened

    def _drain(self):
        if self.dead:
            raise TransportError("connection closed by projector")
        return b""

    def _send(self, data):
        self.sent.append(data)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        self.buffer = answer

    def _recv(self, n, deadline):
        out, self.buffer = self.buffer[:n], self.buffer[n:]
        return out

    def describe(self):
        return "wire"


IS_ON = p.build_frame(p.TYPE_READ_REPLY, bytes([0x00, 0x00, 0x01]))
OK = p.build_frame(p.TYPE_ACK, b"")


def garbled(frame):
    return frame[:-1] + bytes([frame[-1] ^ 0x40])


def test_a_question_whose_answer_is_garbled_is_asked_again():
    """The bad checksum used to stop the command that asked, which then gave no answer at all."""
    wire = Wire(IS_ON, garbled(IS_ON), IS_ON)
    proj = Projector(wire)
    assert proj.power() == PowerState.ON and proj.power() == PowerState.ON
    assert len(wire.sent) == 3
    wire.answers = [garbled(IS_ON)]
    with pytest.raises(Unreachable, match="unreadable reply: 05"):
        proj.power_probe()  # a probe is asked only once


@pytest.mark.parametrize("answer", [b"", garbled(OK), OSError("the adapter was unplugged")],
                         ids=["lost", "garbled", "the link fails as it goes out"])
def test_a_power_command_is_sent_once_whatever_comes_back(answer):
    for send in ("power_on", "power_off"):
        wire = Wire(IS_ON, answer, OK)
        proj = Projector(wire)
        proj.power()
        with pytest.raises(Unreachable):
            getattr(proj, send)()
        assert len(wire.sent) == 2  # the power query, and the command


def test_a_power_command_that_couldnt_go_out_is_tried_again():
    wire = Wire(IS_ON, OK)
    proj = Projector(wire)
    proj.power()
    wire.dead, before = True, proj.sent_at
    proj.power_on()
    assert len(wire.sent) == 2 and wire.opens == 2 and proj.sent_at > before


def test_over_the_network_a_power_command_goes_on_a_fresh_connection():
    """The projector may have dropped an idle session without a word. A question sent on it is asked again, but a power
    command isn't. A serial port has no sessions, so it stays open."""
    for sessions in (True, False):
        wire = Wire(IS_ON, OK, sessions=sessions)
        proj = Projector(wire)
        proj.power()
        proj.power_on()
        assert wire.opens == (2 if sessions else 1)
    assert TcpTransport.sessions and not SerialTransport.sessions


def test_a_garbled_answer_about_its_volume_or_input_is_still_an_answer():
    """After "on", an answer about its volume means that it hasn't started. After an "off" it didn't answer, one about
    its input means that it's still on."""
    for answers in ("answers_volume", "answers_input"):
        assert getattr(Projector(Wire(garbled(IS_ON))), answers)()
        assert not getattr(Projector(Wire(b"")), answers)()
