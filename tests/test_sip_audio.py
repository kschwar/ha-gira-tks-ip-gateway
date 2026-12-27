"""Audio of a door call as the SIP client negotiates it: offer, answer, re-INVITE, end.

Everything runs on 127.0.0.1; the gateway is a list of sent SIP texts plus UDP
sockets that receive the speech.  The AAC encoder is replaced by a stub, so
these tests run without PyAV.
"""

from __future__ import annotations

import asyncio
import re
import socket
from unittest import mock

import pytest

from test_sip_tks_handshake import _video_invite, sip

GATEWAY = ("127.0.0.1", 5060)


class Encoder:
    def push(self, samples):
        pass

    def advance(self, pts):
        return []


@pytest.fixture(autouse=True)
def encoder(monkeypatch):
    monkeypatch.setattr(sip.tks_audio, "DoorAudio", Encoder)


class Speech(asyncio.DatagramProtocol):
    """The gateway's audio port."""

    def __init__(self):
        self.packets = []

    def datagram_received(self, data, addr):
        self.packets.append(data)

    @classmethod
    async def open(cls):
        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            cls, local_addr=("127.0.0.1", 0))
        protocol.transport, protocol.port = transport, transport.get_extra_info("sockname")[1]
        return protocol


def _free_ports():
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as audio:
            video.bind(("127.0.0.1", 0))
            port = video.getsockname()[1]
            try:
                audio.bind(("127.0.0.1", port + 2))
            except (OSError, OverflowError):
                continue
            return port


def _offer(port, *, codecs="0 8 101", cseq=1, to=None, body=True):
    msg = _video_invite("audio@gw")
    msg.body = msg.body.replace("m=video", f"m=audio {port} RTP/AVP {codecs}\r\nm=video") if body else ""
    msg.headers["cseq"] = [f"{cseq} INVITE"]
    if to:
        msg.headers["to"] = [to]
    return msg


async def _until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


def _run(scenario, **options):
    async def main():
        hass = mock.MagicMock()
        hass.async_create_background_task = lambda coro, name: asyncio.create_task(coro)
        client = sip.SipClient(hass, "entry", "127.0.0.1", "user", "synthetic", 5070, _free_ports(), False,
                               "127.0.0.1", **{"audio": True, **options})
        sent = []
        client.transport = mock.Mock(sendto=lambda data, addr: sent.append(data.decode("latin-1")))
        gateway = await Speech.open()
        try:
            await scenario(client, gateway, lambda: re.search(r"m=audio [^\r]*", sent[-1]).group())
        finally:
            client._end_call("idle")
            gateway.transport.close()
            await asyncio.sleep(0)
        assert client.audio_transport is None and client._voice_task is None

    asyncio.run(main())


def test_answer_accepts_audio_only_with_the_option():
    async def with_audio(client, gateway, audio_line):
        await client._handle(_offer(gateway.port, codecs="8 0 101"), GATEWAY)
        assert audio_line() == f"m=audio {client.media_port + 2} RTP/AVP 8"
    _run(with_audio)

    async def without(client, gateway, audio_line):
        await client._handle(_offer(gateway.port), GATEWAY)
        assert audio_line() == "m=audio 0 RTP/AVP 0 8 101"
        assert client.audio_transport is None
    _run(without, audio=False)


def test_offer_without_usable_audio_is_answered_with_video_only():
    async def scenario(client, gateway, audio_line):
        await client._handle(_offer(0), GATEWAY)
        assert audio_line() == "m=audio 0 RTP/AVP 0 8 101"
        assert client.media_active and client.audio_transport is None
    _run(scenario)


def test_occupied_audio_port_does_not_cost_the_picture():
    async def scenario(client, gateway, audio_line):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.bind(("127.0.0.1", client.audio_port))
            await client._handle(_offer(gateway.port), GATEWAY)
        assert audio_line() == "m=audio 0 RTP/AVP 0 8 101"
        assert client.media_active and client.runtime.call_state == "ringing"
    _run(scenario)


def test_door_hears_nothing_before_the_answer_and_speech_after_it():
    async def scenario(client, gateway, audio_line):
        await client._handle(_offer(gateway.port), GATEWAY)
        await asyncio.sleep(0.05)
        assert gateway.packets == []
        await client.answer()
        await _until(lambda: len(gateway.packets) >= 2)
        assert {(len(packet), packet[1] & 0x7F, packet[12:]) for packet in gateway.packets} == {(172, 0, b"\xff" * 160)}
    _run(scenario)


def test_new_offer_during_the_call():
    async def scenario(client, gateway, audio_line):
        await client._handle(_offer(gateway.port), GATEWAY)
        await client.answer()
        await _until(lambda: gateway.packets)
        tag = f"<sip:user@127.0.0.1>;tag={client.call[3]}"
        accepted = f"m=audio {client.audio_port} RTP/AVP 0"

        voice = client._voice_task
        await client._handle(_offer(gateway.port, cseq=2, to=tag, body=False), GATEWAY)
        assert audio_line() == accepted and client._voice_task is voice  # no offer, nothing changes

        await client._handle(_offer(gateway.port, codecs="8 0 101", cseq=2, to=tag), GATEWAY)
        assert audio_line() == accepted and client._voice_task is voice  # viewers keep their codec

        other = await Speech.open()
        try:
            await client._handle(_offer(other.port, codecs="8", cseq=3, to=tag), GATEWAY)
            assert audio_line() == f"m=audio {client.audio_port} RTP/AVP 8"
            await _until(lambda: other.packets)
            assert other.packets[0][1] & 0x7F == 8
        finally:
            other.transport.close()

        await client._handle(_offer(0, cseq=4, to=tag), GATEWAY)
        assert audio_line() == "m=audio 0 RTP/AVP 0 8 101" and client._voice_task is None

        gateway.packets.clear()
        await client._handle(_offer(gateway.port, cseq=5, to=tag), GATEWAY)
        assert audio_line() == accepted
        await _until(lambda: gateway.packets)
    _run(scenario)


def test_failing_encoder_does_not_cost_the_picture(monkeypatch):
    class Failing(Encoder):
        def advance(self, pts):
            raise RuntimeError("synthetic encoder error")

    monkeypatch.setattr(sip.tks_audio, "DoorAudio", Failing)

    async def scenario(client, gateway, audio_line):
        await client._handle(_offer(gateway.port), GATEWAY)
        for number in range(3):
            client._publish(b"\x00\x00\x00\x01" + (b"\x65k" if number == 0 else b"\x41p"), 1000 + 280 * number, True)
        assert len(client.ts_channel.buffer) == 3
        assert client._door_audio is None and not client._ts_muxer.audio
    _run(scenario)


def test_talk_needs_the_audio_option():
    async def scenario(client, gateway, audio_line):
        assert client.rtsp is None
    _run(scenario, audio=False, talk=True)


def test_camera_preview_never_asks_for_audio():
    async def scenario(client, gateway, audio_line):
        client._registered = True
        preview = asyncio.create_task(client.start_camera_preview())
        await _until(lambda: client.runtime.call_state == "preview_starting" and client._response_waiters)
        assert audio_line() == "m=audio 0 RTP/AVP 0 8 101"
        assert client.media_active and client.audio_transport is None
        preview.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview
    _run(scenario)
