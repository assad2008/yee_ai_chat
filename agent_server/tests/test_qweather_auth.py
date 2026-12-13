"""Tests for QWeather (和风天气) Ed25519 JWT authentication."""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.integrations.qweather_auth import QWeatherJwtAuth
from app.core.settings import Settings
from app.integrations.weather import WeatherService


def _private_key_b64() -> tuple[str, Ed25519PrivateKey]:
    key = Ed25519PrivateKey.from_private_bytes(b"\x07" * 32)
    der = key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(der).decode(), key


def _decode_segment(segment: str) -> dict:
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def test_jwt_uses_kid_and_project_id_and_is_cached() -> None:
    key_b64, key = _private_key_b64()
    auth = QWeatherJwtAuth(key_b64, "KID123", "PROJ456", token_ttl=900)

    headers = auth.headers()
    token = headers["Authorization"].removeprefix("Bearer ")
    header_seg, payload_seg, signature_seg = token.split(".")

    assert _decode_segment(header_seg) == {"alg": "EdDSA", "kid": "KID123"}
    payload = _decode_segment(payload_seg)
    assert payload["sub"] == "PROJ456"
    assert payload["exp"] - payload["iat"] >= 900
    key.public_key().verify(
        base64.urlsafe_b64decode(signature_seg + "=" * (-len(signature_seg) % 4)),
        f"{header_seg}.{payload_seg}".encode("ascii"),
    )
    assert auth.headers() == headers


def test_qweather_jwt_is_preferred_and_sent_as_bearer() -> None:
    key_b64, _ = _private_key_b64()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host}{request.url.path}")
        assert request.url.host == "qweather.test"
        assert request.headers["Authorization"].startswith("Bearer ")
        if request.url.path == "/geo/v2/city/lookup":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "location": [
                        {
                            "id": "101110101",
                            "name": "西安",
                            "adm1": "陕西省",
                            "adm2": "西安市",
                            "country": "中国",
                            "tz": "Asia/Shanghai",
                        }
                    ],
                },
            )
        if request.url.path == "/v7/weather/now":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "now": {
                        "text": "晴",
                        "temp": "3",
                        "feelsLike": "-1",
                        "humidity": "82",
                        "windDir": "东南风",
                        "windScale": "3",
                        "windSpeed": "16",
                        "precip": "0.0",
                        "obsTime": "2026-12-12T14:05+08:00",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "code": "200",
                "daily": [
                    {
                        "fxDate": "2026-12-12",
                        "textDay": "晴",
                        "tempMin": "-2",
                        "tempMax": "8",
                        "precip": "0.0",
                        "uvIndex": "2",
                    }
                ],
            },
        )

    settings = Settings(
        default_city="西安",
        # An API key is also present to prove JWT wins.
        qweather_api_key="should-not-be-used",
        qweather_api_host="qweather.test",
        qweather_kid="KID123",
        qweather_project_id="PROJ456",
        qweather_private_key=key_b64,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = WeatherService(settings, client=client)

    async def run() -> dict:
        try:
            return await service.get_weather("西安", 1)
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["source"] == "qweather"
    assert result["current"]["temperature_c"] == 3
    assert "qweather.test/geo/v2/city/lookup" in seen
