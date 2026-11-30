"""
Unit tests for Paper Trading Engine & WEEX Execution Adapter.
"""
import pytest
from src.core.models import Candle, DataQualityStatus
from src.strategies.models import (
    TradeSignal, SignalDirection, SignalCategory, SignalState,
    ScoreBreakdown, EntryMethod
)
from src.execution.paper_engine import PaperTradingEngine
from src.execution.weex_execution import WeexExecutionAdapter
from src.execution.models import PositionStatus


@pytest.fixture
def sample_long_signal():
    breakdown = ScoreBreakdown(total_score=85.0, category=SignalCategory.STRONG)
    return TradeSignal(
        id="sig_exec_test_1",
        strategy_name="SweepReversal",
        symbol="BTC/USDT:USDT",
        timeframe="5m",
        direction=SignalDirection.LONG,
        state=SignalState.CONFIRMED,
        timestamp=1700000000000,
        datetime="2026-11-25T00:00:00Z",
        current_price=90000.0,
        score=breakdown,
        entry_method=EntryMethod.MARKET_CONFIRMATION,
        proposed_entry=90000.0,
        stop_loss=89000.0,
        tp1=91000.0,
        tp2=92000.0,
        tp3=93000.0,
        risk_reward_tp2=2.0,
        atr=500.0,
        position_size_usd=9000.0,
        confirmations=["Low sweep"]
    )


def test_paper_engine_open_position(sample_long_signal):
    engine = PaperTradingEngine(initial_capital_usd=10000.0)
    pos = engine.open_position_from_signal(sample_long_signal)

    assert pos is not None
    assert pos.status == PositionStatus.OPEN
    assert pos.direction == SignalDirection.LONG
    assert len(engine.open_positions) == 1
    # Check that fee was deducted
    assert engine.capital < 10000.0


def test_paper_engine_tp1_and_breakeven(sample_long_signal):
    engine = PaperTradingEngine(initial_capital_usd=10000.0)
    pos = engine.open_position_from_signal(sample_long_signal)
    initial_contracts = pos.initial_contracts
    initial_sl = pos.stop_loss

    # Candle reaches TP1 ($91,000)
    tp1_candle = Candle(
        symbol="BTC/USDT:USDT", exchange="weex", timeframe="5m",
        timestamp=1700000300000, datetime="",
        open=90500.0, high=91200.0, low=90400.0, close=91100.0,
        volume=10.0, quote_volume=None, is_closed=True, quality_status=DataQualityStatus.VALID
    )
    engine.update_positions(tp1_candle)

    assert pos.tp1_hit is True
    # 33% closed
    assert pos.remaining_contracts < initial_contracts
    # SL moved to Breakeven
    assert pos.stop_loss == pos.entry_price
    assert pos.stop_loss > initial_sl
    assert pos.status == PositionStatus.PARTIALLY_CLOSED


def test_paper_engine_stop_loss(sample_long_signal):
    engine = PaperTradingEngine(initial_capital_usd=10000.0)
    pos = engine.open_position_from_signal(sample_long_signal)

    # Candle hits stop loss ($89,000)
    stop_candle = Candle(
        symbol="BTC/USDT:USDT", exchange="weex", timeframe="5m",
        timestamp=1700000300000, datetime="",
        open=89500.0, high=89600.0, low=88800.0, close=88900.0,
        volume=10.0, quote_volume=None, is_closed=True, quality_status=DataQualityStatus.VALID
    )
    engine.update_positions(stop_candle)

    assert len(engine.open_positions) == 0
    assert len(engine.closed_positions) == 1
    assert engine.closed_positions[0].status == PositionStatus.CLOSED
    assert engine.closed_positions[0].exit_reason == "STOP_LOSS"
    assert engine.closed_positions[0].realized_pnl_usd < 0


