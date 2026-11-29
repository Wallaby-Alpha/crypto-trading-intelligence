"""
Unit tests for RiskGovernor, ActiveLivePosition, and Live Bot Execution.
"""
import pytest
from src.bot.risk_governor import RiskGovernor
from src.bot.live_bot import ActiveLivePosition
from src.strategies.models import SignalDirection


def test_risk_governor_sizing_and_notional():
    governor = RiskGovernor(trade_margin_usd=15.0, default_leverage=2, max_open_positions=2)
    
    # 1. BTC with contractSize = 0.0001
    btc_meta = {
        "contractSize": 0.0001,
        "precision": {"amount": 0.0001},
        "limits": {"amount": {"min": 0.0001}}
    }
    contracts, notional = governor.calculate_position_size("BTC/USDT:USDT", price=60000.0, market_meta=btc_meta)
    # $15 margin * 2x leverage = $30 target notional -> 0.0005 BTC = $30.00
    assert contracts == 0.0005
    assert 25.0 <= notional <= 45.0

    # 2. DOGE with contractSize = 100.0
    doge_meta = {
        "contractSize": 100.0,
        "precision": {"amount": 100.0},
        "limits": {"amount": {"min": 100.0}}
    }
    contracts, notional = governor.calculate_position_size("DOGE/USDT:USDT", price=0.06, market_meta=doge_meta)
    # $30 / 0.06 = 500 DOGE -> 500.0 DOGE = $30.00
    assert contracts == 500.0
    assert 25.0 <= notional <= 45.0

    # 3. Safety cap: If min order size would cost $500, it must reject (0.0, 0.0)
    huge_min_meta = {
        "contractSize": 1.0,
        "precision": {"amount": 1.0},
        "limits": {"amount": {"min": 10.0}}
    }
    contracts, notional = governor.calculate_position_size("EXPENSIVE/USDT", price=50.0, market_meta=huge_min_meta)
    # 10 * $50 = $500 >> $45 max allowable
    assert contracts == 0.0
    assert notional == 0.0


def test_risk_governor_max_positions_cap():
    governor = RiskGovernor(max_open_positions=2)

    # 0 positions -> OK
    ok, reason = governor.can_open_position(0)
    assert ok is True

    # 1 position -> OK
    ok, reason = governor.can_open_position(1)
    assert ok is True

    # 2 positions -> Reached cap
    ok, reason = governor.can_open_position(2)
    assert ok is False
    assert "Maximum concurrent positions" in reason


def test_risk_governor_circuit_breaker():
    governor = RiskGovernor(max_daily_loss_usd=25.0)

    # Small loss
    governor.record_trade_result(-10.0)
    assert governor.circuit_breaker_tripped is False
    ok, _ = governor.can_open_position(0)
    assert ok is True

    # Another loss exceeding $25 threshold
    governor.record_trade_result(-20.0)
    assert governor.circuit_breaker_tripped is True
    ok, reason = governor.can_open_position(0)
    assert ok is False
    assert "Daily loss limit reached" in reason


def test_active_position_breakeven_logic():
    pos = ActiveLivePosition(
        symbol="SOL/USDT:USDT",
        direction=SignalDirection.LONG,
        entry_price=150.0,
        stop_loss=147.0,
        tp1=153.0,
        tp2=156.0,
        tp3=159.0,
        contracts=1.0,
        notional_usd=150.0
    )

    assert pos.tp1_hit is False
    assert pos.stop_loss == 147.0

    # Price crosses TP1 ($153.0) -> simulate breakeven update
    curr_price = 153.5
    if curr_price >= pos.tp1:
        pos.tp1_hit = True
        pos.stop_loss = pos.entry_price

    assert pos.tp1_hit is True
    assert pos.stop_loss == 150.0  # Stop Loss is now locked at entry (risk free)


