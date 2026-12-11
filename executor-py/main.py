"""Production entrypoint for executor-py: ccxt ENV initialization, Redis consumer loop, watchdog, and Postgres persistence."""

import argparse
import logging
import os
import sys
import time
from typing import Any, Dict, Optional

import redis

from consumer import SignalConsumer
from db import PostgresStore
from execution import DeltaNeutralExecutor
from telegram_bot import TelegramBot
from watchdog import RiskWatchdog, TelegramNotifier
from directional_config import load_directional_config
from directional_runtime import build_directional_runtime
from distributed_rate_limit import install_shared_rate_limiter

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool = True) -> bool:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("true", "1", "yes", "on")


def _env_bool_optional(name: str) -> Optional[bool]:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return None
    return val.strip().lower() in ("true", "1", "yes", "on")


def _env_float(name: str, default: Optional[float] = None) -> Optional[float]:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return float(val)


def _preload_markets_with_retry(
    client: Any, name: str, attempts: int = 3, base_delay_seconds: float = 1.0
) -> bool:
    """Load the CCXT market map, retrying transient startup failures.

    A single failed preload leaves ``client.markets`` empty for the process
    lifetime, which makes ``client.market(symbol)`` raise "markets not loaded"
    and silently blocks every signal that reaches cost/constraint calculation.
    """
    for attempt in range(1, attempts + 1):
        try:
            client.load_markets()
            if attempt > 1:
                logger.info("Preloaded markets for %s after %d attempts", name, attempt)
            return True
        except Exception as exc:
            if attempt >= attempts:
                logger.warning(
                    "Failed to preload markets for %s after %d attempts: %s",
                    name, attempts, exc,
                )
                return False
            logger.warning(
                "Market preload for %s failed (attempt %d/%d): %s; retrying",
                name, attempt, attempts, exc,
            )
            time.sleep(base_delay_seconds * attempt)
    return False


def build_ccxt_exchanges(load_markets: bool = True, redis_client: Any = None) -> Dict[str, Any]:
    """Initialize ccxt exchange clients from ENV credentials (`OKX_*`, `BYBIT_*`, `MEXC_*`)."""
    import ccxt

    exchanges: Dict[str, Any] = {}
    specs = {
        "okx": {
            "cls": ccxt.okx,
            "apiKey": os.getenv("OKX_API_KEY", ""),
            "secret": os.getenv("OKX_API_SECRET", ""),
            "password": os.getenv("OKX_PASSPHRASE", ""),
        },
        "bybit": {
            "cls": ccxt.bybit,
            "apiKey": os.getenv("BYBIT_API_KEY", ""),
            "secret": os.getenv("BYBIT_API_SECRET", ""),
        },
        "mexc": {
            "cls": ccxt.mexc,
            "apiKey": os.getenv("MEXC_API_KEY", ""),
            "secret": os.getenv("MEXC_API_SECRET", ""),
        },
    }
    sandbox = _env_bool("CEX_SANDBOX", False)
    for name, cfg in specs.items():
        cls = cfg.pop("cls")
        if not cfg.get("apiKey") or not cfg.get("secret"):
            logger.info("Skipping CEX client %s (missing API credentials)", name)
            continue
        params = {k: v for k, v in cfg.items() if v}
        params["enableRateLimit"] = True
        # Per-exchange egress proxy, e.g. MEXC_HTTP_PROXY, to bypass venue-side
        # IP blocks (e.g. MEXC 403 from Akamai/EdgeSuite). socks5:// is mapped
        # to socks5h so DNS also resolves through the proxy.
        proxy_url = os.getenv(f"{name.upper()}_HTTP_PROXY", "")
        if proxy_url:
            if proxy_url.startswith("socks5://"):
                proxy_url = proxy_url.replace("socks5://", "socks5h://", 1)
            # ccxt >= 4 ignores the legacy "proxies" dict and rejects setting
            # both httpProxy and httpsProxy, so only httpsProxy is used.
            params["httpsProxy"] = proxy_url
            logger.info("Using egress proxy for %s", name)
        client = cls(params)
        # Shared Redis quota coordinates Go Scanner and Python executor requests.
        # CCXT enableRateLimit remains on as a second, per-client safety layer.
        # Install it only after the market preload: CCXT's MEXC swap preload
        # issues cost=100 requests that can starve behind other consumers and
        # block startup indefinitely.
        if sandbox:
            sandbox_setter = getattr(client, "set_sandbox_mode", None)
            if not callable(sandbox_setter):
                raise RuntimeError(f"{name} CCXT client does not support sandbox mode")
            before_urls = repr(getattr(client, "urls", {}).get("api")) if isinstance(getattr(client, "urls", None), dict) else None
            sandbox_setter(True)
            urls = getattr(client, "urls", None)
            if isinstance(urls, dict) and "api" in urls:
                after_urls = repr(urls.get("api"))
                if not after_urls or after_urls == before_urls:
                    raise RuntimeError(f"{name} sandbox endpoint could not be verified; refusing Directional startup")
            elif getattr(client, "sandbox", None) is not True:
                raise RuntimeError(f"{name} sandbox state could not be verified; refusing Directional startup")
        if load_markets and hasattr(client, "load_markets"):
            _preload_markets_with_retry(client, name)
        install_shared_rate_limiter(client, redis_client, name)
        exchanges[name] = client
    return exchanges


