import pytest

import main


class FakeRuntime:
    def __init__(self):
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def test_directional_runtime_disabled_by_default(monkeypatch):
    monkeypatch.delenv("DIRECTIONAL_TRADING_ENABLED", raising=False)
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": False})
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: pytest.fail("must not build"))
    assert main.start_directional_runtime(object(), object(), {}, True) is None


def test_directional_runtime_refuses_dry_run_when_enabled(monkeypatch):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: pytest.fail("must fail closed"))
    monkeypatch.setenv("CEX_SANDBOX", "true")
    with pytest.raises(RuntimeError, match="DRY_RUN=true"):
        main.start_directional_runtime(object(), object(), {}, True)


def test_directional_runtime_requires_postgres(monkeypatch):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: pytest.fail("must fail closed"))
    monkeypatch.setenv("CEX_SANDBOX", "true")
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        main.start_directional_runtime(object(), None, {}, False)


@pytest.mark.parametrize(
    "sandbox_value",
    [None, "", "false", "0", "no", "off"],
    ids=["unset", "empty", "false", "zero", "no", "off"],
)
def test_directional_runtime_refuses_start_when_cex_sandbox_is_not_true(
    monkeypatch, sandbox_value
):
    monkeypatch.delenv("DIRECTIONAL_LIVE_CONFIRMED", raising=False)
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(
        main,
        "build_directional_runtime",
        lambda *a: pytest.fail("must fail closed before runtime construction"),
    )
    if sandbox_value is None:
        monkeypatch.delenv("CEX_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("CEX_SANDBOX", sandbox_value)

    with pytest.raises(RuntimeError, match="DIRECTIONAL_LIVE_CONFIRMED=true"):
        main.start_directional_runtime(object(), object(), {}, False)


@pytest.mark.parametrize("live_confirmed", [None, "false", "0", "no", "off"])
def test_directional_runtime_refuses_live_endpoints_without_confirmation(
    monkeypatch, live_confirmed
):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True,
        "exchanges": {"spot_long": "okx", "futures_short": "mexc"},
    })
    monkeypatch.setenv("CEX_SANDBOX", "false")
    if live_confirmed is None:
        monkeypatch.delenv("DIRECTIONAL_LIVE_CONFIRMED", raising=False)
    else:
        monkeypatch.setenv("DIRECTIONAL_LIVE_CONFIRMED", live_confirmed)
    monkeypatch.setattr(
        main,
        "build_directional_runtime",
        lambda *a: pytest.fail("must fail closed before runtime construction"),
    )

    with pytest.raises(RuntimeError, match="DIRECTIONAL_LIVE_CONFIRMED=true"):
        main.start_directional_runtime(
            object(), object(), {"okx": object(), "mexc": object()}, False
        )


def test_directional_runtime_starts_with_confirmed_live_endpoints(monkeypatch):
    runtime = FakeRuntime()
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True,
        "exchanges": {"spot_long": "okx", "futures_short": "mexc"},
    })
    monkeypatch.setenv("CEX_SANDBOX", "false")
    monkeypatch.setenv("DIRECTIONAL_LIVE_CONFIRMED", "true")
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: runtime)

    result = main.start_directional_runtime(
        object(), object(), {"okx": object(), "mexc": object()}, False
    )

    assert result is runtime
    assert runtime.started is True


def test_main_requires_live_confirmation_before_creating_exchange_clients(monkeypatch):
    class FakeRedis:
        @classmethod
        def from_url(cls, *args, **kwargs):
            return cls()

    monkeypatch.setattr(main.redis.Redis, "from_url", FakeRedis.from_url)
    monkeypatch.setattr(main, "PostgresStore", lambda _dsn: None)
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(
        main,
        "build_ccxt_exchanges",
        lambda **kwargs: pytest.fail("must reject live mode before creating exchange clients"),
    )
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("CEX_SANDBOX", "false")
    monkeypatch.delenv("DIRECTIONAL_LIVE_CONFIRMED", raising=False)

    with pytest.raises(RuntimeError, match="DIRECTIONAL_LIVE_CONFIRMED=true"):
        main.main([])


def test_directional_runtime_refuses_when_configured_exchange_client_is_missing(
    monkeypatch,
):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True,
        "exchanges": {"spot_long": "okx", "futures_short": "mexc"},
    })
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.setattr(
        main,
        "build_directional_runtime",
        lambda *a: pytest.fail("must fail closed before runtime construction"),
    )

    # The configured spot client exists, but the required futures client does not.
    with pytest.raises(
        RuntimeError,
        match="one or more configured exchanges are unavailable",
    ):
        main.start_directional_runtime(object(), object(), {"okx": object()}, False)


def test_directional_runtime_is_started_when_explicitly_enabled_live(monkeypatch):
    runtime = FakeRuntime()
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True, "exchanges": {"spot_long": "okx", "futures_short": "okx"}
    })
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.delenv("DIRECTIONAL_LIVE_CONFIRMED", raising=False)
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: runtime)
    result = main.start_directional_runtime(object(), object(), {"okx": object()}, False)
    assert result is runtime
    assert runtime.started is True


