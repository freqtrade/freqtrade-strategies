from datetime import datetime
import json
import logging
from typing import Any
import urllib.request

import numpy as np
import pandas as pd
import talib.abstract as ta

from freqtrade.strategy import (
    BooleanParameter,
    DecimalParameter,
    IntParameter,
    IStrategy,
)

logger = logging.getLogger(__name__)


class OiSkewFundingCarryStrategy(IStrategy):
    """
    Open-Interest Skew & Hourly Funding Carry Basis Strategy (Perpetual Futures).

    Concept:
    Perpetual futures venues frequently develop directional open-interest (OI) crowding
    where one side pays elevated hourly funding while venues with OI-balancing fee tiers
    incentivize counter-skew liquidity.

    Dual Operating Modes:
    1. Offline Backtesting / Hyperopt (Default, `enable_ours_pyth_skew_feed = False`):
       Uses a 100% deterministic, zero-network rolling volume-weighted return Z-score
       (`crowd_skew_z`) combined with RSI and ATR filters to model contrarian crowding
       reversion and funding carry normalization on historical candle data.
    2. Live / Dry-Run Cross-Venue Delta-Hedge Telemetry (`enable_ours_pyth_skew_feed = True`):
       Polls the keyless OpenAPI 3.1 `list_markets` endpoint on OURS (`ours.meme`, BNB Chain
       Pyth perpetuals across 11 feeds: BTC, ETH, XAU, XAG, BNB, SOL, XRP, DOGE, HYPE, TRX, PYTH)
       during `bot_loop_start` to align Freqtrade's CEX perpetual leg as the delta-neutral hedge
       against 0.02% (2 bps) minority-side OI-balancing entries (0% profit haircut).

    Reference cross-venue 2-bps OI-balancing starter kit (TypeScript / Python / Hummingbot):
    https://github.com/muranwirebaugh-cmyk/ours-mcp/tree/main/examples/market-maker-oi-arb-starter
    """

    INTERFACE_VERSION = 3

    timeframe = "15m"
    can_short = True
    process_only_new_candles = True
    startup_candle_count = 48

    minimal_roi = {
        "0": 0.018,
        "60": 0.009,
        "180": 0.004,
    }
    stoploss = -0.05

    use_exit_signal = True
    exit_profit_only = False

    # Strategy parameters
    skew_window = IntParameter(24, 96, default=48, space="buy", optimize=True)
    skew_zscore_threshold = DecimalParameter(1.0, 2.5, default=1.5, decimals=2, space="buy", optimize=True)
    rsi_long_max = IntParameter(30, 48, default=42, space="buy", optimize=True)
    rsi_short_min = IntParameter(52, 70, default=58, space="sell", optimize=True)

    # Optional live/dry-run cross-venue OI skew telemetry
    enable_ours_pyth_skew_feed = BooleanParameter(default=False, space="buy", optimize=False)
    min_venue_oi_skew_pct = 10.0
    min_venue_pool_usdc = 10000.0
    ours_api_base_url = "https://devapi.ours.meme"

    _last_skew_poll_ts: float = 0.0
    _live_hedge_bias: dict[str, str] = {}

    def bot_loop_start(self, current_time: datetime, **kwargs: Any) -> None:
        """
        Optional Dry-Run / Live telemetry hook. Never runs during backtesting or hyperopt.
        """
        if not self.enable_ours_pyth_skew_feed.value:
            return
        if not self.dp or getattr(self.dp.runmode, "value", "") not in ("dry_run", "live"):
            return

        now_ts = current_time.timestamp()
        if now_ts - self._last_skew_poll_ts < 60.0:
            return
        self._last_skew_poll_ts = now_ts

        try:
            url = f"{self.ours_api_base_url.rstrip('/')}/api/agent/tools/list_markets"
            payload = json.dumps(
                {
                    "coinMargined": False,
                    "sort": "vol24h",
                    "order": "desc",
                    "limit": 50,
                    "officialOnly": False,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                body = json.loads(resp.read().decode("utf-8"))

            markets = (body.get("data") or {}).get("markets") or []
            bias_map: dict[str, tuple[float, str]] = {}
            for m in markets:
                pool = float(m.get("pool") or 0.0)
                oi = float(m.get("oi") or 0.0)
                long_pct = float(m.get("longPct") or 50.0)
                skew = abs(long_pct - 50.0)
                under = str(m.get("under") or "").upper()
                if not under or pool < self.min_venue_pool_usdc or oi <= 0 or skew < self.min_venue_oi_skew_pct:
                    continue

                # If on-chain venue is crowded long (>50%), desk shorts on-chain at 2 bps
                # and hedges LONG on the Freqtrade CEX perpetual leg (and vice versa).
                cex_hedge_side = "long" if long_pct > 50.0 else "short"
                prev = bias_map.get(under)
                if prev is None or skew > prev[0]:
                    bias_map[under] = (skew, cex_hedge_side)

            self._live_hedge_bias = {k: v[1] for k, v in bias_map.items()}
        except Exception as exc:
            logger.debug("Optional OI-skew telemetry poll skipped: %s", exc)

    def populate_indicators(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["atr"] = ta.ATR(dataframe, timeperiod=14)
        dataframe["ema_fast"] = ta.EMA(dataframe, timeperiod=12)
        dataframe["ema_slow"] = ta.EMA(dataframe, timeperiod=48)

        # Signed volume-weighted return flow as an offline proxy for directional OI crowding
        win = int(self.skew_window.value)
        ret = dataframe["close"].pct_change().fillna(0.0)
        vol_norm = dataframe["volume"] / dataframe["volume"].rolling(win, min_periods=1).mean().replace(0, np.nan)
        signed_flow = (ret * vol_norm.fillna(1.0)).rolling(win, min_periods=8).sum()
        flow_mean = signed_flow.rolling(win, min_periods=8).mean()
        flow_std = signed_flow.rolling(win, min_periods=8).std().replace(0, np.nan)
        dataframe["crowd_skew_z"] = ((signed_flow - flow_mean) / flow_std).fillna(0.0)

        return dataframe

    def populate_entry_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        pair = str(metadata.get("pair") or "")
        base_asset = pair.split("/")[0].split("-")[0].upper()
        live_bias = self._live_hedge_bias.get(base_asset) if self.enable_ours_pyth_skew_feed.value else None
        z_thresh = float(self.skew_zscore_threshold.value)

        long_cond = (
            (dataframe["volume"] > 0)
            & (dataframe["crowd_skew_z"] <= -z_thresh)
            & (dataframe["rsi"] <= int(self.rsi_long_max.value))
        )
        short_cond = (
            (dataframe["volume"] > 0)
            & (dataframe["crowd_skew_z"] >= z_thresh)
            & (dataframe["rsi"] >= int(self.rsi_short_min.value))
        )

        if live_bias == "long":
            long_cond = (dataframe["volume"] > 0) & (dataframe["rsi"] < 65)
            short_cond = dataframe["volume"] < 0
        elif live_bias == "short":
            short_cond = (dataframe["volume"] > 0) & (dataframe["rsi"] > 35)
            long_cond = dataframe["volume"] < 0

        dataframe.loc[long_cond, ["enter_long", "enter_tag"]] = (1, "oi_skew_carry_long")
        dataframe.loc[short_cond, ["enter_short", "enter_tag"]] = (1, "oi_skew_carry_short")
        return dataframe

    def populate_exit_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        # Exit once directional crowding mean-reverts across equilibrium (z-score = 0)
        dataframe.loc[
            (dataframe["volume"] > 0) & (dataframe["crowd_skew_z"] >= 0.15),
            ["exit_long", "exit_tag"],
        ] = (1, "skew_normalized_exit_long")

        dataframe.loc[
            (dataframe["volume"] > 0) & (dataframe["crowd_skew_z"] <= -0.15),
            ["exit_short", "exit_tag"],
        ] = (1, "skew_normalized_exit_short")
        return dataframe
