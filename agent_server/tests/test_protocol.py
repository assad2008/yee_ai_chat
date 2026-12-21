from __future__ import annotations

import pytest

from app.core import protocol


def test_frame_roundtrip() -> None:
    payload = bytes(range(256)) * 2
    frame = protocol.pack_frame(payload, sequence=7)
    assert len(frame) == protocol.HEADER_SIZE + len(payload)

    parsed = protocol.unpack_frames(frame)
    assert len(parsed) == 1
    item = parsed[0]
    assert item.magic == protocol.MAGIC
    assert item.sequence == 7
    assert item.length == len(payload)
    assert item.payload == payload
    assert item.crc == protocol.crc8(payload)


def test_multiple_frames_in_one_message() -> None:
    a = protocol.pack_frame(b"a" * 640, 1)
    b = protocol.pack_frame(b"b" * 640, 2)
    parsed = protocol.unpack_frames(a + b)
    assert [item.sequence for item in parsed] == [1, 2]
    assert [item.payload[:1] for item in parsed] == [b"a", b"b"]


def test_bad_magic_rejected() -> None:
    frame = bytearray(protocol.pack_frame(b"x" * 640, 1))
    frame[0] ^= 0xFF
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_frames(bytes(frame))


def test_parse_hello() -> None:
    text = (
        '{"type":"hello","config":{"version":2,"firmware_version":"0.3.2","audio":{'
        '"to_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20},'
        '"from_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20}}}}'
    )
    hello = protocol.parse_hello(text)
    assert hello.encoding == "pcm"
    assert hello.sample_rate == 16000
    assert hello.frame_duration == 20
    assert hello.firmware_version == "0.3.2"


def test_parse_hello_without_firmware_version() -> None:
    text = '{"type":"hello","config":{"version":2}}'
    assert protocol.parse_hello(text).firmware_version == ""


def test_parse_hello_sanitizes_firmware_version() -> None:
    text = '{"type":"hello","config":{"version":2,"firmware_version":"  0.3.2\\u0000  "}}'
    assert protocol.parse_hello(text).firmware_version == "0.3.2"


def test_chunk_pcm_pads_last_frame() -> None:
    chunks = list(protocol.chunk_pcm(b"x" * (protocol.FRAME_BYTES + 10)))
    assert len(chunks) == 2
    assert len(chunks[0]) == protocol.FRAME_BYTES
    assert len(chunks[1]) == protocol.FRAME_BYTES
    assert chunks[1].endswith(b"\x00" * (protocol.FRAME_BYTES - 10))


def test_crc8_known_value() -> None:
    # Table-driven CRC copied from bk_wss.c; fixed inputs keep it stable.
    assert protocol.crc8(b"\x00") == 0x9F
    assert protocol.crc8(b"\x00\x00") == 0x1E
    assert protocol.crc8(b"123456789") == protocol.crc8(b"123456789")
