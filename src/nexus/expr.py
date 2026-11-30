from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .errors import ExpressionError

_TEMPLATE_RE = re.compile(r"\$\{([^{}]*)\}")
_WHOLE_RE = re.compile(r"^\s*\$\{([^{}]*)\}\s*$")
_ESCAPE_SENTINEL = "\x00NEXUS_ESCAPED_BRACE\x00"


class DotDict(dict):
    """Dictionary exposing keys as attributes; missing keys resolve to None."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = self.get(name)
        return _wrap(value)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str) and key.startswith("_"):
            raise KeyError(key)
        if key in self:
            return _wrap(super().__getitem__(key))
        return None


class DotList(list):
    def __getitem__(self, index: Any) -> Any:
        try:
            return _wrap(super().__getitem__(index))
        except (IndexError, TypeError):
            return None


def _wrap(value: Any) -> Any:
    if isinstance(value, DotDict):
        return value
    if isinstance(value, dict):
        return DotDict(value)
    if isinstance(value, DotList):
        return value
    if isinstance(value, list):
        return DotList(value)
    return value


def _unwrap(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _unwrap(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwrap(v) for v in value]
    return value


def _parse_date(value: Any, tz: ZoneInfo) -> datetime:
    if value is None:
        return datetime.now(tz)
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=tz)
    if isinstance(value, str):
        text = value.strip()
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            return parsed
        except ValueError:
            try:
                return datetime.combine(date.fromisoformat(text), datetime.min.time(), tzinfo=tz)
            except ValueError as exc:
                raise ExpressionError(f"invalid date: {value!r}") from exc
    raise ExpressionError(f"invalid date value: {value!r}")


class ExpressionEvaluator:
    def __init__(self, timezone_name: str = "Asia/Shanghai") -> None:
        self.tz = ZoneInfo(timezone_name)

    def _functions(self) -> dict[str, Any]:
        def now() -> str:
            return datetime.now(self.tz).isoformat()

        def today() -> str:
            return datetime.now(self.tz).date().isoformat()

        def weekday(value: Any = None) -> int:
            return _parse_date(value, self.tz).isoweekday()

        def format_date(value: Any, fmt: str) -> str:
            return _parse_date(value, self.tz).strftime(fmt)

        def to_json(value: Any) -> str:
            return json.dumps(_unwrap(value), ensure_ascii=False, separators=(",", ":"))

        def from_json(value: Any) -> Any:
            try:
                return _wrap(json.loads(value))
            except (TypeError, json.JSONDecodeError) as exc:
                raise ExpressionError(f"invalid JSON: {exc}") from exc

        def contains(haystack: Any, needle: Any) -> bool:
            try:
                return needle in haystack
            except TypeError:
                return False

        def coalesce(*values: Any) -> Any:
            for value in values:
                if value is not None:
                    return value
            return None

        def length(value: Any) -> int:
            try:
                return len(value)
            except TypeError as exc:
                raise ExpressionError("len() requires a string, array or object") from exc

        def to_lower(value: Any) -> str:
            return str(value).lower()

        def to_upper(value: Any) -> str:
            return str(value).upper()

        return {
            "now": now,
            "today": today,
            "weekday": weekday,
            "format_date": format_date,
            "to_json": to_json,
            "from_json": from_json,
            "contains": contains,
            "coalesce": coalesce,
            "len": length,
            "lower": to_lower,
            "upper": to_upper,
            "true": True,
            "false": False,
            "null": None,
            "True": True,
            "False": False,
            "None": None,
        }

    _BUILTIN_NAMES = {
        "now",
        "today",
        "weekday",
        "format_date",
        "to_json",
        "from_json",
        "contains",
        "coalesce",
        "len",
        "lower",
        "upper",
        "true",
        "false",
        "null",
        "True",
        "False",
        "None",
    }

    def _translate(self, expression: str) -> str:
        out: list[str] = []
        i = 0
        quote: str | None = None
        while i < len(expression):
            ch = expression[i]
            if quote:
                out.append(ch)
                if ch == "\\" and i + 1 < len(expression):
                    out.append(expression[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch in {"'", '"'}:
                quote = ch
                out.append(ch)
                i += 1
                continue
            if expression.startswith("&&", i):
                out.append(" and ")
                i += 2
                continue
            if expression.startswith("||", i):
                out.append(" or ")
                i += 2
                continue
            if ch == "!" and (i + 1 >= len(expression) or expression[i + 1] != "="):
                out.append(" not ")
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _validate_ast(self, tree: ast.AST) -> None:
        allowed = (
            ast.Expression,
            ast.Constant,
            ast.Name,
            ast.Attribute,
            ast.Subscript,
            ast.BinOp,
            ast.BoolOp,
            ast.UnaryOp,
            ast.Compare,
            ast.Call,
            ast.Load,
            ast.And,
            ast.Or,
            ast.Not,
            ast.USub,
            ast.UAdd,
            ast.Add,
            ast.Sub,
            ast.Mult,
            ast.Div,
            ast.Mod,
            ast.Eq,
            ast.NotEq,
            ast.Lt,
            ast.LtE,
            ast.Gt,
            ast.GtE,
            ast.In,
            ast.NotIn,
            ast.Is,
            ast.IsNot,
        )
        for node in ast.walk(tree):
            if not isinstance(node, allowed):
                raise ExpressionError(f"expression node not allowed: {type(node).__name__}")
            if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                raise ExpressionError("private attributes are not allowed")
            if isinstance(node, ast.Name) and node.id.startswith("_"):
                raise ExpressionError("private names are not allowed")
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name):
                    raise ExpressionError("only direct built-in function calls are allowed")
                if node.func.id not in self._BUILTIN_NAMES:
                    raise ExpressionError(f"unknown function: {node.func.id}")
                if node.keywords:
                    raise ExpressionError("keyword arguments are not allowed")

    def _validate_names(self, tree: ast.AST, allowed_roots: set[str]) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if node.id in self._BUILTIN_NAMES:
                    continue
                if node.id not in allowed_roots:
                    raise ExpressionError(f"unknown root: {node.id}")

    def validate(self, expression: str, allowed_roots: Iterable[str] | None = None) -> None:
        translated = self._translate(expression.strip())
        try:
            tree = ast.parse(translated, mode="eval")
        except SyntaxError as exc:
            raise ExpressionError(f"invalid expression: {exc.msg}") from exc
        self._validate_ast(tree)
        if allowed_roots is not None:
            self._validate_names(tree, set(allowed_roots))

    def evaluate(self, expression: str, context: dict[str, Any], *, allowed_roots: Iterable[str] | None = None) -> Any:
        translated = self._translate(expression.strip())
        try:
            tree = ast.parse(translated, mode="eval")
        except SyntaxError as exc:
            raise ExpressionError(f"invalid expression: {exc.msg}") from exc
        self._validate_ast(tree)
        if allowed_roots is not None:
            self._validate_names(tree, set(allowed_roots))
        env: dict[str, Any] = {"__builtins__": {}}
        env.update(self._functions())
        for key, value in context.items():
            env[key] = _wrap(value)
        try:
            return _unwrap(eval(compile(tree, "<nexus-expression>", "eval"), {"__builtins__": {}}, env))
        except ExpressionError:
            raise
        except Exception as exc:
            raise ExpressionError(f"expression evaluation failed: {exc}") from exc

    def render(self, value: Any, context: dict[str, Any]) -> Any:
        if isinstance(value, dict):
            return {key: self.render(item, context) for key, item in value.items()}
        if isinstance(value, list):
            return [self.render(item, context) for item in value]
        if not isinstance(value, str):
            return value
        if value.startswith("$${"):
            return "${" + value[3:]
        text = value.replace("$${", _ESCAPE_SENTINEL)
        whole = _WHOLE_RE.match(text)
        if whole:
            result = self.evaluate(whole.group(1), context)
            return result.replace(_ESCAPE_SENTINEL, "${") if isinstance(result, str) else result

        def replacement(match: re.Match[str]) -> str:
            result = self.evaluate(match.group(1), context)
            if result is None:
                return ""
            if isinstance(result, bool):
                return "true" if result else "false"
            if isinstance(result, (dict, list)):
                return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            return str(result)

        return _TEMPLATE_RE.sub(replacement, text).replace(_ESCAPE_SENTINEL, "${")

    def render_string(self, value: str, context: dict[str, Any]) -> str:
        rendered = self.render(value, context)
        return rendered if isinstance(rendered, str) else json.dumps(rendered, ensure_ascii=False)
