"""Simulate the BK7258 `bk_wss` client against the Python agent server.

Usage (server running with MOCK_PIPELINE=1):
    python scripts/fake_device.py --host 127.0.0.1 --port 8000 --token test-token
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import struct
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import websockets

from app.core import protocol

FRAME_SAMPLES = 320


def make_test_pcm(seconds: float = 1.0, frequency: float = 440.0) -> bytes:
    total = int(16000 * seconds)
    samples = [
        int(8000 * math.sin(2 * math.pi * frequency * i / 16000))
        for i in range(total)
    ]
    return struct.pack(f"<{total}h", *samples)


def load_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != 16000:
            raise SystemExit("WAV must be mono 16-bit 16 kHz")
        return wav.readframes(wav.getnframes())


def save_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm)


async def run(args) -> None:
    uri = f"ws://{args.host}:{args.port}/ws"
    if args.token:
        uri += f"?token={args.token}"

    hello = {
        "type": "hello",
        "config": {
            "version": 2,
            "audio": {
                "to_server": {
                    "format": "pcm",
                    "sample_rate": 16000,
                    "channels": 1,
                    "frame_duration": 20,
                },
                "from_server": {
                    "format": "pcm",
                    "sample_rate": 16000,
                    "channels": 1,
                    "frame_duration": 20,
                },
            },
        },
    }

    pcm_out = load_wav(Path(args.wav)) if args.wav else make_test_pcm(args.seconds)
    pcm_out += b"\x00\x00" * (16000 * 2 * 1)  # 1 s silence to trigger VAD end

    received = bytearray()
    done = asyncio.Event()

    async with websockets.connect(uri, max_size=4 * 1024 * 1024) as websocket:
        await websocket.send(json.dumps(hello))
        first = await websocket.recv()
        print("server:", first)
        if json.loads(first).get("type") != "hello_response":
            raise SystemExit("did not receive hello_response")

        async def sender() -> None:
            seq = 0
            for offset in range(0, len(pcm_out), protocol.FRAME_BYTES):
                chunk = pcm_out[offset : offset + protocol.FRAME_BYTES]
                if len(chunk) < protocol.FRAME_BYTES:
                    chunk += b"\x00" * (protocol.FRAME_BYTES - len(chunk))
                seq = (seq + 1) & 0xFFFF
                await websocket.send(protocol.pack_frame(chunk, seq))
                await asyncio.sleep(0.02)
            print("sent %.2f s PCM" % (len(pcm_out) / 32000))

        async def receiver() -> None:
            while True:
                message = await websocket.recv()
                if isinstance(message, bytes):
                    for frame in protocol.unpack_frames(message):
                        received.extend(frame.payload)
                else:
                    print("server text:", message)
                    if json.loads(message).get("type") == "response.audio.done":
                        done.set()
                        return

        sender_task = asyncio.create_task(sender())
        receiver_task = asyncio.create_task(receiver())
        try:
            await asyncio.wait_for(done.wait(), timeout=args.timeout)
        finally:
            sender_task.cancel()
            receiver_task.cancel()

    if received:
        save_wav(Path(args.output), bytes(received))
        print(f"received {len(received)} bytes, saved {args.output}")
    else:
        print("WARNING: no TTS audio received")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--token", default="test-token")
    parser.add_argument("--wav", help="optional 16k mono 16-bit WAV to send")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--output", default="received.wav")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
