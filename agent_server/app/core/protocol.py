"""Beken WebSocket audio protocol used by `bk_wss`.

Frame layout (little endian, 16-byte header + PCM payload):

    magic      uint16   0xF0D5
    flags      uint16   bit0 = CRC valid
    timestamp  uint32   milliseconds
    sequence   uint16
    length     uint16   payload bytes
    crc        uint8    CRC8, init 0xFF
    reserved   3 bytes
    payload    PCM s16le mono

The CRC table is copied from
`bk_aidk/projects/common_components/network_transfer/bk_wss/bk_wss.c`.
"""
from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass
from typing import Iterable

HEADER = struct.Struct("<HHIHHB3s")
HEADER_SIZE = HEADER.size
MAGIC = 0xF0D5
FLAG_CRC = 1
CRC8_INIT = 0xFF

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 640 bytes

_CRC8_TABLE = (
    0x00, 0xF7, 0xB9, 0x4E, 0x25, 0xD2, 0x9C, 0x6B, 0x4A, 0xBD, 0xF3, 0x04, 0x6F, 0x98, 0xD6, 0x21,
    0x94, 0x63, 0x2D, 0xDA, 0xB1, 0x46, 0x08, 0xFF, 0xDE, 0x29, 0x67, 0x90, 0xFB, 0x0C, 0x42, 0xB5,
    0x7F, 0x88, 0xC6, 0x31, 0x5A, 0xAD, 0xE3, 0x14, 0x35, 0xC2, 0x8C, 0x7B, 0x10, 0xE7, 0xA9, 0x5E,
    0xEB, 0x1C, 0x52, 0xA5, 0xCE, 0x39, 0x77, 0x80, 0xA1, 0x56, 0x18, 0xEF, 0x84, 0x73, 0x3D, 0xCA,
    0xFE, 0x09, 0x47, 0xB0, 0xDB, 0x2C, 0x62, 0x95, 0xB4, 0x43, 0x0D, 0xFA, 0x91, 0x66, 0x28, 0xDF,
    0x6A, 0x9D, 0xD3, 0x24, 0x4F, 0xB8, 0xF6, 0x01, 0x20, 0xD7, 0x99, 0x6E, 0x05, 0xF2, 0xBC, 0x4B,
    0x81, 0x76, 0x38, 0xCF, 0xA4, 0x53, 0x1D, 0xEA, 0xCB, 0x3C, 0x72, 0x85, 0xEE, 0x19, 0x57, 0xA0,
    0x15, 0xE2, 0xAC, 0x5B, 0x30, 0xC7, 0x89, 0x7E, 0x5F, 0xA8, 0xE6, 0x11, 0x7A, 0x8D, 0xC3, 0x34,
    0xAB, 0x5C, 0x12, 0xE5, 0x8E, 0x79, 0x37, 0xC0, 0xE1, 0x16, 0x58, 0xAF, 0xC4, 0x33, 0x7D, 0x8A,
    0x3F, 0xC8, 0x86, 0x71, 0x1A, 0xED, 0xA3, 0x54, 0x75, 0x82, 0xCC, 0x3B, 0x50, 0xA7, 0xE9, 0x1E,
    0xD4, 0x23, 0x6D, 0x9A, 0xF1, 0x06, 0x48, 0xBF, 0x9E, 0x69, 0x27, 0xD0, 0xBB, 0x4C, 0x02, 0xF5,
    0x40, 0xB7, 0xF9, 0x0E, 0x65, 0x92, 0xDC, 0x2B, 0x0A, 0xFD, 0xB3, 0x44, 0x2F, 0xD8, 0x96, 0x61,
    0x55, 0xA2, 0xEC, 0x1B, 0x70, 0x87, 0xC9, 0x3E, 0x1F, 0xE8, 0xA6, 0x51, 0x3A, 0xCD, 0x83, 0x74,
    0xC1, 0x36, 0x78, 0x8F, 0xE4, 0x13, 0x5D, 0xAA, 0x8B, 0x7C, 0x32, 0xC5, 0xAE, 0x59, 0x17, 0xE0,
    0x2A, 0xDD, 0x93, 0x64, 0x0F, 0xF8, 0xB6, 0x41, 0x60, 0x97, 0xD9, 0x2E, 0x45, 0xB2, 0xFC, 0x0B,
    0xBE, 0x49, 0x07, 0xF0, 0x9B, 0x6C, 0x22, 0xD5, 0xF4, 0x03, 0x4D, 0xBA, 0xD1, 0x26, 0x68, 0x9F,
)


class ProtocolError(ValueError):
    pass


@dataclass(slots=True)
class Frame:
    magic: int
    flags: int
    timestamp: int
    sequence: int
    length: int
    crc: int
    payload: bytes


@dataclass(slots=True)
class HelloInfo:
    encoding: str = "pcm"
    decoding: str = "pcm"
    sample_rate: int = SAMPLE_RATE
    channels: int = 1
    frame_duration: int = FRAME_MS
    capabilities: tuple[str, ...] = ()


def crc8(data: bytes, crc: int = CRC8_INIT) -> int:
    for value in data:
        crc = _CRC8_TABLE[(crc ^ value) & 0xFF]
    return crc


def pack_frame(payload: bytes, sequence: int) -> bytes:
    """Build one binary frame for the device."""
    timestamp = int(time.time() * 1000) & 0xFFFFFFFF
    header = HEADER.pack(
        MAGIC,
        FLAG_CRC,
        timestamp,
        sequence & 0xFFFF,
        len(payload) & 0xFFFF,
        crc8(payload),
        b"\x00\x00\x00",
    )
    return header + payload


