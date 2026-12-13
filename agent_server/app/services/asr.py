"""Alibaba Cloud one-sentence ASR (REST /stream/v1/asr)."""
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
    pass


class AlibabaASR:
    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        self._settings = settings
        self._tokens = token_provider
        self._client = httpx.AsyncClient(
            timeout=settings.nls_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def prepare(self) -> None:
        """Overlap a cold token refresh with speech, using the shared token lock."""
        await self._tokens.get_token()

    async def transcribe(self, pcm: bytes, *, settings: Settings | None = None) -> str:
        current = settings or self._settings
        if len(pcm) < current.sample_rate // 10:  # < 100 ms
            return ""

        params = {
            "appkey": current.nls_app_key,
            "format": "pcm",
            "sample_rate": str(current.sample_rate),
            "enable_punctuation_prediction": "true",
            "enable_inverse_text_normalization": "true",
        }
        headers = {
            "X-NLS-Token": "",
            "Content-Type": "application/octet-stream",
        }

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
                text = str(data.get("result") or "").strip()
                logger.info("ASR ok: %r", redact_for_log(text, 80))
                return text

            message = str(data.get("message") or "")
            if status == 40000001 and attempt == 0:
                # Token expired/invalid: refresh once.
                logger.warning("ASR token invalid, refreshing: %s", message)
                self._tokens.invalidate()
                continue
            raise ASRError(f"ASR failed: status={status} message={message}")

        return ""

    def new_stream(self, settings: Settings | None = None) -> "AlibabaStreamingASR | None":
        current = settings or self._settings
        if not current.nls_asr_streaming:
            return None
        return AlibabaStreamingASR(current, self._tokens)

    async def aclose(self) -> None:
        await self._client.aclose()


class AlibabaStreamingASR:
    """NLS real-time transcription fed while the user is speaking.

    The adaptive VAD decides when the utterance ends. By then the audio has
    already been recognized, so ``finish`` only waits for the final sentence.
    Every wait is bounded: a dead sender, a stalled receiver or a full backlog
    raises ``ASRError`` so the pipeline can fall back to one-shot recognition.
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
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
        current = self._settings
        token = await self._tokens.get_token()
        base = current.nls_asr_ws_url or (
            f"wss://nls-gateway-{current.nls_region}.aliyuncs.com/ws/v1"
        )
        separator = "&" if "?" in base else "?"
        ws = await websockets.connect(
            f"{base}{separator}token={token}",
            open_timeout=current.asr_start_timeout_s,
            close_timeout=0.5,
        )
        self._ws = ws
        if self._closed:
            self._ws = None
            await ws.close()
            raise ASRError("streaming ASR closed during connect")
        try:
            start = json.loads(self._request("StartTranscription"))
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
                    continue
                event = json.loads(message)
                name = (event.get("header") or {}).get("name")
                if name == "TranscriptionStarted":
                    break
                if name == "TaskFailed":
                    raise ASRError(self._detail(event))
        except BaseException:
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
        self._sender = asyncio.create_task(self._send_loop())
        self._receiver = asyncio.create_task(self._receive_loop())
        self._started = True
        logger.info(
            "streaming ASR started after %d ms",
            round((time.monotonic() - self._started_at) * 1000),
        )

    def feed(self, pcm: bytes) -> None:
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
        """Drop results produced by noise before the local VAD start."""
        self._parts.clear()

    @property
    def healthy(self) -> bool:
        """False once the stream failed, closed or produced a terminal event."""
        return (
            not self._closed
            and not self._failed
            and self._error is None
            and not self._done.is_set()
        )

    @property
    def dropped_bytes(self) -> int:
        return self._dropped_bytes

    async def _wait_drain(self, timeout: float) -> None:
        """Wait for queued audio, but wake on sender death/close too."""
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
        if self._ws is None or not self._started:
            raise ASRError("streaming ASR did not start")
        if self._error is not None:
            raise self._error
        if self._closed:
            raise ASRError("streaming ASR closed")

        current = self._settings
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
            await asyncio.wait_for(
                ws.send(self._request("StopTranscription")),
                timeout=max(0.2, current.asr_start_timeout_s),
            )
        except (asyncio.TimeoutError, WebSocketException, OSError) as exc:
            raise ASRError(f"streaming ASR stop failed: {exc}") from exc

        try:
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
        callback = self.on_partial
        if callback is None:
            return
        try:
            callback(text, sentence_end)
        except Exception:  # pragma: no cover - endpoint callbacks are defensive
            logger.exception("streaming ASR partial callback failed")

    @staticmethod
    def _detail(event: dict) -> str:
        header = event.get("header") or {}
        return f"ASR failed: status={header.get('status')} {header.get('status_text') or ''}"


class MockASR:
    async def transcribe(self, pcm: bytes, **_kwargs) -> str:
        if len(pcm) < 16000 // 5:
            return ""
        return "你好小艾"

    async def aclose(self) -> None:
        return None
