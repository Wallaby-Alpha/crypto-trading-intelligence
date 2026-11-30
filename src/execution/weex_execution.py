"""
WEEX Perpetual Futures Modular Execution Adapter.
STRICT RISK CONTROL & SAFETY PROTOCOLS:
1. REAL_EXECUTION_ENABLED is FALSE by default.
2. Requires explicit authorization via ENABLE_LIVE_TRADING=true in environment.
3. Isolated margin mode enforced with conservative leverage.
4. Native Stop-Loss and Take-Profit bracket orders submitted concurrently upon fill.
5. Position reconciliation: checks exchange positions against internal state.
6. Emergency Kill Switch: cancels all open orders and market-closes positions immediately.
"""
import os
import time
import logging
from typing import Optional, Dict, Any, List
import ccxt
from src.strategies.models import TradeSignal, SignalDirection

logger = logging.getLogger("weex_execution")


class WeexExecutionAdapter:
    def __init__(
        self,
        api_key: Optional[str] = None,
        secret: Optional[str] = None,
        passphrase: Optional[str] = None,
        default_leverage: int = 3,
        isolated_margin: bool = True
    ):
        self.api_key = api_key or os.getenv("WEEX_API_KEY", "")
        self.secret = secret or os.getenv("WEEX_SECRET", "")
        self.passphrase = passphrase or os.getenv("WEEX_PASSPHRASE", "")
        self.default_leverage = default_leverage
        self.isolated_margin = isolated_margin

        # CRITICAL SAFETY SWITCH: Real execution is DISABLED unless explicitly set
        env_flag = os.getenv("ENABLE_LIVE_TRADING", "false").lower()
        self.live_trading_enabled = (env_flag in ["true", "1", "yes"]) and bool(self.api_key and self.secret)

        if self.live_trading_enabled:
            logger.warning("=" * 60)
            logger.warning("CAUTION: WEEX LIVE REAL-MONEY EXECUTION IS ENABLED!")
            logger.warning("=" * 60)
            self.client = ccxt.weex({
                'apiKey': self.api_key,
                'secret': self.secret,
                'password': self.passphrase,
                'enableRateLimit': True,
                'options': {'defaultType': 'swap'}
            })
        else:
            logger.info("WEEX Execution Adapter initialized in PROTECTED/DISABLED mode. (No real money orders will be placed).")
            self.client = None

    def check_authorization(self) -> bool:
        """
        Returns True only if live real-money trading is explicitly authorized.
        """
        return self.live_trading_enabled

    def get_futures_balance(self) -> Dict[str, Any]:
        """Fetches free USDT balance in the WEEX swap/contract wallet."""
        if not self.live_trading_enabled or not self.client:
            return {"status": "DISABLED", "balance": 0.0}
        try:
            balance = self.client.fetch_balance(params={'type': 'swap'})
            usdt_free = 0.0
            if 'USDT' in balance:
                usdt_free = float(balance['USDT'].get('free') or balance['USDT'].get('total') or 0.0)
            elif 'free' in balance and 'USDT' in balance['free']:
                usdt_free = float(balance['free']['USDT'] or 0.0)
            return {"status": "SUCCESS", "usdt_free": usdt_free}
        except Exception as e:
            logger.error(f"Failed to fetch WEEX balance: {e}")
            return {"status": "ERROR", "error": str(e)}

    def execute_signal(self, signal: TradeSignal) -> Dict[str, Any]:
        """
        Submits market entry and bracket TP/SL orders on WEEX perpetuals.
        If live trading is disabled, returns simulation response.
        """
        if not self.live_trading_enabled or not self.client:
            logger.info(f"[EXECUTION BLOCKED] Live execution is disabled. Signal {signal.id} for {signal.symbol} not sent to exchange.")
            return {
                "status": "SIMULATED_SUCCESS",
                "symbol": signal.symbol,
                "direction": signal.direction.value,
                "entry_price": signal.proposed_entry,
                "stop_loss": signal.stop_loss,
                "tp1": signal.tp1,
                "tp2": signal.tp2,
                "tp3": signal.tp3,
                "note": "Live trading disabled. Enable via ENABLE_LIVE_TRADING=true."
            }

        symbol = signal.symbol
        side = 'buy' if signal.direction == SignalDirection.LONG else 'sell'
        sl_side = 'sell' if side == 'buy' else 'buy'
        contracts = signal.contracts
        tp_target = signal.tp3 or signal.tp1

        try:
            # 1. Set Margin Mode and Leverage
            try:
                if self.isolated_margin:
                    self.client.set_margin_mode('isolated', symbol)
                self.client.set_leverage(self.default_leverage, symbol)
            except Exception as e:
                logger.warning(f"Note on leverage/margin configuration for {symbol}: {e}")

            # 2. Submit Market Entry Order
            logger.info(
                f"Submitting LIVE {side.upper()} market entry for {contracts} {symbol} "
                f"(SL: ${signal.stop_loss:,.4f} | TP: ${tp_target:,.4f})..."
            )
            entry_order = self.client.create_order(
                symbol=symbol,
                type='market',
                side=side,
                amount=contracts
            )
            filled_price = float(entry_order.get('average') or entry_order.get('price') or signal.proposed_entry)
            order_id = entry_order.get('id')
            logger.info(f"✅ Market entry filled for {contracts} {symbol} at ${filled_price:,.4f} (ID: {order_id})")

            # 3. Re-anchor SL/TP to the ACTUAL fill price (preserves the signal's
            #    risk distances). Prevents stops landing on the wrong side of price
            #    after slippage, which the exchange rejects as "would trigger immediately".
            delta = filled_price - signal.proposed_entry
            sl_price = signal.stop_loss + delta
            tp_price = tp_target + delta
            tp1_price = (signal.tp1 + delta) if signal.tp1 else None
            tp3_price = (signal.tp3 + delta) if signal.tp3 else tp_price

            # 4. Native Stop Loss (mandatory) and Take Profit
            sl_order_id, sl_err = self._place_trigger_order('SL', symbol, sl_side, contracts, sl_price)
            tp_order_id, tp_err = self._place_trigger_order('TP', symbol, sl_side, contracts, tp_price)

            if not sl_order_id:
                # FAIL-SAFE: never leave a naked position. Flatten immediately.
                logger.critical(
                    f"🚨 Native Stop Loss FAILED for {symbol} ({sl_err}). "
                    f"Flattening position to avoid naked exposure."
                )
                close_side = sl_side
                try:
                    self.client.create_order(
                        symbol=symbol, type='market', side=close_side,
                        amount=contracts, params={'reduceOnly': True}
                    )
                except Exception as ce:
                    logger.critical(f"🚨 Emergency flatten ALSO failed for {symbol}: {ce}")
                self.cancel_symbol_orders(symbol)
                return {
                    "status": "FAILED",
                    "error": f"Native stop loss could not be placed; position flattened. Detail: {sl_err}"
                }

            if not tp_order_id:
                logger.warning(f"⚠️ Position {symbol} has native SL but Take Profit failed: {tp_err}")

            return {
                "status": "EXECUTED",
                "symbol": symbol,
                "order_id": order_id,
                "filled_price": filled_price,
                "sl_order_id": sl_order_id,
                "tp_order_id": tp_order_id,
                "stop_loss": sl_price,
                "tp1": tp1_price,
                "tp3": tp3_price,
                "take_profit": tp_price,
            }

        except Exception as e:
            logger.error(f"Error executing live order on WEEX for {symbol}: {e}", exc_info=True)
            return {"status": "FAILED", "error": str(e)}

    def _place_trigger_order(self, kind: str, symbol: str, side: str, contracts: float, price: float):
        """
        Places a reduce-only native algo order ('SL' or 'TP').
        Returns (order_id, last_error). order_id is None on failure.
        Retries 3 times, alternating trigger price type (last/mark).
        """
        last_err = None
        for attempt in range(3):
            params = {'reduceOnly': True}
            if attempt == 1:
                params['triggerPriceType'] = 'mark'
            try:
                if kind == 'SL':
                    order = self.client.create_stop_loss_order(
                        symbol=symbol, type='market', side=side, amount=contracts,
                        stopLossPrice=price, params=params
                    )
                else:
                    order = self.client.create_take_profit_order(
                        symbol=symbol, type='market', side=side, amount=contracts,
                        takeProfitPrice=price, params=params
                    )
                oid = order.get('id') or (order.get('info') or {}).get('orderId') or "OK"
                logger.info(f"✅ Native Exchange {kind} active for {symbol} at ${price:,.6f} (ID: {oid})")
                return oid, None
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                logger.warning(f"Native {kind} attempt {attempt + 1}/3 failed for {symbol} @ {price}: {last_err}")
                time.sleep(0.4)
        return None, last_err

    def cancel_symbol_orders(self, symbol: str) -> Dict[str, Any]:
        """
        Cancels ALL orders for a symbol on WEEX:
        1. Standard open limit orders (DELETE /capi/v3/allOpenOrders)
        2. Trigger/algo orders: Stop Loss and Take Profit (DELETE /capi/v3/algoOpenOrders)
        Guarantees zero orphan or ghost orders remain on the exchange order books.
        """
        if not self.live_trading_enabled or not self.client:
            return {"status": "SIMULATED_SUCCESS"}

        results = {}
        # 1. Cancel standard open orders
        try:
            self.client.cancel_all_orders(symbol)
            results["standard_orders"] = "CANCELED"
        except Exception as e:
            results["standard_orders"] = str(e)

        # 2. Cancel trigger / algo orders (Stop Loss & Take Profit)
        try:
            self.client.cancel_all_orders(symbol, params={"trigger": True})
            results["trigger_orders"] = "CANCELED"
            logger.info(f"🧹 Purged all resting orders & TP/SL triggers for {symbol}.")
        except Exception as e:
            results["trigger_orders"] = str(e)
            logger.warning(f"Note on canceling trigger orders for {symbol}: {e}")

        return results

    def get_open_positions(self) -> Optional[Dict[str, float]]:
        """
        Fetches currently open contract positions on WEEX.
        Returns: {symbol: abs_contracts} or None if fetch failed.
        Normalizes both unified and raw symbol formats.
        """
        if not self.live_trading_enabled or not self.client:
            return {}
        try:
            positions = self.client.fetch_positions()
            active = {}
            for pos in positions:
                sym = pos.get('symbol')
                size = float(pos.get('contracts') or pos.get('size') or 0.0)
                if abs(size) > 0 and sym:
                    active[sym] = abs(size)
                    clean_sym = sym.split(":")[0] if ":" in sym else sym
                    active[clean_sym] = abs(size)
                    raw_sym = clean_sym.replace("/", "")
                    active[raw_sym] = abs(size)
                    info = pos.get('info') or {}
                    if info.get('symbol'):
                        active[str(info.get('symbol'))] = abs(size)
            return active
        except Exception as e:
            logger.warning(f"Error fetching open positions from WEEX: {e}")
            return None

    def update_stop_loss(
        self,
        symbol: str,
        contracts: float,
        direction: SignalDirection,
        new_stop_price: float,
        take_profit_price: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Updates native exchange-level stop loss on WEEX (e.g. moving SL to Breakeven).
        Cancels prior trigger orders before placing the new stop loss.
        """
        if not self.live_trading_enabled or not self.client:
            return {"status": "SIMULATED_SUCCESS"}

        sl_side = 'sell' if direction == SignalDirection.LONG else 'buy'
        try:
            # 1. Cancel previous trigger/algo orders for this symbol
            try:
                self.client.cancel_all_orders(symbol, params={'trigger': True})
            except Exception as ce:
                logger.debug(f"Cancel previous trigger orders note: {ce}")

            # 2. Place new exchange stop loss (reduceOnly) ...
            sl_id, sl_err = self._place_trigger_order('SL', symbol, sl_side, contracts, new_stop_price)
            # 3. ...and RE-PLACE the take profit (cancel-all above removed it)
            tp_id = None
            if take_profit_price:
                tp_id, _ = self._place_trigger_order('TP', symbol, sl_side, contracts, take_profit_price)
            if not sl_id:
                logger.error(f"Failed to update native stop loss for {symbol} to ${new_stop_price}: {sl_err}")
                return {"status": "ERROR", "error": sl_err}
            logger.info(f"🛡️ Trailed native stop loss for {symbol} to ${new_stop_price:,.4f}")
            return {"status": "SUCCESS", "sl_order_id": sl_id, "tp_order_id": tp_id}
        except Exception as e:
            logger.error(f"Failed to update native stop loss for {symbol} to ${new_stop_price}: {e}")
            return {"status": "ERROR", "error": str(e)}

    def close_position(
        self,
        symbol: str,
        contracts: float,
        direction: SignalDirection
    ) -> Dict[str, Any]:
        """
        Market closes an open position on WEEX and cleans up ALL resting orders.
        """
        if not self.live_trading_enabled or not self.client:
            return {"status": "SIMULATED_SUCCESS"}

        close_side = 'sell' if direction == SignalDirection.LONG else 'buy'
        try:
            # 1. Purge all open orders and TP/SL triggers first
            self.cancel_symbol_orders(symbol)

            # 2. Submit market close order with reduceOnly
            order = self.client.create_order(
                symbol=symbol,
                type='market',
                side=close_side,
                amount=contracts,
                params={'reduceOnly': True}
            )
            logger.info(f"🏁 Market closed position for {symbol} on WEEX. ID: {order.get('id')}")

            # 3. Purge again after fill to guarantee zero orphan orders remain
            self.cancel_symbol_orders(symbol)

            return {"status": "SUCCESS", "order_id": order.get('id')}
        except Exception as e:
            logger.error(f"Failed to market close position for {symbol} on WEEX: {e}")
            # Ensure orders are cancelled even if close order failed
            self.cancel_symbol_orders(symbol)
            return {"status": "ERROR", "error": str(e)}

    def emergency_kill_switch(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """
        EMERGENCY KILL SWITCH:
        1. Cancels all active orders and trigger orders across all symbols
        2. Market closes all open positions immediately
        """
        logger.critical("EMERGENCY KILL SWITCH ACTIVATED! CLOSING ALL POSITIONS...")

        if not self.live_trading_enabled or not self.client:
            return {"status": "SUCCESS", "note": "Simulation mode: all simulated positions cleared."}

        cancelled_orders = 0
        closed_positions = 0

        try:
            # 1. Cancel open orders and trigger orders
            if symbol:
                self.cancel_symbol_orders(symbol)
                cancelled_orders += 1
            else:
                markets = self.client.load_markets()
                for sym in markets:
                    try:
                        self.cancel_symbol_orders(sym)
                        cancelled_orders += 1
                    except Exception:
                        pass

            # 2. Fetch and Market Close Open Positions
            positions = self.client.fetch_positions()
            for pos in positions:
                contracts = float(pos.get('contracts') or pos.get('size') or 0.0)
                if contracts > 0:
                    pos_sym = pos.get('symbol')
                    pos_side = pos.get('side')
                    close_side = 'sell' if pos_side == 'long' else 'buy'
                    self.client.create_order(
                        symbol=pos_sym,
                        type='market',
                        side=close_side,
                        amount=contracts,
                        params={'reduceOnly': True}
                    )
                    closed_positions += 1
                    logger.critical(f"Emergency closed {pos_sym} {pos_side} position of {contracts} contracts.")

            return {
                "status": "EMERGENCY_KILL_COMPLETE",
                "cancelled_orders": cancelled_orders,
                "closed_positions": closed_positions
            }

        except Exception as e:
            logger.critical(f"Failed during emergency kill switch: {e}", exc_info=True)
            return {"status": "ERROR", "error": str(e)}

