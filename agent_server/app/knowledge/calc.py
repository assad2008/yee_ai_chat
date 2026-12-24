"""Safe arithmetic evaluation and unit conversion for the ``calculate`` tool.

The evaluator walks a Python AST instead of calling :func:`eval`, so the model
cannot execute arbitrary code.  Unit conversion covers the units a child is
likely to ask about (length, mass, temperature, area, volume, speed, time,
data size and pressure) and accepts Chinese aliases.

负责 ``calculate`` 工具的安全算术求值与单位换算：表达式按 AST 白名单逐节点
求值，单位表覆盖儿童常问的长度、质量、温度、面积、体积、速度、时间、数据
量与压强，并接受中文单位名。
"""
from __future__ import annotations

import ast
import math
import operator
from typing import Any, Callable

# 表达式长度上限，避免超长输入拖慢解析。
_MAX_EXPRESSION = 200
# 结果绝对值上限，超过即视为溢出。
_MAX_RESULT = 1e100


class CalcError(ValueError):
    """A user-safe calculation error.

    消息会直接返回给用户，因此只写中文提示，不暴露内部实现细节。
    """


# ---------------------------------------------------------------------------
# Expression evaluation
# ---------------------------------------------------------------------------
_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _factorial(number: Any) -> int:
    """计算阶乘，输入限定为 0 到 100 的整数。"""
    if isinstance(number, float) and not number.is_integer():
        raise CalcError("阶乘只支持整数")
    value = int(number)
    # 上限 100 用于拦住超大阶乘，否则结果会触达 _MAX_RESULT 上限。
    if value < 0 or value > 100:
        raise CalcError("阶乘只支持 0 到 100 的整数")
    return math.factorial(value)


_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
    "factorial": _factorial,
}
_CONSTS = {"pi": math.pi, "e": math.e}

# 把中文/全角运算符换成 Python 运算符；^ 统一改写为幂运算。
_TRANSLATION = str.maketrans(
    {
        "×": "*",
        "÷": "/",
        "（": "(",
        "）": ")",
        "，": ",",
        "．": ".",
        "％": "%",
        "＋": "+",
        "－": "-",
        "＊": "*",
        "／": "/",
        "^": "**",
    }
)


def clean_number(value: Any) -> int | float:
    """Round floats to 10 decimals and collapse integral values to int.

    浮点数先四舍五入到 10 位小数以消除 0.30000000000000004 之类的尾差，
    整数值统一转回 ``int``；非有限值、布尔值和超限值都抛 :class:`CalcError`。
    """
    if isinstance(value, bool):
        raise CalcError("不支持布尔值")
    if isinstance(value, int):
        if abs(value) > _MAX_RESULT:
            raise CalcError("计算结果太大")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CalcError("计算结果不是有效数字")
        if abs(value) > _MAX_RESULT:
            raise CalcError("计算结果太大")
        rounded = round(value, 10)
        if rounded.is_integer():
            return int(rounded)
        return rounded
    raise CalcError("计算结果不是数字")


def _checked(value: Any) -> Any:
    """拒绝复数结果，并统一走 :func:`clean_number` 规整数值。"""
    if isinstance(value, complex):
        raise CalcError("不支持复数")
    return clean_number(value)


def _eval_node(node: ast.AST) -> Any:
    """递归求值一个 AST 节点，只放行白名单内的语法。

    安全边界：节点类型与运算符全部查表，函数名只能来自 ``_FUNCS``，且不允许
    属性访问、下标、关键字参数、推导式等语法，因此模型无法触达任意代码。
    """
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise CalcError("表达式包含不支持的常量")
        return node.value

    if isinstance(node, ast.Name):
        if node.id in _CONSTS:
            return _CONSTS[node.id]
        raise CalcError(f"未知的变量：{node.id}")

    if isinstance(node, ast.BinOp):
        operation = _BIN_OPS.get(type(node.op))
        if operation is None:
            raise CalcError("表达式包含不支持的运算符")
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Pow):
            # 指数与底数都设上限，防止 2**100000 之类的巨量计算。
            if abs(right) > 1000 or abs(left) > 1e6:
                raise CalcError("指数太大")
        try:
            return _checked(operation(left, right))
        except ZeroDivisionError:
            raise CalcError("不能除以 0") from None
        except (OverflowError, ValueError) as exc:
            raise CalcError("计算结果超出范围") from exc

    if isinstance(node, ast.UnaryOp):
        operation = _UNARY_OPS.get(type(node.op))
        if operation is None:
            raise CalcError("表达式包含不支持的一元运算符")
        return _checked(operation(_eval_node(node.operand)))

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
            raise CalcError("不支持这个函数")
        if node.keywords:
            raise CalcError("函数不支持关键字参数")
        args = [_eval_node(arg) for arg in node.args]
        try:
            return _checked(_FUNCS[node.func.id](*args))
        except CalcError:
            raise
        except (TypeError, ValueError, ZeroDivisionError, OverflowError) as exc:
            raise CalcError("函数参数不正确") from exc

    raise CalcError("表达式包含不支持的语法")


