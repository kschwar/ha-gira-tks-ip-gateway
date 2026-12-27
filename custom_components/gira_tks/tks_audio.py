"""Door station audio (G.711 over RTP) for the Gira TKS camera stream.

Browsers and Home Assistant's stream component cannot play G.711, so it is
transcoded to AAC and muxed into the MPEG-TS next to the video.  The audio
timeline follows the video clock: `DoorAudio.advance` is called once per video
frame and always returns audio up to that point, padded with silence.  A track
without packets would otherwise be dropped by Home Assistant's stream worker
when the gateway starts sending audio later than video.

Audio is only passed on to connected viewers; nothing is stored.

`TalkBuffer` is the other direction: speech from a viewer (see tks_rtsp) on its
way to the door station.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from fractions import Fraction

try:  # both come with Home Assistant's stream integration, which is optional here
    import av
    import numpy as np
except ImportError:
    av = np = None

PT_PCMU = 0
PT_PCMA = 8
CODEC_NAMES = {PT_PCMU: "PCMU", PT_PCMA: "PCMA"}
SILENCE = {PT_PCMU: b"\xff", PT_PCMA: b"\xd5"}

RATE_IN = 8000
RATE_OUT = 16000
AAC_FRAME = 1024
AAC_BIT_RATE = 32000
ADTS_RATE_INDEX = 8  # 16 kHz
PACKET_SAMPLES = 160  # 20 ms
PREBUFFER = RATE_IN * 60 // 1000
MAX_BUFFER = RATE_IN * 400 // 1000
MAX_PADDING = RATE_IN * 30
# Limits from RFC 3550: up to 100 packets back is late, up to 3000 ahead is loss.  Anything else
# only counts as a renumbered stream once a second packet continues it.
MAX_MISORDER = 100
MAX_DROPOUT = 3000
MAX_CATCH_UP = 0.2  # seconds of overdue speech packets still sent after a stall


def _alaw_table() -> np.ndarray:
    out = []
    for code in range(256):
        value = code ^ 0x55
        exponent, mantissa = (value >> 4) & 0x07, value & 0x0F
        sample = (mantissa << 4) + 8
        if exponent:
            sample = (sample + 0x100) << (exponent - 1)
        out.append(sample if value & 0x80 else -sample)
    return np.array(out, dtype=np.int16)


def _ulaw_table() -> np.ndarray:
    out = []
    for code in range(256):
        value = ~code & 0xFF
        sample = ((((value & 0x0F) << 3) + 0x84) << ((value >> 4) & 0x07)) - 0x84
        out.append(-sample if value & 0x80 else sample)
    return np.array(out, dtype=np.int16)


_TABLES = {PT_PCMU: _ulaw_table(), PT_PCMA: _alaw_table()} if np is not None else {}


def decode_g711(payload_type: int, payload: bytes) -> np.ndarray:
    return _TABLES[payload_type][np.frombuffer(payload, dtype=np.uint8)]


def parse_audio_media(sdp: str) -> tuple[str | None, int, list[int]] | None:
    """Return (address, port, G.711 payload types in offered order) of the audio section."""
    address = None
    port = 0
    payload_types: list[int] = []
    section = ""
    for line in sdp.replace("\r", "").split("\n"):
        if line.startswith("m="):
            parts = line[2:].split()
            section = parts[0] if parts else ""
            if section == "audio" and not payload_types:
                try:
                    port = int(parts[1].split("/")[0])
                    payload_types = [int(pt) for pt in parts[3:] if int(pt) in CODEC_NAMES]
                except (IndexError, ValueError):
                    return None
        elif line.startswith("c=IN IP4 ") and section in ("", "audio"):
            address = line[9:].split("/")[0].strip()
    return (address, port, payload_types) if payload_types else None


def parse_rtp(data: bytes) -> tuple[int, int, bytes] | None:
    """Return (payload type, sequence number, payload) of a G.711 RTP packet."""
    if len(data) < 12 or data[0] >> 6 != 2:
        return None
    payload_type = data[1] & 0x7F
    if payload_type not in CODEC_NAMES:
        return None
    offset = 12 + 4 * (data[0] & 0x0F)
    if data[0] & 0x10:
        if len(data) < offset + 4:
            return None
        offset += 4 + int.from_bytes(data[offset + 2:offset + 4], "big") * 4
    end = len(data) - (data[-1] if data[0] & 0x20 else 0)
    if end <= offset:
        return None
    return payload_type, int.from_bytes(data[2:4], "big"), data[offset:end]


class G711Rtp(asyncio.DatagramProtocol):
    """Receives G.711 from the gateway."""

    def __init__(self, gateway: str, publish: Callable[[np.ndarray], None],
                 forward: Callable[[int, bytes, int], None] | None = None) -> None:
        self.gateway = gateway
        self.publish = publish
        self.forward = forward
        self.packets = 0
        self.lost = 0
        self.peak = 0
        self.codec = ""
        self.transport: asyncio.DatagramTransport | None = None
        self._last_sequence: int | None = None
        self._restart_sequence: int | None = None
        self._ssrc = b""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if addr[0] != self.gateway or (packet := parse_rtp(data)) is None:
            return
        payload_type, sequence, payload = packet
        if data[8:12] != self._ssrc:
            self._ssrc, self._last_sequence = data[8:12], None  # a new stream has its own numbering
        missing = 0
        if self._last_sequence is not None:
            delta = (sequence - self._last_sequence) & 0xFFFF
            if delta == 0 or delta >= 0x10000 - MAX_MISORDER:
                return  # duplicate or too late, its slot has already been played
            if delta <= MAX_DROPOUT:
                missing = delta - 1
                self.lost += missing
            elif sequence != self._restart_sequence:
                self._restart_sequence = (sequence + 1) & 0xFFFF
                return
        self._last_sequence, self._restart_sequence = sequence, None
        samples = decode_g711(payload_type, payload)
        self.packets += 1
        self.codec = CODEC_NAMES[payload_type]
        self.peak = max(self.peak, int(np.abs(samples.astype(np.int32)).max()))
        self.publish(samples)
        if self.forward:
            self.forward(payload_type, payload, missing)


class TalkBuffer:
    """Evens out the irregular arrival of speech; silence whenever nobody talks."""

    def __init__(self, payload_type: int) -> None:
        self.payload_type = payload_type
        self.packets = 0
        self.peak = 0
        self._data = bytearray()
        self._primed = False

    def push(self, payload_type: int, payload: bytes) -> None:
        if payload_type != self.payload_type:
            return
        self.packets += 1
        self.peak = max(self.peak, int(np.abs(decode_g711(payload_type, payload).astype(np.int32)).max()))
        self._data += payload
        if len(self._data) > MAX_BUFFER:
            del self._data[:-PREBUFFER]
        if len(self._data) >= PREBUFFER:
            self._primed = True

    def pull(self) -> bytes:
        """Return the next 20 ms."""
        block = b""
        if self._primed:
            block = bytes(self._data[:PACKET_SAMPLES])
            del self._data[:PACKET_SAMPLES]
            self._primed = len(block) == PACKET_SAMPLES
        return block + SILENCE[self.payload_type] * (PACKET_SAMPLES - len(block))


async def send_voice(transport: asyncio.DatagramTransport, address: tuple[str, int], talk: TalkBuffer,
                     ssrc: int) -> None:
    """Behave like a phone: a steady stream of packets every 20 ms, silent while muted."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    count = 0
    while not transport.is_closing():
        header = bytes((0x80, talk.payload_type | (0x80 if count == 0 else 0))) + (count & 0xFFFF).to_bytes(2, "big")
        header += (count * PACKET_SAMPLES & 0xFFFFFFFF).to_bytes(4, "big") + ssrc.to_bytes(4, "big")
        transport.sendto(header + talk.pull(), address)
        count += 1
        delay = start + count * 0.02 - loop.time()
        if delay < -MAX_CATCH_UP:
            start -= delay  # carry on from now instead of sending everything overdue at once
        await asyncio.sleep(max(0.0, delay))


