"""Function-calling tools exposed to the LLM.

The tools are deliberately small and return compact JSON.  The model sees the
results, not the user directly; the pipeline still stores only the final
assistant answer in the conversation history.

中文职责：定义模型可调用的函数工具及其 JSON Schema，并把模型给出的参数
安全地转成服务调用；工具只回传紧凑 JSON，最终答复和历史仍由 pipeline
统一处理，注册表还会按设备的禁用工具和配置动态裁剪工具列表。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from ..core.settings import Settings
from ..integrations.weather import WeatherError, WeatherService
from ..integrations.web_search import DeepSeekWebSearch, WebSearchError
from ..knowledge import calc, cn_holidays, culture, solar_terms
from ..knowledge.city_tz import resolve_city_timezone
from ..knowledge.lunar import LunarError, lunar_info
from ..knowledge.math_quiz import MathQuiz

logger = logging.getLogger(__name__)

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# 拼进 system 提示的工具说明；新增工具时必须同步这里与 ``_register_all``。
TOOL_HINT = (
    "你可以调用工具获取实时信息：当前日期时间、农历、天气、空气质量、生活指数、"
    "天气预警、数学计算和单位换算、二十四节气、法定节假日、古诗词、成语故事、"
    "睡前故事、数学口算游戏以及联网搜索。"
    "用户问今天几号、现在几点、农历、天气、空气、穿衣、预警、算术、换算、节气、"
    "放假、古诗、成语、故事、做题、新闻或最新信息时，先调用相应工具，不要凭记忆编造。"
    "工具结果只用于回答，不要朗读网址、工具名或 Markdown 列表。"
)

# 所有工具处理函数统一签名：参数字典 + 连接上下文，返回可 JSON 序列化的结果。
Handler = Callable[[dict[str, Any], "ToolContext"], Awaitable[Any]]


@dataclass(slots=True)
class ToolContext:
    """Per-connection context passed to tool handlers.

    Most tools ignore it; stateful tools such as ``math_quiz`` use
    ``session_key`` to keep games isolated between devices (and between two
    conversations on the same device).  ``settings`` makes per-device
    timezone/city/tool choices take effect without rebuilding the registry.

    中文说明：``session_key`` 用来把口算游戏等有状态工具按设备/会话隔离；
    ``settings`` 允许单个连接覆盖时区、默认城市和禁用工具，无需重建注册表。
    """

    session_key: str = ""
    settings: Settings | None = None


# 最多缓存 8 个时区对象；典型部署只用到 1–2 个。
@lru_cache(maxsize=8)
def _resolve_timezone(name: str) -> dt.tzinfo:
    """Resolve an IANA name to tzinfo, cache it, and fall back to UTC+8.

    中文说明：设备缺少 tzdata 时 ``ZoneInfo`` 会抛异常，这里退回固定 UTC+8，
    保证天气、节气等工具仍能工作，只记录一条警告。
    """
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("timezone %r is not available, using UTC+8", name)
        # 缺 tzdata 时按中国时区兜底，宁可近似也不要让工具直接失败。
        return dt.timezone(dt.timedelta(hours=8), "UTC+08:00")


def _strict_timezone(name: str) -> dt.tzinfo:
    """Resolve an IANA name and raise ``ValueError`` when unsupported.

    中文说明：与 ``_resolve_timezone`` 不同，这里把非法时区当参数错误抛出，
    让模型看到原因并换一个时区，而不是悄悄用 UTC+8 回答。
    """
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ValueError(f"不支持的时区：{name}") from exc


def _format_offset(now: dt.datetime) -> str:
    """Format a UTC offset as ``+08:00``/``-05:00`` for tool output."""
    offset = now.utcoffset() or dt.timedelta()
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    hours, remainder = divmod(abs(total), 3600)
    minutes = remainder // 60
    return f"{sign}{hours:02d}:{minutes:02d}"


def _weekday_text(date: dt.date) -> str:
    return _WEEKDAYS[date.weekday()]


def _parse_date(value: Any, today: dt.date) -> dt.date:
    """Parse a tool ``date`` argument, accepting relative and common formats.

    中文说明：空值或“今天”返回 ``today``；无年份的“8月3日”“8/3”按今年
    补全；全部格式都失败时抛 ``LunarError``，由 ``execute`` 转成错误 JSON。
    """
    text = str(value or "").strip()
    if not text or text.lower() in {"today", "今天", "今日"}:
        return today
    if text.lower() in {"tomorrow", "明天"}:
        return today + dt.timedelta(days=1)
    if text.lower() in {"yesterday", "昨天"}:
        return today - dt.timedelta(days=1)

    # 支持 ISO、斜杠、中文和“月/日”简写；最后两种缺年份，按今年补。
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日", "%m月%d日", "%m/%d"):
        try:
            parsed = dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if fmt in ("%m月%d日", "%m/%d"):
            parsed = parsed.replace(year=today.year)
        return parsed
    raise LunarError("日期格式不对，请使用 YYYY-MM-DD")


def _error_json(
    message: str,
    *,
    code: str = "error",
    retryable: bool = False,
    tool: str = "",
) -> str:
    payload: dict[str, Any] = {
        "ok": False,
        "error": message,
        "code": code,
        "retryable": retryable,
    }
    if tool:
        payload["tool"] = tool
    return json.dumps(payload, ensure_ascii=False)


def _classify_tool_error(exc: Exception) -> tuple[str, bool]:
    msg = str(exc or "").lower()
    if any(k in msg for k in ("timeout", "超时", "timed out")):
        return "timeout", True
    if any(k in msg for k in ("429", "rate limit", "限流", "繁忙")):
        return "rate_limited", True
    if any(k in msg for k in ("401", "403", "鉴权", "密钥", "未配置", "凭证", "余额")):
        return "auth_or_config", False
    if any(k in msg for k in ("没有找到", "未找到", "无结果", "不存在")):
        return "not_found", False
    if any(k in msg for k in ("网络", "连接失败", "connect")):
        return "network", True
    if isinstance(exc, ValueError):
        return "invalid_args", False
    return "error", False


class ToolRegistry:
    """Builds the tool specs and executes the model's tool calls.

    中文说明：构造时按配置注册工具；``weather``/``search`` 可注入替身，便于
    测试。注册表同时保存函数 schema 和处理函数，执行和展示都由它统一裁剪。
    """

    def __init__(
        self,
        settings: Settings,
        *,
        weather: Any | None = None,
        search: Any | None = None,
    ):
        """Build the registry and its tool specs from ``settings``.

        中文说明：未配置联网搜索时不注册 ``web_search``，和风天气未启用时
        不注册空气质量、生活指数和天气预警，模型因此看不到不可用的工具。
        """
        self.settings = settings
        self._tz = _resolve_timezone(settings.timezone)
        self._weather = weather or WeatherService(settings)
        if search is not None:
            self._search = search
        elif settings.web_search_configured():
            self._search = DeepSeekWebSearch(settings)
        else:
            self._search = None

        self._specs: list[dict] = []
        self._handlers: dict[str, Handler] = {}
        self._quiz = MathQuiz()
        self._register_all()

    # ------------------------------------------------------------------
    # Registry API
    # ------------------------------------------------------------------
    def now(self, settings: Settings | None = None) -> dt.datetime:
        """返回指定设置时区下的当前时间，省略参数时用注册表自身的设置。"""
        current = settings or self.settings
        return dt.datetime.now(_resolve_timezone(current.timezone))

    def _disabled_tool_names(
        self, settings: Settings | None = None
    ) -> frozenset[str]:
        current = settings or self.settings
        return frozenset(str(name) for name in current.disabled_tools)

    def specs(self, settings: Settings | None = None) -> list[dict]:
        """当前启用工具的函数 schema 列表，``disabled_tools`` 中的会被过滤。"""
        disabled = self._disabled_tool_names(settings)
        return [
            spec
            for spec in self._specs
            if spec["function"]["name"] not in disabled
        ]

    def catalog(self) -> list[dict]:
        """All registered tools with their current enabled state (admin UI).

        中文说明：管理后台用；已禁用工具仍会列出，只是 ``enabled`` 为 False。
        """
        disabled = self._disabled_tool_names()
        return [
            {
                "name": spec["function"]["name"],
                "description": spec["function"]["description"],
                "enabled": spec["function"]["name"] not in disabled,
            }
            for spec in self._specs
        ]

    def refresh_runtime(self) -> None:
        """Re-read settings that the registry caches at construction.

        中文说明：管理页修改时区后调用，重新解析缓存的时区对象。
        """
        self._tz = _resolve_timezone(self.settings.timezone)

    def system_hint(self, settings: Settings | None = None) -> str:
        """拼给模型的工具提示，包含今天的日期和本轮实际可用/禁用工具。"""
        current = settings or self.settings
        now = self.now(current)
        disabled = self._disabled_tool_names(current)
        available = [spec["function"]["name"] for spec in self.specs(current)]
        hint = (
            f"{TOOL_HINT} 今天是 {now.year}年{now.month}月{now.day}日，"
            f"{_weekday_text(now.date())}。"
        )
        if available:
            hint += " 当前可用工具：" + "、".join(available) + "。"
        if disabled:
            hint += " 当前禁用工具：" + "、".join(sorted(disabled)) + "，不要调用。"
        return hint

    async def execute(
        self,
        name: str,
        arguments: str | dict | None = None,
        context: ToolContext | None = None,
    ) -> str:
        """Run one tool call and return either JSON text or an error JSON.

        中文说明：依次处理禁用/未知工具、参数解析、调用和异常；业务异常转
        ``{"error": ...}`` 让模型能继续组织回答，未预期异常记日志后返回通用
        提示，避免把堆栈或内部细节播报出去。
        """
        context = context or ToolContext()
        if name in self._disabled_tool_names(context.settings):
            logger.info("LLM requested disabled tool %r", name)
            return _error_json(
                f"工具已禁用：{name}", code="disabled", retryable=False, tool=name
            )

        handler = self._handlers.get(name)
        if handler is None:
            logger.warning("LLM requested unknown tool %r", name)
            return _error_json(
                f"未知工具：{name}", code="unknown_tool", retryable=False, tool=name
            )

        # 模型偶尔把参数写成字符串，这里两种形态都接受；非法 JSON 直接报错。
        if isinstance(arguments, dict):
            args = arguments
        else:
            raw = str(arguments or "").strip()
            if not raw:
                args = {}
            else:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    logger.warning("tool %s got invalid JSON: %s", name, exc)
                    return _error_json(
                        "工具参数不是有效的 JSON",
                        code="invalid_json",
                        retryable=False,
                        tool=name,
                    )
                if not isinstance(parsed, dict):
                    return _error_json(
                        "工具参数必须是 JSON 对象",
                        code="invalid_args",
                        retryable=False,
                        tool=name,
                    )
                args = parsed

        try:
            result = await handler(args, context)
        except (WeatherError, WebSearchError, LunarError, ValueError) as exc:
            # 预期内的业务错误：把中文原因和稳定错误码交给上层。
            logger.info("tool %s failed: %s", name, exc)
            code, retryable = _classify_tool_error(exc)
            return _error_json(str(exc), code=code, retryable=retryable, tool=name)
        except Exception:
            # 未知异常只记日志并返回通用提示，避免泄露堆栈。
            logger.exception("tool %s crashed", name)
            return _error_json(
                "工具执行失败，请稍后再试",
                code="internal_error",
                retryable=False,
                tool=name,
            )

        # 紧凑 JSON 减少 token，且工具结果保持单行。
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        logger.info("tool %s ok: %s", name, text[:200])
        return text

    def peek_quiz(self, session_key: str) -> dict | None:
        """Read-only active quiz snapshot without creating state or revealing answers."""
        return self._quiz.peek(session_key)

    def stage_quiz(self, args: dict, session_key: str) -> tuple[dict, int, Any]:
        """Execute a math_quiz action on a single-session copy for atomic commit."""
        return self._quiz.stage(args, session_key)

    def commit_quiz(self, session_key: str, expected_version: int, next_state: Any) -> bool:
        """Commit a staged single-session math_quiz state if its version still matches."""
        return self._quiz.commit_staged(session_key, expected_version, next_state)

    def clear_session(self, session_key: str) -> None:
        """Drop per-session state (called when a WebSocket session ends).

        中文说明：WebSocket 断开时清掉口算游戏等有状态工具的状态。
        """
        self._quiz.clear_session(session_key)

    async def aclose(self) -> None:
        """关闭天气和搜索服务的 HTTP 客户端，释放连接。"""
        for service in (self._weather, self._search):
            close = getattr(service, "aclose", None)
            if close is not None:
                await close()

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------
    def _register(
        self,
        name: str,
        description: str,
        parameters: dict,
        handler: Handler,
    ) -> None:
        """追加一条函数 schema，并按工具名登记处理函数。"""
        self._specs.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters,
                },
            }
        )
        self._handlers[name] = handler

    def _register_all(self) -> None:
        """按模型看到的顺序注册内置工具。

        中文说明：未配置的服务（联网搜索、和风天气）不会注册，避免模型调用
        不可用工具；模型看到的工具 schema 顺序也由注册顺序决定。
        """
        self._register(
            "get_current_datetime",
            "获取当前日期、时间、星期和时区。用户问今天几号、现在几点、星期几，"
            "或者需要以今天为基准计算日期时调用。可以查询其他城市或时区的当前时间。",
            {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "城市名，例如 东京、纽约、西安；不传表示默认时区",
                    },
                    "timezone": {
                        "type": "string",
                        "description": "IANA 时区，例如 Asia/Tokyo、America/New_York；优先于 city",
                    },
                },
            },
            self._tool_datetime,
        )
        self._register(
            "get_lunar_date",
            "查询公历日期对应的中国农历日期、干支生肖和传统节日。"
            "用户问农历几月几号、今年属什么、农历节日时调用。",
            {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "公历日期，格式 YYYY-MM-DD；不传表示今天",
                    }
                },
            },
            self._tool_lunar,
        )
        self._register(
            "calculate",
            "计算数学表达式或换算单位。用户问算术、百分比、平方根、三角函数，"
            "或者长度、重量、温度、面积、体积、速度、时间等单位换算时调用。"
            "expression 传数学表达式（支持 + - * / **、sqrt、sin、cos、log、pi 等，"
            "三角函数用弧度）；单位换算传 value、from_unit、to_unit（如 公里/英里、"
            "公斤/斤、摄氏度/华氏度）。两种方式只能选一种。",
            {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "数学表达式，例如 (12+8)*3、sqrt(16)、sin(pi/2)；百分数写成 (50/100)*80，增加10%写成 200*(1+10/100)，% 在 Python 表达式里仅表示取余",
                    },
                    "value": {
                        "type": "number",
                        "description": "要换算的数值",
                    },
                    "from_unit": {
                        "type": "string",
                        "description": "原单位，例如 公里、kg、摄氏度、GB",
                    },
                    "to_unit": {
                        "type": "string",
                        "description": "目标单位，例如 英里、斤、华氏度、MB",
                    },
                },
            },
            self._tool_calculate,
        )
        self._register(
            "get_solar_term",
            "查询二十四节气的日期和时间。用户问今天是什么节气、下一个节气是什么、"
            "今年立春/冬至是哪天时调用。可传年份和节气名；不传年份表示今年。",
            {
                "type": "object",
                "properties": {
                    "year": {
                        "type": "integer",
                        "description": "公历年，例如 2026；不传表示今年",
                        "minimum": 1900,
                        "maximum": 2100,
                    },
                    "name": {
                        "type": "string",
                        "description": "节气名，例如 立春、清明、冬至；不传返回全年列表",
                    },
                },
            },
            self._tool_solar_term,
        )
        self._register(
            "get_holiday",
            "查询中国法定节假日、调休上班日和放假天数。用户问放假安排、还有几天放假、"
            "某天是不是节假日或要不要上班时调用。已内置 2026–2027 年安排。",
            {
                "type": "object",
                "properties": {
                    "year": {
                        "type": "integer",
                        "description": "公历年，例如 2027；不传表示今年",
                        "minimum": 1900,
                        "maximum": 2100,
                    },
                    "date": {
                        "type": "string",
                        "description": "查询某一天，格式 YYYY-MM-DD，例如 2026-10-01；优先于 year",
                    },
                },
            },
            self._tool_holiday,
        )
        self._register(
            "get_culture_content",
            "获取古诗词、成语故事或睡前故事。用户想听古诗、学成语、听睡前故事时调用。"
            "可按标题、作者（仅诗词）或主题关键词查找；都不传则随机推荐一个。"
            "给小朋友讲的时候要读原文或故事内容，不要只报标题。",
            {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["poem", "idiom", "story"],
                        "description": "poem=古诗词，idiom=成语故事，story=睡前故事",
                    },
                    "title": {
                        "type": "string",
                        "description": "标题或成语，例如 静夜思、守株待兔、小月亮找朋友",
                    },
                    "author": {
                        "type": "string",
                        "description": "诗人名字，例如 李白、杜甫；仅 poem 有效",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "主题关键词，例如 月亮、春天、坚持、友谊",
                    },
                },
                "required": ["kind"],
            },
            self._tool_culture,
        )
        self._register(
            "math_quiz",
            "和小朋友玩数学口算游戏。用户想做数学题、答题、换一题或结束游戏时调用。"
            "action=start 开始一局（默认 5 题）；action=answer 提交孩子说的答案；"
            "action=next 换一题；action=stop 结束并总结；action=status 查看当前题目和进度。"
            "每次只调用一个 action。出题后把 question 读给孩子听，不要说出答案；"
            "孩子回答后必须调用 action=answer 判题，不要自己判断对错。"
            "答对后如果返回 next_question，就继续读下一题；答错一次会返回 hint，"
            "鼓励孩子再试一次；第二次答错会公布答案并进入下一题。",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "answer", "hint", "next", "stop", "status"],
                        "description": "要执行的动作",
                    },
                    "answer": {
                        "type": "string",
                        "description": "孩子说的答案，action=answer 时填写，例如 15、十五",
                    },
                    "level": {
                        "type": "string",
                        "enum": ["easy", "medium", "hard"],
                        "description": "难度：easy 1-2 年级、medium 3-4 年级、hard 5-6 年级；默认 easy",
                    },
                    "topic": {
                        "type": "string",
                        "enum": ["add", "sub", "mul", "div", "mixed"],
                        "description": "题型：加法/减法/乘法/除法/混合；默认 mixed",
                    },
                    "count": {
                        "type": "integer",
                        "description": "每局题数，3 到 10，默认 5",
                        "minimum": 3,
                        "maximum": 10,
                    },
                },
                "required": ["action"],
            },
            self._tool_math_quiz,
        )
        self._register(
            "get_weather",
            "查询城市当前天气和未来三天预报，包括温度、体感、湿度、风力和降雨。"
            "用户问天气、气温、会不会下雨、穿什么衣服时调用。不传城市时使用默认城市。",
            {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "城市名，例如 西安、北京、上海；不传表示默认城市",
                    },
                    "days": {
                        "type": "integer",
                        "description": "预报天数，1 到 3，默认 2",
                        "minimum": 1,
                        "maximum": 3,
                    },
                },
            },
            self._tool_weather,
        )
        if self.settings.qweather_enabled:
            self._register(
                "get_air_quality",
                "查询城市当前空气质量，包括 AQI、污染等级、主要污染物和 PM2.5。"
                "用户问空气质量、雾霾、要不要戴口罩、能不能开窗或户外活动时调用。"
                "不要用它查温度、下雨或穿衣建议。",
                {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名，例如 西安、北京；不传表示默认城市",
                        }
                    },
                },
                self._tool_air_quality,
            )
            self._register(
                "get_life_index",
                "查询和风天气生活指数，例如穿衣、紫外线、运动、感冒、洗车、晾晒。"
                "用户问今天穿什么、要不要防晒、适不适合运动时调用。"
                "types 是指数编号：1 运动、2 洗车、3 穿衣、4 钓鱼、5 紫外线、6 旅游、"
                "7 花粉过敏、8 舒适度、9 感冒、10 空气污染扩散、11 空调、12 太阳镜、"
                "13 化妆、14 晾晒、15 交通、16 防晒；不传默认 1,2,3,5,9。",
                {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名，例如 西安、北京；不传表示默认城市",
                        },
                        "types": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1, "maximum": 16},
                            "description": "生活指数编号列表，最多 8 个；不传使用常用默认值",
                        },
                    },
                },
                self._tool_life_index,
            )
            self._register(
                "get_weather_warning",
                "查询城市当前生效的天气预警，例如暴雨、高温、大风、寒潮。"
                "用户问有没有天气预警、天气警报、要不要注意安全时调用；"
                "没有预警时会返回空列表。不要用它查日常天气。",
                {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名，例如 西安、北京；不传表示默认城市",
                        }
                    },
                },
                self._tool_weather_warning,
            )
        if self._search is not None:
            self._register(
                "web_search",
                "使用 DeepSeek 联网搜索实时信息，例如新闻、近期事件、价格、赛事结果或需要核实的事实。"
                "用户明确要求搜索、询问最新消息时调用。不要用它查天气。",
                {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词或问题，最多 128 个字符",
                        },
                        "count": {
                            "type": "integer",
                            "description": "返回结果数量，1 到 5，默认 3",
                            "minimum": 1,
                            "maximum": 5,
                        },
                    },
                    "required": ["query"],
                },
                self._tool_web_search,
            )

    async def _tool_datetime(self, args: dict[str, Any], context: ToolContext) -> dict:
        """先按 city/timezone 解析目标时区，再返回日期、时间、星期和 UTC 偏移。"""
        city = args.get("city")
        timezone = args.get("timezone")
        if city is not None and not isinstance(city, str):
            city = str(city)
        if timezone is not None and not isinstance(timezone, str):
            timezone = str(timezone)

        current = context.settings or self.settings
        timezone_name, matched_city = resolve_city_timezone(
            city, timezone, current.timezone
        )
        now = dt.datetime.now(_strict_timezone(timezone_name))
        result = {
            "date": now.date().isoformat(),
            "time": now.strftime("%H:%M:%S"),
            "weekday": _weekday_text(now.date()),
            "timezone": timezone_name,
            "utc_offset": _format_offset(now),
            "iso": now.isoformat(timespec="seconds"),
        }
        if matched_city:
            result["city"] = matched_city
        return result

    async def _tool_lunar(self, args: dict[str, Any], context: ToolContext) -> dict:
        """把 date 参数解析成公历日期后交给农历模块；缺省为今天。"""
        today = self.now(context.settings).date()
        target = _parse_date(args.get("date"), today)
        return lunar_info(target).as_dict()

    async def _tool_calculate(self, args: dict[str, Any], _context: ToolContext) -> dict:
        """expression 与单位换算互斥；两者都缺时抛 ValueError，由 execute 转错误 JSON。"""
        expression = args.get("expression")
        from_unit = args.get("from_unit")
        to_unit = args.get("to_unit")

        if expression not in (None, ""):
            if from_unit or to_unit:
                raise ValueError("expression 和单位换算参数不能同时使用")
            return calc.evaluate_expression(str(expression))

        if from_unit and to_unit:
            value = args.get("value")
            if value is None:
                raise ValueError("单位换算需要 value")
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("value 必须是数字") from exc
            return calc.convert_units(number, str(from_unit), str(to_unit))

        raise ValueError("请提供 expression，或 value + from_unit + to_unit")

    async def _tool_solar_term(
        self, args: dict[str, Any], context: ToolContext
    ) -> dict:
        """year 缺省为今年，超出 1900–2100 抛参数错误；不传节气名时返回全年列表。"""
        today = self.now(context.settings).date()
        raw_year = args.get("year")
        if raw_year in (None, ""):
            year = today.year
        else:
            try:
                year = int(raw_year)
            except (TypeError, ValueError) as exc:
                raise ValueError("year 必须是整数") from exc
        if not 1900 <= year <= 2100:
            raise ValueError("year 超出支持范围 1900–2100")

        name = args.get("name")
        if name not in (None, ""):
            return solar_terms.named_term(year, str(name))

        result = {
            "year": year,
            "terms": solar_terms.solar_terms(year),
        }
        if year == today.year:
            result.update(solar_terms.term_context(today))
        return result

    async def _tool_holiday(self, args: dict[str, Any], context: ToolContext) -> dict:
        """优先按 date 查单日，其次按 year 查全年，都缺省时返回今年报告。"""
        date_text = args.get("date")
        if date_text not in (None, ""):
            try:
                day = dt.date.fromisoformat(str(date_text).strip())
            except ValueError as exc:
                raise ValueError("日期格式应为 YYYY-MM-DD") from exc
            return cn_holidays.date_report(day)

        raw_year = args.get("year")
        if raw_year not in (None, ""):
            try:
                year = int(raw_year)
            except (TypeError, ValueError) as exc:
                raise ValueError("year 必须是整数") from exc
            return cn_holidays.holiday_year(year)

        today = self.now(context.settings).date()
        return cn_holidays.holiday_report(today.year, today)

    async def _tool_culture(self, args: dict[str, Any], _context: ToolContext) -> dict:
        """kind 必填；title/author/keyword 为空时按 None 交给内容库随机或按关键词推荐。"""
        kind = args.get("kind")
        if kind in (None, ""):
            raise ValueError("kind 不能为空")

        def text_arg(name: str) -> str | None:
            value = args.get(name)
            if value in (None, ""):
                return None
            return str(value)

        return culture.get_content(
            str(kind),
            title=text_arg("title"),
            author=text_arg("author"),
            keyword=text_arg("keyword"),
        )

    async def _tool_math_quiz(self, args: dict[str, Any], context: ToolContext) -> dict:
        """把参数原样交给 MathQuiz，并用 session_key 隔离不同设备/会话的进度。"""
        return self._quiz.handle(args, context.session_key)

    async def _tool_weather(self, args: dict[str, Any], context: ToolContext) -> dict:
        """days 非法或缺失时静默回落到 2 天，避免一次坏参数让整轮回答失败。"""
        current = context.settings or self.settings
        city = args.get("city")
        if city is not None and not isinstance(city, str):
            city = str(city)
        city = city or current.default_city
        try:
            days = int(args.get("days") or 2)
        except (TypeError, ValueError):
            # 参数坏掉时用默认 2 天，不把解析错误抛给用户。
            days = 2
        return await self._weather.get_weather(city, days)

    async def _tool_air_quality(
        self, args: dict[str, Any], context: ToolContext
    ) -> dict:
        """city 缺省用设备默认城市；未启用和风天气时该工具不会注册。"""
        current = context.settings or self.settings
        city = args.get("city")
        if city is not None and not isinstance(city, str):
            city = str(city)
        return await self._weather.get_air_quality(city or current.default_city)

    async def _tool_life_index(
        self, args: dict[str, Any], context: ToolContext
    ) -> dict:
        """types 允许单个整数或列表，统一转成 list 后交给和风天气。"""
        current = context.settings or self.settings
        city = args.get("city")
        if city is not None and not isinstance(city, str):
            city = str(city)
        types = args.get("types")
        if types is not None and not isinstance(types, list):
            types = [types]
        return await self._weather.get_life_indices(
            city or current.default_city, types
        )

    async def _tool_weather_warning(
        self, args: dict[str, Any], context: ToolContext
    ) -> dict:
        """city 缺省用默认城市；没有预警时返回空列表，由模型自然表达。"""
        current = context.settings or self.settings
        city = args.get("city")
        if city is not None and not isinstance(city, str):
            city = str(city)
        return await self._weather.get_weather_warning(city or current.default_city)

    async def _tool_web_search(self, args: dict[str, Any], _context: ToolContext) -> dict:
        """未配置搜索或查询为空时抛 WebSearchError；count 非法时回落到 3。"""
        if self._search is None:
            raise WebSearchError("联网搜索未配置")
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise WebSearchError("搜索内容不能为空")
        try:
            count = int(args.get("count") or 3)
        except (TypeError, ValueError):
            count = 3
        return await self._search.search(query, count)
