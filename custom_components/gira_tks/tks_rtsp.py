"""Local RTSP endpoint with an audio back channel, so viewers can talk to the door.

go2rtc (which serves Home Assistant's WebRTC players) sends speech to a camera
only through RTSP: the SDP lists the back channel as a `sendonly` track, the
client sets it up like any other track and writes RTP into it.  This endpoint
offers the door camera that way.  It listens on the loopback interface only and
speaks RTP interleaved over the RTSP connection.

Access needs a token of its own (Basic authentication).  It is part of the URL
as `user:password@`, because go2rtc and Home Assistant mask only that part in
the log, and go2rtc logs the URL whenever a call ends.

Audio is passed through as G.711, which browsers play in WebRTC without any
transcoding.  Speech is handed to the SIP client, which forwards it during an
answered call and drops it otherwise.

The gateway sends a keyframe only every 2 to 3 seconds.  go2rtc shares one
connection between all viewers and repeats PLAY when another one joins (option
`keyframe=play` in the URL), so that is answered with everything since the last
keyframe instead of leaving the new viewer without a picture until the next one.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import re
import secrets
from collections.abc import Callable
from urllib.parse import urlsplit

from . import tks_audio, tks_video

_LOGGER = logging.getLogger(__name__)

HOST = "127.0.0.1"
USER = "gira"
PATH = "door"
VIDEO_PT = 96
START_CODE = b"\x00\x00\x00\x01"
MAX_RTP_PAYLOAD = 1400
MAX_REQUEST = 16 * 1024
MAX_AUDIO_BACKLOG = 256 * 1024
MAX_CONNECTIONS = 16
MAX_CHANNEL = 254  # one byte, and the next number belongs to RTCP
AUTH_TIMEOUT = 10.0  # until the first request with a valid token
IDLE_TIMEOUT = 90.0  # go2rtc sends a keep-alive shortly before the announced 60 s
VIDEO_QUEUE = 32
TALKER_TIMEOUT = 1.0
REPLAY = b"replay"
TRACKS = ("video", "audio", "talk")


def h264_payloads(nals: list[bytes]) -> list[bytes]:
    """Split NAL units (without start code) into RTP payloads (RFC 6184, single NAL and FU-A)."""
    payloads = []
    for nal in nals:
        if len(nal) <= MAX_RTP_PAYLOAD:
            payloads.append(nal)
            continue
        indicator = (nal[0] & 0xE0) | 28
        body = nal[1:]
        step = MAX_RTP_PAYLOAD - 2
        for pos in range(0, len(body), step):
            flags = (0x80 if pos == 0 else 0) | (0x40 if pos + step >= len(body) else 0)
            payloads.append(bytes((indicator, flags | (nal[0] & 0x1F))) + body[pos:pos + step])
    return payloads


class _Track:
    """RTP numbering of one outgoing track on one connection."""

    def __init__(self, channel: int, payload_type: int) -> None:
        self.channel = channel
        self.payload_type = payload_type
        self.sequence = secrets.randbits(16)
        self.ssrc = secrets.token_bytes(4)

    def packet(self, payload: bytes, timestamp: int, marker: bool) -> bytes:
        self.sequence = (self.sequence + 1) & 0xFFFF
        return (bytes((0x24, self.channel)) + (12 + len(payload)).to_bytes(2, "big")
                + bytes((0x80, self.payload_type | (0x80 if marker else 0)))
                + self.sequence.to_bytes(2, "big") + (timestamp & 0xFFFFFFFF).to_bytes(4, "big") + self.ssrc + payload)


class _Connection:

    def __init__(self, server: RtspServer, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.server, self.reader, self.writer = server, reader, writer
        self.session = secrets.token_hex(8)
        self.video: _Track | None = None
        self.audio: _Track | None = None
        self.talk_channel: int | None = None
        self.authorized = False
        self.playing = False
        self._pump: asyncio.Task | None = None
        self._queue: asyncio.Queue[bytes] | None = None
        self._timestamp = 0

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        auth_deadline = loop.time() + AUTH_TIMEOUT
        try:
            while True:
                async with asyncio.timeout_at(loop.time() + IDLE_TIMEOUT if self.authorized else auth_deadline):
                    if not await self._read():
                        return
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, TimeoutError, ValueError):
            pass
        finally:
            if self._pump:
                self._pump.cancel()
            self.writer.close()

    async def _read(self) -> bool:
        """Handle one RTP packet or request; False ends the connection."""
        first = await self.reader.readexactly(1)
        if first == b"$":
            if not self.authorized:
                return False
            channel, *size = await self.reader.readexactly(3)
            data = await self.reader.readexactly(int.from_bytes(size, "big"))
            if self.playing and channel == self.talk_channel:
                self.server.talk(self, data)
        elif first not in b"\r\n":
            return await self._request((first + await self.reader.readuntil(b"\r\n\r\n")).decode("latin-1"))
        return True

    def _check_token(self, authorization: str) -> bool:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            given = base64.b64decode(credentials, validate=True)
        except ValueError:
            return False
        return hmac.compare_digest(given, f"{USER}:{self.server.token}".encode())

    async def _request(self, text: str) -> bool:
        lines = text.split("\r\n")
        method, url, _version = lines[0].split(" ", 2)
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
        if length := int(headers.get("content-length", 0)):
            if length > MAX_REQUEST:
                return False
            await self.reader.readexactly(length)
        cseq = headers.get("cseq", "0")
        path, _, track = urlsplit(url).path.strip("/").partition("/")
        if method == "OPTIONS":
            self._reply(cseq, "200 OK", Public="OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN")
            return True
        if not self._check_token(headers.get("authorization", "")):
            # Clients ask without credentials first and repeat the request after this answer.
            self._reply(cseq, "401 Unauthorized", **{"WWW-Authenticate": 'Basic realm="Gira TKS"'})
            return True
        self.authorized = True
        if path != PATH:
            self._reply(cseq, "404 Not Found")
            return False
        if method == "DESCRIBE":
            if (sdp := self.server.describe()) is None:
                self._reply(cseq, "404 Not Found")
                return False
            self._reply(cseq, "200 OK", sdp, **{"Content-Base": f"{self.server.public_url}/", "Content-Type": "application/sdp"})
        elif method == "SETUP":
            if track not in TRACKS:
                self._reply(cseq, "404 Not Found")
                return True
            transport = headers.get("transport", "")
            interleaved = re.search(r"interleaved=(\d{1,3})\b", transport)
            if not interleaved or "/TCP" not in transport or (channel := int(interleaved[1])) > MAX_CHANNEL:
                self._reply(cseq, "461 Unsupported Transport")
                return True
            if track == "video":
                self.video = _Track(channel, VIDEO_PT)
            elif track == "audio":
                self.audio = _Track(channel, self.server.audio_payload_type())
            else:
                self.talk_channel = channel
            self._reply(cseq, "200 OK", Transport=f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}",
                        Session=f"{self.session};timeout=60")
        elif method == "PLAY":
            self._reply(cseq, "200 OK", Session=self.session)
            self.playing = True
            if self.video and self._pump is None:
                self._pump = asyncio.get_running_loop().create_task(self._send_video())
            elif self._queue is not None and not self._queue.full():
                self._queue.put_nowait(REPLAY)
        elif method == "TEARDOWN":
            self._reply(cseq, "200 OK", Session=self.session)
            return False
        else:  # GET_PARAMETER and SET_PARAMETER serve as keep-alive
            self._reply(cseq, "200 OK", Session=self.session)
        return True

    def _reply(self, cseq: str, status: str, body: str = "", **headers: str) -> None:
        lines = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", *(f"{name}: {value}" for name, value in headers.items())]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n" + body).encode("latin-1"))

    async def _send_video(self) -> None:
        channel = self.server.video_channel
        self._queue = queue = asyncio.Queue(maxsize=VIDEO_QUEUE)
        channel.clients.add(queue)
        try:
            for chunk in tuple(channel.buffer):
                await self._write_frame(chunk)
            while chunk := await queue.get():
                if chunk != REPLAY:
                    await self._write_frame(chunk)
                elif channel.buffer:
                    # The buffer holds all frames that are still queued as well.
                    while not queue.empty():
                        if not queue.get_nowait():
                            return
                    channel.resync.discard(queue)
                    # Squeezed into a few clock ticks, running viewers just keep their picture.
                    for chunk in tuple(channel.buffer):
                        await self._write_frame(chunk, self._timestamp + 1)
        except ConnectionError:
            pass
        finally:
            channel.clients.discard(queue)
            channel.resync.discard(queue)
            self.writer.close()

    async def _write_frame(self, chunk: bytes, timestamp: int | None = None) -> None:
        if timestamp is None:
            timestamp = int.from_bytes(chunk[:4], "big")
        self._timestamp = timestamp
        out, pos = [], 4
        while pos < len(chunk):
            end = pos + 2 + int.from_bytes(chunk[pos:pos + 2], "big")
            out.append(self.video.packet(chunk[pos + 2:end], timestamp, end == len(chunk)))
            pos = end
        self.writer.write(b"".join(out))
        await self.writer.drain()

    def send_audio(self, payload_type: int, payload: bytes, timestamp: int) -> None:
        if (self.playing and self.audio and self.audio.payload_type == payload_type
                and self.writer.transport.get_write_buffer_size() < MAX_AUDIO_BACKLOG):
            self.writer.write(self.audio.packet(payload, timestamp, False))


class RtspServer:

    def __init__(self, is_active: Callable[[], bool], parameter_sets: Callable[[], tuple[bytes, bytes]],
                 audio_payload_type: Callable[[], int | None], on_speech: Callable[[int, bytes], None]) -> None:
        # Not the token of the MPEG-TS URLs: this one only works on this host.
        self.token = secrets.token_urlsafe(32)
        self.url = ""  # with credentials, empty while stopped
        self.public_url = ""
        self.video_channel = tks_video.StreamChannel(VIDEO_QUEUE)
        self._is_active = is_active
        self._parameter_sets = parameter_sets
        self._audio_payload_type = audio_payload_type
        self._on_speech = on_speech
        self._server: asyncio.Server | None = None
        self._connections: dict[_Connection, asyncio.Task] = {}
        self._audio_timestamp = secrets.randbits(32)
        self._talker: _Connection | None = None
        self._talker_seen = 0.0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, HOST, 0, limit=MAX_REQUEST)
        address = f"{HOST}:{self._server.sockets[0].getsockname()[1]}/{PATH}"
        self.url, self.public_url = f"rtsp://{USER}:{self.token}@{address}", f"rtsp://{address}"

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            self._server = None
        for task in tuple(self._connections.values()):
            task.cancel()
        self.url = self.public_url = ""

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) >= MAX_CONNECTIONS:
            writer.close()
            return
        connection = _Connection(self, reader, writer)
        self._connections[connection] = asyncio.current_task()
        try:
            await connection.run()
        except asyncio.CancelledError:
            pass  # stop(); ending normally keeps asyncio's server from logging it
        finally:
            del self._connections[connection]
            if self._talker is connection:
                self._talker = None

    def audio_payload_type(self) -> int:
        payload_type = self._audio_payload_type()
        return tks_audio.PT_PCMU if payload_type is None else payload_type

    def describe(self) -> str | None:
        """Return the SDP, or None while there is nothing to show."""
        if not self._is_active():
            return None
        fmtp = "packetization-mode=1"
        sps, pps = (nal.removeprefix(START_CODE) for nal in self._parameter_sets())
        if len(sps) > 3 and pps:
            fmtp += (f";profile-level-id={sps[1:4].hex()};sprop-parameter-sets="
                     f"{base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}")
        lines = ["v=0", f"o=- 0 0 IN IP4 {HOST}", "s=Gira TKS", f"c=IN IP4 {HOST}", "t=0 0", "a=control:*",
                 f"m=video 0 RTP/AVP {VIDEO_PT}", f"a=rtpmap:{VIDEO_PT} H264/90000", f"a=fmtp:{VIDEO_PT} {fmtp}",
                 "a=recvonly", "a=control:video"]
        if (payload_type := self._audio_payload_type()) is not None:
            for direction, control in (("recvonly", "audio"), ("sendonly", "talk")):
                lines += [f"m=audio 0 RTP/AVP {payload_type}",
                          f"a=rtpmap:{payload_type} {tks_audio.CODEC_NAMES[payload_type]}/8000",
                          f"a={direction}", f"a=control:{control}"]
        return "\r\n".join(lines) + "\r\n"

    def push_frame(self, access_unit: bytes, pts_seconds: float, keyframe: bool) -> None:
        payloads = h264_payloads([nal for nal in access_unit.split(START_CODE) if nal])
        self.video_channel.publish(
            (round(pts_seconds * 90000) & 0xFFFFFFFF).to_bytes(4, "big")
            + b"".join(len(payload).to_bytes(2, "big") + payload for payload in payloads), keyframe)

    def push_audio(self, payload_type: int, payload: bytes, missing: int) -> None:
        """Pass on one G.711 packet; `missing` packets were lost right before it."""
        self._audio_timestamp += len(payload) * (missing + 1)
        for connection in tuple(self._connections):
            connection.send_audio(payload_type, payload, self._audio_timestamp)

    def talk(self, connection: _Connection, data: bytes) -> None:
        now = asyncio.get_running_loop().time()
        if connection is not self._talker and self._talker and now - self._talker_seen < TALKER_TIMEOUT:
            return  # one speaker at a time, two mixed streams would be unintelligible
        if (packet := tks_audio.parse_rtp(data)) is not None:
            self._talker, self._talker_seen = connection, now
            self._on_speech(packet[0], packet[2])

    def end_stream(self) -> None:
        """Disconnect all viewers at the end of a call."""
        self.video_channel.close_all()
        for connection in tuple(self._connections):
            connection.writer.close()
