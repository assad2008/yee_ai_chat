"""Audio helpers shared by the device and admin APIs.

设备侧只收发裸 PCM，后台的试听/下载接口需要标准的 WAV 容器（RIFF 头 + fmt/data
块），这里把二者做一次无重采样的封装。
"""
from __future__ import annotations

import io
import wave


def pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """把 s16le 单声道 PCM 包成可被浏览器/播放器直接识别的 WAV 字节流。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        # 与设备协议保持一致：单声道、16 bit 小端、采样率由调用方指定。
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()