def unpack_frames(data: bytes) -> list[Frame]:
    """Parse one or more frames from a WebSocket binary message."""
    frames: list[Frame] = []
    offset = 0
    while offset < len(data):
        if len(data) - offset < HEADER_SIZE:
            raise ProtocolError("short header")
        magic, flags, timestamp, sequence, length, crc, _reserved = HEADER.unpack_from(data, offset)
        if magic != MAGIC:
            raise ProtocolError(f"bad magic 0x{magic:04X}")
        end = offset + HEADER_SIZE + length
        if end > len(data):
            raise ProtocolError("payload truncated")
        payload = data[offset + HEADER_SIZE : end]
        # The firmware only verifies CRC with DEBUG_CRC; log/ignore mismatch here
        # instead of dropping audio.
        frames.append(Frame(magic, flags, timestamp, sequence, length, crc, payload))
        offset = end
    return frames


def parse_hello(text: str) -> HelloInfo:
    try:
        root = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"hello is not valid JSON: {exc}") from exc
    if root.get("type") != "hello":
        raise ProtocolError("first message must be type=hello")
    config = root.get("config") or {}
    audio = config.get("audio") or {}
    to_server = audio.get("to_server") or {}
    from_server = audio.get("from_server") or {}
    raw_caps = config.get("capabilities") or []
    capabilities: list[str] = []
    if isinstance(raw_caps, (list, tuple)):
        for item in raw_caps:
            value = str(item or "").strip()
            if value and value not in capabilities:
                capabilities.append(value)
    return HelloInfo(
        encoding=str(to_server.get("format", "pcm")).lower(),
        decoding=str(from_server.get("format", "pcm")).lower(),
        sample_rate=int(to_server.get("sample_rate", SAMPLE_RATE)),
        channels=int(to_server.get("channels", 1)),
        frame_duration=int(to_server.get("frame_duration", FRAME_MS)),
        capabilities=tuple(capabilities),
    )


# Capabilities this server can provide.  A device only gets the intersection
# with the list it advertises in hello.config.capabilities.
SERVER_CAPABILITIES: tuple[str, ...] = (
    "turn_v1",
    "text_delta_v1",
    "cancel_v1",
    "playback_report_v1",
)


def hello_response(
    msg: str = "ok",
    *,
    capabilities: Iterable[str] = (),
    send_greeting: bool | None = None,
    idle_timeout_s: float | None = None,
) -> str:
    payload: dict = {
        "type": "hello_response",
        "code": 200,
        "msg": msg,
        "capabilities": list(capabilities),
    }
    if send_greeting is not None:
        payload["send_greeting"] = bool(send_greeting)
    if idle_timeout_s is not None:
        payload["idle_timeout_s"] = int(idle_timeout_s)
    return json.dumps(payload, ensure_ascii=False)


def turn_state(turn_id: int, state: str) -> str:
    return json.dumps(
        {"type": "turn.state", "turn_id": int(turn_id), "state": state},
        ensure_ascii=False,
    )


def response_text_delta(turn_id: int, seq: int, text: str) -> str:
    return json.dumps(
        {
            "type": "response.text.delta",
            "turn_id": int(turn_id),
            "seq": int(seq),
            "text": text,
        },
        ensure_ascii=False,
    )


def response_text_done(turn_id: int, seq: int) -> str:
    return json.dumps(
        {"type": "response.text.done", "turn_id": int(turn_id), "seq": int(seq)},
        ensure_ascii=False,
    )


def turn_cancelled(turn_id: int) -> str:
    return json.dumps(
        {"type": "turn.cancelled", "turn_id": int(turn_id)},
        ensure_ascii=False,
    )


def turn_done(turn_id: int, reason: str = "ok") -> str:
    return json.dumps(
        {"type": "turn.done", "turn_id": int(turn_id), "reason": reason},
        ensure_ascii=False,
    )


def turn_error(turn_id: int, message: str, retryable: bool = True) -> str:
    return json.dumps(
        {
            "type": "turn.error",
            "turn_id": int(turn_id),
            "message": message,
            "retryable": bool(retryable),
        },
        ensure_ascii=False,
    )


def reply_text(text: str, turn_id: int | None = None) -> str:
    payload = {"type": "reply_text", "text": text}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


def request_text(text: str, turn_id: int | None = None) -> str:
    payload = {"type": "request_text", "text": text}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


def response_audio_done(mode: str = "mutil-chat", turn_id: int | None = None) -> str:
    payload = {"type": "response.audio.done", "mode": mode}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


def agent_command(action: str, **fields) -> str:
    """Device control message (show weather, end the conversation, ...)."""
    payload = {"type": "agent.command", "action": action}
    payload.update(fields)
    return json.dumps(payload, ensure_ascii=False)


def agent_activity() -> str:
    """Tell the device that speech started, so its local idle timer resets."""
    return json.dumps({"type": "agent.activity"}, ensure_ascii=False)


def chunk_pcm(pcm: bytes, frame_bytes: int = FRAME_BYTES) -> Iterable[bytes]:
    for offset in range(0, len(pcm), frame_bytes):
        chunk = pcm[offset : offset + frame_bytes]
        if chunk:
            # Keep every frame at the negotiated duration; pad the last one.
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            yield chunk
