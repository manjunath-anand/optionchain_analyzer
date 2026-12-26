from __future__ import annotations

import math
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from .instruments import Instrument

_FEED_FIELDS = {
    "tk": "instrument_token",
    "ltp": "last_traded_price",
    "oi": "open_interest",
    "v": "volume",
    "ltq": "last_traded_quantity",
    "bp": "buy_price",
    "sp": "sell_price",
    "bq": "buy_quantity",
    "sq": "sell_quantity",
    "op": "open",
    "h": "high",
    "lo": "low",
    "c": "close",
    "ltt": "last_traded_time",
    "e": "exchange_segment",
    "ts": "trading_symbol",
}


def normalize_tick(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    for short, long in _FEED_FIELDS.items():
        if short in row:
            result[long] = row[short]
    return result


def _float(value: Any) -> float | None:
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _d1_d2(spot: float, strike: float, years: float, rate: float, volatility: float) -> tuple[float, float]:
    d1 = (math.log(spot / strike) + (rate + volatility * volatility / 2) * years) / (
        volatility * math.sqrt(years)
    )
    return d1, d1 - volatility * math.sqrt(years)


def black_scholes_price(
    spot: float, strike: float, years: float, rate: float, volatility: float, option_type: str
) -> float:
    d1, d2 = _d1_d2(spot, strike, years, rate, volatility)
    discount = math.exp(-rate * years)
    if option_type == "CE":
        return spot * normal_cdf(d1) - strike * discount * normal_cdf(d2)
    return strike * discount * normal_cdf(-d2) - spot * normal_cdf(-d1)


def option_greeks(
    spot: float, strike: float, years: float, rate: float, volatility: float, option_type: str
) -> dict[str, float]:
    d1, d2 = _d1_d2(spot, strike, years, rate, volatility)
    density = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    sign = 1 if option_type == "CE" else -1
    delta = normal_cdf(d1) if sign == 1 else normal_cdf(d1) - 1
    gamma = density / (spot * volatility * math.sqrt(years))
    theta = (
        -(spot * density * volatility) / (2 * math.sqrt(years))
        - sign * rate * strike * math.exp(-rate * years) * normal_cdf(sign * d2)
    ) / 365
    vega = spot * density * math.sqrt(years) / 100
    return {"delta": delta, "gamma": gamma, "theta_per_day": theta, "vega_per_1pct": vega}


def implied_volatility(
    premium: float, spot: float, strike: float, years: float, rate: float, option_type: str
) -> float | None:
    if premium <= 0 or spot <= 0 or strike <= 0 or years <= 0:
        return None
    low, high = 1e-4, 5.0
    low_price = black_scholes_price(spot, strike, years, rate, low, option_type)
    high_price = black_scholes_price(spot, strike, years, rate, high, option_type)
    if premium < low_price or premium > high_price:
        return None
    for _ in range(80):
        middle = (low + high) / 2
        theoretical = black_scholes_price(spot, strike, years, rate, middle, option_type)
        if abs(theoretical - premium) < 1e-5:
            return middle
        if theoretical < premium:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def option_flow(option_type: str, oi_change: float, premium_change: float, underlying_change: float) -> dict[str, str]:
    if oi_change > 0 and premium_change > 0:
        activity = "long_build_up"
    elif oi_change > 0 and premium_change < 0:
        activity = "writing_or_short_build_up"
    elif oi_change < 0 and premium_change > 0:
        activity = "short_covering"
    elif oi_change < 0 and premium_change < 0:
        activity = "long_unwinding"
    else:
        activity = "mixed_or_unchanged"

    if option_type == "CE":
        confirmation = "confirmed" if underlying_change > 0 and premium_change > 0 else "not_confirmed"
    else:
        confirmation = "confirmed" if underlying_change < 0 and premium_change > 0 else "not_confirmed"
    return {"activity": activity, "underlying_confirmation": confirmation}


class UnderlyingState:
    def __init__(self, history_bars: int):
        self.bars: deque[dict[str, float]] = deque(maxlen=max(30, history_bars + 5))
        self.current_bar: dict[str, Any] | None = None
        self.last_volume: float | None = None
        self.last_price: float | None = None
        self.vwap_numerator = 0.0
        self.vwap_volume = 0.0

    def update(self, tick: dict[str, Any]) -> None:
        price = _float(tick.get("last_traded_price"))
        if price is None or price <= 0:
            return
        now = datetime.now(timezone.utc)
        minute = now.replace(second=0, microsecond=0)
        volume = _float(tick.get("volume"))
        volume_delta = max(0.0, volume - self.last_volume) if volume is not None and self.last_volume is not None else 0.0
        if volume is not None:
            self.last_volume = volume
        if volume_delta:
            self.vwap_numerator += price * volume_delta
            self.vwap_volume += volume_delta

        if self.current_bar is None or self.current_bar["minute"] != minute:
            if self.current_bar is not None:
                self.bars.append(self.current_bar)
            self.current_bar = {"minute": minute, "open": price, "high": price, "low": price, "close": price}
        else:
            self.current_bar["high"] = max(self.current_bar["high"], price)
            self.current_bar["low"] = min(self.current_bar["low"], price)
            self.current_bar["close"] = price
        self.last_price = price

    def summary(self, history_bars: int) -> dict[str, Any]:
        bars = list(self.bars) + ([self.current_bar] if self.current_bar else [])
        atr: float | None = None
        if len(bars) >= 2:
            true_ranges = []
            for index in range(1, len(bars)):
                bar, previous = bars[index], bars[index - 1]
                true_ranges.append(
                    max(
                        bar["high"] - bar["low"],
                        abs(bar["high"] - previous["close"]),
                        abs(bar["low"] - previous["close"]),
                    )
                )
            recent = true_ranges[-history_bars:]
            if len(recent) == history_bars:
                atr = sum(recent) / history_bars
        closes = [bar["close"] for bar in bars]
        momentum = None
        if len(closes) >= 2 and closes[-2]:
            momentum = (closes[-1] / closes[-2] - 1) * 100
        return {
            "last_price": self.last_price,
            "vwap": self.vwap_numerator / self.vwap_volume if self.vwap_volume else None,
            "atr": atr,
            "atr_period": history_bars,
            "momentum_percent_1m": momentum,
            "bars_available": len(bars),
        }


class OptionAnalyzer:
    def __init__(self, instruments: list[Instrument], risk_free_rate: float, history_bars: int):
        self.instruments = {item.token: item for item in instruments}
        self.risk_free_rate = risk_free_rate
        self.history_bars = history_bars
        self.latest: dict[str, dict[str, Any]] = {}
        self.previous: dict[str, dict[str, Any]] = {}
        self.underlying_state: dict[str, UnderlyingState] = defaultdict(
            lambda: UnderlyingState(self.history_bars)
        )
        self.spot_prices: dict[str, float] = {}

    def process(self, row: dict[str, Any]) -> dict[str, Any] | None:
        tick = normalize_tick(row)
        token = str(tick.get("instrument_token", ""))
        instrument = self.instruments.get(token)
        if instrument is None:
            return None
        tick["instrument_token"] = token
        tick["received_at"] = datetime.now(timezone.utc).isoformat()
        tick["instrument_kind"] = instrument.kind
        tick["underlying"] = instrument.underlying
        tick["trading_symbol"] = instrument.trading_symbol
        if instrument.expiry:
            tick["expiry"] = instrument.expiry.isoformat()
        if instrument.strike is not None:
            tick["strike"] = instrument.strike
        if instrument.option_type:
            tick["option_type"] = instrument.option_type
        self.previous[token] = self.latest.get(token, {})
        self.latest[token] = tick

        if instrument.kind == "spot":
            self.underlying_state[instrument.underlying].update(tick)
            price = _float(tick.get("last_traded_price"))
            if price:
                self.spot_prices[instrument.underlying] = price
        if instrument.kind == "benchmark":
            return None
        return self.snapshot(instrument.underlying)

    def snapshot(self, underlying: str) -> dict[str, Any]:
        spot_instrument = next(
            (item for item in self.instruments.values() if item.kind == "spot" and item.underlying == underlying),
            None,
        )
        spot_tick = self.latest.get(spot_instrument.token, {}) if spot_instrument else {}
        spot = _float(spot_tick.get("last_traded_price"))
        previous_spot = _float(self.previous.get(spot_instrument.token, {}).get("last_traded_price")) if spot_instrument else None
        underlying_change = (
            spot - previous_spot
            if spot is not None and previous_spot is not None
            else None
        )
        future_instrument = next(
            (item for item in self.instruments.values() if item.kind == "future" and item.underlying == underlying),
            None,
        )
        future_tick = self.latest.get(future_instrument.token, {}) if future_instrument else {}
        previous_future = self.previous.get(future_instrument.token, {}) if future_instrument else {}
        future_price = _float(future_tick.get("last_traded_price"))
        previous_future_price = _float(previous_future.get("last_traded_price"))
        future_oi = _float(future_tick.get("open_interest"))
        previous_future_oi = _float(previous_future.get("open_interest"))
        benchmark_instrument = next(
            (item for item in self.instruments.values() if item.kind == "benchmark"),
            None,
        )
        benchmark_tick = self.latest.get(benchmark_instrument.token, {}) if benchmark_instrument else {}
        previous_benchmark = self.previous.get(benchmark_instrument.token, {}) if benchmark_instrument else {}
        benchmark_price = _float(benchmark_tick.get("last_traded_price"))
        previous_benchmark_price = _float(previous_benchmark.get("last_traded_price"))
        options = [
            item for item in self.instruments.values()
            if item.kind == "option" and item.underlying == underlying and item.token in self.latest
        ]
        call_oi = sum(_float(self.latest[item.token].get("open_interest")) or 0 for item in options if item.option_type == "CE")
        put_oi = sum(_float(self.latest[item.token].get("open_interest")) or 0 for item in options if item.option_type == "PE")
        concentration: dict[str, dict[str, float]] = {"CE": {}, "PE": {}}
        chain = []
        for item in options:
            tick = self.latest[item.token]
            prior = self.previous.get(item.token, {})
            premium = _float(tick.get("last_traded_price"))
            oi = _float(tick.get("open_interest"))
            oi_change = (oi - _float(prior.get("open_interest"))) if oi is not None and _float(prior.get("open_interest")) is not None else None
            premium_change = (premium - _float(prior.get("last_traded_price"))) if premium is not None and _float(prior.get("last_traded_price")) is not None else None
            if oi is not None and item.option_type:
                concentration[item.option_type][str(item.strike)] = oi
            bid = _float(tick.get("buy_price"))
            ask = _float(tick.get("sell_price"))
            spread_percent = ((ask - bid) / ((ask + bid) / 2) * 100) if bid and ask and ask >= bid else None
            volume = _float(tick.get("volume"))
            liquidity = (
                "unknown"
                if spread_percent is None or volume is None
                else "good"
                if spread_percent <= 1.0 and volume > 0
                else "thin"
            )
            years = max((item.expiry - datetime.now().date()).days / 365, 1 / 365) if item.expiry else 0
            iv = (
                implied_volatility(premium, spot, item.strike or 0, years, self.risk_free_rate, item.option_type or "CE")
                if premium and spot and item.strike and item.option_type
                else None
            )
            greeks = (
                option_greeks(spot, item.strike or 0, years, self.risk_free_rate, iv, item.option_type or "CE")
                if iv and spot and item.strike
                else None
            )
            flow = option_flow(
                item.option_type or "CE",
                oi_change or 0,
                premium_change or 0,
                underlying_change or 0,
            )
            chain.append(
                {
                    "symbol": item.trading_symbol,
                    "expiry": item.expiry.isoformat() if item.expiry else None,
                    "option_type": item.option_type,
                    "strike": item.strike,
                    "premium": premium,
                    "premium_change": premium_change,
                    "premium_direction": "rising" if (premium_change or 0) > 0 else "falling" if (premium_change or 0) < 0 else "unchanged",
                    "open_interest": oi,
                    "oi_change": oi_change,
                    "oi_concentration_percent": (oi / (call_oi if item.option_type == "CE" else put_oi) * 100)
                    if oi is not None and (call_oi if item.option_type == "CE" else put_oi)
                    else None,
                    "volume": volume,
                    "bid": bid,
                    "ask": ask,
                    "spread_percent": spread_percent,
                    "liquidity": liquidity,
                    "iv_percent": iv * 100 if iv is not None else None,
                    "greeks": greeks,
                    **flow,
                }
            )
        put_support = max(
            (item for item in options if item.option_type == "PE" and _float(self.latest[item.token].get("open_interest")) is not None),
            key=lambda item: _float(self.latest[item.token].get("open_interest")) or 0,
            default=None,
        )
        call_resistance = max(
            (item for item in options if item.option_type == "CE" and _float(self.latest[item.token].get("open_interest")) is not None),
            key=lambda item: _float(self.latest[item.token].get("open_interest")) or 0,
            default=None,
        )
        state = self.underlying_state[underlying]
        def oi_level(item: Instrument, field_name: str) -> dict[str, Any]:
            current_oi = _float(self.latest[item.token].get("open_interest"))
            previous_oi = _float(self.previous.get(item.token, {}).get("open_interest"))
            return {
                "strike": item.strike,
                field_name: current_oi,
                "change": current_oi - previous_oi if current_oi is not None and previous_oi is not None else None,
                "strengthening": current_oi > previous_oi if current_oi is not None and previous_oi is not None else None,
                "status": (
                    "strengthening" if current_oi > previous_oi else "weakening" if current_oi < previous_oi else "stable"
                )
                if current_oi is not None and previous_oi is not None
                else "insufficient_data",
            }

        return {
            "underlying": underlying,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "underlying_price": spot,
            "underlying_change": underlying_change,
            "underlying_volume": _float(spot_tick.get("volume")),
            "price_action": state.summary(self.history_bars),
            "futures": {
                "symbol": future_instrument.trading_symbol if future_instrument else None,
                "expiry": future_instrument.expiry.isoformat()
                if future_instrument and future_instrument.expiry
                else None,
                "price": future_price,
                "price_change": future_price - previous_future_price
                if future_price is not None and previous_future_price is not None
                else None,
                "open_interest": future_oi,
                "oi_change": future_oi - previous_future_oi
                if future_oi is not None and previous_future_oi is not None
                else None,
                "volume": _float(future_tick.get("volume")),
            },
            "market_direction": {
                "symbol": benchmark_instrument.trading_symbol if benchmark_instrument else None,
                "price": benchmark_price,
                "change": benchmark_price - previous_benchmark_price
                if benchmark_price is not None and previous_benchmark_price is not None
                else None,
                "change_percent": (
                    (benchmark_price / previous_benchmark_price - 1) * 100
                    if benchmark_price is not None and previous_benchmark_price
                    else None
                ),
            },
            "oi_summary": {"call_oi": call_oi, "put_oi": put_oi, "put_call_oi_ratio": put_oi / call_oi if call_oi else None},
            "support_resistance": {
                "support": oi_level(put_support, "put_oi") if put_support else None,
                "resistance": oi_level(call_resistance, "call_oi") if call_resistance else None,
            },
            "options": sorted(chain, key=lambda row: (row["strike"] or 0, row["option_type"] or "")),
        }