def test_environment_parsers_and_preflight_paths(monkeypatch):
    class GoodRedis:
        def ping(self):
            return True

    class GoodDB:
        def __init__(self):
            self.schema_checked = False

        def ensure_schema(self):
            self.schema_checked = True

        def load_profile_settings(self):
            return {"default": {}}

    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("CANARY_MAX_NOTIONAL_USDT", raising=False)
    assert main._env_bool("DRY_RUN", True) is True
    assert main._env_bool_optional("DRY_RUN") is None
    assert main._env_float("CANARY_MAX_NOTIONAL_USDT", 20.0) == 20.0

    db = GoodDB()
    assert main.run_preflight(GoodRedis(), db, True) is True
    assert db.schema_checked is True

    class BrokenRedis:
        def ping(self):
            raise RuntimeError("redis unavailable")

    monkeypatch.delenv("OKX_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("MEXC_API_KEY", raising=False)
    assert main.run_preflight(BrokenRedis(), None, False) is False


def test_build_ccxt_exchanges_uses_sandbox_and_skips_missing_credentials(monkeypatch):
    import sys
    from types import SimpleNamespace

    created = []

    class FakeClient:
        def __init__(self, params):
            self.params = params
            self.sandbox = False
            self.loaded = False
            created.append(self)

        def set_sandbox_mode(self, enabled):
            self.sandbox = enabled

        def load_markets(self):
            self.loaded = True

    fake_ccxt = SimpleNamespace(okx=FakeClient, bybit=FakeClient, mexc=FakeClient)
    monkeypatch.setitem(sys.modules, "ccxt", fake_ccxt)
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.setenv("OKX_API_KEY", "key")
    monkeypatch.setenv("OKX_API_SECRET", "secret")
    monkeypatch.setenv("OKX_PASSPHRASE", "pass")
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
    monkeypatch.setenv("MEXC_API_KEY", "mexc-key")
    monkeypatch.setenv("MEXC_API_SECRET", "mexc-secret")

    exchanges = main.build_ccxt_exchanges(load_markets=True)
    assert set(exchanges) == {"okx", "mexc"}
    assert len(created) == 2
    assert all(client.sandbox and client.loaded for client in created)
    assert all(client.params["enableRateLimit"] is True for client in created)


def test_build_ccxt_exchanges_installs_shared_limiter_after_market_preload(monkeypatch):
    """A cost=100 MEXC swap preload must not compete for the shared quota."""
    import sys
    from types import SimpleNamespace

    events = []

    class FakeClient:
        def __init__(self, params):
            self.params = params
            self.sandbox = False

        def set_sandbox_mode(self, enabled):
            self.sandbox = enabled

        def load_markets(self):
            events.append("load_markets")

    fake_ccxt = SimpleNamespace(okx=FakeClient, bybit=FakeClient, mexc=FakeClient)
    monkeypatch.setitem(sys.modules, "ccxt", fake_ccxt)
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.setenv("OKX_API_KEY", "key")
    monkeypatch.setenv("OKX_API_SECRET", "secret")
    monkeypatch.setenv("OKX_PASSPHRASE", "pass")
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
    monkeypatch.setenv("MEXC_API_KEY", "mexc-key")
    monkeypatch.setenv("MEXC_API_SECRET", "mexc-secret")
    monkeypatch.setattr(
        main, "install_shared_rate_limiter",
        lambda client, redis_client, name: events.append(f"limiter:{name}"),
    )

    main.build_ccxt_exchanges(load_markets=True, redis_client=object())

    expected = []
    for name in ("okx", "mexc"):
        expected.extend(["load_markets", f"limiter:{name}"])
    assert events == expected


@pytest.mark.parametrize(
    ("sandbox", "live_confirmed"),
    [("true", None), ("false", "true")],
    ids=["sandbox", "explicit-live"],
)
def test_main_stops_directional_workers_on_keyboard_interrupt(
    monkeypatch, sandbox, live_confirmed
):
    class FakePubsub:
        def subscribe(self, channel):
            self.channel = channel

        def get_message(self, timeout):
            raise KeyboardInterrupt()

    class FakeRedis:
        @classmethod
        def from_url(cls, *args, **kwargs):
            return cls()

        def pubsub(self, **kwargs):
            return FakePubsub()

    class FakeRuntime:
        def __init__(self):
            self.started = True
            self.stopped = False

        def stop(self):
            self.stopped = True

    telegram_bots = []

    class FakeTelegram:
        def __init__(self, **kwargs):
            self.send = lambda message: None
            self.started = False
            self.directional_runtime = None
            telegram_bots.append(self)

        def start(self):
            self.started = True

    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

    class FakeConsumer:
        def __init__(self, **kwargs):
            pass

        def process_signal(self, signal):
            return None

    class FakeWatchdog:
        def __init__(self, **kwargs):
            self.reconcile_positions = lambda: None
            self.check_margin_ratios = lambda: None
            self.check_adl_indicators = lambda: None
            self.check_exit_conditions = lambda: None

    runtime = FakeRuntime()
    monkeypatch.setattr(main.redis.Redis, "from_url", FakeRedis.from_url)
    monkeypatch.setattr(main, "PostgresStore", lambda dsn: None)
    monkeypatch.setattr(main, "build_ccxt_exchanges", lambda **kwargs: {})
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True, "exchanges": {"spot_long": "okx", "futures_short": "okx"}
    })
    monkeypatch.setenv("CEX_SANDBOX", sandbox)
    if live_confirmed is None:
        monkeypatch.delenv("DIRECTIONAL_LIVE_CONFIRMED", raising=False)
    else:
        monkeypatch.setenv("DIRECTIONAL_LIVE_CONFIRMED", live_confirmed)
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(main, "start_directional_runtime", lambda *a: runtime)
    def forbidden_arbitrage_constructor(**kwargs):
        pytest.fail("Directional-only mode must not construct Arbitrage components")

    monkeypatch.setattr(main, "TelegramBot", FakeTelegram)
    monkeypatch.setattr(main, "DeltaNeutralExecutor", forbidden_arbitrage_constructor)
    monkeypatch.setattr(main, "SignalConsumer", forbidden_arbitrage_constructor)
    monkeypatch.setattr(main, "RiskWatchdog", forbidden_arbitrage_constructor)
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("DATABASE_URL", "")
    main.main([])
    assert runtime.stopped is True
    assert len(telegram_bots) == 1
    assert telegram_bots[0].started is True
    assert telegram_bots[0].directional_runtime is runtime


