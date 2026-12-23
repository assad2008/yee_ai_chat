"""Isolated integration test: compiled firmware code on both sides of the local ASGI app."""
import argparse
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

def run(greeting, v2=False):
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--bridge", required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.server.resolve()))
    from fastapi.testclient import TestClient
    from app.core import protocol
    from app.core.settings import Settings
    from app.main import create_app
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        uplink = base / "up"
        downlink = base / "down"
        subprocess.run([args.bridge.resolve(), "make-v2" if v2 else "make", uplink], check=True)
        hello, packets = uplink.read_bytes().split(b"\n", 1)
        parsed = protocol.parse_hello(hello.decode())
        assert parsed.sample_rate == 16000 and parsed.frame_duration == 20
        if v2:
            assert "turn_v1" in parsed.capabilities and "text_delta_v1" in parsed.capabilities
        frames = protocol.unpack_frames(packets)
        assert len(frames) == 850
        for i, frame in enumerate(frames):
            assert frame.crc == protocol.crc8(frame.payload)
            assert (frame.length, frame.sequence, frame.timestamp) == (640, i+1, 20*i)
        settings = Settings(data_dir=base, db_path=base/"test.db", mock_pipeline=True,
                            send_greeting=greeting, greeting_text="你好", device_tokens=("local-test",),
                            require_device_token=True, admin_username="", admin_password="",
                            admin_token="", idle_timeout_s=5)
        expected = bytearray()
        with TestClient(create_app(settings)) as client, downlink.open("wb") as output:
            auth = {"Authorization": "Bearer local-test"}
            assert client.post("/device", headers={"Authorization": "Bearer invalid-local"}).status_code == 401
            for path, response in [("health", client.get("/healthz", headers=auth)),
                                   ("device", client.post("/device", headers=auth))]:
                assert response.status_code == 200
                (base / ("check." + path)).write_bytes(response.content)
            subprocess.run([args.bridge.resolve(), "probe", base / "check"], check=True)
            with client.websocket_connect("/ws", headers={"Authorization":"Bearer local-test"}) as ws:
                states = []
                def record():
                    message = ws.receive()
                    if "bytes" in message:
                        opcode, body = 2, message["bytes"]
                        for f in protocol.unpack_frames(body):
                            expected.extend(f.payload)
                    else:
                        opcode, body = 1, message["text"].encode()
                    output.write(struct.pack("<BH", opcode, len(body)) + body)
                    if opcode == 2:
                        return "audio"
                    event = json.loads(body)
                    if event["type"] == "turn.state":
                        states.append(event["state"])
                    return event["type"]
                ws.send_text(hello.decode())
                first = record()
                assert first == "hello_response"
                if v2:
                    # Greeting still uses the full-text path with MockLLM.
                    if greeting:
                        events = []
                        while True:
                            events.append(record())
                            if events[-1] == "turn.done":
                                break
                        assert "reply_text" in events and events.count("audio") == 35
                        assert record() == "turn.state"
                elif greeting:
                    assert record() == "reply_text"
                    for _ in range(35):
                        assert record() == "audio"
                    assert record() == "response.audio.done"
                for turn in range(10):
                    states.clear()
                    for i in range(turn*85, (turn+1)*85):
                        ws.send_bytes(packets[i*656:(i+1)*656])
                    if v2:
                        events = []
                        for _ in range(96):
                            events.append(record())
                            if events[-1] == "turn.done":
                                break
                        assert events[-1] == "turn.done", events
                        # v2 signals the end of capture via finalizing.
                        # agent.activity is a tool keepalive, absent in mock chat.
                        assert states.count("finalizing") == 1, states
                        assert "agent.activity" not in events
                        assert "request_text" in events
                        assert "reply_text" in events
                        assert "response.audio.done" in events
                        assert events.count("audio") == 35
                        assert record() == "turn.state" and states[-1] == "listening"
                    else:
                        events = []
                        for _ in range(64):
                            events.append(record())
                            if events[-1] == "response.audio.done":
                                break
                        assert events == ["request_text","reply_text"] + ["audio"]*35 + ["response.audio.done"], events
        subprocess.run([args.bridge.resolve(), "greeting" if greeting else "read", downlink], check=True)
        assert (base/"down.pcm").read_bytes() == expected
        print(f"PASS v2={v2} greeting={greeting}, 10 turns, {len(frames)} input frames, {len(expected)} decoded bytes match PCM exactly")

if __name__ == "__main__":
    run(False)
    run(True)
    run(False, True)
    run(True, True)
