"""Small, read-only query plans with explicit need coverage and date checks.

中文职责：把“天气 + 穿衣 / 空气质量 / 计算”这类多诉求拆成只读调用，
按地点与目标日期逐项校验结果，并输出可直接审核的简短回答和覆盖状态。
本模块不访问网络、不写会话库，也不负责设备控制。
"""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence

WEATHER_NEEDS = frozenset({"rain", "weather", "clothing", "humidity", "wind"})
WEATHER_ALL_NEEDS = frozenset({"rain", "weather", "clothing", "air_quality", "humidity", "wind"})
DAY_LABELS = {0: "今天", 1: "明天", 2: "后天", 3: "大后天"}
FORECAST_LIMIT_DAYS = 3


@dataclass(frozen=True, slots=True)
class QueryCall:
    """One independent read-only call belonging to a plan."""

    id: str
    name: str
    arguments: dict[str, Any]
    needs: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "arguments": dict(self.arguments),
            "needs": list(self.needs),
        }


@dataclass(frozen=True, slots=True)
class QueryPlan:
    """Read-only work for one turn.

    ``needs`` is the user's requested coverage.  ``calls`` may be fewer than
    needs (one weather call can cover rain and clothing) and may be empty when
    the requested date or capability is not available.  ``answer_source``
    records how each need is intended to be answered; an unavailable source is
    never filled with a guess.
    """

    city: str | None
    effective_city: str
    target_date: str | None
    day_offset: int
    needs: tuple[str, ...]
    calls: tuple[QueryCall, ...]
    answer_source: dict[str, str] = field(default_factory=dict)
    expression: str | None = None
    calc_label: str | None = None
    calc_args: dict[str, Any] | None = None

    @property
    def call_names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(call.name for call in self.calls))

    @property
    def public_reply_required(self) -> bool:
        # One plain need keeps the existing LLM wording path.  Multiple needs
        # or a hard coverage limit should return a checked short answer.
        return len(self.needs) > 1 or len(self.calls) != 1 or not self.calls

    def as_dict(self) -> dict[str, Any]:
        data = {
            "city": self.city,
            "effective_city": self.effective_city,
            "target_date": self.target_date,
            "day_offset": self.day_offset,
            "needs": list(self.needs),
            "calls": [call.as_dict() for call in self.calls],
            "answer_source": dict(self.answer_source),
            "expression": self.expression,
        }
        if self.calc_args is not None:
            data["calc_args"] = dict(self.calc_args)
        return data


@dataclass(frozen=True, slots=True)
class MultiCityPlan:
    """Independent per-city plans; one city's result never overwrites another."""

    plans: tuple[QueryPlan, ...]

    @property
    def calls(self) -> tuple[QueryCall, ...]:
        return tuple(call for plan in self.plans for call in plan.calls)

    @property
    def call_names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(call.name for call in self.calls))

    @property
    def needs(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(need for plan in self.plans for need in plan.needs)
        )

    @property
    def public_reply_required(self) -> bool:
        return True

    def as_dict(self) -> dict[str, Any]:
        return {"cities": [plan.as_dict() for plan in self.plans]}


def single_call_plan(plan: QueryPlan | MultiCityPlan) -> QueryPlan | MultiCityPlan:
    """Limit execution to one read without hiding other requested results."""
    first = plan.calls[0]

    def limit(part: QueryPlan) -> QueryPlan:
        kept = tuple(call for call in part.calls if call is first)
        covered = {need for call in kept for need in call.needs}
        omitted = {need for call in part.calls for need in call.needs} - covered
        sources = {**part.answer_source, **{need: "plan_disabled" for need in omitted}}
        if "clothing" in covered and first.name == "get_weather":
            sources["clothing"] = "suggestion_from_temperature_wind_and_rain"
        return replace(part, calls=kept, answer_source=sources)

    if isinstance(plan, MultiCityPlan):
        return MultiCityPlan(tuple(limit(part) for part in plan.plans))
    return limit(plan)


def day_label(day_offset: int) -> str:
    return DAY_LABELS.get(day_offset, f"第{day_offset + 1}天")


