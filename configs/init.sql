-- nafaz_arb v3.1 PostgreSQL persistent schema

CREATE TABLE IF NOT EXISTS runtime_settings (
    profile_id TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    dry_run BOOLEAN NOT NULL DEFAULT TRUE,
    canary_max_notional_usdt DOUBLE PRECISION,
    max_notional_usdt DOUBLE PRECISION,
    target_hold_days DOUBLE PRECISION,
    basis_target_spread DOUBLE PRECISION,
    basis_adverse_stop_spread DOUBLE PRECISION,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS target_hold_days DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS basis_target_spread DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS basis_adverse_stop_spread DOUBLE PRECISION;

UPDATE runtime_settings
SET target_hold_days = CASE profile_id
    WHEN 'funding_carry_core' THEN 7.0
    WHEN 'basis_convergence_fast' THEN 1.0
    ELSE 3.0
END
WHERE target_hold_days IS NULL;

UPDATE runtime_settings
SET basis_target_spread = 0.001,
    basis_adverse_stop_spread = 0.005
WHERE profile_id = 'basis_convergence_fast'
  AND (basis_target_spread IS NULL OR basis_adverse_stop_spread IS NULL);

INSERT INTO runtime_settings (
    profile_id, enabled, dry_run, canary_max_notional_usdt, max_notional_usdt,
    target_hold_days, basis_target_spread, basis_adverse_stop_spread
)
VALUES
    ('funding_carry_core', TRUE, TRUE, 20.0, 1000.0, 7.0, NULL, NULL),
    ('basis_convergence_fast', TRUE, TRUE, 20.0, 1000.0, 1.0, 0.001, 0.005)
ON CONFLICT (profile_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS signal_audit (
    signal_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    route_type TEXT NOT NULL,
    base_asset TEXT NOT NULL,
    target_notional_usdt DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    payload JSONB NOT NULL,
    result JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS trade_executions (
    id BIGSERIAL PRIMARY KEY,
    signal_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    base_asset TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run BOOLEAN NOT NULL,
    qty DOUBLE PRECISION NOT NULL DEFAULT 0,
    effective_notional_usdt DOUBLE PRECISION NOT NULL DEFAULT 0,
    leg_a JSONB NOT NULL,
    leg_b JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS active_positions (
    base_asset TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    qty DOUBLE PRECISION NOT NULL,
    leg_a JSONB NOT NULL,
    leg_b JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    opened_at_ms BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM NOW()) * 1000)::BIGINT),
    realized_pnl_usdt DOUBLE PRECISION,
    close_reason TEXT,
    closed_at TIMESTAMPTZ
);

ALTER TABLE active_positions ADD COLUMN IF NOT EXISTS opened_at_ms BIGINT;
ALTER TABLE active_positions ADD COLUMN IF NOT EXISTS realized_pnl_usdt DOUBLE PRECISION;
ALTER TABLE active_positions ADD COLUMN IF NOT EXISTS close_reason TEXT;
ALTER TABLE active_positions ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;
UPDATE active_positions
SET opened_at_ms = (EXTRACT(EPOCH FROM updated_at) * 1000)::BIGINT
WHERE opened_at_ms IS NULL;
ALTER TABLE active_positions ALTER COLUMN opened_at_ms SET DEFAULT ((EXTRACT(EPOCH FROM NOW()) * 1000)::BIGINT);
ALTER TABLE active_positions ALTER COLUMN opened_at_ms SET NOT NULL;

CREATE TABLE IF NOT EXISTS risk_events (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    details JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS closed_trades (
    id BIGSERIAL PRIMARY KEY,
    base_asset TEXT NOT NULL,
    profile_id TEXT,
    qty DOUBLE PRECISION NOT NULL DEFAULT 0,
    leg_a_exchange TEXT,
    leg_b_exchange TEXT,
    entry_price_a DOUBLE PRECISION,
    entry_price_b DOUBLE PRECISION,
    exit_price_a DOUBLE PRECISION,
    exit_price_b DOUBLE PRECISION,
    closed_qty_a DOUBLE PRECISION NOT NULL DEFAULT 0,
    closed_qty_b DOUBLE PRECISION NOT NULL DEFAULT 0,
    realized_pnl_usdt DOUBLE PRECISION,
    fees_usdt DOUBLE PRECISION NOT NULL DEFAULT 0,
    net_pnl_usdt DOUBLE PRECISION,
    pnl_status TEXT NOT NULL DEFAULT 'unavailable',
    close_reason TEXT,
    opened_at_ms BIGINT,
    closed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_closed_trades_closed_at ON closed_trades (closed_at DESC);
CREATE INDEX IF NOT EXISTS idx_closed_trades_asset ON closed_trades (base_asset);
ALTER TABLE closed_trades ALTER COLUMN fees_usdt DROP NOT NULL;
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS funding_usdt DOUBLE PRECISION;
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS entry_fees_usdt DOUBLE PRECISION;
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS exit_fees_usdt DOUBLE PRECISION;
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS fee_source_a TEXT DEFAULT 'missing';
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS fee_source_b TEXT DEFAULT 'missing';
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS funding_source TEXT DEFAULT 'missing';
ALTER TABLE closed_trades ADD COLUMN IF NOT EXISTS unwind_cost_usdt DOUBLE PRECISION;
ALTER TABLE closed_trades ALTER COLUMN unwind_cost_usdt DROP DEFAULT;

-- Clean up any legacy duplicate records before enforcing unique index
DELETE FROM closed_trades a USING closed_trades b
WHERE a.id < b.id
  AND a.base_asset = b.base_asset
  AND a.opened_at_ms = b.opened_at_ms
  AND a.opened_at_ms IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_closed_trades_asset_opened ON closed_trades (base_asset, opened_at_ms) WHERE opened_at_ms IS NOT NULL;

ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS min_profit_usdt DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS max_loss_usdt DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS allow_loss_on_hold BOOLEAN;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS funding_flip_confirm_samples INTEGER;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS funding_flip_confirm_window_ms BIGINT;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS emergency_max_hold_days DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS max_leg_drawdown_pct DOUBLE PRECISION;
ALTER TABLE runtime_settings ADD COLUMN IF NOT EXISTS max_open_positions INTEGER;

UPDATE runtime_settings
SET min_profit_usdt = COALESCE(min_profit_usdt, 0.0),
    max_loss_usdt = COALESCE(max_loss_usdt, 0.05),
    allow_loss_on_hold = COALESCE(allow_loss_on_hold, FALSE),
    emergency_max_hold_days = COALESCE(emergency_max_hold_days, 14.0),
    max_leg_drawdown_pct = COALESCE(max_leg_drawdown_pct, 0.60),
    max_open_positions = COALESCE(max_open_positions, 3);
UPDATE runtime_settings
SET funding_flip_confirm_samples = COALESCE(funding_flip_confirm_samples, 3),
    funding_flip_confirm_window_ms = COALESCE(funding_flip_confirm_window_ms, 300000);




-- Directional Trading v1 uses an independent position model; do not overload
-- active_positions, whose primary key and leg_a/leg_b shape are arbitrage-specific.
CREATE TABLE IF NOT EXISTS directional_positions (
    position_id TEXT PRIMARY KEY,
    parent_position_id TEXT REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    risk_group_id TEXT NOT NULL,
    strategy_type TEXT NOT NULL CHECK (strategy_type IN ('SPOT_LONG', 'FUTURES_SHORT')),
    exchange TEXT NOT NULL,
    market_type TEXT NOT NULL CHECK (market_type IN ('spot', 'linear_perpetual')),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    status TEXT NOT NULL CHECK (status IN (
        'SCANNING', 'SIGNAL_VALIDATED', 'RISK_APPROVED', 'ENTRY_PENDING',
        'POSITION_OPEN', 'PROTECTION_PENDING', 'PROTECTED', 'PARTIAL_EXIT',
        'TRAILING', 'EXIT_PENDING', 'EMERGENCY_EXIT', 'CLOSED'
    )),
    entry_price NUMERIC,
    initial_sl NUMERIC,
    current_sl NUMERIC,
    tp1_price NUMERIC,
    tp2_price NUMERIC,
    atr_1h_snapshot NUMERIC,
    regime_4h_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk_budget_usdt NUMERIC NOT NULL CHECK (risk_budget_usdt >= 0),
    reserved_risk_usdt NUMERIC NOT NULL DEFAULT 0 CHECK (reserved_risk_usdt >= 0),
    quantity NUMERIC NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    pre_entry_base_balance NUMERIC,
    notional_usdt NUMERIC NOT NULL DEFAULT 0 CHECK (notional_usdt >= 0),
    realized_pnl_usdt NUMERIC,
    unrealized_pnl_usdt NUMERIC,
    exchange_stop_order_id TEXT,
    protection_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (protection_status IN ('PENDING', 'VERIFIED', 'FAILED', 'NOT_REQUIRED')),
    trailing_active BOOLEAN NOT NULL DEFAULT FALSE,
    tp1_hit BOOLEAN NOT NULL DEFAULT FALSE,
    last_exit_price NUMERIC,
    entry_fee_usdt NUMERIC NOT NULL DEFAULT 0,
    exit_fee_usdt NUMERIC NOT NULL DEFAULT 0,
    funding_usdt NUMERIC NOT NULL DEFAULT 0,
    entry_fee_in_realized BOOLEAN NOT NULL DEFAULT FALSE,
    pnl_status TEXT NOT NULL DEFAULT 'INCOMPLETE'
        CHECK (pnl_status IN ('VERIFIED', 'ESTIMATED', 'INCOMPLETE')),
    exit_reason TEXT,
    opened_at_ms BIGINT,
    closed_at_ms BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (parent_position_id IS NULL OR parent_position_id <> position_id)
);

ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS pre_entry_base_balance NUMERIC;
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS tp1_hit BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS last_exit_price NUMERIC;
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS entry_fee_usdt NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS exit_fee_usdt NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS funding_usdt NUMERIC NOT NULL DEFAULT 0;
-- Legacy rows stored realized PnL before the entry fee; new closes include it.
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS entry_fee_in_realized BOOLEAN NOT NULL DEFAULT FALSE;

-- Keep the durable lifecycle constraint aligned with PositionState.CANCELLED.
ALTER TABLE directional_positions
    DROP CONSTRAINT IF EXISTS directional_positions_status_check;
ALTER TABLE directional_positions
    ADD CONSTRAINT directional_positions_status_check CHECK (status IN (
        'SCANNING', 'SIGNAL_VALIDATED', 'RISK_APPROVED', 'ENTRY_PENDING',
        'POSITION_OPEN', 'PROTECTION_PENDING', 'PROTECTED', 'PARTIAL_EXIT',
        'TRAILING', 'EXIT_PENDING', 'EMERGENCY_EXIT', 'CLOSED', 'CANCELLED'
    ));
ALTER TABLE directional_positions ADD COLUMN IF NOT EXISTS pnl_status TEXT NOT NULL DEFAULT 'INCOMPLETE';
ALTER TABLE directional_positions
    DROP CONSTRAINT IF EXISTS directional_positions_status_check;
ALTER TABLE directional_positions
    ADD CONSTRAINT directional_positions_status_check CHECK (status IN (
        'SCANNING', 'SIGNAL_VALIDATED', 'RISK_APPROVED', 'ENTRY_PENDING',
        'POSITION_OPEN', 'PROTECTION_PENDING', 'PROTECTED', 'PARTIAL_EXIT',
        'TRAILING', 'EXIT_PENDING', 'EMERGENCY_EXIT', 'CLOSED', 'CANCELLED'
    ));

CREATE INDEX IF NOT EXISTS idx_directional_positions_status
    ON directional_positions (status);
CREATE INDEX IF NOT EXISTS idx_directional_positions_risk_group
    ON directional_positions (risk_group_id);
CREATE INDEX IF NOT EXISTS idx_directional_positions_parent
    ON directional_positions (parent_position_id);

CREATE TABLE IF NOT EXISTS directional_position_events (
    event_id BIGSERIAL PRIMARY KEY,
    position_id TEXT NOT NULL REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_directional_events_position_created
    ON directional_position_events (position_id, created_at);

CREATE TABLE IF NOT EXISTS directional_orders (
    order_record_id BIGSERIAL PRIMARY KEY,
    position_id TEXT NOT NULL REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    exchange TEXT NOT NULL,
    exchange_order_id TEXT,
    client_order_id TEXT,
    order_role TEXT NOT NULL CHECK (order_role IN ('ENTRY', 'STOP_LOSS', 'TP1', 'TP2', 'TRAILING_STOP', 'EXIT', 'EMERGENCY_EXIT')),
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    order_type TEXT NOT NULL,
    requested_qty NUMERIC NOT NULL CHECK (requested_qty >= 0),
    filled_qty NUMERIC NOT NULL DEFAULT 0 CHECK (filled_qty >= 0),
    reduce_only BOOLEAN NOT NULL DEFAULT FALSE,
    trigger_price NUMERIC,
    status TEXT NOT NULL,
    raw_response JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_directional_orders_exchange_order
    ON directional_orders (exchange, exchange_order_id)
    WHERE exchange_order_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_directional_orders_client_order
    ON directional_orders (exchange, client_order_id)
    WHERE client_order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_directional_orders_position
    ON directional_orders (position_id, created_at);


-- Atomic parent/child risk reservations and one shared directional allocation cap.
CREATE TABLE IF NOT EXISTS directional_pnl_events (
    exchange_order_id TEXT PRIMARY KEY,
    position_id TEXT NOT NULL REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    utc_date DATE NOT NULL,
    gross_pnl_usdt NUMERIC NOT NULL,
    fee_usdt NUMERIC NOT NULL DEFAULT 0,
    funding_usdt NUMERIC NOT NULL DEFAULT 0,
    net_pnl_usdt NUMERIC NOT NULL,
    pnl_status TEXT NOT NULL DEFAULT 'INCOMPLETE'
        CHECK (pnl_status IN ('VERIFIED', 'ESTIMATED', 'INCOMPLETE')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS directional_feature_snapshots (
    position_id TEXT PRIMARY KEY REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_directional_feature_snapshots_symbol
    ON directional_feature_snapshots ((snapshot->>'exchange'), (snapshot->>'symbol'));

CREATE TABLE IF NOT EXISTS directional_daily_pnl (
    utc_date DATE PRIMARY KEY,
    realized_pnl_usdt NUMERIC NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS directional_risk_groups (
    risk_group_id TEXT PRIMARY KEY,
    budget_usdt NUMERIC NOT NULL CHECK (budget_usdt > 0),
    reserved_risk_usdt NUMERIC NOT NULL DEFAULT 0 CHECK (reserved_risk_usdt >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS directional_risk_reservations (
    position_id TEXT PRIMARY KEY REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    risk_group_id TEXT NOT NULL REFERENCES directional_risk_groups(risk_group_id) ON DELETE RESTRICT,
    reserved_risk_usdt NUMERIC NOT NULL CHECK (reserved_risk_usdt > 0),
    released_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS directional_portfolio_allocation (
    singleton_id SMALLINT PRIMARY KEY CHECK (singleton_id = 1),
    cap_usdt NUMERIC NOT NULL CHECK (cap_usdt > 0),
    allocated_notional_usdt NUMERIC NOT NULL DEFAULT 0 CHECK (allocated_notional_usdt >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO directional_portfolio_allocation (singleton_id, cap_usdt, allocated_notional_usdt)
VALUES (1, 50, 0)
ON CONFLICT (singleton_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS directional_allocation_reservations (
    position_id TEXT PRIMARY KEY REFERENCES directional_positions(position_id) ON DELETE RESTRICT,
    notional_usdt NUMERIC NOT NULL CHECK (notional_usdt > 0),
    released_at TIMESTAMPTZ
);
