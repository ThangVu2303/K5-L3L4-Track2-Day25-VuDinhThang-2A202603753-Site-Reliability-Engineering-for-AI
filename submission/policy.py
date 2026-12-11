"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Every value here is justified by a measurement in
submission/REPORT.md.

Capacity facts used below (vlab/provider.py, measured in results/baseline.json):
  main-large     : 6 slots, ~0.12 s TTFT + 31 x 8 ms decode  -> ~0.37 s/request
                   -> ~6 / 0.37 ~= 16 req/s through the primary model.
  fallback-small : 12 slots, ~0.05 s TTFT + 31 x 4 ms decode -> ~0.17 s/request
                   -> ~70 req/s, so it can absorb a full primary outage.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # degrade instead of failing when main-large is down
    "max_attempts": 3,                   # 1 try + 2 retries per model (20% 503 -> 0.2^3 = 0.8% left)
    "request_timeout_s": 2.0,            # a call slower than 2 s already blew the 800 ms TTFT SLO
    "max_inflight": 14,                  # ~6 in service + ~8 queued: queue wait stays < ~600 ms
    "tenant_rate_per_s": 10.0,           # 8 req/s normal tenant + 25% headroom; ~60% of primary capacity
    "tenant_burst": 14,                  # absorbs Poisson bursts of a normal tenant (~1.4 s of rate)
    "breaker_failure_threshold": 5,      # 5 consecutive failures: 0.2^5 = 0.03% chance under 20% noise
    "breaker_reset_s": 2.0,              # probe a dead model every 2 s, not on every request
}

# Retry/backoff constants (not read by the gateway; used by the hooks below).
BACKOFF_BASE_S = 0.05      # first retry waits U(0, 0.1 s)
BACKOFF_CAP_S = 0.25       # never spend more than 250 ms of the TTFT budget on one backoff
RETRYABLE_STATUS = {502, 503, 504}   # transient provider/upstream failures only


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter (AWS): U(0, min(cap, base * 2^attempt)),
    which spreads retries so they do not hit a struggling provider in lockstep.
    If the provider sent `retry-after`, never retry earlier than it asked
    (a retry before that point is a guaranteed second 429 and pure extra load).
    """
    if retry_after_s is not None and retry_after_s > 0:
        return retry_after_s + rng.uniform(0, BACKOFF_BASE_S)
    return rng.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt)))


def is_retryable(status: int) -> bool:
    """Retry only transient upstream failures (502/503/504).

    429 is NOT retried inside the request: the provider's retry-after is >= 1 s,
    so waiting for it can only produce a reply that is already outside the
    800 ms TTFT SLO while holding a gateway slot (see REPORT B3).
    Other 4xx (400, 401, 403, 404, 413...) are deterministic: the same request
    fails the same way, so a retry only multiplies load.
    """
    return status in RETRYABLE_STATUS


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (exactly one probe goes through) -> closed on success / open on failure.
    Thread-safe: the gateway calls allow()/record() from many threads."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_out = False
        self.lock = threading.Lock()

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.probe_out = False

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half_open"
                    self.probe_out = True
                    return True          # the single probe
                return False
            # half_open: a probe is already in flight, everyone else goes to fallback
            if not self.probe_out:
                self.probe_out = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_out = False
                return
            if self.state == "half_open":
                self._open()             # probe failed: stay away another reset_s
            elif self.state == "closed":
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self._open()
            # failures recorded while already open (late in-flight calls) change nothing


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant: refill `rate_per_s` tokens per
    second up to `burst`; one token per request. Thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Answer 503 now instead of queueing a request that will miss the SLO.

    With 6 primary slots at ~0.37 s each, a request that finds more than
    `max_inflight` (~6 in service + ~8 waiting) ahead of it waits > ~0.5 s in
    the provider queue on top of its own ~0.15 s TTFT, i.e. it is already late.
    Shedding by in-flight count is a direct, non-lagging signal (Little's law),
    unlike p95 TTFT which reacts only after requests have already been slow.
    """
    return inflight >= int(CONFIG["max_inflight"])


def now() -> float:
    return time.monotonic()