@pytest.mark.asyncio
async def test_live_bot_scan_symbol_pipeline():
    from unittest.mock import MagicMock
    from src.bot.live_bot import LiveTradingBot
    from src.core.models import Candle, DataQualityStatus

    bot = LiveTradingBot()

    # Generate 50 dummy candles
    dummy_candles = []
    base_ts = 1700000000000
    for i in range(50):
        dummy_candles.append(Candle(
            symbol="BTC/USDT:USDT",
            exchange="weex",
            timeframe="15m",
            timestamp=base_ts + i * 900000,
            datetime=f"2026-11-26T00:{i:02d}:00Z",
            open=90000.0 + i * 10,
            high=90050.0 + i * 10,
            low=89950.0 + i * 10,
            close=90020.0 + i * 10,
            volume=10.0 + i,
            quote_volume=None,
            is_closed=True,
            quality_status=DataQualityStatus.VALID
        ))

    bot.weex_data.fetch_ohlcv = MagicMock(return_value=dummy_candles)
    bot.calculate_htf_trend = MagicMock(return_value="BULLISH")
    bot.telegram.send_message = MagicMock(return_value=True)

    # Ensure scan_symbol completes without any AttributeError or TypeError
    await bot.scan_symbol("BTC/USDT:USDT")


@pytest.mark.asyncio
async def test_strict_htf_bias_filtering():
    from unittest.mock import MagicMock
    from src.bot.live_bot import LiveTradingBot
    from src.strategies.models import TradeSignal, SignalDirection, SignalState, EntryMethod, ScoreBreakdown, SignalCategory

    bot = LiveTradingBot()
    bot.strict_htf_bias = True

    # Dummy qualified signal
    score = ScoreBreakdown(total_score=80.0, category=SignalCategory.STRONG)
    long_signal = TradeSignal(
        id="TEST-LONG", strategy_name="Trend Pullback Sweep", symbol="BTC/USDT:USDT",
        timeframe="15m", direction=SignalDirection.LONG, state=SignalState.CONFIRMED,
        timestamp=1700000000000, datetime="", current_price=60000.0, score=score,
        entry_method=EntryMethod.LIMIT_SWEPT_LEVEL, proposed_entry=60000.0,
        stop_loss=59800.0, tp1=60200.0, tp2=60400.0, tp3=60600.0,
        risk_reward_tp2=2.0, atr=100.0, position_size_usd=15.0, contracts=0.0002
    )

    bot.coordinator.evaluate_bundle = MagicMock(return_value=[long_signal])
    bot.event_engine.analyze_candle = MagicMock(return_value=MagicMock())
    bot.weex_exec.execute_signal = MagicMock()
    
    from src.core.models import Candle, DataQualityStatus
    test_candles = [
        Candle(
            symbol="BTC/USDT:USDT", exchange="weex", timeframe="15m",
            timestamp=1700000000000 + i * 900000, datetime="",
            open=60000.0, high=60050.0, low=59950.0, close=60000.0,
            volume=10.0, is_closed=True, quality_status=DataQualityStatus.VALID
        )
        for i in range(40)
    ]
    bot.weex_data.fetch_ohlcv = MagicMock(return_value=test_candles)

    # 1. 1H is BEARISH -> Long setup MUST be blocked!
    bot.calculate_htf_trend = MagicMock(return_value="BEARISH")
    await bot.scan_symbol("BTC/USDT:USDT")
    assert "BTC/USDT:USDT" not in bot.active_positions
    bot.weex_exec.execute_signal.assert_not_called()

    # 2. 1H is NEUTRAL -> Long setup MUST be blocked!
    bot.calculate_htf_trend = MagicMock(return_value="NEUTRAL")
    await bot.scan_symbol("BTC/USDT:USDT")
    assert "BTC/USDT:USDT" not in bot.active_positions
    bot.weex_exec.execute_signal.assert_not_called()

    # 3. 1H is BULLISH -> Long setup is allowed to execute!
    bot.calculate_htf_trend = MagicMock(return_value="BULLISH")
    bot.weex_exec.execute_signal.return_value = {"status": "EXECUTED", "order_id": "123", "filled_price": 60000.0}
    bot.telegram.send_message = MagicMock(return_value=True)
    await bot.scan_symbol("BTC/USDT:USDT")
    assert "BTC/USDT:USDT" in bot.active_positions
    bot.weex_exec.execute_signal.assert_called_once()


