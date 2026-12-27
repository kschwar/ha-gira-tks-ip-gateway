"""Tests for the local RTSP endpoint that carries speech back (tks_rtsp)."""

from __future__ import annotations

import asyncio
import base64
import types
from urllib.parse import urlsplit

import pytest

from test_sip_tks_handshake import sip

SPS, PPS = b"\x00\x00\x00\x01\x67\x42\x00\x1e\xaa", b"\x00\x00\x00\x01\x68\xce\x3c\x80"


def _frame(kind: int, number: int) -> bytes:
    return b"\x00\x00\x00\x01" + bytes((kind, number)) + b"\x55" * 20


class Client:
    """Just enough RTSP: requests, and RTP packets by channel."""

    def __init__(self, reader, writer, token):
        self.reader, self.writer, self.token, self.packets = reader, writer, token, []

    async def request(self, method, track="", **headers):
        lines = [f"{method} rtsp://127.0.0.1/door{track} RTSP/1.0", "CSeq: 1"]
        if self.token:
            lines.append(f"Authorization: Basic {base64.b64encode(f'gira:{self.token}'.encode()).decode()}")
        lines += [f"{name}: {value}" for name, value in headers.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        while (first := await self.reader.readexactly(1)) == b"$":
            await self._packet()
        head = (first + await self.reader.readuntil(b"\r\n\r\n")).decode()
        length = next((int(line[15:]) for line in head.split("\r\n") if line.startswith("Content-Length:")), 0)
        return head + (await self.reader.readexactly(length)).decode()

    async def setup(self, track, channel):
        reply = await self.request("SETUP", f"/{track}", Transport=f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}")
        assert reply.startswith("RTSP/1.0 200")

    async def _packet(self):
        channel, high, low = await self.reader.readexactly(3)
        data = await self.reader.readexactly(high << 8 | low)
        self.packets.append((channel, int.from_bytes(data[4:8], "big"), data[12:]))

    async def read_packets(self, count):
        for _ in range(count):
            assert await asyncio.wait_for(self.reader.readexactly(1), 2) == b"$"
            await self._packet()
        return self.packets[-count:]

    def speak(self, channel, payload):
        data = bytes((0x80, 0)) + bytes(10) + payload
        self.writer.write(bytes((0x24, channel)) + len(data).to_bytes(2, "big") + data)


def _run(scenario, **state):
    async def main():
        speech = []
        call = types.SimpleNamespace(**{"active": True, "payload_type": 0, **state})
        server = sip.tks_rtsp.RtspServer(lambda: call.active, lambda: (SPS, PPS),
                                         lambda: call.payload_type, lambda *packet: speech.append(packet))
        await server.start()
        writers = []

        async def connect(token=None):
            reader, writer = await asyncio.open_connection("127.0.0.1", urlsplit(server.url).port)
            writers.append(writer)
            return Client(reader, writer, server.token if token is None else token)

        try:
            await scenario(server, connect, speech)
        finally:
            for writer in writers:
                writer.close()
            await server.stop()
            await asyncio.sleep(0)

    asyncio.run(main())


def test_listens_on_loopback_only():
    async def scenario(server, connect, speech):
        assert [sock.getsockname()[0] for sock in server._server.sockets] == ["127.0.0.1"]
    _run(scenario)


def test_token_is_only_sent_as_user_info():
    async def scenario(server, connect, speech):
        url = urlsplit(server.url)
        assert (url.username, url.password, url.path) == ("gira", server.token, "/door")
        # go2rtc and Home Assistant mask `user:password@` in the log, but nothing in the path.
        assert server.token not in await (await connect()).request("DESCRIBE")
    _run(scenario)


@pytest.mark.parametrize("method,track", [("DESCRIBE", ""), ("SETUP", "/talk"), ("PLAY", "")])
@pytest.mark.parametrize("token", ["", "wrong"])
def test_needs_the_token(method, track, token):
    async def scenario(server, connect, speech):
        client = await connect(token)
        reply = await client.request(method, track)
        assert reply.startswith("RTSP/1.0 401") and "WWW-Authenticate: Basic" in reply
        # Clients repeat the request on the same connection.
        client.token = server.token
        assert (await client.request("DESCRIBE")).startswith("RTSP/1.0 200")
    _run(scenario)


def test_needs_a_running_call():
    async def scenario(server, connect, speech):
        client = await connect()
        assert (await client.request("DESCRIBE")).startswith("RTSP/1.0 404")
        assert await client.reader.read() == b""
    _run(scenario, active=False)


def test_number_of_connections_is_limited(monkeypatch):
    monkeypatch.setattr(sip.tks_rtsp, "MAX_CONNECTIONS", 1)

    async def scenario(server, connect, speech):
        viewer = await connect()
        await viewer.request("DESCRIBE")
        surplus = await connect()
        assert await asyncio.wait_for(surplus.reader.read(), 2) == b""
        assert (await viewer.request("GET_PARAMETER")).startswith("RTSP/1.0 200")
    _run(scenario)


def test_connection_without_token_is_closed_after_a_while(monkeypatch):
    async def scenario(server, connect, speech):
        viewer = await connect()
        await viewer.request("DESCRIBE")
        monkeypatch.setattr(sip.tks_rtsp, "AUTH_TIMEOUT", 1.0)
        silent = await connect("")
        assert (await silent.request("OPTIONS")).startswith("RTSP/1.0 200")  # does not count as access
        assert await asyncio.wait_for(silent.reader.read(), 5) == b""
        assert (await viewer.request("GET_PARAMETER")).startswith("RTSP/1.0 200")
    _run(scenario)


def test_packets_without_token_end_the_connection():
    async def scenario(server, connect, speech):
        client = await connect("")
        client.speak(4, b"voice")
        assert await asyncio.wait_for(client.reader.read(), 2) == b""
        assert speech == []
    _run(scenario)


def test_idle_connection_is_closed(monkeypatch):
    monkeypatch.setattr(sip.tks_rtsp, "IDLE_TIMEOUT", 0.2)

    async def scenario(server, connect, speech):
        client = await connect()
        await client.request("DESCRIBE")
        assert await asyncio.wait_for(client.reader.read(), 2) == b""
    _run(scenario)


@pytest.mark.parametrize("track,transport,status", [
    ("/audio", "RTP/AVP/TCP;unicast;interleaved=254-255", 200),
    ("/audio", "RTP/AVP/TCP;unicast;interleaved=255-256", 461),
    ("/audio", "RTP/AVP/TCP;unicast;interleaved=3000-3001", 461),
    ("/audio", "RTP/AVP/TCP;unicast", 461),
    ("/audio", "RTP/AVP;unicast;client_port=5000-5001", 461),
    ("/other", "RTP/AVP/TCP;unicast;interleaved=0-1", 404),
])
def test_setup_checks_track_and_channel(track, transport, status):
    async def scenario(server, connect, speech):
        client = await connect()
        assert (await client.request("SETUP", track, Transport=transport)).startswith(f"RTSP/1.0 {status}")
        assert (await client.request("PLAY")).startswith("RTSP/1.0 200")
        server.push_audio(0, b"voice", 0)
        if status == 200:
            assert [(channel, data) for channel, _timestamp, data in await client.read_packets(1)] == [(254, b"voice")]
    _run(scenario)


def test_description_offers_the_back_channel_only_with_audio():
    async def scenario(server, connect, speech):
        reply = await (await connect()).request("DESCRIBE")
        assert "a=recvonly\r\na=control:audio" in reply
        assert "a=sendonly\r\na=control:talk" in reply
        assert "sprop-parameter-sets=Z0IAHqo=,aM48gA==" in reply
    _run(scenario)

    async def without_audio(server, connect, speech):
        assert "m=audio" not in await (await connect()).request("DESCRIBE")
    _run(without_audio, payload_type=None)


def test_only_one_viewer_talks_at_a_time():
    async def scenario(server, connect, speech):
        first, second = await connect(), await connect()
        for client in (first, second):
            await client.setup("talk", 4)
        first.speak(4, b"early")
        assert (await first.request("PLAY")).startswith("RTSP/1.0 200")
        await second.request("PLAY")
        first.speak(4, b"first")
        first.speak(6, b"other channel")
        await first.request("GET_PARAMETER")  # answered after the packets before it
        second.speak(4, b"second")
        await second.request("GET_PARAMETER")
        assert speech == [(0, b"first")]
    _run(scenario)


def test_another_play_repeats_the_picture_since_the_last_keyframe():
    async def scenario(server, connect, speech):
        client = await connect()
        await client.setup("video", 0)
        server.push_frame(_frame(0x65, 1), 1.00, True)
        server.push_frame(_frame(0x41, 2), 1.04, False)
        await client.request("PLAY")
        shown = await client.read_packets(2)
        assert [(channel, data[1]) for channel, _timestamp, data in shown] == [(0, 1), (0, 2)]
        await client.request("PLAY")
        repeated = await client.read_packets(2)
        assert [data[1] for _channel, _timestamp, data in repeated] == [1, 2]
        times = [timestamp for _channel, timestamp, _data in shown + repeated]
        assert times == sorted(set(times)) and times[-1] < 1.08 * 90000
    _run(scenario)


def test_viewers_are_disconnected_when_the_call_ends():
    async def scenario(server, connect, speech):
        client = await connect()
        await client.setup("video", 0)
        await client.request("PLAY")
        server.end_stream()
        assert await asyncio.wait_for(client.reader.read(), 2) == b""
    _run(scenario)


@pytest.mark.parametrize("call_state,forwarded", [
    ("ringing", []), ("preview_active", []), ("answered", [(0, b"voice")]), ("ended_local", []),
])
def test_speech_reaches_the_door_only_during_an_answered_call(call_state, forwarded):
    pushed = []
    client = types.SimpleNamespace(
        _talk=types.SimpleNamespace(push=lambda *packet: pushed.append(packet)),
        runtime=types.SimpleNamespace(call_state=call_state))
    sip.SipClient._speech(client, 0, b"voice")
    assert pushed == forwarded
