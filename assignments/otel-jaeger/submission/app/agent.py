"""ai-agent-service: answers weather questions with a tool call and a (mock) LLM call.

POST /chat  {"query": "...", "fault": null | "tool_error" | "tool_timeout" | "llm_error"}
  normal        -> 200
  tool_error    -> tool answers 500 every time; 1 call + 2 retries (backoff + full jitter) -> 503
  tool_timeout  -> tool slower than TOOL_TIMEOUT_S; timeouts are not retried          -> 504
  llm_error     -> mock LLM raises                                                    -> 502

Trace shape for one request:
  POST /chat (SERVER, FastAPIInstrumentor, continues the caller's traceparent)
    invoke_agent weather-agent (INTERNAL)
      execute_tool get_weather (INTERNAL)
        GET (CLIENT, one per attempt, http.request.resend_count on retries)
          -> GET /weather (SERVER, weather-tool-service)
      chat mock-llm (CLIENT, GenAI semantic conventions)
"""
from __future__ import annotations

import asyncio
import os
import random
from typing import Literal

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.propagate import inject
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel

from pii import scrub
from telemetry import setup_tracing

TOOL_URL = os.getenv("TOOL_URL", "http://weather-tool:8001")
TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "1.0"))
TOOL_MAX_ATTEMPTS = int(os.getenv("TOOL_MAX_ATTEMPTS", "3"))   # 1 call + 2 retries
BACKOFF_BASE_S = float(os.getenv("BACKOFF_BASE_S", "0.1"))
BACKOFF_CAP_S = float(os.getenv("BACKOFF_CAP_S", "1.0"))
LLM_MODEL = os.getenv("LLM_MODEL", "mock-llm-small")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mock")

app = FastAPI(title="ai-agent-service")
tracer = setup_tracing(app)
http = httpx.AsyncClient()


class ToolUnavailable(Exception):
    """Tool kept answering 5xx after every retry, or answered a non-retryable error."""


class ToolTimeout(Exception):
    """Tool did not answer within TOOL_TIMEOUT_S."""


class LLMError(Exception):
    """The LLM provider failed."""


class ChatRequest(BaseModel):
    query: str = ""
    fault: Literal["tool_error", "tool_timeout", "llm_error"] | None = None


def backoff_delay(retry: int) -> float:
    """Exponential backoff with full jitter, capped: U(0, min(cap, base * 2^retry))."""
    return random.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** retry))


async def call_tool_once(location: str, fault: str | None, resend_count: int) -> httpx.Response:
    """One HTTP attempt = one CLIENT span. Context goes out as a W3C traceparent header."""
    params = {"location": location}
    if fault:
        params["fault"] = fault
    url = httpx.URL(f"{TOOL_URL}/weather", params=params)
    with tracer.start_as_current_span("GET", kind=SpanKind.CLIENT,
                                      record_exception=False, set_status_on_exception=False) as span:
        span.set_attribute("http.request.method", "GET")
        span.set_attribute("url.full", str(url))
        span.set_attribute("server.address", url.host)
        span.set_attribute("server.port", url.port or 80)
        if resend_count:
            span.set_attribute("http.request.resend_count", resend_count)
        headers: dict[str, str] = {}
        inject(headers)  # W3C Trace Context propagator: adds `traceparent`
        try:
            resp = await http.get(url, headers=headers, timeout=TOOL_TIMEOUT_S)
        except httpx.TimeoutException as exc:
            span.record_exception(exc)
            span.set_attribute("error.type", "timeout")
            span.set_status(Status(StatusCode.ERROR, f"no answer within {TOOL_TIMEOUT_S}s"))
            raise ToolTimeout(f"weather tool timed out after {TOOL_TIMEOUT_S}s") from exc
        span.set_attribute("http.response.status_code", resp.status_code)
        if resp.status_code >= 400:
            span.set_attribute("error.type", str(resp.status_code))
            span.set_status(Status(StatusCode.ERROR))
        return resp


async def get_weather(location: str, fault: str | None) -> dict:
    """Call the tool, retrying only transient failures (5xx)."""
    with tracer.start_as_current_span("execute_tool get_weather") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", "get_weather")
        for attempt in range(TOOL_MAX_ATTEMPTS):
            if attempt:
                await asyncio.sleep(backoff_delay(attempt))
            resp = await call_tool_once(location, fault, resend_count=attempt)
            if resp.status_code < 400:
                return resp.json()
            if resp.status_code < 500:  # 4xx is deterministic: retrying cannot help
                raise ToolUnavailable(f"weather tool rejected the call: HTTP {resp.status_code}")
        raise ToolUnavailable(f"weather tool failed {TOOL_MAX_ATTEMPTS} times: HTTP {resp.status_code}")


async def call_llm(prompt: str, fail: bool) -> str:
    """Mock LLM call, one CLIENT span named per GenAI semconv: `{operation} {model}`.
    Prompt and completion text are not recorded (opt-in content, may contain PII)."""
    with tracer.start_as_current_span(f"chat {LLM_MODEL}", kind=SpanKind.CLIENT) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.provider.name", LLM_PROVIDER)
        span.set_attribute("gen_ai.request.model", LLM_MODEL)
        span.set_attribute("gen_ai.request.temperature", 0.2)
        await asyncio.sleep(random.uniform(0.15, 0.35))
        if fail:
            raise LLMError("mock LLM provider returned an internal error")
        answer = "Hà Nội hôm nay 28°C, trời nắng, khả năng mưa thấp."
        span.set_attribute("gen_ai.response.model", LLM_MODEL)
        span.set_attribute("gen_ai.response.finish_reasons", ["stop"])
        span.set_attribute("gen_ai.usage.input_tokens", max(1, len(prompt) // 4))
        span.set_attribute("gen_ai.usage.output_tokens", max(1, len(answer) // 4))
        return answer


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/chat")
async def chat(req: ChatRequest):
    query = scrub(req.query)  # never let raw user text into telemetry
    server_span = trace.get_current_span()
    server_span.set_attribute("app.query.redacted", query)
    server_span.set_attribute("app.fault", req.fault or "none")
    tool_fault = {"tool_error": "error", "tool_timeout": "timeout"}.get(req.fault or "")
    try:
        with tracer.start_as_current_span("invoke_agent weather-agent") as span:
            span.set_attribute("gen_ai.operation.name", "invoke_agent")
            span.set_attribute("gen_ai.agent.name", "weather-agent")
            weather = await get_weather("Hanoi", tool_fault)
            answer = await call_llm(f"User query: {query}. Context: {weather}", req.fault == "llm_error")
    except ToolTimeout as exc:
        return JSONResponse({"error": str(exc)}, status_code=504)
    except ToolUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except LLMError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    return {"status": "success", "response": answer, "weather": weather}
