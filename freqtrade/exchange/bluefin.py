"""Bluefin exchange subclass"""

import logging
from copy import deepcopy
from datetime import datetime
from typing import Any

import ccxt

from freqtrade.constants import BidAsk, BuySell, EntryExit
from freqtrade.enums import MarginMode, TradingMode
from freqtrade.exceptions import ExchangeError
from freqtrade.exchange import Exchange
from freqtrade.exchange.exchange_types import CcxtOrder, FtHas, Ticker
from freqtrade.util.datetime_helpers import dt_from_ts


logger = logging.getLogger(__name__)


class Bluefin(Exchange):
    """Bluefin exchange class.
    Contains adjustments needed for Freqtrade to work with this exchange.

    Bluefin is a Sui-based DEX with USDC-settled linear perps only (no spot).
    Architecturally similar to Hyperliquid: wallet auth (Sui Ed25519),
    leverage set per-order, order average price reconstructed from trades.
    """

    _ft_has: FtHas = {
        "ohlcv_has_history": False,
        "l2_limit_range": [20],
        "trades_has_history": False,
        "tickers_have_bid_ask": False,
        "stoploss_on_exchange": False,
        "exchange_has_overrides": {"fetchTrades": False},
        "marketOrderRequiresPrice": True,
        "download_data_parallel_quick": False,
        "ws_enabled": False,
    }
    _ft_has_futures: FtHas = {
        "stoploss_on_exchange": True,
        "stoploss_order_types": {"limit": "limit"},
        "stoploss_blocks_assets": False,
        "stop_price_prop": "stopPrice",
        "funding_fee_candle_limit": 500,
        "uses_leverage_tiers": True,
        "mark_ohlcv_price": "futures",
    }

    _supported_trading_mode_margin_pairs: list[tuple[TradingMode, MarginMode]] = [
        (TradingMode.FUTURES, MarginMode.ISOLATED),
        (TradingMode.FUTURES, MarginMode.CROSS),
    ]

    def _init_ccxt(
        self, exchange_config: dict[str, Any], sync: bool, ccxt_kwargs: dict[str, Any]
    ) -> ccxt.Exchange:
        api = super()._init_ccxt(exchange_config, sync, ccxt_kwargs)
        if exchange_config.get("sandbox", False):
            api.set_sandbox_mode(True)
            logger.info("Bluefin sandbox mode enabled (staging URLs)")
        return api

    def _lev_prep(self, pair: str, leverage: float, side: BuySell, accept_fail: bool = False):
        if self.trading_mode != TradingMode.SPOT:
            self.set_margin_mode(pair, self.margin_mode, params={"leverage": int(leverage)})

    def _get_rate_from_ticker(
        self, side: EntryExit, ticker: Ticker, conf_strategy: dict, price_side: BidAsk
    ) -> float | None:
        rate = super()._get_rate_from_ticker(side, ticker, conf_strategy, price_side)
        if rate is None and ticker.get("last"):
            logger.info("Bluefin: %s unavailable, falling back to last price", price_side)
            return ticker["last"]
        return rate

    def _adjust_order_average(self, order: dict) -> dict:
        """
        Bluefin's fetchOrder reconstructs filled orders from trades but may not
        populate `average` in all cases. Fetch trades and compute weighted average.
        """
        if (
            order["average"] is None
            and order["status"] in ("canceled", "closed")
            and order["filled"] > 0
        ):
            trades = self.get_trades_for_order(
                order["id"], order["symbol"], since=dt_from_ts(order["timestamp"])
            )
            if trades:
                total_amount = sum(t["amount"] for t in trades)
                order["average"] = (
                    sum(t["price"] * t["amount"] for t in trades) / total_amount
                    if total_amount
                    else None
                )
        return order

    def fetch_order(self, order_id: str, pair: str, params: dict | None = None) -> CcxtOrder:
        order = super().fetch_order(order_id, pair, params)
        order = self._adjust_order_average(order)
        self._log_exchange_response("fetch_order2", order)
        return order

    def fetch_orders(
        self, pair: str, since: datetime, params: dict | None = None
    ) -> list[CcxtOrder]:
        orders = super().fetch_orders(pair, since, params)
        for idx, order in enumerate(deepcopy(orders)):
            orders[idx] = self._adjust_order_average(order)
        self._log_exchange_response("fetch_orders2", orders)
        return orders

    def get_funding_fees(
        self, pair: str, amount: float, is_short: bool, open_date: datetime
    ) -> float:
        """
        Bluefin has fetchFundingRateHistory but not fetchFundingHistory.
        Calculate funding fees from rate history and mark prices.
        """
        if self.trading_mode == TradingMode.FUTURES:
            try:
                return self._fetch_and_calculate_funding_fees(pair, amount, is_short, open_date)
            except ExchangeError:
                logger.warning(f"Could not update funding fees for {pair}.")
        return 0.0
