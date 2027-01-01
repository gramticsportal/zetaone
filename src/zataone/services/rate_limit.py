"""Small in-process sliding-window rate limiter.

State is per instance, so with N Cloud Run instances the effective ceiling is up to
N times the configured one. It slows abuse down; it is not a hard global quota.
Costly work is separately capped per workspace in billing_service.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

_MAX_KEYS = 10_000


class RateLimiter:
    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        """Record a hit for `key`; raise 429 when it is over the limit."""
        now = time.monotonic()
        with self._lock:
            if len(self._hits) >= _MAX_KEYS:
                self._prune(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                retry = max(1, math.ceil(self.window_s - (now - hits[0])))
                raise HTTPException(
                    status_code=429,
                    detail="Too many attempts. Please try again later.",
                    headers={"Retry-After": str(retry)},
                )
            hits.append(now)

    def _prune(self, now: float) -> None:
        for k in [k for k, h in self._hits.items() if not h or now - h[-1] >= self.window_s]:
            del self._hits[k]
        # Still full: drop the oldest-inserted keys so memory stays bounded.
        for k in list(self._hits)[: max(0, len(self._hits) - _MAX_KEYS + 1)]:
            del self._hits[k]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def client_ip(request: Request) -> str:
    """Caller IP. X-Forwarded-For is client-controlled except for the entries our proxies append.

    Cloud Run appends the caller's address last. Behind an extra load balancer, set
    ZATAONE_TRUSTED_PROXY_HOPS to the number of entries appended by trusted proxies.
    """
    if os.environ.get("K_SERVICE"):
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        try:
            hops = max(1, int(os.environ.get("ZATAONE_TRUSTED_PROXY_HOPS", "1")))
        except ValueError:
            hops = 1
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


signup_limiter = RateLimiter(limit=5, window_s=3600)
login_ip_limiter = RateLimiter(limit=20, window_s=300)
login_email_limiter = RateLimiter(limit=10, window_s=900)
public_check_limiter = RateLimiter(limit=30, window_s=60)
