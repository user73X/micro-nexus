from __future__ import annotations

import pytest

from nexus.errors import ExpressionError
from nexus.expr import ExpressionEvaluator


def test_expressions_and_functions() -> None:
    evaluator = ExpressionEvaluator("Asia/Shanghai")
    context = {"trigger": {"input": {"value": "hello"}}, "steps": {"a": {"output": {"n": 2}}}}
    assert evaluator.evaluate("steps.a.output.n + 1", context) == 3
    assert evaluator.render("${ trigger.input.value }", context) == "hello"
    assert evaluator.render({"x": "v=${ trigger.input.value }", "n": "${ steps.a.output.n + 3 }"}, context) == {
        "x": "v=hello",
        "n": 5,
    }
    assert evaluator.render("$${literal}", context) == "${literal}"
    assert isinstance(evaluator.evaluate("weekday('2026-11-30')", context), int)
    assert evaluator.evaluate("format_date('2026-11-30', '%Y')", context) == "2026"
    assert evaluator.evaluate("contains('abc', 'b')", context) is True
    assert evaluator.evaluate("coalesce(null, 'x')", context) == "x"


def test_missing_root_is_an_error() -> None:
    evaluator = ExpressionEvaluator()
    with pytest.raises(ExpressionError):
        evaluator.evaluate("nope.value", {}, allowed_roots={"trigger"})


def test_arbitrary_code_is_rejected() -> None:
    evaluator = ExpressionEvaluator()
    for expression in ("__import__('os')", "open('x')", "(lambda: 1)()"):
        with pytest.raises(ExpressionError):
            evaluator.evaluate(expression, {})
