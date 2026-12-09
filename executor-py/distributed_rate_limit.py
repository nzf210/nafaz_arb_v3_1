"""Cross-process CEX API rate limiting shared with the Go Hedge Scanner.

The Redis token bucket is intentionally conservative and configurable. CCXT's
native limiter remains enabled as an additional per-client safety layer.
"""
from __future__ import annotations

import email.utils
import inspect
import logging
import os
import time
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_TOKEN_BUCKET_LUA = r"""
local cooldown = redis.call('PTTL', KEYS[2])
if cooldown > 0 then return cooldown end
local tm = redis.call('TIME')
local now = tonumber(tm[1]) * 1000 + math.floor(tonumber(tm[2]) / 1000)
local vals = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(vals[1])
local ts = tonumber(vals[2])
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
if tokens == nil then tokens = burst end
if ts == nil then ts = now end
tokens = math.min(burst, tokens + math.max(0, now - ts) * rate / 1000)
local wait = 0
if tokens >= cost then tokens = tokens - cost else wait = math.ceil((cost - tokens) * 1000 / rate) end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', KEYS[1], math.max(1000, math.ceil(burst * 2000 / rate)))
return wait
"""


def _retry_after_seconds(value: Any, now: Optional[datetime] = None) -> float:
    if value is None:
        return 0.0
    try:
        seconds = float(str(value).strip())
        return max(0.0, seconds)
    except (TypeError, ValueError):
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        return max(0.0, (parsed - current).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _response_headers(exc: Exception) -> dict:
    for attr in ("headers", "responseHeaders", "response_headers"):
        value = getattr(exc, attr, None)
        if isinstance(value, dict):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "headers", None)
    return value if isinstance(value, dict) else {}


def _scope(api: Any, path: Any) -> str:
    api_text = " ".join(api) if isinstance(api, (list, tuple)) else str(api)
    path_text = str(path).lower()
    if any(token in path_text for token in ("order", "trade", "cancel", "batch")):
        return "order"
    if "private" in api_text.lower():
        return "private"
    return "public"


def _rate(exchange: str, scope: str) -> float:
    key = f"RATE_LIMIT_{exchange.upper()}_{scope.upper()}_RPS"
    fallback = "CEX_RATE_LIMIT_RPS" if scope == "public" else (
        "CEX_PRIVATE_RATE_LIMIT_RPS" if scope == "private" else "CEX_ORDER_RATE_LIMIT_RPS"
    )
    default = 15.0 if scope == "public" else (5.0 if scope == "private" else 2.0)
    try:
        return max(0.1, float(os.getenv(key, os.getenv(fallback, str(default)))))
    except (TypeError, ValueError):
        return default


def _quota_key(exchange: str, scope: str) -> str:
    if scope == "public":
        identity = "ip"
    else:
        # Stable non-secret identifier for the account/API-key quota namespace.
        identity = os.getenv("RATE_LIMIT_ACCOUNT_ID", "default").strip() or "default"
    return f"nafaz:rl:v1:{exchange}:{scope}:{identity}"


class SharedRateLimiter:
    def __init__(self, redis_client: Any, exchange: str, sleep: Callable[[float], None] = time.sleep):
        self.redis = redis_client
        self.exchange = exchange.lower()
        self.sleep = sleep

    def acquire(self, scope: str, cost: float = 1.0) -> None:
        rate = _rate(self.exchange, scope)
        request_cost = max(0.01, float(cost))
        bucket_capacity = max(rate, request_cost)
        key = _quota_key(self.exchange, scope)
        # A high-cost request (CCXT uses cost=100 for MEXC swap markets) can
        # starve forever while another process keeps draining the shared
        # bucket. Bound the total wait and fall back to CCXT's per-client
        # limiter instead of blocking the caller indefinitely.
        max_wait_ms = max(1000, int(os.getenv("RATE_LIMIT_MAX_WAIT_MS", "30000")))
        waited_ms = 0
        while True:
            try:
                wait_ms = int(self.redis.eval(_TOKEN_BUCKET_LUA, 2, key, key + ":cooldown",
                                              rate, bucket_capacity, request_cost))
            except Exception:
                # Redis outage: CCXT's built-in per-client limiter remains active.
                logger.warning("Shared API limiter unavailable for %s/%s; using CCXT local limiter",
                               self.exchange, scope)
                return
            if wait_ms <= 0:
                try:
                    self.redis.hincrby(f"nafaz:rl:metrics:v1:{self.exchange}:{scope}", "requests", 1)
                except Exception:
                    pass
                return
            if waited_ms + wait_ms > max_wait_ms:
                logger.warning(
                    "Shared API limiter starvation for %s/%s (cost=%s, waited=%dms, "
                    "next_wait=%dms); falling back to CCXT local limiter",
                    self.exchange, scope, request_cost, waited_ms, wait_ms,
                )
                return
            try:
                self.redis.hincrby(f"nafaz:rl:metrics:v1:{self.exchange}:{scope}", "throttled", 1)
            except Exception:
                pass
            waited_ms += wait_ms
            self.sleep(wait_ms / 1000.0)

    def record_retry_after(self, scope: str, exc: Exception) -> None:
        headers = _response_headers(exc)
        retry_after = next((v for k, v in headers.items()
                            if str(k).lower() == "retry-after"), None)
        seconds = _retry_after_seconds(retry_after)
        key = _quota_key(self.exchange, scope)
        try:
            self.redis.hincrby(f"nafaz:rl:metrics:v1:{self.exchange}:{scope}", "rate_limited", 1)
            if seconds > 0:
                self.redis.psetex(key + ":cooldown", max(1, int(seconds * 1000)), "1")
        except Exception:
            logger.warning("Could not publish shared Retry-After cooldown for %s/%s",
                           self.exchange, scope)


def install_shared_rate_limiter(exchange_client: Any, redis_client: Any, exchange_name: str) -> None:
    """Wrap CCXT's common fetch2 path so every REST request shares Redis quota."""
    if redis_client is None:
        return
    limiter = SharedRateLimiter(redis_client, exchange_name)
    original_fetch2 = exchange_client.fetch2
    try:
        fetch2_signature = inspect.signature(original_fetch2)
    except (TypeError, ValueError):
        fetch2_signature = None

    @wraps(original_fetch2)
    def coordinated_fetch2(*args, **kwargs):
        bound = (
            fetch2_signature.bind_partial(*args, **kwargs)
            if fetch2_signature is not None
            else None
        )
        call_args = bound.arguments if bound is not None else {}
        path = call_args.get("path", args[0] if args else kwargs.get("path"))
        api = call_args.get(
            "api", args[1] if len(args) > 1 else kwargs.get("api", "public")
        )
        scope = _scope(api, path)
        config = call_args.get("config", kwargs.get("config"))
        cfg = config if isinstance(config, dict) else {}
        cost = cfg.get("cost", 1)
        limiter.acquire(scope, cost)
        try:
            return original_fetch2(*args, **kwargs)
        except Exception as exc:
            limiter.record_retry_after(scope, exc)
            raise

    exchange_client.fetch2 = coordinated_fetch2