def normalize_place(value: object) -> str:
    """Normalize common administrative suffixes without confusing different cities."""
    text = "".join(str(value or "").strip().split())
    changed = True
    while changed and len(text) > 1:
        changed = False
        for suffix in ("自治州", "地区", "市", "县", "区"):
            if text.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)]
                changed = True
                break
    return text.lower()


def place_matches(expected: object, actual: object) -> bool:
    """Accept canonical/suffix variants such as 西安 vs 西安市."""
    left = normalize_place(expected)
    right = normalize_place(actual)
    if not left or not right:
        return False
    return left == right


def _available(available: set[str] | frozenset[str] | None, name: str) -> bool:
    return available is None or name in available


def build_query_plan(
    *,
    today: dt.date,
    city: str | None = None,
    default_city: str = "",
    day_offset: int = 0,
    needs: Sequence[str] = (),
    available: set[str] | frozenset[str] | None = None,
    expression: str | None = None,
    calc_label: str | None = None,
    calc_args: dict[str, Any] | None = None,
) -> QueryPlan:
    """Build a deterministic plan from parsed needs; never invokes a service."""
    has_calc = bool(expression or calc_args)
    ordered_needs: list[str] = []
    for name in [*needs, *(["calculation"] if has_calc else [])]:
        if name not in ordered_needs:
            ordered_needs.append(name)
    offset = max(0, int(day_offset))
    has_weather_need = any(name in WEATHER_ALL_NEEDS for name in ordered_needs)
    target_date = (today + dt.timedelta(days=offset)).isoformat() if has_weather_need else None
    effective_city = str(city or default_city or "").strip()
    calls: list[QueryCall] = []
    sources: dict[str, str] = {}

    weather_needs = [name for name in ordered_needs if name in WEATHER_NEEDS]
    range_ok = offset < FORECAST_LIMIT_DAYS

    if weather_needs and range_ok and _available(available, "get_weather"):
        args: dict[str, Any] = {"days": offset + 1}
        if city:
            args["city"] = city
        calls.append(
            QueryCall(
                id="weather",
                name="get_weather",
                arguments=args,
                needs=tuple(weather_needs),
            )
        )

    clothing_today = (
        "clothing" in ordered_needs
        and offset == 0
        and _available(available, "get_life_index")
    )
    if clothing_today:
        args = {"types": [3]}
        if city:
            args["city"] = city
        calls.append(
            QueryCall(
                id="life",
                name="get_life_index",
                arguments=args,
                needs=("clothing",),
            )
        )

    air_call = False
    if "air_quality" in ordered_needs and offset == 0 and _available(available, "get_air_quality"):
        args = {"city": city} if city else {}
        calls.append(
            QueryCall(
                id="air",
                name="get_air_quality",
                arguments=args,
                needs=("air_quality",),
            )
        )
        air_call = True

    calc_call = False
    if has_calc and _available(available, "calculate"):
        c_args = (
            dict(calc_args)
            if calc_args is not None and not expression
            else {"expression": expression}
        )
        calls.append(
            QueryCall(
                id="calc",
                name="calculate",
                arguments=c_args,
                needs=("calculation",),
            )
        )
        calc_call = True

    weather_call = any(item.name == "get_weather" for item in calls)
    life_call = any(item.name == "get_life_index" for item in calls)

    for need in ordered_needs:
        if need in {"weather", "rain"}:
            if offset >= FORECAST_LIMIT_DAYS:
                sources[need] = "out_of_range"
            elif weather_call:
                sources[need] = "forecast_for_target_date"
            else:
                sources[need] = "unavailable_capability"
        elif need in {"humidity", "wind"}:
            if offset >= FORECAST_LIMIT_DAYS:
                sources[need] = "out_of_range"
            elif not weather_call:
                sources[need] = "unavailable_capability"
            elif offset == 0:
                sources[need] = "current_observation"
            else:
                sources[need] = "forecast_for_target_date"
        elif need == "clothing":
            if offset >= FORECAST_LIMIT_DAYS:
                sources[need] = "out_of_range"
            elif life_call:
                sources[need] = "life_index_today"
            elif weather_call:
                sources[need] = "suggestion_from_temperature_wind_and_rain"
            else:
                sources[need] = "unavailable_capability"
        elif need == "air_quality":
            if offset > 0:
                sources[need] = "unavailable_future"
            elif air_call:
                sources[need] = "current_air"
            else:
                sources[need] = "unavailable_capability"
        elif need == "calculation":
            sources[need] = "calculate_result" if calc_call else "unavailable_capability"

    return QueryPlan(
        city=str(city).strip() if city else None,
        effective_city=effective_city,
        target_date=target_date,
        day_offset=offset,
        needs=tuple(ordered_needs),
        calls=tuple(calls),
        answer_source=sources,
        expression=expression,
        calc_label=calc_label,
        calc_args=dict(calc_args) if calc_args is not None and not expression else None,
    )