def run_preflight(redis_client: Any, db_store: Optional[PostgresStore], dry_run: bool) -> bool:
    """Verify Redis, Postgres, and CEX credentials before going live."""
    ok = True
    try:
        redis_client.ping()
        logger.info("[PREFLIGHT] Redis ping: OK")
    except Exception:
        logger.exception("[PREFLIGHT] Redis ping FAILED")
        ok = False

    if db_store is not None:
        try:
            db_store.ensure_schema()
            settings = db_store.load_profile_settings()
            logger.info("[PREFLIGHT] PostgreSQL schema & settings: OK (%d profiles)", len(settings))
        except Exception:
            logger.exception("[PREFLIGHT] PostgreSQL FAILED")
            ok = False

    if not dry_run:
        has_any_key = any(
            os.getenv(k) for k in ("OKX_API_KEY", "BYBIT_API_KEY", "MEXC_API_KEY")
        )
        if not has_any_key:
            logger.error("[PREFLIGHT] Live mode (DRY_RUN=false) requires at least one CEX API key set")
            ok = False

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "")
    if tg_token and tg_chat:
        logger.info("[PREFLIGHT] Telegram configuration: OK (target chat: %s)", tg_chat)
    else:
        logger.warning("[PREFLIGHT] Telegram bot token or chat ID not set; alerts will stay local")
    return ok




def start_directional_runtime(
    redis_client: Any,
    db_store: Optional[PostgresStore],
    exchanges: Dict[str, Any],
    dry_run: bool,
    config: Optional[Dict[str, Any]] = None,
):
    """Start directional workers only after sandbox or explicit live confirmation."""
    if config is None:
        config_path = os.getenv("DIRECTIONAL_CONFIG_PATH", "configs/directional_v1.yaml")
        enabled_override = _env_bool_optional("DIRECTIONAL_TRADING_ENABLED")
        config = load_directional_config(config_path, enabled_override=enabled_override)
    if not config.get("enabled"):
        logger.info("Directional Trading is disabled")
        return None
    if db_store is None:
        raise RuntimeError("Directional Trading requires PostgreSQL persistence")
    if dry_run:
        raise RuntimeError(
            "Directional Trading requires DRY_RUN=false for exchange sandbox order simulation; "
            "DRY_RUN=true is not a substitute for exchange sandbox mode"
        )
    if not _env_bool("CEX_SANDBOX", False) and not _env_bool(
        "DIRECTIONAL_LIVE_CONFIRMED", False
    ):
        raise RuntimeError(
            "Directional Trading requires CEX_SANDBOX=true or "
            "DIRECTIONAL_LIVE_CONFIRMED=true for live endpoints"
        )
    futures_exchange = str(config["exchanges"]["futures_short"])
    auto_futures = futures_exchange.lower() == "auto"
    if not auto_futures and futures_exchange not in exchanges:
        raise RuntimeError("Directional sandbox preflight failed: one or more configured exchanges are unavailable")
    if auto_futures and len(exchanges) < 2:
        raise RuntimeError("Directional sandbox preflight failed: automatic Futures selection requires at least two connected CEXs")
    if str(config["exchanges"]["spot_long"]).lower() == "auto":
        if not exchanges:
            raise RuntimeError("Directional sandbox preflight failed: no connected Spot CEX candidates")
    elif str(config["exchanges"]["spot_long"]) not in exchanges:
        raise RuntimeError("Directional sandbox preflight failed: configured Spot exchange is unavailable")
    runtime = build_directional_runtime(config, db_store, redis_client, exchanges)
    runtime.start()
    logger.info("Directional Trading runtime started")
    return runtime

