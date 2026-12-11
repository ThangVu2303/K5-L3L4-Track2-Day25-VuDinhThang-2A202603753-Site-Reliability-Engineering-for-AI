"""Regex PII scrubbing (from demos/pii-scrubbing.py, regex part only).

Applied before any user text reaches a span attribute, event or span name.
"""
from __future__ import annotations

import re

PATTERNS = {
    "EMAIL": re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"),
    "CREDIT_CARD": re.compile(r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b"),
    "CCCD": re.compile(r"\b\d{12}\b"),
    "PHONE": re.compile(r"(\+84|\b0)\d{9,10}\b"),
}


def scrub(text: str) -> str:
    for name, pattern in PATTERNS.items():
        text = pattern.sub(f"[REDACTED_{name}]", text)
    return text
