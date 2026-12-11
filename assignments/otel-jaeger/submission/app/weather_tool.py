"""weather-tool-service: the agent's tool, exposed over HTTP.

GET /weather?location=Hanoi[&fault=error|timeout]
  fault=error   -> HTTP 500 on every call (the agent's retries all fail)
  fault=timeout -> answers only after TOOL_SLOW_S, longer than the agent's client timeout
The SERVER span (status, http.response.status_code) comes from FastAPIInstrumentor,
which also extracts the W3C traceparent sent by the agent.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from telemetry import setup_tracing

TOOL_SLOW_S = float(os.getenv("TOOL_SLOW_S", "3.0"))

app = FastAPI(title="weather-tool-service")
tracer = setup_tracing(app)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/weather")
async def weather(location: str = "Hanoi", fault: str | None = None):
    if fault == "error":
        return JSONResponse({"error": "weather backend unavailable"}, status_code=500)
    if fault == "timeout":
        await asyncio.sleep(TOOL_SLOW_S)
    with tracer.start_as_current_span("weather.lookup") as span:
        span.set_attribute("app.weather.location", location)
        await asyncio.sleep(0.05)
        return {"location": location, "temperature_c": 28, "condition": "Sunny"}
