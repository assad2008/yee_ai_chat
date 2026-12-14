"""Alibaba Cloud TTS (REST + streaming WebSocket, raw 16 kHz PCM).

中文职责：把回复文本切句后合成 16 kHz / 16 bit 单声道 PCM，提供 REST（整段
返回或按分句产出）与 WebSocket 流式两种通道；负责文本清洗、Token 失效重试与
音频格式校验，不做播放与重采样。
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import uuid
import wave
from collections.abc import AsyncIterator
import math
import struct

import httpx
import websockets
from websockets.exceptions import WebSocketException

from .nls_token import NLSTokenProvider
from ..core.settings import Settings

logger = logging.getLogger(__name__)

# NLS 单次合成文本上限；保守取 300 字，避免长句超时或切分不均。
MAX_TTS_CHARS = 300


class TTSError(RuntimeError):
    """语音合成失败（网络、协议、鉴权或音频格式异常）的统一异常。"""
    pass


# SSML/XML tags in model output make NLS answer 41020001 ("SSML text is not
# supported").  Only ASCII tag names are removed so maths such as "x<5" and
# ordinary angle brackets in Chinese text survive.
# 中文：只剔除 ASCII 标签名的标签，避免误删 "x<5" 这类正文。
_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*(?: [^<>]*)?/?>")
_SPACE_RUN_RE = re.compile(r"[ \t\u3000]+")

# 41020001 covers several client-side causes; only text-shaped ones may be
# skipped.  A bad voice name ("Engine return error code: 418") must still fail.
# 中文：仅当错误文本命中这些“文本本身”的标记时才允许跳过该片段。
_TEXT_ERROR_MARKERS = (
    "input text is valid",
    "illegal ssml",
    "ssml text",
    "no text specified",
    "text is empty",
)


def _text_failure(exc: TTSError) -> bool:
    """判断失败是否由“文本内容”引起，仅这类 41020001 可以跳过。"""
    message = str(exc).lower()
    return "41020001" in message and any(
        marker in message for marker in _TEXT_ERROR_MARKERS
    )


def _sanitize_text(text: str) -> str:
    """删除 SSML/XML 标签，并把连续空白（含全角空格）压成单个空格。"""
    value = _TAG_RE.sub("", text or "")
    return _SPACE_RUN_RE.sub(" ", value).strip()


def _speakable(text: str) -> bool:
    """Text with no letters/digits (only quotes, dots, emoji) is unspeakable.

    中文：只含引号、标点或表情的片段没有可读内容，NLS 也无法合成。
    """
    return any(char.isalnum() for char in text)


def _split_text(text: str, limit: int = MAX_TTS_CHARS) -> list[str]:
    """把回复文本切成可独立合成的片段，兼顾首包时延与 NLS 长度上限。

    首句在句末标点且已积累 40 字时即可切出，让语音尽早开始；异常长句按
    ``limit`` 强制切分。返回的片段已过滤掉不可朗读内容。
    """
    text = _sanitize_text(text)
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for char in text:
        current += char
        if len(current) >= limit:
            # 超过单次上限立即切分。
            chunks.append(current)
            current = ""
        elif char in "。！？；\n" and len(current) >= 40:
            # 句末标点且已积累 40 字以上时切分，保证首包尽快出声。
            chunks.append(current)
            current = ""
    if current:
        chunks.append(current)
    # 纯标点/表情的片段直接丢弃，避免无谓请求。
    return [chunk for chunk in chunks if _speakable(chunk)]


class AlibabaTTS:
    """REST 合成客户端：按句切分后逐段请求 NLS，以 PCM 块的形式产出。"""

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        """保存配置与 Token 提供者，并建立复用的 HTTP 连接池。"""
        self._settings = settings
        self._tokens = token_provider
        self._client = httpx.AsyncClient(
            timeout=settings.nls_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> bytes:
        """把整段文本合成为一整段 PCM。

        HTTP 试听接口需要完整波形，因此内部消费 ``stream`` 并把所有块拼接。
        """
        # The HTTP voice-preview endpoint still needs a complete waveform.
        return b"".join([part async for part in self.stream(
            text, voice=voice, speech_rate=speech_rate, volume=volume, settings=settings
        )])

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        """按分句逐段合成并产出 PCM；单个片段文本非法时跳过，不影响后续片段。"""
        for chunk in _split_text(text):
            try:
                async for block in self._stream_chunk(chunk, **kwargs):
                    yield block
            except TTSError as exc:
                if not _text_failure(exc):
                    raise
                # Drop only this unspeakable chunk; later chunks still play.
                logger.warning(
                    "TTS skipped an invalid chunk: %r (%s)", chunk[:40], exc
                )

    async def _stream_chunk(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> AsyncIterator[bytes]:
        """合成单个文本片段并逐块产出 PCM。

        ``voice`` / ``speech_rate`` / ``volume`` 为空时取配置默认值，数值越界
        会被夹到 NLS 允许范围。Token 失效（响应体含 token 字样）时作废并重试
        一次，其余失败抛 ``TTSError``。
        """
        current = settings or self._settings
        # format=pcm 输出裸流；volume 0~100、speech_rate -500~500 为允许范围。
        body = {
            "appkey": current.nls_app_key,
            "token": "",
            "text": text,
            "format": "pcm",
            "sample_rate": current.sample_rate,
            "voice": voice or current.nls_tts_voice,
            "volume": (
                current.nls_tts_volume
                if volume is None
                else max(0, min(100, int(volume)))
            ),
            "speech_rate": (
                current.nls_tts_speed
                if speech_rate is None
                else max(-500, min(500, int(speech_rate)))
            ),
            "pitch_rate": current.nls_tts_pitch,
        }

        # 最多两轮：第二轮只用于 Token 失效后的重试。
        for attempt in range(2):
            body["token"] = await self._tokens.get_token()
            try:
                async with self._client.stream(
                    "POST", current.nls_tts_url, json=body,
                    headers={"Content-Type": "application/json"},
                ) as response:
                    content_type = response.headers.get("content-type", "").lower()
                    if response.status_code != 200 or "json" in content_type:
                        # 只保留前 4 KB 错误体，足够判断是否 token 关键字。
                        error = (await response.aread())[:4096].lower()
                        # 响应体出现 token 说明鉴权失败，可刷新后重试一次。
                        if b"token" in error and attempt == 0:
                            self._tokens.invalidate()
                            continue
                        raise TTSError(f"TTS failed: HTTP {response.status_code}")

                    # Inspect once even if the signature spans network reads.
                    # 中文：容器签名可能跨多个网络分片，先攒够 12 字节再判断。
                    head = bytearray()
                    raw = False
                    total = 0
                    async for block in response.aiter_bytes():
                        if not raw:
                            head.extend(block)
                            if len(head) < 12:
                                continue
                            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                                # WAV 头为 RIFF....WAVE，先收完再按容器解析。
                                continue
                            if head[:3] == b"ID3" or head[:2] == b"\xff\xfb":
                                # ID3 头或 MPEG 帧同步字，说明网关忽略了 format=pcm。
                                raise TTSError("TTS returned MP3 despite format=pcm")
                            raw = True
                            block = bytes(head)
                            head.clear()
                        total += len(block)
                        yield block

                    if not raw and head:
                        # Rare WAV fallback. Parse fmt/data instead of assuming
                        # a 44-byte header in files with extra metadata chunks.
                        # 中文：用 wave 模块解析真实头，兼容带额外元数据块的 WAV。
                        try:
                            with wave.open(io.BytesIO(head), "rb") as wav:
                                # 只接受 16 kHz 单声道 16 bit，避免后续播放链路错位。
                                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
                                    1, 2, current.sample_rate
                                ):
                                    raise TTSError("Unexpected TTS WAV format")
                                audio = wav.readframes(wav.getnframes())
                        except (wave.Error, EOFError) as exc:
                            raise TTSError("Invalid TTS audio header") from exc
                        total = len(audio)
                        if audio:
                            yield audio
                    # 16 bit PCM 的字节数必须为偶数，否则尾部采样不完整。
                    if not total or total % 2:
                        raise TTSError("Empty or incomplete TTS audio")
                    return
            except httpx.HTTPError as exc:
                # Never replay a partially emitted phrase after a disconnect.
                # 中文：已产出的片段不能重放，否则用户会听到重复语音。
                raise TTSError(f"TTS network error: {exc}") from exc

    async def aclose(self) -> None:
        """关闭底层 HTTP 连接池。"""
        await self._client.aclose()


class _TTSRetry(Exception):
    """内部重试信号：Token 类失败用它区分，以便关闭连接后重建。"""
    pass


def _tts_request(task_id: str, appkey: str, name: str, payload: dict | None = None) -> str:
    """构造 FlowingSpeechSynthesizer 协议报文，``payload`` 按需附带。"""
    body = {
        "header": {
            "message_id": uuid.uuid4().hex,
            "task_id": task_id,
            "namespace": "FlowingSpeechSynthesizer",
            "name": name,
            "appkey": appkey,
        }
    }
    if payload is not None:
        body["payload"] = payload
    return json.dumps(body, ensure_ascii=False)


def _tts_failure(event: dict) -> Exception:
    """把 TaskFailed 事件映射成内部可重试异常或对外 ``TTSError``。"""
    header = event.get("header") or {}
    status = header.get("status")
    detail = str(header.get("status_text") or "")
    # 40000001/40000002 及含 token 字样的失败，都当作 Token 失效可重试。
    if status in {40000001, 40000002} or "token" in detail.lower():
        return _TTSRetry(detail)
    return TTSError(f"TTS failed: status={status} {detail}")


class StreamingTTSSession:
    """One reusable NLS WebSocket connection for a single voice reply.

    StartSynthesis is per clause, but the TCP/TLS/WebSocket handshake is paid
    once. Measured first PCM is ~250 ms after RunSynthesis; the REST endpoint
    waits for the whole clause (~600 ms). The connection is opened while ASR
    runs, so the first clause does not pay the handshake either.

    中文：同一回复的所有分句共用一个连接，StartSynthesis 按句下发，省去每次
    合成的握手开销；连接可在 ASR 阶段就打开，首句无需等待建连。实测首包约
    250 ms，明显快于 REST 整句合成。
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        """保存配置与 Token 提供者；连接在首次 ``open`` 时才建立。"""
        self._settings = settings
        self._tokens = token_provider
        self._ws = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        """建立 WebSocket 连接；已连接时直接复用，加锁避免并发建连。

        Token 通过查询参数下发，``open_timeout`` 防止网络问题卡住语音链路。
        """
        if self._ws is not None:
            return
        async with self._lock:
            if self._ws is not None:
                return
            current = self._settings
            token = await self._tokens.get_token()
            # 地域决定默认网关域名；配置项可直接覆盖完整 WS 地址。
            base = current.nls_tts_ws_url or (
                f"wss://nls-gateway-{current.nls_region}.aliyuncs.com/ws/v1"
            )
            # 自定义地址可能已带 query，需要按“&”或“?”拼接 token。
            separator = "&" if "?" in base else "?"
            self._ws = await websockets.connect(
                f"{base}{separator}token={token}",
                open_timeout=current.nls_timeout,
                close_timeout=2,  # 给关闭握手留 2 s，避免半开连接拖住退出。
            )

    async def close(self) -> None:
        """关闭连接（幂等）；先置空引用再关闭，避免其他协程继续使用。"""
        async with self._lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        """按分句逐段合成；片段文本非法时关闭并重建连接，保证后续片段仍能播报。"""
        for chunk in _split_text(text):
            try:
                async for block in self._stream_chunk(chunk, **kwargs):
                    yield block
            except TTSError as exc:
                if not _text_failure(exc):
                    raise
                # The failed task may leave the socket unusable; reconnect for
                # the next chunk instead of losing the rest of the reply.
                # 中文：失败任务可能让连接不可用，重建后再合成下一句。
                await self.close()
                logger.warning(
                    "TTS skipped an invalid chunk: %r (%s)", chunk[:40], exc
                )

    async def _stream_chunk(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> AsyncIterator[bytes]:
        """合成单个片段：最多两次尝试，Token 失效时刷新并重连。

        网络错误或 Token 错误时，只要已经产出过音频就不再重试，避免同一句
        被重复播报。
        """
        current = settings or self._settings
        emitted = False
        # 最多两次：一次常规失败重连，一次 Token 失效刷新。
        for attempt in range(2):
            try:
                await self.open()
                async for block in self._task(
                    current,
                    text,
                    voice=voice or current.nls_tts_voice,
                    speech_rate=(
                        current.nls_tts_speed
                        if speech_rate is None
                        else max(-500, min(500, int(speech_rate)))
                    ),
                    volume=(
                        current.nls_tts_volume
                        if volume is None
                        else max(0, min(100, int(volume)))
                    ),
                ):
                    emitted = True
                    yield block
                return
            except asyncio.CancelledError:
                # 取消时先关连接，避免遗留半开连接。
                await self.close()
                raise
            except _TTSRetry:
                # Never replay a partially emitted phrase after a token error.
                # 中文：已产出音频或已重试过就不再重放，避免重复播报。
                if emitted or attempt:
                    raise TTSError("TTS token rejected") from None
                self._tokens.invalidate()
                await self.close()
            except TTSError:
                raise
            except (OSError, asyncio.TimeoutError, WebSocketException) as exc:
                await self.close()
                # 首次尝试且未产出音频才重连重试，否则直接报错。
                if emitted or attempt:
                    raise TTSError(f"TTS network error: {exc}") from exc
        raise TTSError("TTS failed")

    async def _task(
        self,
        current: Settings,
        text: str,
        *,
        voice: str,
        speech_rate: int,
        volume: int,
    ) -> AsyncIterator[bytes]:
        """对单个片段执行 StartSynthesis -> RunSynthesis -> StopSynthesis 流程。

        返回 PCM 片段迭代器；``TaskFailed`` 抛出对应异常，整句没有音频时抛
        ``TTSError``。
        """
        ws = self._ws
        if ws is None:
            raise TTSError("TTS connection is not open")
        task_id = uuid.uuid4().hex
        # payload 指定音色、PCM 格式与采样率，以及音量、语速与音高。
        await ws.send(
            _tts_request(
                task_id,
                current.nls_app_key,
                "StartSynthesis",
                {
                    "voice": voice,
                    "format": "pcm",
                    "sample_rate": current.sample_rate,
                    "volume": volume,
                    "speech_rate": speech_rate,
                    "pitch_rate": current.nls_tts_pitch,
                },
            )
        )
        while True:
            message = await asyncio.wait_for(ws.recv(), timeout=current.nls_timeout)
            if isinstance(message, (bytes, bytearray)):
                continue
            event = json.loads(message)
            name = (event.get("header") or {}).get("name")
            if name == "SynthesisStarted":
                break
            if name == "TaskFailed":
                raise _tts_failure(event)
        # RunSynthesis 携带实际文本，紧接着 StopSynthesis 表示文本已全部下发。
        await ws.send(
            _tts_request(task_id, current.nls_app_key, "RunSynthesis", {"text": text})
        )
        await ws.send(_tts_request(task_id, current.nls_app_key, "StopSynthesis"))
        total = 0
        while True:
            message = await asyncio.wait_for(ws.recv(), timeout=current.nls_timeout)
            if isinstance(message, (bytes, bytearray)):
                # 二进制帧才是音频数据，文本帧属于控制事件。
                if message:
                    total += len(message)
                    yield bytes(message)
                continue
            event = json.loads(message)
            name = (event.get("header") or {}).get("name")
            if name == "SynthesisCompleted":
                break
            if name == "TaskFailed":
                raise _tts_failure(event)
        if not total:
            # 整句没有产出任何 PCM，按失败处理。
            raise TTSError("Empty TTS audio")


class AlibabaStreamingTTS:
    """NLS FlowingSpeechSynthesizer (WebSocket) factory.

    ``new_session`` gives the voice pipeline one connection per reply so the
    handshake overlaps ASR and every clause reuses the same socket.

    中文：``new_session`` 为每次语音回复创建独立会话，一次握手覆盖该回复的
    所有分句；连接可在 ASR 阶段调用 ``open`` 与识别并行准备。
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        """保存配置与 Token 提供者；工厂本身不持有连接。"""
        self._settings = settings
        self._tokens = token_provider

    def new_session(self, settings: Settings | None = None) -> StreamingTTSSession:
        """为一次语音回复创建独立会话（一次握手，多次分句合成）。"""
        return StreamingTTSSession(settings or self._settings, self._tokens)

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> bytes:
        """把整段文本合成为一整段 PCM，内部临时开会话并在结束时关闭。"""
        session = self.new_session(settings)
        try:
            return b"".join(
                [
                    part
                    async for part in session.stream(
                        text,
                        voice=voice,
                        speech_rate=speech_rate,
                        volume=volume,
                    )
                ]
            )
        finally:
            await session.close()

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        """按分句流式产出 PCM，结束时关闭本次会话。"""
        settings = kwargs.get("settings") or self._settings
        session = self.new_session(settings)
        try:
            async for block in session.stream(text, **kwargs):
                yield block
        finally:
            await session.close()

    async def aclose(self) -> None:
        """工厂不持有连接，无需释放。"""
        return None



class MockTTS:
    """Generate a short beep so the protocol/playback path can be tested.

    中文：生成固定提示音，用于验证协议、播放与打断链路。
    """

    def __init__(self, sample_rate: int = 16000):
        """记录采样率，用于生成对应长度的提示音。"""
        self._rate = sample_rate

    async def synthesize(self, text: str, **_kwargs) -> bytes:
        """生成 0.5 s 660 Hz 正弦提示音加 0.2 s 静音，共 0.7 s。"""
        # 0.5 s 660 Hz + 0.2 s silence; enough to verify speaker playback.
        # 中文：16 kHz 单声道 16 bit 小端；8000 为振幅，听感足够明显。
        duration = 0.5 + 0.2
        total = int(self._rate * duration)
        samples = bytearray()
        beep_samples = int(self._rate * 0.5)
        for index in range(total):
            if index < beep_samples:
                value = int(8000 * math.sin(2 * math.pi * 660 * index / self._rate))
            else:
                value = 0
            samples.extend(struct.pack("<h", value))
        return bytes(samples)

    async def aclose(self) -> None:
        """Mock 不持有连接，无需释放。"""
        return None