def _number(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return value


def _valid_wind_text(value: object) -> str:
    text = str(value or "").strip()
    if not text or text == "级":
        return ""
    return text


def _sentence(text: str) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    return value if value[-1] in "。！？.!?" else value + "。"


def _payload_of(result: Mapping[str, Any]) -> dict[str, Any] | None:
    payload = result.get("payload")
    if isinstance(payload, dict):
        return payload
    raw = result.get("raw")
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _call_ok(result: Mapping[str, Any] | None) -> bool:
    return bool(result and result.get("ok", False))


def _call_failure_code(result: Mapping[str, Any] | None) -> str:
    if not result:
        return "not_run"
    return str(result.get("status") or "error")


def _forecast_row(
    payload: Mapping[str, Any] | None,
    target_date: str | None,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(payload, Mapping):
        return None, "missing_payload"
    forecast = payload.get("forecast")
    if not isinstance(forecast, list):
        return None, "missing_forecast"
    if target_date:
        for item in forecast:
            if isinstance(item, dict) and str(item.get("date") or "")[:10] == target_date:
                return item, ""
    return None, "missing_date"


def _city_status(payload: Mapping[str, Any] | None, expected_city: str) -> tuple[bool, str]:
    if not isinstance(payload, Mapping):
        return False, "invalid_payload"
    returned = str(payload.get("city") or "").strip()
    if expected_city and not place_matches(expected_city, returned):
        return False, "invalid_location"
    if not returned:
        return False, "missing_city"
    return True, ""


def _weather_message(row: Mapping[str, Any], city: str, label: str, date: str) -> tuple[str | None, str]:
    text = str(row.get("weather") or "").strip()
    low = _number(row.get("min_c"))
    high = _number(row.get("max_c"))
    if not text or low is None or high is None:
        return None, "missing_fields"
    message = f"{label}（{date}）{city}天气{text}，气温{low:g}到{high:g}℃"
    wind = row.get("wind")
    if wind not in (None, ""):
        message += f"，风力{wind}"
    return message, ""


def _rain_signal(row: Mapping[str, Any]) -> tuple[str | None, str]:
    probability = _number(row.get("rain_probability_pct"))
    precip = _number(row.get("precip_mm"))
    description = str(row.get("weather") or "").strip()
    if probability is None and precip is None and not description:
        return None, "missing_fields"
    rainy = any(word in description for word in ("雨", "雪", "冰雹"))
    if probability is not None:
        if probability > 0:
            if rainy and "雪" in description:
                return f"可能有雪，降水概率约{probability:g}%", ""
            if rainy:
                return f"可能有雨，降雨概率约{probability:g}%", ""
            return f"有可能下雨，降雨概率约{probability:g}%", ""
        if rainy:
            return f"预报有{description}", ""
        return f"预计不下雨，降水概率为{probability:g}%", ""
    if precip is not None:
        if precip > 0:
            return f"有降水，预计降水量约{precip:g}毫米", ""
        if rainy:
            return f"预报有{description}", ""
        return "预计没有降水", ""
    if rainy:
        return f"预报有{description}", ""
    return f"预计不下雨（{description}）", ""


def _clothing_advice(row: Mapping[str, Any]) -> tuple[str | None, str]:
    low = _number(row.get("min_c"))
    high = _number(row.get("max_c"))
    if low is None or high is None:
        return None, "missing_fields"
    avg = (float(low) + float(high)) / 2.0
    if avg <= 5:
        advice = "建议穿厚外套或棉服，注意保暖"
    elif avg <= 15:
        advice = "建议穿毛衣或外套"
    elif avg <= 24:
        advice = "建议穿长袖或薄外套"
    else:
        advice = "建议穿短袖等轻薄衣物"
    description = str(row.get("weather") or "")
    precip = _number(row.get("precip_mm"))
    probability = _number(row.get("rain_probability_pct"))
    if any(word in description for word in ("雨", "雪")) or (
        probability is not None and probability >= 40
    ) or (precip is not None and precip > 0):
        advice += "，出门记得带伞"
    return advice, ""


def _label_line(plan: QueryPlan) -> str:
    label = day_label(plan.day_offset)
    if plan.target_date:
        return f"{label}（{plan.target_date}）"
    return label


def evaluate_query_plan(
    plan: QueryPlan,
    results: Mapping[str, Mapping[str, Any] | None],
    *,
    default_city: str = "",
) -> dict[str, Any]:
    """Validate every result against place/date/fields and build coverage."""
    effective_city = plan.effective_city or default_city
    label = day_label(plan.day_offset)
    prefix = _label_line(plan)
    date = plan.target_date or ""
    weather_result = results.get("weather")
    life_result = results.get("life")
    air_result = results.get("air")
    calc_result = results.get("calc")
    weather_payload = _payload_of(weather_result) if _call_ok(weather_result) else None
    life_payload = _payload_of(life_result) if _call_ok(life_result) else None
    air_payload = _payload_of(air_result) if _call_ok(air_result) else None
    calc_payload = _payload_of(calc_result) if _call_ok(calc_result) else None

    weather_city_ok, weather_city_reason = _city_status(
        weather_payload, effective_city
    ) if weather_payload is not None else (False, "")
    row, row_reason = (
        _forecast_row(weather_payload, plan.target_date)
        if weather_payload is not None and weather_city_ok
        else (None, "")
    )
    weather_valid = row is not None
    current_obj: Mapping[str, Any] | None = None
    if (
        plan.day_offset == 0
        and weather_city_ok
        and isinstance(weather_payload, Mapping)
        and isinstance(weather_payload.get("current"), Mapping)
    ):
        current_obj = weather_payload.get("current")
    current = (
        current_obj
        if current_obj is not None and str(current_obj.get("weather") or "").strip()
        else None
    )
    weather_current_valid = current is not None
    observed_at = (
        str(weather_payload.get("observed_at") or "").strip()
        if isinstance(weather_payload, Mapping)
        else ""
    )
    need_items: list[dict[str, Any]] = []

    def add_need(name: str, status: str, message: str, source: str = "") -> None:
        need_items.append(
            {
                "name": name,
                "status": status,
                "message": message,
                "answer_source": source or plan.answer_source.get(name, ""),
            }
        )

    def weather_unavailable_message(need: str) -> tuple[str, str]:
        source = plan.answer_source.get(need, "")
        if source == "out_of_range":
            return "unsupported_range", f"现有预报最多查到{label}之前的第三天，无法确认{prefix}的天气。"
        if source == "unavailable_capability":
            return "unsupported_capability", f"当前没有可用的天气查询，暂时查不到{prefix}的天气。"
        if weather_payload is None:
            code = _call_failure_code(weather_result)
            if code == "timeout":
                return "timeout", f"{prefix}{effective_city}的天气查询超时了，暂时没查到。"
            return "error", f"暂时没查到{prefix}{effective_city}的天气。"
        if not weather_city_ok:
            return weather_city_reason or "invalid_location", f"查到的城市和{effective_city}不一致，不能当作{effective_city}的天气。"
        if row_reason == "missing_date":
            return "invalid_date", f"天气预报里没有{prefix}这一天的数据，不能拿别的日期代替。"
        if row_reason == "missing_forecast":
            return "missing_fields", f"{prefix}{effective_city}的天气结果缺少逐日预报。"
        return "missing_fields", f"{prefix}{effective_city}的天气结果缺少必要字段。"

    for need in plan.needs:
        if plan.answer_source.get(need) == "plan_disabled":
            label_text = {
                "weather": "天气",
                "rain": "降水",
                "clothing": "穿衣",
                "air_quality": "空气质量",
                "humidity": "湿度",
                "wind": "风力",
                "calculation": "计算",
            }[need]
            place = effective_city if need != "calculation" else ""
            add_need(need, "plan_disabled", f"组合查询已关闭，{place}{label_text}请单独问。")
            continue
        if need == "humidity":
            if plan.day_offset == 0:
                hum = _number(current_obj.get("humidity_pct")) if current_obj is not None else None
                if hum is not None:
                    obs_note = f"（观测时间{observed_at}）" if observed_at else ""
                    add_need(
                        need,
                        "ok",
                        f"当前{effective_city}湿度为{hum:g}%{obs_note}",
                        "current_observation",
                    )
                else:
                    code, msg = weather_unavailable_message(need)
                    if weather_payload is not None and weather_city_ok:
                        add_need(need, "missing_fields", f"{prefix}{effective_city}的天气结果缺少当前湿度数据。")
                    else:
                        add_need(need, code, msg)
            else:
                hum = _number(row.get("humidity_pct")) if weather_valid and row is not None else None
                if hum is not None:
                    add_need(need, "ok", f"{prefix}{effective_city}湿度约{hum:g}%")
                elif weather_payload is not None and not weather_city_ok:
                    add_need(need, *weather_unavailable_message(need))
                elif plan.answer_source.get(need) in {"out_of_range", "unavailable_capability"} or weather_payload is None:
                    add_need(need, *weather_unavailable_message(need))
                elif row_reason == "missing_date":
                    add_need(need, *weather_unavailable_message(need))
                else:
                    add_need(
                        need,
                        "missing_fields",
                        f"当前天气接口没有提供{prefix}{effective_city}的湿度预报数据。",
                    )
            continue
        if need == "wind":
            if plan.day_offset == 0:
                wind_text = _valid_wind_text(current_obj.get("wind")) if current_obj is not None else ""
                wind_kmh = _number(current_obj.get("wind_kmh")) if current_obj is not None else None
                if wind_text or wind_kmh is not None:
                    obs_note = f"（观测时间{observed_at}）" if observed_at else ""
                    if wind_text and wind_kmh is not None:
                        desc = f"{wind_text}，风速约{wind_kmh:g}公里每小时"
                    elif wind_text:
                        desc = wind_text
                    else:
                        desc = f"风速约{wind_kmh:g}公里每小时"
                    add_need(
                        need,
                        "ok",
                        f"当前{effective_city}风力{desc}{obs_note}",
                        "current_observation",
                    )
                else:
                    if weather_payload is not None and weather_city_ok:
                        add_need(need, "missing_fields", f"{prefix}{effective_city}的天气结果缺少当前风力数据。")
                    else:
                        add_need(need, *weather_unavailable_message(need))
            else:
                wind_text = _valid_wind_text(row.get("wind")) if weather_valid and row is not None else ""
                wind_kmh = _number(row.get("wind_kmh")) if weather_valid and row is not None else None
                if wind_text or wind_kmh is not None:
                    desc = wind_text if wind_text else f"风速约{wind_kmh:g}公里每小时"
                    add_need(need, "ok", f"{prefix}{effective_city}风力{desc}")
                elif weather_payload is not None and not weather_city_ok:
                    add_need(need, *weather_unavailable_message(need))
                elif plan.answer_source.get(need) in {"out_of_range", "unavailable_capability"} or weather_payload is None:
                    add_need(need, *weather_unavailable_message(need))
                elif row_reason == "missing_date":
                    add_need(need, *weather_unavailable_message(need))
                else:
                    add_need(
                        need,
                        "missing_fields",
                        f"当前天气接口没有提供{prefix}{effective_city}的风力预报数据。",
                    )
            continue
        if need == "weather":
            if weather_valid and row is not None:
                message, error = _weather_message(row, effective_city, label, date)
                if message:
                    add_need(need, "ok", message)
                else:
                    add_need(need, error or "missing_fields", f"{prefix}{effective_city}的天气预报缺少气温或天气现象。")
            elif weather_current_valid and current is not None:
                weather_text = str(current.get("weather") or "").strip()
                temperature = _number(current.get("temperature_c"))
                if temperature is not None:
                    text = f"{label}{effective_city}现在{weather_text}，气温{temperature:g}℃"
                else:
                    text = f"{label}{effective_city}现在{weather_text}"
                add_need(
                    need,
                    "ok",
                    text,
                    "current_observation",
                )
            else:
                add_need(need, *weather_unavailable_message(need))
        elif need == "rain":
            if weather_valid and row is not None:
                phrase, error = _rain_signal(row)
                if phrase:
                    add_need(need, "ok", f"{prefix}{effective_city}{phrase}")
                else:
                    add_need(need, error or "missing_fields", f"{prefix}{effective_city}的预报缺少降雨信息。")
            else:
                add_need(need, *weather_unavailable_message(need))
        elif need == "clothing":
            source = plan.answer_source.get(need, "")
            if source == "out_of_range":
                add_need(need, "unsupported_range", f"现有预报查不到{prefix}，暂时给不出穿衣建议。")
                continue
            if source == "unavailable_capability":
                add_need(need, "unsupported_capability", f"当前没有可用的天气查询，暂时给不出{prefix}的穿衣建议。")
                continue
            used_life = False
            if life_payload is not None:
                life_city_ok, _ = _city_status(life_payload, effective_city)
                if life_city_ok and isinstance(life_payload.get("indices"), list):
                    for item in life_payload.get("indices") or []:
                        if (
                            isinstance(item, dict)
                            and item.get("type") == 3
                            and str(item.get("date") or "")[:10] == plan.target_date
                            and str(item.get("text") or "").strip()
                        ):
                            add_need(
                                need,
                                "ok",
                                f"根据{label}的穿衣指数，{str(item.get('text')).strip()}",
                                "life_index_today",
                            )
                            used_life = True
                            break
            if used_life:
                continue
            if weather_valid and row is not None:
                advice, error = _clothing_advice(row)
                if advice:
                    add_need(
                        need,
                        "ok",
                        f"根据{label}预报气温{float(_number(row.get('min_c')) or 0):g}到{float(_number(row.get('max_c')) or 0):g}℃，{advice}",
                        "suggestion_from_temperature_wind_and_rain",
                    )
                else:
                    add_need(
                        need,
                        error or "missing_fields",
                        f"查到了{prefix}{effective_city}的预报，但缺少气温数据，暂时给不出穿衣建议。",
                    )
                continue
            add_need(need, *weather_unavailable_message(need))
        elif need == "air_quality":
            source = plan.answer_source.get(need, "")
            if source == "unavailable_future":
                add_need(
                    need,
                    "unsupported_future",
                    f"空气质量接口只能查询当前实况，无法确认{prefix}的空气质量。",
                )
                continue
            if source == "unavailable_capability":
                add_need(
                    need,
                    "unsupported_capability",
                    f"当前没有可用的空气质量查询，暂时查不到{prefix}的空气质量。",
                )
                continue
            if air_payload is None:
                code = _call_failure_code(air_result)
                text = (
                    f"{prefix}{effective_city}的空气质量查询超时了，暂时没查到。"
                    if code == "timeout"
                    else f"{prefix}{effective_city}的空气质量暂时没查到。"
                )
                add_need(need, "timeout" if code == "timeout" else "error", text)
                continue
            air_city_ok, _ = _city_status(air_payload, effective_city)
            if not air_city_ok:
                add_need(need, "invalid_location", f"空气质量结果的城市和{effective_city}不一致，不能作为参考。")
                continue
            aqi = _number(air_payload.get("aqi"))
            category = str(
                air_payload.get("category") or air_payload.get("level") or ""
            ).strip()
            if aqi is None and not category:
                add_need(need, "missing_fields", f"{prefix}{effective_city}的空气质量结果缺少 AQI 或等级。")
                continue
            parts = [f"今天{effective_city}空气质量{category}".strip()]
            if aqi is not None:
                parts.append(f"AQI为{aqi:g}")
            primary = str(air_payload.get("primary") or "").strip()
            text = "，".join(parts)
            if primary:
                text += f"，主要污染物是{primary}"
            add_need(need, "ok", text)
        elif need == "calculation":
            if plan.answer_source.get(need) == "unavailable_capability":
                add_need(need, "unsupported_capability", "当前没有可用的计算器，暂时算不了这道题。")
                continue
            value = calc_payload.get("result") if isinstance(calc_payload, dict) else None
            if _number(value) is None:
                code = _call_failure_code(calc_result)
                add_need(need, "timeout" if code == "timeout" else "error", "这道题暂时没算出来。")
                continue
            label_text = plan.calc_label or plan.expression
            if not label_text and plan.calc_args:
                label_text = f"{plan.calc_args.get('value', '')}{plan.calc_args.get('from_unit', '')}换算为{plan.calc_args.get('to_unit', '')}"
            label_text = label_text or "算式"
            unit = str(calc_payload.get("to_unit") or "")
            rendered = f"{value:g}" if isinstance(value, float) else str(value)
            add_need(need, "ok", f"{label_text}等于{rendered}{unit}")

    messages: list[str] = []
    for item in need_items:
        text = _sentence(item["message"])
        if text and text not in messages:
            messages.append(text)
    ok_count = sum(1 for item in need_items if item["status"] == "ok")
    if ok_count == len(need_items):
        status = "complete"
    elif ok_count:
        status = "partial"
    else:
        status = "failed"

    weather_context: dict[str, Any] | None = None
    weather_only_needs = [name for name in plan.needs if name in WEATHER_ALL_NEEDS]
    if weather_only_needs:
        weather_context = {
            "city": effective_city,
            "days": max(1, min(plan.day_offset + 1, 3)),
            "date": plan.target_date or "",
            "needs": weather_only_needs,
            "validated": bool(
                weather_valid
                or weather_current_valid
                or any(
                    item["name"] in {"humidity", "wind"} and item["status"] == "ok"
                    for item in need_items
                )
            ),
        }

    return {
        "status": status,
        "city": effective_city,
        "target_date": plan.target_date,
        "needs": need_items,
        "covered": [item["name"] for item in need_items if item["status"] == "ok"],
        "missing": [item["name"] for item in need_items if item["status"] != "ok"],
        "public_reply": "".join(messages),
        "weather_context": weather_context,
    }


def evaluate_multi_city_plan(
    plan: MultiCityPlan,
    results_by_city: Sequence[Mapping[str, Mapping[str, Any] | None]],
    *,
    default_city: str = "",
) -> dict[str, Any]:
    """Evaluate each city independently, preserving partial coverage and order."""
    city_results: list[dict[str, Any]] = []
    combined_needs: list[dict[str, Any]] = []
    replies: list[str] = []
    for index, subplan in enumerate(plan.plans):
        results = results_by_city[index] if index < len(results_by_city) else {}
        item = evaluate_query_plan(subplan, results, default_city=default_city)
        city_results.append(item)
        city_label = item.get("city") or subplan.city or default_city
        for need in item["needs"]:
            combined_needs.append({**need, "city": city_label})
        text = str(item.get("public_reply") or "").strip()
        if text:
            replies.append(text)
    ok_count = sum(1 for need in combined_needs if need["status"] == "ok")
    if combined_needs and ok_count == len(combined_needs):
        status = "complete"
    elif ok_count:
        status = "partial"
    else:
        status = "failed"
    return {
        "status": status,
        "city_results": city_results,
        "needs": combined_needs,
        "covered": [need["name"] for need in combined_needs if need["status"] == "ok"],
        "missing": [need["name"] for need in combined_needs if need["status"] != "ok"],
        "public_reply": " ".join(replies).strip(),
        "weather_context": None,
    }


__all__ = [
    "MultiCityPlan",
    "QueryCall",
    "QueryPlan",
    "WEATHER_ALL_NEEDS",
    "WEATHER_NEEDS",
    "build_query_plan",
    "day_label",
    "evaluate_query_plan",
    "evaluate_multi_city_plan",
    "normalize_place",
    "place_matches",
]