def evaluate_expression(expression: str) -> dict:
    """Evaluate a math expression and return ``{"expression", "result"}``.

    文本先做符号归一化并去掉结尾等号，再用 ``ast.parse`` 以 ``eval`` 模式建树，
    随后交给白名单求值器；任何非法输入都转换成 :class:`CalcError`。
    """
    text = str(expression or "").strip()
    if not text:
        raise CalcError("表达式不能为空")
    if len(text) > _MAX_EXPRESSION:
        raise CalcError("表达式太长")
    text = text.translate(_TRANSLATION).strip()
    if text.endswith("="):
        text = text[:-1].strip()
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise CalcError("表达式语法错误") from exc
    result = clean_number(_eval_node(tree.body))
    return {"expression": text, "result": result}


# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------
# 单位名 -> (类别, 相对基准单位的系数)；每个类别的基准单位系数为 1。
_UNITS: dict[str, tuple[str, float]] = {}


def _add(category: str, factor: float, *names: str) -> None:
    """把一组同类别、同换算系数的单位别名注册进 ``_UNITS``。"""
    for name in names:
        _UNITS[name] = (category, factor)


# Length (base: metre)
_add("length", 1.0, "m", "meter", "meters", "metre", "metres", "米")
_add("length", 1000.0, "km", "kilometer", "kilometers", "kilometre", "千米", "公里")
_add("length", 0.01, "cm", "centimeter", "centimeters", "厘米")
_add("length", 0.001, "mm", "millimeter", "millimeters", "毫米")
_add("length", 1609.344, "mi", "mile", "miles", "英里")
_add("length", 0.9144, "yd", "yard", "yards", "码")
_add("length", 0.3048, "ft", "foot", "feet", "英尺")
_add("length", 0.0254, "in", "inch", "inches", "英寸")
_add("length", 1852.0, "nmi", "海里")
# 以下为市制长度：1 里 = 500 米，1 丈 = 10/3 米，1 尺 = 1/3 米，1 寸 = 1/30 米。
_add("length", 500.0, "里")
_add("length", 10.0 / 3.0, "丈")
_add("length", 1.0 / 3.0, "尺")
_add("length", 1.0 / 30.0, "寸")

# Mass (base: kilogram)
_add("mass", 1.0, "kg", "kilogram", "kilograms", "公斤", "千克")
_add("mass", 0.001, "g", "gram", "grams", "克")
_add("mass", 1e-6, "mg", "milligram", "milligrams", "毫克")
_add("mass", 1000.0, "t", "ton", "tons", "tonne", "吨")
_add("mass", 0.45359237, "lb", "lbs", "pound", "pounds", "磅")
_add("mass", 0.028349523125, "oz", "ounce", "ounces", "盎司")
# 市制质量：1 斤 = 500 克，1 两 = 50 克（1 斤 = 10 两）。
_add("mass", 0.5, "斤")
_add("mass", 0.05, "两")

# Area (base: square metre)
_add("area", 1.0, "m2", "平方米", "平米")
_add("area", 1e6, "km2", "平方千米", "平方公里")
_add("area", 1e-4, "cm2", "平方厘米")
_add("area", 10000.0, "ha", "hectare", "hectares", "公顷")
# 市制面积：1 亩 = 2000/3 ≈ 666.67 平方米。
_add("area", 2000.0 / 3.0, "亩")
_add("area", 4046.8564224, "acre", "acres", "英亩")
_add("area", 0.09290304, "ft2", "平方英尺")

# Volume (base: litre)
_add("volume", 1.0, "l", "liter", "liters", "litre", "litres", "升")
_add("volume", 0.001, "ml", "milliliter", "milliliters", "毫升")
_add("volume", 1000.0, "m3", "立方米")
_add("volume", 3.785411784, "gal", "gallon", "gallons", "加仑")
_add("volume", 0.946352946, "qt", "quart", "quarts", "夸脱")
_add("volume", 0.473176473, "pt", "pint", "pints", "品脱")
_add("volume", 0.2365882365, "cup", "cups", "杯")
_add("volume", 0.0295735295625, "floz", "盎司液")

# Speed (base: metre per second)
_add("speed", 1.0, "m/s", "米/秒", "米每秒")
_add("speed", 1.0 / 3.6, "km/h", "kmh", "kph", "公里/小时", "千米/小时")
_add("speed", 0.44704, "mph", "英里/小时")
_add("speed", 0.5144444444444445, "knot", "knots", "节")

