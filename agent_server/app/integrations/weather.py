"""Weather tool backend.

Two providers are supported:

* QWeather (和风天气) when credentials are configured.  Either an API key
  (``QWEATHER_API_KEY``, sent in the ``X-QW-Api-Key`` header) or an Ed25519 JWT
  (``QWEATHER_KID`` + ``QWEATHER_PROJECT_ID`` + ``QWEATHER_PRIVATE_KEY``, sent as
  ``Authorization: Bearer``) can be used; the host can be pointed at the
  project's dedicated QWeather API host.
* Open-Meteo by default.  It needs no key and is good enough for a toy; QWeather
  is preferred when configured because it is faster and more reliable from
  mainland China.

Both providers are normalised to the same compact JSON shape so the LLM does
not have to care where the data came from.

本模块是天气工具的后端：实况/预报在配置了凭证时优先走和风天气，请求失败或
未配置时降级到免密钥的 Open-Meteo；空气质量、生活指数与预警只有和风提供。
两家返回都会被整理成同一套精简结构供 LLM 使用。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from typing import Any

import httpx

from .qweather_auth import QWeatherJwtAuth
from ..core.settings import Settings
from ..core.version import SERVICE_VERSION

logger = logging.getLogger(__name__)

OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# 周一至周日对应的单字，用于把日期拼成“周X”。
_WEEKDAY_PREFIX = "一二三四五六日"
_FORECAST_LABELS = ("今天", "明天", "后天")

# WMO 天气代码到中文描述的映射，Open-Meteo 用它翻译 weather_code。
_WMO_TEXT: dict[int, str] = {
    0: "晴",
    1: "晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨伴冰雹",
}


class WeatherError(RuntimeError):
    """A user-safe weather lookup failure."""


def _round_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _round_float(value: Any, digits: int = 1, default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return default


def _wind_scale(kmh: Any) -> int | None:
    """把风速（km/h）换算成 0~12 的蒲福风级；无法解析时返回 None。"""
    try:
        speed = float(kmh)
    except (TypeError, ValueError):
        return None
    # 蒲福风级各档的上限风速，落在第 level 档之前即记为 level 级。
    thresholds = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118)
    for level, limit in enumerate(thresholds):
        if speed < limit:
            return level
    return 12


def _weekday(date_text: str) -> str:
    """把 ISO 日期转成“周X”；日期无效时返回空串。"""
    try:
        date = dt.date.fromisoformat(date_text[:10])
    except ValueError:
        return ""
    return "周" + _WEEKDAY_PREFIX[date.weekday()]


def _weather_text(code: Any) -> str:
    try:
        return _WMO_TEXT.get(int(code), "未知天气")
    except (TypeError, ValueError):
        return "未知天气"


def _format_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # "2026-12-09T23:15+08:00" -> "2026-12-09 23:15"
    if "T" in text:
        text = text.replace("T", " ")
    return text[:16]


def _candidate_names(city: str) -> list[str]:
    """生成城市名的候选写法，兼容带“市/县/区”后缀的中文地名。"""
    city = city.strip()
    candidates = [city]
    # 去掉已有后缀，或给不带后缀的短名字补上“市”，提高地理编码命中率。
    for suffix in ("市", "县", "区"):
        if city.endswith(suffix) and len(city) > len(suffix):
            candidates.append(city[: -len(suffix)])
            break
    if not city.endswith(("市", "县", "区")) and len(city) >= 2:
        candidates.append(city + "市")
    seen: set[str] = set()
    result: list[str] = []
    for item in candidates:
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result[:2]


def _region_text(*parts: Any) -> str:
    """把省、市等行政区名去重后用中文逗号拼接。"""
    values: list[str] = []
    for part in parts:
        text = str(part or "").strip()
        if text and text not in values:
            values.append(text)
    return "，".join(values)


class WeatherService:
    """Async weather lookup with a small in-memory cache.

    带进程内短期缓存的异步天气查询；优先和风天气，失败时降级到 Open-Meteo。
    """

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=settings.tool_timeout,
            headers={"User-Agent": f"Yee-Agent/{SERVICE_VERSION}"},
        )
        self._owns_client = client is None
        # 主缓存只存完整天气结果，TTL 300 秒；辅助缓存放城市解析、空气质量等数据。
        self._cache: dict[str, tuple[float, dict]] = {}
        self._cache_ttl = 300.0
        self._aux_cache: dict[str, tuple[float, dict]] = {}
        self._qweather_jwt: QWeatherJwtAuth | None = None
        # 三项 JWT 配置齐全时才启用 Ed25519 签名，否则继续使用 API Key。
        if (
            settings.qweather_private_key
            and settings.qweather_kid
            and settings.qweather_project_id
        ):
            try:
                self._qweather_jwt = QWeatherJwtAuth(
                    settings.qweather_private_key,
                    settings.qweather_kid,
                    settings.qweather_project_id,
                    settings.qweather_token_ttl,
                )
            except ValueError as exc:
                logger.warning("QWeather JWT disabled: %s", exc)

    async def aclose(self) -> None:
        """关闭自建的 HTTP 客户端；外部传入的客户端由调用方负责关闭。"""
        if self._owns_client:
            await self._client.aclose()

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------
    def _aux_get(self, key: str) -> dict | None:
        """读取辅助缓存；过期条目会被惰性删除并返回 None。"""
        item = self._aux_cache.get(key)
        if item is None:
            return None
        expires_at, value = item
        if time.monotonic() >= expires_at:
            self._aux_cache.pop(key, None)
            return None
        return value

    def _aux_put(self, key: str, value: dict, ttl: float) -> None:
        """写入辅助缓存；条目数达到 64 时整体清空以限制内存占用。"""
        if len(self._aux_cache) >= 64:
            self._aux_cache.clear()
        self._aux_cache[key] = (time.monotonic() + ttl, value)

    @staticmethod
    def _city_name(city: str | None, default: str) -> str:
        """规范化城市名；为空时回退到默认城市，最终兜底“西安”。"""
        name = (city or default or "西安").strip()
        return name or "西安"

    async def get_weather(self, city: str | None = None, days: int = 2) -> dict:
        """获取指定城市的当前天气与未来 1~3 天预报。

        优先和风天气，任何异常都会记录日志并降级到 Open-Meteo；返回值包含
        城市、时区、当前天气和逐日预报，字段对两家供应商保持一致。
        """
        city = self._city_name(city, self._settings.default_city)
        try:
            days = int(days or 2)
        except (TypeError, ValueError):
            days = 2
        # 预报天数限定在 1~3 天，超出范围直接截断。
        days = max(1, min(days, 3))

        # 缓存键由小写城市名与天数组成，避免不同天数共用同一份结果。
        cache_key = f"{city.lower()}|{days}"
        cached = self._cache.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < self._cache_ttl:
            logger.info("weather cache hit: %s", city)
            return cached[1]

        result: dict | None = None
        if self._qweather_jwt is not None or self._settings.qweather_api_key:
            try:
                result = await self._fetch_qweather(city, days)
            except Exception as exc:
                # 和风天气失败不向用户抛出，静默降级到免密钥的 Open-Meteo。
                logger.warning("QWeather failed, falling back to Open-Meteo: %s", exc)

        if result is None:
            result = await self._fetch_open_meteo(city, days)

        # 简单容量上限：条目超过 64 个时整体清空，避免无界增长。
        if len(self._cache) >= 64:
            self._cache.clear()
        self._cache[cache_key] = (time.monotonic(), result)
        return result

    async def get_air_quality(self, city: str | None = None) -> dict:
        """Current AQI and pollutants (QWeather only).

        仅和风天气提供空气质量；结果缓存 10 分钟，未配置凭证时会抛出错误。
        """
        city = self._city_name(city, self._settings.default_city)
        cache_key = f"air|{city.lower()}"
        cached = self._aux_get(cache_key)
        if cached is not None:
            logger.info("air quality cache hit: %s", city)
            return cached

        location = await self._qweather_location(city)
        data = await self._get_json(
            f"{self._qweather_host()}/v7/air/now",
            params={"location": str(location.get("id") or ""), "lang": "zh"},
            headers=self._qweather_headers(),
        )
        if str(data.get("code")) != "200":
            raise WeatherError(
                f"和风天气空气质量返回错误 {data.get('code') or '未知'}"
            )

        now = data.get("now") or {}
        result = {
            "city": str(location.get("name") or city),
            "region": _region_text(location.get("adm1"), location.get("adm2")),
            "source": "qweather",
            "observed_at": _format_time(now.get("pubTime")),
            "aqi": _round_int(now.get("aqi")),
            "level": str(now.get("level") or ""),
            "category": str(now.get("category") or ""),
            "primary": str(now.get("primary") or ""),
            "pm2p5": _round_int(now.get("pm2p5")),
            "pm10": _round_int(now.get("pm10")),
            "no2": _round_int(now.get("no2")),
            "so2": _round_int(now.get("so2")),
            # 和风天气返回的 CO 单位是 mg/m³，保留一位小数足够口语播报。
            "co": _round_float(now.get("co"), 1),
            "o3": _round_int(now.get("o3")),
        }
        self._aux_put(cache_key, result, 600)
        return result

    async def get_life_indices(
        self, city: str | None = None, types: Any | None = None
    ) -> dict:
        """Daily life indices such as dressing, UV and exercise (QWeather only).

        仅和风天气提供生活指数；types 可传字符串或列表，默认查询运动、洗车、
        穿衣、紫外线和感冒五类，结果缓存 30 分钟。
        """
        city = self._city_name(city, self._settings.default_city)
        selected: list[int] = []
        # 允许调用方用“1,2,3”这样的中文/英文逗号串指定指数类型。
        if isinstance(types, (str, int)):
            types = str(types).replace("，", ",").split(",")
        # 和风天气生活指数类型编号为 1~16，去重后最多查询 8 类。
        for value in types or (1, 2, 3, 5, 9):
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= number <= 16 and number not in selected:
                selected.append(number)
        if not selected:
            selected = [1, 2, 3, 5, 9]
        selected = selected[:8]

        cache_key = f"indices|{city.lower()}|{','.join(map(str, selected))}"
        cached = self._aux_get(cache_key)
        if cached is not None:
            logger.info("life indices cache hit: %s", city)
            return cached

        location = await self._qweather_location(city)
        data = await self._get_json(
            f"{self._qweather_host()}/v7/indices/1d",
            params={
                "location": str(location.get("id") or ""),
                "type": ",".join(map(str, selected)),
                "lang": "zh",
            },
            headers=self._qweather_headers(),
        )
        if str(data.get("code")) != "200":
            raise WeatherError(
                f"和风天气生活指数返回错误 {data.get('code') or '未知'}"
            )

        indices: list[dict] = []
        for item in data.get("daily") or []:
            indices.append(
                {
                    "date": str(item.get("date") or ""),
                    "type": _round_int(item.get("type")),
                    "name": str(item.get("name") or ""),
                    "level": str(item.get("level") or ""),
                    "category": str(item.get("category") or ""),
                    "text": str(item.get("text") or "").strip(),
                }
            )
        result = {
            "city": str(location.get("name") or city),
            "region": _region_text(location.get("adm1"), location.get("adm2")),
            "source": "qweather",
            "indices": indices,
        }
        self._aux_put(cache_key, result, 1800)
        return result

    async def get_weather_warning(self, city: str | None = None) -> dict:
        """Active severe-weather warnings (QWeather only).

        仅和风天气提供预警；结果缓存 10 分钟，无预警时补一条可直接播报的提示。
        """
        city = self._city_name(city, self._settings.default_city)
        cache_key = f"warning|{city.lower()}"
        cached = self._aux_get(cache_key)
        if cached is not None:
            logger.info("weather warning cache hit: %s", city)
            return cached

        location = await self._qweather_location(city)
        data = await self._get_json(
            f"{self._qweather_host()}/v7/warning/now",
            params={"location": str(location.get("id") or ""), "lang": "zh"},
            headers=self._qweather_headers(),
        )
        if str(data.get("code")) != "200":
            raise WeatherError(
                f"和风天气预警返回错误 {data.get('code') or '未知'}"
            )

        warnings: list[dict] = []
        for item in data.get("warning") or []:
            warnings.append(
                {
                    "id": str(item.get("id") or ""),
                    "title": str(item.get("title") or ""),
                    "type": str(item.get("typeName") or item.get("type") or ""),
                    "level": str(item.get("level") or ""),
                    "severity": str(item.get("severity") or ""),
                    "color": str(item.get("severityColor") or ""),
                    "status": str(item.get("status") or ""),
                    "start": _format_time(item.get("startTime")),
                    "end": _format_time(item.get("endTime")),
                    "published": _format_time(item.get("pubTime")),
                    "text": str(item.get("text") or "").strip(),
                }
            )
        result = {
            "city": str(location.get("name") or city),
            "region": _region_text(location.get("adm1"), location.get("adm2")),
            "source": "qweather",
            "count": len(warnings),
            "warnings": warnings,
        }
        # 没有预警时给出明确文案，模型可直接口语化回复。
        if not warnings:
            result["message"] = "当前没有生效的天气预警"
        self._aux_put(cache_key, result, 600)
        return result

    # ------------------------------------------------------------------
    # QWeather
    # ------------------------------------------------------------------
    def _qweather_host(self) -> str:
        """返回带协议的 API 主机地址；裸域名按 https 补全并去掉末尾斜杠。"""
        host = (self._settings.qweather_api_host or "devapi.qweather.com").strip().rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = "https://" + host
        return host

    def _qweather_headers(self) -> dict[str, str]:
        """Auth headers: Bearer JWT takes priority over the API key.

        JWT 可用时优先返回 Bearer 头，否则退回 X-QW-Api-Key；两者都没有则报错。
        """
        if self._qweather_jwt is not None:
            return self._qweather_jwt.headers()
        if self._settings.qweather_api_key:
            return {"X-QW-Api-Key": self._settings.qweather_api_key}
        raise WeatherError("未配置和风天气凭证")

    async def _qweather_location(self, city: str) -> dict:
        """Resolve a city name to a QWeather location (cached for 12 hours).

        依次尝试候选城市写法，命中后把 location 对象缓存 12 小时；其中的 id
        就是后续天气接口所需的城市编号。
        """
        cache_key = f"loc|{city.lower()}"
        cached = self._aux_get(cache_key)
        if cached is not None:
            return cached

        host = self._qweather_host()
        headers = self._qweather_headers()
        # 城市名先按候选写法逐个查询，任一候选没有结果就继续尝试下一个。
        for candidate in _candidate_names(city):
            geo = await self._get_json(
                f"{host}/geo/v2/city/lookup",
                params={"location": candidate, "number": 1, "lang": "zh"},
                headers=headers,
            )
            if str(geo.get("code")) != "200" or not geo.get("location"):
                continue
            location = geo["location"][0]
            if not str(location.get("id") or ""):
                raise WeatherError("和风天气没有返回城市编号")
            self._aux_put(cache_key, location, 12 * 3600)
            return location
        raise WeatherError(f"没有找到 {city}")

    async def _fetch_qweather(self, city: str, days: int) -> dict:
        """调用和风天气的实时天气与 3 天预报接口，并转换成统一结构。"""
        host = self._qweather_host()
        headers = self._qweather_headers()
        location = await self._qweather_location(city)
        location_id = str(location.get("id") or "")
        if not location_id:
            raise WeatherError("和风天气没有返回城市编号")

        # 当前天气与 3 天预报并发请求，少一次网络往返。
        now_task = self._get_json(
            f"{host}/v7/weather/now",
            params={"location": location_id, "lang": "zh"},
            headers=headers,
        )
        daily_task = self._get_json(
            f"{host}/v7/weather/3d",
            params={"location": location_id, "lang": "zh"},
            headers=headers,
        )
        now_data, daily_data = await asyncio.gather(now_task, daily_task)
        # 和风天气以 code=200 表示成功，其余状态码都视为失败。
        if str(now_data.get("code")) != "200" or str(daily_data.get("code")) != "200":
            raise WeatherError(
                f"和风天气返回错误 {now_data.get('code') or daily_data.get('code')}"
            )

        now = now_data.get("now") or {}
        # 只保留请求的天数，标签依次为今天、明天、后天。
        daily_items = (daily_data.get("daily") or [])[:days]

        wind_dir = str(now.get("windDir") or "").strip()
        wind_scale = str(now.get("windScale") or "").strip()
        wind_text = (
            f"{wind_dir}{wind_scale}级" if wind_scale else ""
        )
        current = {
            "weather": str(now.get("text") or "未知天气"),
            "temperature_c": _round_int(now.get("temp")),
            "feels_like_c": _round_int(now.get("feelsLike")),
            "humidity_pct": _round_int(now.get("humidity")),
            "wind": wind_text,
            "wind_kmh": _round_int(now.get("windSpeed")),
            "precipitation_mm": _round_float(now.get("precip"), 1, 0.0),
        }

        forecast: list[dict] = []
        for index, item in enumerate(daily_items):
            date_text = str(item.get("fxDate") or "")
            forecast.append(
                {
                    "date": date_text,
                    "weekday": _weekday(date_text),
                    "label": _FORECAST_LABELS[index] if index < len(_FORECAST_LABELS) else f"第{index + 1}天",
                    "weather": str(item.get("textDay") or "未知天气"),
                    "min_c": _round_int(item.get("tempMin")),
                    "max_c": _round_int(item.get("tempMax")),
                    "precip_mm": _round_float(item.get("precip"), 1),
                    "uv_index": _round_int(item.get("uvIndex")),
                }
            )

        return {
            "city": str(location.get("name") or city),
            "region": _region_text(location.get("adm1"), location.get("adm2")),
            "country": str(location.get("country") or ""),
            "source": "qweather",
            "timezone": str(location.get("tz") or self._settings.timezone),
            "observed_at": _format_time(now.get("obsTime")),
            "current": current,
            "forecast": forecast,
        }

    # ------------------------------------------------------------------
    # Open-Meteo
    # ------------------------------------------------------------------
    async def _fetch_open_meteo(self, city: str, days: int) -> dict:
        """调用 Open-Meteo 的预报接口；无需密钥，作为和风天气的降级方案。"""
        geo = await self._geocode_open_meteo(city)
        latitude = geo.get("latitude")
        longitude = geo.get("longitude")
        if latitude is None or longitude is None:
            raise WeatherError("城市坐标无效")

        data = await self._get_json(
            OPEN_METEO_FORECAST_URL,
            # 只请求需要的字段，减少响应体积与解析开销。
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": (
                    "temperature_2m,apparent_temperature,relative_humidity_2m,"
                    "weather_code,wind_speed_10m,precipitation"
                ),
                "daily": (
                    "weather_code,temperature_2m_max,temperature_2m_min,"
                    "precipitation_probability_max,precipitation_sum"
                ),
                "timezone": "auto",
                "forecast_days": days,
            },
        )

        current_data = data.get("current") or {}
        if not current_data:
            raise WeatherError("天气服务没有返回当前天气")

        wind_kmh = _round_int(current_data.get("wind_speed_10m"))
        # Open-Meteo 不直接给风力等级，这里由风速换算成蒲福风级。
        wind_level = _wind_scale(current_data.get("wind_speed_10m"))
        current = {
            "weather": _weather_text(current_data.get("weather_code")),
            "temperature_c": _round_int(current_data.get("temperature_2m")),
            "feels_like_c": _round_int(current_data.get("apparent_temperature")),
            "humidity_pct": _round_int(current_data.get("relative_humidity_2m")),
            "wind": f"{wind_level}级" if wind_level is not None else "",
            "wind_kmh": wind_kmh,
            "precipitation_mm": _round_float(current_data.get("precipitation"), 1, 0.0),
        }

        daily = data.get("daily") or {}
        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        rain_probs = daily.get("precipitation_probability_max") or []
        rain_sums = daily.get("precipitation_sum") or []

        forecast: list[dict] = []
        # 逐日字段是平行数组，长度可能短于 days，取值时逐项判空。
        for index, date_text in enumerate(dates[:days]):
            forecast.append(
                {
                    "date": date_text,
                    "weekday": _weekday(date_text),
                    "label": _FORECAST_LABELS[index] if index < len(_FORECAST_LABELS) else f"第{index + 1}天",
                    "weather": _weather_text(codes[index] if index < len(codes) else None),
                    "min_c": _round_int(lows[index] if index < len(lows) else None),
                    "max_c": _round_int(highs[index] if index < len(highs) else None),
                    "rain_probability_pct": _round_int(
                        rain_probs[index] if index < len(rain_probs) else None
                    ),
                    "precip_mm": _round_float(
                        rain_sums[index] if index < len(rain_sums) else None, 1
                    ),
                }
            )

        return {
            "city": str(geo.get("name") or city),
            "region": _region_text(geo.get("admin1"), geo.get("admin2")),
            "country": str(geo.get("country") or ""),
            "source": "open-meteo",
            "timezone": str(data.get("timezone") or geo.get("timezone") or self._settings.timezone),
            "observed_at": _format_time(current_data.get("time")),
            "current": current,
            "forecast": forecast,
        }

    async def _geocode_open_meteo(self, city: str) -> dict:
        """把城市名解析为经纬度；逐个尝试候选写法，全部失败时抛出最后错误。"""
        last_error: Exception | None = None
        for candidate in _candidate_names(city):
            try:
                data = await self._get_json(
                    OPEN_METEO_GEOCODE_URL,
                    params={
                        "name": candidate,
                        "count": 1,
                        "language": "zh",
                        "format": "json",
                    },
                )
            except WeatherError as exc:
                last_error = exc
                continue
            results = data.get("results") or []
            if results:
                return results[0]
        if last_error is not None:
            raise last_error
        raise WeatherError(f"没有找到 {city}，请换一个城市名试试")

    # ------------------------------------------------------------------
    # HTTP helper
    # ------------------------------------------------------------------
    async def _get_json(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> dict:
        """GET 并解析 JSON；网络、状态码和格式错误统一包装成 WeatherError。"""
        try:
            response = await self._client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise WeatherError("天气服务网络连接失败") from exc
        if response.status_code != 200:
            raise WeatherError(f"天气服务返回 HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise WeatherError("天气服务返回了无效数据") from exc
        if not isinstance(data, dict):
            raise WeatherError("天气服务返回格式无效")
        return data
