"""Initialize Sentry and instrument the audit agent's tools."""

import json
import os
from collections.abc import Callable
from functools import wraps
from inspect import signature
from pathlib import Path
from typing import ParamSpec, TypeVar

import sentry_sdk
from dotenv import load_dotenv
from pydantic import BaseModel
from sentry_sdk.integrations.openai import OpenAIIntegration
from sentry_sdk.tracing import Span

PROJECT_ROOT = Path(__file__).resolve().parents[1]
P = ParamSpec("P")
R = TypeVar("R")


def init_sentry() -> None:
    load_dotenv(PROJECT_ROOT / ".env")
    sentry_sdk.init(
        dsn=os.getenv("SENTRY_DSN") or None,
        environment=os.getenv("SENTRY_ENVIRONMENT", "development"),
        traces_sample_rate=1.0,
        send_default_pii=True,
        disabled_integrations=[OpenAIIntegration],
    )


def _json_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return str(value)


def trace_json(value: object) -> str:
    """Encode span payloads as JSON while preserving Decimal precision."""
    return json.dumps(value, default=_json_value, ensure_ascii=False)


def ai_span(operation: str, name: str, **attributes: str) -> Span:
    span = sentry_sdk.start_span(op=f"gen_ai.{operation}", name=f"{operation} {name}")
    span.set_data("gen_ai.operation.name", operation)
    for key, value in attributes.items():
        span.set_data(key, value)
    return span


def traced_tool(function: Callable[P, R]) -> Callable[P, R]:
    """Record a deterministic tool's arguments, result, duration, and failures."""
    name = function.__name__
    parameters = signature(function)

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with ai_span("execute_tool", name, **{"gen_ai.tool.name": name}) as span:
            sentry_sdk.add_breadcrumb(category="audit.tool", message=f"Running {name}")
            try:
                arguments = parameters.bind(*args, **kwargs).arguments
                span.set_data("gen_ai.tool.call.arguments", trace_json(arguments))
                result = function(*args, **kwargs)
                span.set_data("gen_ai.tool.call.result", trace_json(result))
                return result
            except Exception:
                span.set_status("internal_error")
                sentry_sdk.add_breadcrumb(
                    category="audit.tool", message=f"Failed {name}", level="error"
                )
                raise

    return wrapped