class DoorAudio:
    """Turns irregular G.711 packets into a gapless AAC track on the video clock."""

    def __init__(self) -> None:
        if av is None:
            raise ImportError("PyAV and numpy are required for audio")
        self._encoder = av.CodecContext.create("aac", "w")
        self._encoder.sample_rate = RATE_OUT
        self._encoder.layout = "mono"
        self._encoder.format = "fltp"
        self._encoder.bit_rate = AAC_BIT_RATE
        self._encoder.time_base = Fraction(1, RATE_OUT)
        self._received = np.empty(0, dtype=np.int16)
        self._pending = np.empty(0, dtype=np.float32)
        self._primed = False
        self._origin: float | None = None  # video time of the first frame viewers get
        self._produced = 0  # input samples put on the timeline
        self._encoded = 0  # output samples given to the encoder
        self._previous = 0.0

    def push(self, samples: np.ndarray) -> None:
        self._received = np.concatenate((self._received, samples))
        if len(self._received) > MAX_BUFFER:
            self._received = self._received[-PREBUFFER:]
        if len(self._received) >= PREBUFFER:
            self._primed = True

    def advance(self, pts_seconds: float) -> list[tuple[bytes, float]]:
        """Return the ADTS frames (with their timestamps) up to the given video time."""
        if self._origin is None:
            self._origin = pts_seconds
        need = min(int((pts_seconds - self._origin) * RATE_IN) - self._produced, MAX_PADDING)
        if need <= 0:
            return []
        self._produced += need
        block = np.zeros(need, dtype=np.float32)
        if self._primed:
            take = min(need, len(self._received))
            block[:take] = self._received[:take] / 32768.0
            self._received = self._received[take:]
            self._primed = take == need
        # Double the rate by linear interpolation; G.711 has no content above 4 kHz.
        upsampled = np.empty(need * 2, dtype=np.float32)
        upsampled[1::2] = block
        upsampled[0::2] = (np.concatenate(([self._previous], block[:-1])) + block) / 2
        self._previous = float(block[-1])
        self._pending = np.concatenate((self._pending, upsampled))
        out: list[tuple[bytes, float]] = []
        while len(self._pending) >= AAC_FRAME:
            frame = av.AudioFrame.from_ndarray(self._pending[:AAC_FRAME].reshape(1, -1), format="fltp", layout="mono")
            frame.sample_rate = RATE_OUT
            frame.time_base = Fraction(1, RATE_OUT)
            frame.pts = self._encoded
            self._encoded += AAC_FRAME
            self._pending = self._pending[AAC_FRAME:]
            out.extend((_adts(bytes(packet)), self._origin + packet.pts / RATE_OUT) for packet in self._encoder.encode(frame))
        return out


def _adts(raw: bytes) -> bytes:
    length = len(raw) + 7
    return bytes((
        0xFF, 0xF1, (1 << 6) | (ADTS_RATE_INDEX << 2), (1 << 6) | (length >> 11),
        (length >> 3) & 0xFF, ((length & 7) << 5) | 0x1F, 0xFC,
    )) + raw
