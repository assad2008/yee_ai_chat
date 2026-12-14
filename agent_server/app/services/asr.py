"""Alibaba Cloud one-sentence ASR (REST /stream/v1/asr).

中文职责：封装阿里云 NLS 的一句话识别（REST）与实时流式识别，向上提供
``transcribe`` / ``new_stream`` 两个入口；负责 Token 失效重试、超时控制
与失败回退所需的状态标记，不涉及音频采集与 VAD 判定。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

import httpx
import websockets
from websockets.exceptions import WebSocketException

from .nls_token import NLSTokenProvider
from ..core.privacy import redact_for_log
from ..core.settings import Settings

logger = logging.getLogger(__name__)


class ASRError(RuntimeError):
    """识别失败（网络、协议、鉴权或音频内容）的统一异常。

    上层捕获后通常回退到 REST 一次性识别，或直接放弃本次语音输入。
    """
    pass


class AlibabaASR:
    """一句话识别（REST）客户端：把整段 PCM 作为请求体 POST 给 NLS。

    复用传入的 ``NLSTokenProvider``，因此多次调用共享同一个有效 Token；
    内部持有 HTTP 连接池，退出前需调用 ``aclose``。
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        """保存配置与 Token 提供者，并建立复用的 HTTP 连接池。"""
        self._settings = settings
        self._tokens = token_provider
        self._client = httpx.AsyncClient(
            timeout=settings.nls_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def prepare(self) -> None:
        """Overlap a cold token refresh with speech, using the shared token lock.

        中文：会话开始前预热 Token，避免首句识别时才同步等待鉴权。
        """
        await self._tokens.get_token()

    async def transcribe(self, pcm: bytes, *, settings: Settings | None = None) -> str:
        """把一段 16 kHz / 16 bit 单声道 PCM 识别为文本。

        ``settings`` 为空时使用实例配置；音频短于 100 ms 直接返回空串。
        Token 失效（status=40000001）时刷新并重试一次，其余失败抛
        ``ASRError``；成功时返回去掉首尾空白的识别文本。
        """
        current = settings or self._settings
        if len(pcm) < current.sample_rate // 10:  # < 100 ms
            return ""

        # NLS 要求 PCM 裸流；打开标点预测与 ITN（数字/日期等转成阿拉伯形式）。
        params = {
            "appkey": current.nls_app_key,
            "format": "pcm",
            "sample_rate": str(current.sample_rate),
            "enable_punctuation_prediction": "true",
            "enable_inverse_text_normalization": "true",
        }
        # X-NLS-Token 占位，每轮请求前才填入有效 Token；正文必须是二进制流。
        headers = {
            "X-NLS-Token": "",
            "Content-Type": "application/octet-stream",
        }

        # 最多两轮：第二轮只用于 Token 过期后的重试。
        for attempt in range(2):
            headers["X-NLS-Token"] = await self._tokens.get_token()
            try:
                response = await self._client.post(
                    current.nls_asr_url,
                    params=params,
                    headers=headers,
                    content=pcm,
                )
            except httpx.HTTPError as exc:
                raise ASRError(f"ASR network error: {exc}") from exc

            try:
                data = response.json()
            except ValueError:
                raise ASRError(
                    f"ASR returned non-JSON (HTTP {response.status_code}): "
                    f"{response.text[:200]}"
                )

            status_raw = data.get("status")
            try:
                status = int(status_raw)
            except (TypeError, ValueError):
                status = status_raw

            if status == 20000000:
                # 20000000 是 NLS 的成功状态码，识别文本放在 result 字段。
                text = str(data.get("result") or "").strip()
                logger.info("ASR ok: %r", redact_for_log(text, 80))
                return text

            message = str(data.get("message") or "")
            # 40000001 表示 Token 过期或无效：作废缓存后仅重试一次。
            if status == 40000001 and attempt == 0:
                # Token expired/invalid: refresh once.
                logger.warning("ASR token invalid, refreshing: %s", message)
                self._tokens.invalidate()
                continue
            raise ASRError(f"ASR failed: status={status} message={message}")

        return ""

    def new_stream(self, settings: Settings | None = None) -> "AlibabaStreamingASR | None":
        """流式开关打开时创建实时识别会话，否则返回 ``None``。

        本方法不建立连接，会话的 ``start`` 与 ``close`` 由调用方负责。
        """
        current = settings or self._settings
        if not current.nls_asr_streaming:
            return None
        return AlibabaStreamingASR(current, self._tokens)

    async def aclose(self) -> None:
        """关闭底层 HTTP 连接池。"""
        await self._client.aclose()


class AlibabaStreamingASR:
    """NLS real-time transcription fed while the user is speaking.

    The adaptive VAD decides when the utterance ends. By then the audio has
    already been recognized, so ``finish`` only waits for the final sentence.
    Every wait is bounded: a dead sender, a stalled receiver or a full backlog
    raises ``ASRError`` so the pipeline can fall back to one-shot recognition.

    中文：音频帧由 ``feed`` 写入有界队列，后台发送/接收任务与 NLS 交互；
    VAD 判定说话结束时音频已基本识别完，``finish`` 只等最后一句并发送
    StopTranscription。所有等待都有超时，发送端死亡、接收端停滞或队列
    积压都会抛 ``ASRError``，由上层回退到 REST 一次性识别。
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        """初始化发送队列、后台任务句柄与计时字段。

        队列容量按 ``asr_queue_ms`` 折算成帧数（默认 1 s 音频），队列满时
        只标记溢出，不阻塞音频回调。
        """
        self._settings = settings
        self._tokens = token_provider
        self._task_id = uuid.uuid4().hex
        queue_frames = max(1, settings.asr_queue_ms // max(1, settings.frame_ms))
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=queue_frames)
        self._parts: list[str] = []
        self._ws = None
        self._sender: asyncio.Task | None = None
        self._receiver: asyncio.Task | None = None
        self._done = asyncio.Event()
        self._error: Exception | None = None
        self._closed = False
        self._started = False
        self._failed = False
        self._started_at = time.monotonic()
        self._first_feed = None
        self._bytes = 0
        self._overflow = False
        self._dropped_bytes = 0
        self._overflow_logged = False
        self.queue_peak = 0
        # Optional callback(text, sentence_end) used by the endpoint detector.
        self.on_partial = None
        # Monotonic marks for VOICE_TRACE.
        self.drain_at = 0.0
        self.final_at = 0.0
        self.send_stop_at = 0.0

    def _request(self, name: str) -> str:
        """构造 NLS 协议报文头：SpeechTranscriber 命名空间加本次任务 task_id。

        返回 JSON 字符串，payload 由调用方按具体指令补充。
        """
        return json.dumps(
            {
                "header": {
                    "message_id": uuid.uuid4().hex,
                    "task_id": self._task_id,
                    "namespace": "SpeechTranscriber",
                    "name": name,
                    "appkey": self._settings.nls_app_key,
                }
            },
            ensure_ascii=False,
        )

    async def start(self) -> None:
        """建立 WebSocket 并完成 StartTranscription 握手，随后启动收发任务。

        Token 通过查询参数下发；握手阶段只接受文本事件。超时、TaskFailed
        或连接期间被关闭都会抛 ``ASRError``，实例同时被标记为不可用。
        """
        current = self._settings
        token = await self._tokens.get_token()
        # 地域决定默认网关域名；配置项可直接覆盖完整 WS 地址。
        base = current.nls_asr_ws_url or (
            f"wss://nls-gateway-{current.nls_region}.aliyuncs.com/ws/v1"
        )
        # 自定义地址可能已带 query，需要按“&”或“?”拼接 token。
        separator = "&" if "?" in base else "?"
        ws = await websockets.connect(
            f"{base}{separator}token={token}",
            open_timeout=current.asr_start_timeout_s,
            close_timeout=0.5,  # 关闭握手最多等 0.5 s，避免退出被网络拖住。
        )
        self._ws = ws
        if self._closed:
            self._ws = None
            await ws.close()
            raise ASRError("streaming ASR closed during connect")
        try:
            start = json.loads(self._request("StartTranscription"))
            # payload 描述音频格式、是否返回中间结果与句间静音阈值。
            start["payload"] = {
                "format": "pcm",
                "sample_rate": current.sample_rate,
                "enable_intermediate_result": bool(current.nls_asr_intermediate),
                "enable_punctuation_prediction": True,
                "enable_inverse_text_normalization": True,
                "max_sentence_silence": max(200, min(2000, current.nls_asr_silence_ms)),
            }
            await ws.send(json.dumps(start, ensure_ascii=False))
            while True:
                message = await asyncio.wait_for(
                    ws.recv(), timeout=current.asr_start_timeout_s
                )
                if isinstance(message, (bytes, bytearray)):
                    # 握手阶段可能混入二进制帧，忽略即可。
                    continue
                event = json.loads(message)
                name = (event.get("header") or {}).get("name")
                if name == "TranscriptionStarted":
                    break
                if name == "TaskFailed":
                    raise ASRError(self._detail(event))
        except BaseException:
            # 任何失败都标记实例不可用并关闭连接，便于上层回退到 REST。
            self._failed = True
            self._ws = None
            try:
                await ws.close()
            except Exception:
                pass
            raise
        if self._closed:
            self._ws = None
            await ws.close()
            raise ASRError("streaming ASR closed during handshake")
        # 握手完成后拆成收发两个后台任务，音频上行与事件下行互不阻塞。
        self._sender = asyncio.create_task(self._send_loop())
        self._receiver = asyncio.create_task(self._receive_loop())
        self._started = True
        logger.info(
            "streaming ASR started after %d ms",
            round((time.monotonic() - self._started_at) * 1000),
        )

    def feed(self, pcm: bytes) -> None:
        """非阻塞地把一帧 PCM 放入发送队列，供后台任务上行给 NLS。

        队列满时不阻塞音频回调，只置位溢出标记并累计丢弃字节数，以便
        ``finish`` 回退到一次性识别。
        """
        if self._closed or self._error is not None or not pcm:
            return
        if self._first_feed is None:
            self._first_feed = time.monotonic()
        self._bytes += len(pcm)
        self.queue_peak = max(self.queue_peak, self._queue.qsize())
        try:
            self._queue.put_nowait(pcm)
            self.queue_peak = max(self.queue_peak, self._queue.qsize())
        except asyncio.QueueFull:
            # Never block the audio loop.  Mark the stream as incomplete so
            # finish() fails over to one-shot recognition with the full PCM.
            self._overflow = True
            self._dropped_bytes += len(pcm)
            if not self._overflow_logged:
                self._overflow_logged = True
                logger.warning(
                    "streaming ASR backlog full (%d bytes dropped); "
                    "will fall back to one-shot recognition",
                    self._dropped_bytes,
                )

    def reset(self) -> None:
        """Drop results produced by noise before the local VAD start.

        中文：本地 VAD 判定开始说话时调用，丢弃此前因噪声产生的识别结果。
        """
        self._parts.clear()

    @property
    def healthy(self) -> bool:
        """False once the stream failed, closed or produced a terminal event.

        中文：任一失败、关闭或终止事件发生后返回 False，供上层决定是否回退。
        """
        return (
            not self._closed
            and not self._failed
            and self._error is None
            and not self._done.is_set()
        )

    @property
    def dropped_bytes(self) -> int:
        """返回因队列溢出被丢弃的音频字节数，用于判断是否需要回退。"""
        return self._dropped_bytes

    async def _wait_drain(self, timeout: float) -> None:
        """Wait for queued audio, but wake on sender death/close too.

        中文：等待队列排空，同时监听发送端死亡与关闭；超时抛 ``ASRError``。
        """
        join = asyncio.create_task(self._queue.join())
        done = asyncio.create_task(self._done.wait())
        try:
            finished, _ = await asyncio.wait(
                {join, done},
                timeout=max(0.01, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._error is not None:
                raise self._error
            if self._closed:
                raise ASRError("streaming ASR closed")
            if join in finished:
                return
            if done in finished:
                raise ASRError("streaming ASR ended before the queue drained")
            raise ASRError("streaming ASR queue did not drain")
        finally:
            for task in (join, done):
                if not task.done():
                    task.cancel()
            await asyncio.gather(join, done, return_exceptions=True)

    async def finish(self) -> str:
        """结束本次流式识别并返回拼接后的完整文本。

        先等发送队列排空，再发送 StopTranscription 并等待
        TranscriptionCompleted（默认 800 ms）。队列溢出、网络或 Token 错误、
        等待超时与空文本都会抛 ``ASRError``，由上层回退到 REST 识别。
        """
        if self._ws is None or not self._started:
            raise ASRError("streaming ASR did not start")
        if self._error is not None:
            raise self._error
        if self._closed:
            raise ASRError("streaming ASR closed")

        current = self._settings
        # 先让已采集的音频全部上行，默认最多等 300 ms。
        await self._wait_drain(current.asr_drain_timeout_ms / 1000.0)
        self.drain_at = time.monotonic()
        if self._overflow:
            raise ASRError("streaming ASR backlog overflow")
        if self._error is not None:
            raise self._error
        if self._done.is_set() and not self._closed:
            # NLS may have completed the task on its own (long internal
            # silence).  Use the collected sentences without sending Stop to
            # a receiver that is already gone.
            text = "".join(self._parts).strip()
            if text:
                self.final_at = time.monotonic()
                logger.info(
                    "streaming ASR final (auto-completed) after %d ms: %r",
                    round((time.monotonic() - self._started_at) * 1000),
                    redact_for_log(text, 60),
                )
                return text

        ws = self._ws
        if ws is None:
            raise ASRError("streaming ASR connection closed")
        self.send_stop_at = time.monotonic()
        try:
            # 发送 StopTranscription 至少给 0.2 s，避免连接卡死时久等。
            await asyncio.wait_for(
                ws.send(self._request("StopTranscription")),
                timeout=max(0.2, current.asr_start_timeout_s),
            )
        except (asyncio.TimeoutError, WebSocketException, OSError) as exc:
            raise ASRError(f"streaming ASR stop failed: {exc}") from exc

        try:
            # 等 NLS 补齐最后一句并回传 TranscriptionCompleted。
            await asyncio.wait_for(
                self._done.wait(),
                timeout=max(0.05, current.asr_final_timeout_ms / 1000.0),
            )
        except asyncio.TimeoutError:
            raise ASRError("streaming ASR did not finish") from None
        self.final_at = time.monotonic()
        if self._error is not None:
            raise self._error
        if self._closed:
            raise ASRError("streaming ASR closed")

        text = "".join(self._parts).strip()
        logger.info(
            "streaming ASR final after %d ms: %r",
            round((time.monotonic() - self._started_at) * 1000),
            redact_for_log(text, 60),
        )
        if not text:
            raise ASRError("streaming ASR returned empty text")
        return text

    async def close(self) -> None:
        """幂等关闭：置位完成事件、取消收发任务并关闭 WebSocket。

        关闭过程中的异常全部忽略，可重复调用。
        """
        self._closed = True
        self._done.set()
        for task in (self._sender, self._receiver):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._sender, self._receiver):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _send_loop(self) -> None:
        """串行取出队列中的音频帧写入 WebSocket。

        出错时记录 ``_error`` 并置位 ``_done``；取消时原样抛出。
        """
        try:
            while True:
                pcm = await self._queue.get()
                try:
                    ws = self._ws
                    if ws is None:
                        raise ASRError("streaming ASR connection closed")
                    await ws.send(pcm)
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("streaming ASR sender failed: %s", exc)
            self._error = exc
            self._done.set()

    async def _receive_loop(self) -> None:
        """持续读取 NLS 文本事件：中间结果、句子结束、任务失败与合成完成。

        二进制帧不是本接口的输出，直接跳过；异常统一记录到 ``_error``。
        """
        try:
            while True:
                ws = self._ws
                if ws is None:
                    break
                message = await ws.recv()
                if isinstance(message, (bytes, bytearray)):
                    continue
                event = json.loads(message)
                name = (event.get("header") or {}).get("name")
                if name == "TranscriptionResultChanged":
                    result = str((event.get("payload") or {}).get("result") or "").strip()
                    if result:
                        self._notify_partial(result, False)
                elif name == "SentenceEnd":
                    # 只有 SentenceEnd 的文本才进入最终结果，中间结果仅用于提示。
                    result = str((event.get("payload") or {}).get("result") or "").strip()
                    if result:
                        self._parts.append(result)
                        self._notify_partial(result, True)
                elif name == "TaskFailed":
                    raise ASRError(self._detail(event))
                elif name == "TranscriptionCompleted":
                    break
        except asyncio.CancelledError:
            raise
        except (WebSocketException, OSError) as exc:
            self._error = ASRError(f"streaming ASR network error: {exc}")
        except Exception as exc:
            self._error = exc
        finally:
            self._done.set()

    def _notify_partial(self, text: str, sentence_end: bool) -> None:
        """把中间结果转发给端点检测回调；回调异常只记录，不影响识别主流程。"""
        callback = self.on_partial
        if callback is None:
            return
        try:
            callback(text, sentence_end)
        except Exception:  # pragma: no cover - endpoint callbacks are defensive
            logger.exception("streaming ASR partial callback failed")

    @staticmethod
    def _detail(event: dict) -> str:
        """从 TaskFailed 事件头提取状态码与描述，拼成异常消息。"""
        header = event.get("header") or {}
        return f"ASR failed: status={header.get('status')} {header.get('status_text') or ''}"


class MockASR:
    """本地 Mock：不访问网络，用于无云凭证时的链路联调与测试。"""

    async def transcribe(self, pcm: bytes, **_kwargs) -> str:
        """输入短于 0.2 s 视为没有语音，否则返回固定文本。"""
        if len(pcm) < 16000 // 5:  # 0.2 s @16 kHz = 3200 个采样点
            return ""
        return "你好小艾"

    async def aclose(self) -> None:
        """Mock 不持有连接，无需释放。"""
        return None