def test_build_ccxt_exchanges_retries_transient_market_preload_failure(monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = []

    class FakeClient:
        def __init__(self, params):
            self.params = params
            self.sandbox = False
            self.markets = {}

        def set_sandbox_mode(self, enabled):
            self.sandbox = enabled

        def load_markets(self):
            calls.append(1)
            if len(calls) % 2 == 1:
                raise RuntimeError("context deadline exceeded")
            self.markets = {"BTC/USDT": {"active": True}}

    fake_ccxt = SimpleNamespace(okx=FakeClient, bybit=FakeClient, mexc=FakeClient)
    monkeypatch.setitem(sys.modules, "ccxt", fake_ccxt)
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.setenv("OKX_API_KEY", "key")
    monkeypatch.setenv("OKX_API_SECRET", "secret")
    monkeypatch.setenv("OKX_PASSPHRASE", "pass")
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
    monkeypatch.setenv("MEXC_API_KEY", "mexc-key")
    monkeypatch.setenv("MEXC_API_SECRET", "mexc-secret")
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)

    exchanges = main.build_ccxt_exchanges(load_markets=True)

    assert set(exchanges) == {"okx", "mexc"}
    # Each exchange fails once, then succeeds on the retry.
    assert len(calls) == 4
    assert all(client.markets for client in exchanges.values())


def test_build_ccxt_exchanges_continues_after_market_preload_retries_exhausted(monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = []

    class FakeClient:
        def __init__(self, params):
            self.params = params
            self.sandbox = False
            self.markets = {}

        def set_sandbox_mode(self, enabled):
            self.sandbox = enabled

        def load_markets(self):
            calls.append(1)
            raise RuntimeError("network down")

    fake_ccxt = SimpleNamespace(okx=FakeClient, bybit=FakeClient, mexc=FakeClient)
    monkeypatch.setitem(sys.modules, "ccxt", fake_ccxt)
    monkeypatch.setenv("CEX_SANDBOX", "true")
    monkeypatch.setenv("OKX_API_KEY", "key")
    monkeypatch.setenv("OKX_API_SECRET", "secret")
    monkeypatch.setenv("OKX_PASSPHRASE", "pass")
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
    monkeypatch.setenv("MEXC_API_KEY", "mexc-key")
    monkeypatch.setenv("MEXC_API_SECRET", "mexc-secret")
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)

    exchanges = main.build_ccxt_exchanges(load_markets=True)

    # Startup stays degraded-but-alive instead of crashing the whole runtime.
    assert set(exchanges) == {"okx", "mexc"}
    assert len(calls) == 6  # 3 attempts per exchange


def test_directional_runtime_auto_futures_requires_two_connected_cexs(monkeypatch):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {
        "enabled": True,
        "exchanges": {"spot_long": "okx", "futures_short": "auto"},
    })
    monkeypatch.setenv("CEX_SANDBOX", "true")
    with pytest.raises(RuntimeError, match="automatic Futures selection requires at least two"):
        main.start_directional_runtime(
            object(), object(), {"okx": object()}, False
        )