def test_weex_execution_adapter_safety_mode(sample_long_signal):
    adapter = WeexExecutionAdapter()
    assert adapter.check_authorization() is False

    # Placing order while unauthorized returns SIMULATED_SUCCESS and blocks live exchange calls
    res = adapter.execute_signal(sample_long_signal)
    assert res["status"] == "SIMULATED_SUCCESS"
    assert "Live trading disabled" in res["note"]

    # Emergency kill switch operates safely in simulation mode
    kill_res = adapter.emergency_kill_switch()
    assert kill_res["status"] == "SUCCESS"

    # update_stop_loss and close_position operate safely in simulation mode
    sl_res = adapter.update_stop_loss("BTC/USDT:USDT", 0.0005, sample_long_signal.direction, 61000.0)
    assert sl_res["status"] == "SIMULATED_SUCCESS"

    close_res = adapter.close_position("BTC/USDT:USDT", 0.0005, sample_long_signal.direction)
    assert close_res["status"] == "SIMULATED_SUCCESS"

    # cancel_symbol_orders operates safely in simulation mode
    cancel_res = adapter.cancel_symbol_orders("BTC/USDT:USDT")
    assert cancel_res["status"] == "SIMULATED_SUCCESS"

    # get_open_positions returns empty dict in simulation mode
    positions = adapter.get_open_positions()
    assert positions == {}


def test_weex_open_positions_normalization():
    from unittest.mock import MagicMock
    adapter = WeexExecutionAdapter()
    adapter.live_trading_enabled = True
    adapter.client = MagicMock()
    adapter.client.fetch_positions.return_value = [
        {"symbol": "BTC/USDT:USDT", "contracts": -2.0, "info": {"symbol": "BTCUSDT"}},
        {"symbol": "ETH/USDT:USDT", "contracts": 1.5, "info": {"symbol": "ETHUSDT"}}
    ]

    open_pos = adapter.get_open_positions()
    assert open_pos is not None
    # Verify negative contracts (shorts) are recognized
    assert open_pos["BTC/USDT:USDT"] == 2.0
    assert open_pos["BTC/USDT"] == 2.0
    assert open_pos["BTCUSDT"] == 2.0
    # Verify longs are recognized
    assert open_pos["ETH/USDT:USDT"] == 1.5
    assert open_pos["ETHUSDT"] == 1.5




def test_weex_execute_signal_places_sl_tp_and_flattens_on_sl_failure(monkeypatch):
    from unittest.mock import MagicMock
    from src.execution.weex_execution import WeexExecutionAdapter
    import src.execution.weex_execution as mod
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "true")
    ad = WeexExecutionAdapter(api_key="k", secret="s", passphrase="p")
    ad.client = MagicMock()
    ad.client.create_order.return_value = {"id": "1", "average": 101.0}
    ad.client.create_stop_loss_order.return_value = {"id": "sl"}
    ad.client.create_take_profit_order.return_value = {"id": "tp"}
    sig = MagicMock()
    sig.symbol = "BTC/USDT:USDT"; sig.contracts = 1; sig.id = "x"
    sig.direction = mod.SignalDirection.LONG
    sig.proposed_entry = 100.0; sig.stop_loss = 99.0
    sig.tp1 = 101.0; sig.tp2 = 102.0; sig.tp3 = 103.0
    res = ad.execute_signal(sig)
    assert res["status"] == "EXECUTED"
    assert res["stop_loss"] == 100.0 and res["tp3"] == 104.0  # re-anchored to fill 101
    assert res["sl_order_id"] == "sl" and res["tp_order_id"] == "tp"

    # SL failure -> position flattened, reported FAILED
    ad.client.create_order.reset_mock()
    ad.client.create_order.return_value = {"id": "2", "average": 100.0}
    ad.client.create_stop_loss_order.side_effect = Exception("rejected")
    res = ad.execute_signal(sig)
    assert res["status"] == "FAILED"
    assert ad.client.create_order.call_count == 2  # entry + reduceOnly flatten