# Time (base: second)
_add("time", 1.0, "s", "sec", "second", "seconds", "秒")
_add("time", 0.001, "ms", "millisecond", "milliseconds", "毫秒")
_add("time", 60.0, "min", "minute", "minutes", "分钟")
_add("time", 3600.0, "h", "hr", "hour", "hours", "小时")
_add("time", 86400.0, "day", "days", "天")
_add("time", 604800.0, "week", "weeks", "周", "星期")

# Data size (binary units)
_add("data", 1.0, "b", "byte", "bytes", "字节")
_add("data", 1024.0, "kb", "kib", "千字节")
_add("data", 1024.0**2, "mb", "mib", "兆字节")
_add("data", 1024.0**3, "gb", "gib", "吉字节")
_add("data", 1024.0**4, "tb", "tib", "太字节")

# Pressure (base: pascal)
_add("pressure", 1.0, "pa", "帕", "帕斯卡")
_add("pressure", 1000.0, "kpa", "千帕")
_add("pressure", 100000.0, "bar", "巴")
_add("pressure", 101325.0, "atm", "标准大气压")
_add("pressure", 133.322387415, "mmhg", "毫米汞柱")
_add("pressure", 6894.757293168, "psi")

_TEMPERATURES = {
    # 摄氏度、华氏度、开尔文的别名统一成 C、F、K 三个内部标记。
    "c": "C",
    "celsius": "C",
    "°c": "C",
    "℃": "C",
    "摄氏度": "C",
    "f": "F",
    "fahrenheit": "F",
    "°f": "F",
    "℉": "F",
    "华氏度": "F",
    "k": "K",
    "kelvin": "K",
    "开尔文": "K",
}


def _normalize_unit(unit: str) -> str:
    """去掉首尾空白和空格并转小写，把上标 ²/³ 与合字单位还原成 ASCII 写法。"""
    text = str(unit or "").strip().lower().replace(" ", "")
    return (
        text.replace("²", "2")
        .replace("³", "3")
        .replace("㎡", "m2")
        .replace("㎥", "m3")
    )


def _to_celsius(value: float, unit: str) -> float:
    """把摄氏、华氏或开尔文数值换算成摄氏度。"""
    if unit == "C":
        return value
    if unit == "F":
        return (value - 32.0) * 5.0 / 9.0
    return value - 273.15


def _from_celsius(value: float, unit: str) -> float:
    """把摄氏度数值换算回目标单位。"""
    if unit == "C":
        return value
    if unit == "F":
        return value * 9.0 / 5.0 + 32.0
    return value + 273.15


def resolve_unit_category(unit: str) -> str | None:
    """返回单位别名所属的物理量类别；未知单位返回 None。"""
    key = _normalize_unit(unit)
    if not key:
        return None
    if key in _TEMPERATURES:
        return "temperature"
    info = _UNITS.get(key)
    return info[0] if info is not None else None


def unit_aliases_longest_first() -> tuple[str, ...]:
    """返回所有支持单位别名（按长度降序），便于语句解析优先匹配长单位。"""
    names = set(_UNITS.keys()) | set(_TEMPERATURES.keys())
    return tuple(sorted(names, key=lambda item: (-len(item), item)))


def convert_units(value: Any, from_unit: str, to_unit: str) -> dict:
    """Convert ``value`` between two units and return a compact result.

    温度走单独的摄氏中转公式；其他单位按“数值 × 源系数 ÷ 目标系数”换算。
    单位未知、类别不一致或数值非法时抛 :class:`CalcError`。
    """
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CalcError("数值无效") from exc
    if not math.isfinite(number):
        raise CalcError("数值无效")

    source = _normalize_unit(from_unit)
    target = _normalize_unit(to_unit)
    if not source or not target:
        raise CalcError("单位不能为空")

    if source in _TEMPERATURES or target in _TEMPERATURES:
        if source not in _TEMPERATURES or target not in _TEMPERATURES:
            raise CalcError("温度不能和其他类型的单位换算")
        result = _from_celsius(
            _to_celsius(number, _TEMPERATURES[source]), _TEMPERATURES[target]
        )
        return {
            "value": clean_number(number),
            "from_unit": str(from_unit),
            "to_unit": str(to_unit),
            "result": clean_number(result),
        }

    source_info = _UNITS.get(source)
    target_info = _UNITS.get(target)
    if source_info is None:
        raise CalcError(f"不支持的单位：{from_unit}")
    if target_info is None:
        raise CalcError(f"不支持的单位：{to_unit}")
    if source_info[0] != target_info[0]:
        raise CalcError("这两个单位不是同一类，不能换算")
    result = number * source_info[1] / target_info[1]
    return {
        "value": clean_number(number),
        "from_unit": str(from_unit),
        "to_unit": str(to_unit),
        "result": clean_number(result),
    }
