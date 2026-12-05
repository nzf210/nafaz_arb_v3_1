import pytest

from directional_account_risk import (
    CCXTDirectionalAccountProvider, DirectionalRiskSnapshotProvider,
)


class FakeExchange:
    def __init__(self, total, free):
        self.total = total
        self.free = free

    def fetch_balance(self, params=None):
        return {"total": {"USDT": self.total}, "free": {"USDT": self.free}}


class FakeStore:
    def directional_portfolio_state(self):
        return {"allocation_remaining_usdt": 30}

    def directional_open_reserved_risk_usdt(self):
        return 1.5

    def directional_daily_realized_pnl(self, date):
        return -0.5


def test_account_provider_sums_configured_accounts_and_uses_venue_free_balance():
    okx = FakeExchange(80, 20)
    mexc = FakeExchange(40, 10)
    provider = CCXTDirectionalAccountProvider(
        {("okx", "spot"): okx, ("mexc", "linear_perpetual"): mexc},
        [("okx", "spot"), ("mexc", "linear_perpetual")],
    )
    snapshot = provider.snapshot("mexc", "linear_perpetual")
    assert snapshot.directional_equity_usdt == 120
    assert snapshot.venue_available_usdt == 10


def test_risk_snapshot_reserves_open_risk_against_daily_and_portfolio_caps():
    accounts = CCXTDirectionalAccountProvider(
        {("okx", "spot"): FakeExchange(80, 20)},
        [("okx", "spot")],
    )
    provider = DirectionalRiskSnapshotProvider(FakeStore(), accounts, 5, 4)
    snapshot = provider.snapshot("okx", "BTC/USDT", "spot")
    assert snapshot.directional_equity_usdt == 80
    assert snapshot.daily_remaining_usdt == pytest.approx(3)
    assert snapshot.portfolio_remaining_usdt == pytest.approx(2.5)
    assert snapshot.remaining_allocation_usdt == 20
    assert snapshot.venue_available_usdt == 20


def test_account_provider_fails_closed_when_balance_is_missing():
    provider = CCXTDirectionalAccountProvider(
        {("okx", "spot"): FakeExchange(80, None)}, [("okx", "spot")]
    )
    with pytest.raises(RuntimeError, match="USDT total/free missing"):
        provider.snapshot("okx", "spot")


def test_snapshot_fails_closed_when_one_equity_route_errors():
    class FailingClient:
        def fetch_balance(self, params=None):
            raise Exception("mexc 403 Forbidden")

    class OkClient:
        def fetch_balance(self, params=None):
            return {"total": {"USDT": 100.0}, "free": {"USDT": 90.0}}

    provider = CCXTDirectionalAccountProvider(
        {("okx", "spot"): OkClient(), ("mexc", "linear_perpetual"): FailingClient()},
        [("okx", "spot"), ("mexc", "linear_perpetual")],
    )
    try:
        provider.snapshot("okx", "spot")
    except RuntimeError as exc:
        assert "mexc" in str(exc)
    else:
        assert False, "snapshot must fail closed when any equity route fails"
