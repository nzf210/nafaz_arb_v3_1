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
    with pytest.raises(RuntimeError, match="DRY_RUN=true"):
        main.start_directional_runtime(object(), object(), {}, True)


def test_directional_runtime_requires_postgres(monkeypatch):
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: pytest.fail("must fail closed"))
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        main.start_directional_runtime(object(), None, {}, False)


def test_directional_runtime_is_started_when_explicitly_enabled_live(monkeypatch):
    runtime = FakeRuntime()
    monkeypatch.setattr(main, "load_directional_config", lambda *a, **k: {"enabled": True})
    monkeypatch.setattr(main, "build_directional_runtime", lambda *a: runtime)
    result = main.start_directional_runtime(object(), object(), {"okx": object()}, False)
    assert result is runtime
    assert runtime.started is True