def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="nafaz_arb v3.1 Executor & Watchdog")
    parser.add_argument("--preflight", action="store_true", help="Run connectivity & readiness checks then exit")
    args = parser.parse_args(argv)

    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    db_url = os.getenv("DATABASE_URL", "")
    dry_run = _env_bool("DRY_RUN", True)
    canary_cap = _env_float("CANARY_MAX_NOTIONAL_USDT", 20.0)
    max_open_positions = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
    max_leg_drawdown_pct = _env_float("MAX_LEG_DRAWDOWN_PCT", 0.60)
    watchdog_interval_sec = float(os.getenv("WATCHDOG_INTERVAL_SEC", "15"))

    redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    db_store = PostgresStore(dsn=db_url) if db_url else None

    if args.preflight:
        sys.exit(0 if run_preflight(redis_client, db_store, dry_run) else 1)

    if db_store is not None:
        db_store.ensure_schema()
        db_store.sync_env_overrides(
            dry_run=_env_bool_optional("DRY_RUN"),
            canary_max_notional_usdt=_env_float("CANARY_MAX_NOTIONAL_USDT"),
            max_open_positions=int(os.getenv("MAX_OPEN_POSITIONS")) if os.getenv("MAX_OPEN_POSITIONS") else None,
            max_leg_drawdown_pct=_env_float("MAX_LEG_DRAWDOWN_PCT"),
        )

    config_path = os.getenv("DIRECTIONAL_CONFIG_PATH", "configs/directional_v1.yaml")
    enabled_override = _env_bool_optional("DIRECTIONAL_TRADING_ENABLED")
    directional_config = load_directional_config(config_path, enabled_override=enabled_override)
    if directional_config.get("enabled") and not _env_bool("CEX_SANDBOX", False):
        if not _env_bool("DIRECTIONAL_LIVE_CONFIRMED", False):
            raise RuntimeError(
                "Directional Trading is enabled but CEX_SANDBOX is not true; "
                "set DIRECTIONAL_LIVE_CONFIRMED=true to run on live endpoints"
            )
        logger.warning(
            "Directional Trading explicitly confirmed for LIVE exchange endpoints "
            "(CEX_SANDBOX=false)"
        )

    exchanges = {} if dry_run else build_ccxt_exchanges(load_markets=True, redis_client=redis_client)
    directional_runtime = start_directional_runtime(
        redis_client, db_store, exchanges, dry_run, directional_config
    )
    if directional_runtime is not None:
        logger.warning("Directional-only mode active; Arbitrage consumer and watchdog are intentionally not started")
        tg_bot = TelegramBot(
            dry_run=dry_run,
            redis_client=redis_client,
            db_store=db_store,
            exchanges=exchanges,
            canary_cap=canary_cap or 20.0,
            max_open_positions=max_open_positions,
            max_leg_drawdown_pct=max_leg_drawdown_pct or 0.60,
        )
        tg_bot.directional_runtime = directional_runtime
        tg_bot.start()
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            logger.info("Directional shutdown requested")
        finally:
            directional_runtime.stop()
        return
    tg_bot = TelegramBot(
        dry_run=dry_run,
        redis_client=redis_client,
        db_store=db_store,
        exchanges=exchanges,
        canary_cap=canary_cap or 20.0,
        max_open_positions=max_open_positions,
        max_leg_drawdown_pct=max_leg_drawdown_pct or 0.60,
    )
    executor = DeltaNeutralExecutor(exchanges=exchanges, notifier=tg_bot.send)
    consumer = SignalConsumer(
        redis_client=redis_client,
        executor=executor,
        default_dry_run=dry_run,
        canary_max_notional_usdt=canary_cap,
        max_open_positions=max_open_positions,
        db_store=db_store,
        notifier=tg_bot,
    )
    watchdog = RiskWatchdog(
        redis_client=redis_client,
        exchanges=exchanges,
        notifier=tg_bot,
        unwind_callback=lambda pos: executor.unwind_route(pos, dry_run=dry_run),
        db_store=db_store,
        dry_run=dry_run,
    )
    tg_bot.executor = executor
    tg_bot.consumer = consumer
    tg_bot.watchdog = watchdog
    tg_bot.start()

    pubsub = redis_client.pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe("core:signals")
    logger.info(
        "Executor & Watchdog started (dry_run=%s, canary_cap=%s, db_enabled=%s)",
        dry_run,
        canary_cap,
        bool(db_store),
    )

    last_watchdog_ts = 0.0
    try:
        while True:
            try:
                msg = pubsub.get_message(timeout=1.0)
                if msg and msg.get("data"):
                    res = consumer.process_signal(msg["data"])
                    logger.info("Signal processed: %s", res)
            except Exception:
                logger.exception("Signal processing failed; executor keeps running")

            now = time.time()
            if now - last_watchdog_ts >= watchdog_interval_sec:
                for step_name, step in (
                    ("reconcile", watchdog.reconcile_positions),
                    ("margin", watchdog.check_margin_ratios),
                    ("adl", watchdog.check_adl_indicators),
                    ("exits", watchdog.check_exit_conditions),
                ):
                    try:
                        step()
                    except Exception:
                        logger.exception("Watchdog step failed: %s (loop continues)", step_name)
                last_watchdog_ts = now
    except KeyboardInterrupt:
        logger.info("Shutdown requested")
    finally:
        if directional_runtime is not None:
            directional_runtime.stop()

if __name__ == "__main__":
    main()
