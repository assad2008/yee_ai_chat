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

中文说明：本模块实现 BK7258 设备与云端之间的二进制音频帧编解码。帧头固定
16 字节、按小端排列，各字段的偏移与含义如下（偏移相对帧头首字节）：

- magic（uint16，偏移 0）：固定 0xF0D5，用于丢弃非本协议的二进制消息；
- flags（uint16，偏移 2）：标志位，bit0 为 1 表示本帧 CRC 有效（当前恒置位）；
- timestamp（uint32，偏移 4）：发送端毫秒时间戳，仅用于时延/抖动统计；
- sequence（uint16，偏移 8）：帧序号，65535 后回绕，供接收侧检测乱序；
- length（uint16，偏移 10）：payload 字节数，不含 16 字节帧头；
- crc（uint8，偏移 12）：payload 的 CRC8 校验值，初值为 0xFF；
- reserved（3 字节，偏移 13~15）：保留字段，发送时填 0，解析时忽略；
- payload（紧随帧头）：PCM s16le 单声道采样数据。

一个 WebSocket 二进制消息可携带多帧，解析时按帧头中的 length 逐帧推进偏移。
"""
from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass
from typing import Iterable

# 帧头格式：小端；H=magic、H=flags、I=timestamp、H=sequence、H=length、B=crc、3s=保留。
HEADER = struct.Struct("<HHIHHB3s")
HEADER_SIZE = HEADER.size
MAGIC = 0xF0D5
# flags 的 bit0：置位表示 CRC 已计算；其余位保留，解析时不作判断。
FLAG_CRC = 1
# CRC8 初值，与固件 bk_wss.c 的实现保持一致。
CRC8_INIT = 0xFF

SAMPLE_RATE = 16000
FRAME_MS = 20
# 每帧字节数：16000 Hz × 20 ms ÷ 1000 × 2 字节/采样 = 640 字节（不含帧头）。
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
    """设备上报的二进制帧或 hello 消息不符合协议时抛出。"""

    pass


@dataclass(slots=True)
class Frame:
    """解析后的单帧：帧头字段 + 原始 payload（不做 CRC 校验）。"""

    magic: int
    flags: int
    timestamp: int
    sequence: int
    length: int
    crc: int
    payload: bytes


@dataclass(slots=True)
class HelloInfo:
    """hello 中协商出的音频参数；默认值与 BK7258 固件一致（PCM 单声道 16 kHz）。"""

    encoding: str = "pcm"
    decoding: str = "pcm"
    sample_rate: int = SAMPLE_RATE
    channels: int = 1
    frame_duration: int = FRAME_MS
    capabilities: tuple[str, ...] = ()
    # 固件在 hello 中自报的版本号，仅用于会话记录展示；旧固件缺省为空串。
    firmware_version: str = ""
    # control_v1 的运行时声明。旧固件没有该字段时保持空列表、未静音、
    # revision 为 0，服务端不会向其下发控制动作。
    control_features: tuple[str, ...] = ()
    control_muted: bool = False
    control_revision: int = 0
    control_scene: str = "normal"


def crc8(data: bytes, crc: int = CRC8_INIT) -> int:
    """逐字节查表累加 CRC8；查表数据由固件 bk_wss.c 复制而来。"""
    for value in data:
        crc = _CRC8_TABLE[(crc ^ value) & 0xFF]
    return crc


def pack_frame(payload: bytes, sequence: int) -> bytes:
    """Build one binary frame for the device.

    时间戳取当前毫秒数并截断为 32 位；序号与长度按 16 位回绕；
    CRC 只覆盖 payload，不含帧头。返回值可直接作为 WebSocket 二进制消息。
    """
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
    """Parse one or more frames from a WebSocket binary message.

    头部不足 16 字节、magic 不符或 length 越界时抛 ``ProtocolError``。
    地址偏移按 length 推进，因此单条消息可含多帧；本函数不校验 CRC。
    """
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
    """解析首条 hello 文本消息，取出编解码格式、音频参数与能力列表。

    JSON 非法或 ``type`` 不是 ``hello`` 时抛 ``ProtocolError``；
    ``config``/``audio`` 等层级缺失时按空字典处理并回落到默认音频参数。
    """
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
    # 能力列表去重并剔除空项，后续与服务端声明的能力取交集。
    capabilities: list[str] = []
    if isinstance(raw_caps, (list, tuple)):
        for item in raw_caps:
            value = str(item or "").strip()
            if value and value not in capabilities:
                capabilities.append(value)
    # 固件版本仅接受短的字符串并过滤控制字符，用于后台会话历史展示。
    firmware_version = ""
    raw_version = config.get("firmware_version")
    if isinstance(raw_version, str):
        cleaned = "".join(
            char for char in raw_version.strip() if char.isprintable()
        )
        firmware_version = cleaned[:64]
    control = config.get("control") if isinstance(config, dict) else None
    control_features: list[str] = []
    control_muted = False
    control_revision = 0
    control_scene = "normal"
    if isinstance(control, dict):
        raw_features = control.get("features") or []
        if isinstance(raw_features, (list, tuple)):
            for item in raw_features[:32]:
                value = str(item or "").strip()[:32]
                if value and value not in control_features:
                    control_features.append(value)
        control_muted = control.get("muted") is True
        raw_revision = control.get("revision")
        if (
            isinstance(raw_revision, int)
            and not isinstance(raw_revision, bool)
            and 0 <= raw_revision <= 0xFFFFFFFF
        ):
            control_revision = raw_revision
        raw_scene = control.get("scene")
        if raw_scene in {"normal", "quiet", "night", "eco", "sleep", "study", "story"}:
            control_scene = raw_scene
    return HelloInfo(
        encoding=str(to_server.get("format", "pcm")).lower(),
        decoding=str(from_server.get("format", "pcm")).lower(),
        sample_rate=int(to_server.get("sample_rate", SAMPLE_RATE)),
        channels=int(to_server.get("channels", 1)),
        frame_duration=int(to_server.get("frame_duration", FRAME_MS)),
        capabilities=tuple(capabilities),
        firmware_version=firmware_version,
        control_features=tuple(control_features),
        control_muted=control_muted,
        control_revision=control_revision,
        control_scene=control_scene,
    )


# Capabilities this server can provide.  A device only gets the intersection
# with the list it advertises in hello.config.capabilities.
# 中文补充：设备未声明同名能力时对应功能保持关闭，用于兼容旧固件。
SERVER_CAPABILITIES: tuple[str, ...] = (
    "turn_v1",
    "text_delta_v1",
    "cancel_v1",
    "playback_report_v1",
    "control_v1",
)

# control_v1 的功能集合；双方取交集后，只有设备声明且服务端支持的能力可用。
SERVER_CONTROL_FEATURES: tuple[str, ...] = (
    "audio",
    "display",
    "status",
    "scene_basic",
    "led",
    "weather_page",
    "calendar_page",
    "battery",
)


def hello_response(
    msg: str = "ok",
    *,
    capabilities: Iterable[str] = (),
    send_greeting: bool | None = None,
    idle_timeout_s: float | None = None,
) -> str:
    """构造 hello_response；可选字段仅在调用方显式传入时才下发。"""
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


def control_complete(
    turn_id: int,
    *,
    request_id: str | None = None,
    notice: str = "",
    next_state: str = "listen",
) -> str:
    """Terminate a control turn that has no spoken reply.

    中文说明：静音或切页回合不能下发 response.audio.done（固件只会在播放/缓冲
    阶段接受），改用 control.complete 作为该回合唯一的结束事件。
    """
    payload: dict = {
        "type": "control.complete",
        "turn_id": int(turn_id),
        "notice": str(notice or "")[:60],
        "next": next_state if next_state in {"listen", "home"} else "listen",
    }
    if request_id:
        payload["request_id"] = str(request_id)
    return json.dumps(payload, ensure_ascii=False)


def turn_state(turn_id: int, state: str) -> str:
    """下发回合状态变更（如 listening/thinking/speaking）。"""
    return json.dumps(
        {"type": "turn.state", "turn_id": int(turn_id), "state": state},
        ensure_ascii=False,
    )


def response_text_delta(turn_id: int, seq: int, text: str) -> str:
    """下发增量文本片段；``seq`` 从 0 递增，供设备拼接与去重。"""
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
    """下发文本结束标记，``seq`` 与最后一个 delta 对应。"""
    return json.dumps(
        {"type": "response.text.done", "turn_id": int(turn_id), "seq": int(seq)},
        ensure_ascii=False,
    )


def turn_cancelled(turn_id: int) -> str:
    """通知设备该回合已被取消（用户打断或服务端超时）。"""
    return json.dumps(
        {"type": "turn.cancelled", "turn_id": int(turn_id)},
        ensure_ascii=False,
    )


def turn_done(turn_id: int, reason: str = "ok") -> str:
    """回合正常结束；``reason`` 供设备日志区分正常完成与降级完成。"""
    return json.dumps(
        {"type": "turn.done", "turn_id": int(turn_id), "reason": reason},
        ensure_ascii=False,
    )


def turn_error(turn_id: int, message: str, retryable: bool = True) -> str:
    """下发回合级错误；``retryable`` 决定设备是否自动重试。"""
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
    """旧协议的单条完整回复文本（不支持流式时使用）。"""
    payload = {"type": "reply_text", "text": text}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


def request_text(text: str, turn_id: int | None = None) -> str:
    """把 ASR 结果作为 request_text 回显给设备，便于端侧显示。"""
    payload = {"type": "request_text", "text": text}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


# mode 默认值 "mutil-chat" 是设备端既有协议值（拼写保持原样），改动会破坏兼容。
def response_audio_done(mode: str = "mutil-chat", turn_id: int | None = None) -> str:
    """通知设备本回合音频已发完，可开始播放缓冲。"""
    payload = {"type": "response.audio.done", "mode": mode}
    if turn_id is not None:
        payload["turn_id"] = int(turn_id)
    return json.dumps(payload, ensure_ascii=False)


def agent_command(action: str, **fields) -> str:
    """Device control message (show weather, end the conversation, ...).

    ``fields`` 原样并入消息体；具体 action 的字段约定由固件侧解析。
    """
    payload = {"type": "agent.command", "action": action}
    payload.update(fields)
    return json.dumps(payload, ensure_ascii=False)


def agent_activity() -> str:
    """Tell the device that speech started, so its local idle timer resets.

    由服务端在检测到用户开口时下发，避免设备端空闲计时误触发。
    """
    return json.dumps({"type": "agent.activity"}, ensure_ascii=False)


def chunk_pcm(pcm: bytes, frame_bytes: int = FRAME_BYTES) -> Iterable[bytes]:
    """把连续 PCM 按固定帧长切片；末片补零，保证设备侧始终收到定长帧。"""
    for offset in range(0, len(pcm), frame_bytes):
        chunk = pcm[offset : offset + frame_bytes]
        if chunk:
            # Keep every frame at the negotiated duration; pad the last one.
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            yield chunk
