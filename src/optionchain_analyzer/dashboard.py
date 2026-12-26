from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import streamlit as st

from optionchain_analyzer.config import load_settings
from optionchain_analyzer.dashboard_data import load_dashboard_data


def _number(value: Any, digits: int = 2) -> str:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{parsed:,.{digits}f}" if math.isfinite(parsed) else "—"


def _realized_volatility(ticks: list[dict[str, Any]]) -> tuple[float | None, int]:
    minute_prices: dict[datetime, float] = {}
    for tick in ticks:
        if tick["instrument_kind"] != "spot":
            continue
        price = tick.get("last_traded_price")
        timestamp = datetime.fromisoformat(tick["received_at"])
        if isinstance(price, (int, float)) and price > 0:
            minute_prices[timestamp.replace(second=0, microsecond=0)] = float(price)
    ordered = sorted(minute_prices.items())
    returns = [
        math.log(price / previous_price)
        for (timestamp, price), (previous_timestamp, previous_price) in zip(
            ordered[1:], ordered
        )
        if (timestamp - previous_timestamp) == timedelta(minutes=1)
        and price > 0
        and previous_price > 0
    ]
    if len(returns) < 30:
        return None, len(returns)
    annualized = math.sqrt(sum(value * value for value in returns) / len(returns) * 252 * 375)
    return annualized * 100, len(returns)


def _option_frame(
    snapshot: dict[str, Any], history: dict[str, dict[str, Any]]
) -> pd.DataFrame:
    rows = []
    for option in snapshot.get("options", []):
        observations = history.get(option.get("symbol"), {})
        first = observations.get("first") or {}
        last = observations.get("last") or {}
        first_oi = first.get("open_interest")
        last_oi = last.get("open_interest")
        rows.append(
            {
                **option,
                "oi_change_window": (
                    last_oi - first_oi
                    if isinstance(last_oi, (int, float))
                    and isinstance(first_oi, (int, float))
                    else None
                ),
                "premium_change_window": (
                    last.get("premium") - first.get("premium")
                    if isinstance(last.get("premium"), (int, float))
                    and isinstance(first.get("premium"), (int, float))
                    else None
                ),
            }
        )
    return pd.DataFrame(rows)


def _minute_market_frame(ticks: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for tick in ticks:
        if tick["instrument_kind"] != "spot":
            continue
        rows.append(
            {
                "time": pd.Timestamp(tick["received_at"]).floor("min"),
                "price": tick.get("last_traded_price"),
                "volume": tick.get("volume"),
            }
        )
    if not rows:
        return pd.DataFrame(columns=["time", "price", "volume_delta"])
    frame = pd.DataFrame(rows).dropna(subset=["price"]).sort_values("time")
    frame = frame.groupby("time", as_index=False).last()
    volume = pd.to_numeric(frame["volume"], errors="coerce")
    change = volume.diff()
    frame["volume_delta"] = change.where(change >= 0, volume).fillna(0)
    return frame


def _market_change(
    ticks: list[dict[str, Any]], kind: str, field: str
) -> tuple[float | None, float | None, float | None]:
    matching = [
        tick
        for tick in ticks
        if tick["instrument_kind"] == kind
        and isinstance(tick.get(field), (int, float))
    ]
    if not matching:
        return None, None, None
    first = float(matching[0][field])
    latest = float(matching[-1][field])
    change = latest - first
    percent = change / first * 100 if first else None
    return latest, change, percent


def _render_charts(
    snapshot: dict[str, Any],
    options: pd.DataFrame,
    market_ticks: list[dict[str, Any]],
) -> None:
    market = _minute_market_frame(market_ticks)
    chart_col, change_col = st.columns(2)
    with chart_col:
        with st.container(border=True):
            st.subheader("Underlying price and volume")
            if len(market) > 1:
                source = market[["time", "price", "volume_delta"]].reset_index(drop=True)
                st.echarts_chart(
                    {
                        "tooltip": {"trigger": "axis"},
                        "legend": {},
                        "dataset": {"source": source},
                        "xAxis": {"type": "time"},
                        "yAxis": [{"type": "value", "name": "Price"}, {"type": "value", "name": "Volume"}],
                        "series": [
                            {
                                "type": "line",
                                "name": "Price",
                                "showSymbol": False,
                                "encode": {"x": "time", "y": "price"},
                            },
                            {
                                "type": "bar",
                                "name": "Volume",
                                "yAxisIndex": 1,
                                "encode": {"x": "time", "y": "volume_delta"},
                            },
                        ],
                    },
                    height=320,
                    alt="Underlying price and traded volume by minute",
                )
            else:
                st.info("Price and volume history will appear after more spot ticks arrive.")

    with change_col:
        with st.container(border=True):
            st.subheader("Change in OI by strike")
            if not options.empty and {"strike", "option_type", "oi_change_window"}.issubset(options.columns):
                changes = options.pivot_table(
                    index="strike",
                    columns="option_type",
                    values="oi_change_window",
                    aggfunc="first",
                ).reset_index()
                changes.columns.name = None
                if "CE" not in changes:
                    changes["CE"] = None
                if "PE" not in changes:
                    changes["PE"] = None
                changes["strike"] = changes["strike"].map(_number)
                st.echarts_chart(
                    {
                        "tooltip": {"trigger": "axis"},
                        "legend": {},
                        "dataset": {"source": changes[["strike", "CE", "PE"]]},
                        "xAxis": {"type": "category", "name": "Strike"},
                        "yAxis": {"type": "value", "name": "OI change"},
                        "series": [
                            {"type": "bar", "name": "Calls", "encode": {"x": "strike", "y": "CE"}},
                            {"type": "bar", "name": "Puts", "encode": {"x": "strike", "y": "PE"}},
                        ],
                    },
                    height=320,
                    alt="Call and put open-interest changes by strike for the selected period",
                )
            else:
                st.info("Option-chain history will appear after snapshots are collected.")

    with st.container(border=True):
        st.subheader("Implied volatility by strike")
        if not options.empty and {"strike", "option_type", "iv_percent"}.issubset(options.columns):
            iv = options.pivot_table(
                index="strike",
                columns="option_type",
                values="iv_percent",
                aggfunc="first",
            ).reset_index()
            iv.columns.name = None
            if "CE" not in iv:
                iv["CE"] = None
            if "PE" not in iv:
                iv["PE"] = None
            st.echarts_chart(
                {
                    "tooltip": {"trigger": "axis"},
                    "legend": {},
                    "dataset": {"source": iv[["strike", "CE", "PE"]]},
                    "xAxis": {"type": "category", "name": "Strike"},
                    "yAxis": {"type": "value", "name": "IV (%)"},
                    "series": [
                        {"type": "line", "name": "Calls", "showSymbol": False, "encode": {"x": "strike", "y": "CE"}},
                        {"type": "line", "name": "Puts", "showSymbol": False, "encode": {"x": "strike", "y": "PE"}},
                    ],
                },
                height=300,
                alt="Implied volatility across call and put strikes",
            )
        else:
            st.info("Implied volatility is unavailable until usable option prices arrive.")


def _render_chain(options: pd.DataFrame) -> None:
    st.subheader("Option chain and positioning")
    if options.empty:
        st.info("No option-chain snapshot is available yet.")
        return
    columns = [
        "strike",
        "option_type",
        "premium",
        "premium_change",
        "premium_change_window",
        "premium_direction",
        "open_interest",
        "oi_change",
        "oi_change_window",
        "volume",
        "spread_percent",
        "liquidity",
        "iv_percent",
        "activity",
        "underlying_confirmation",
    ]
    visible = options[[column for column in columns if column in options]].copy()
    st.dataframe(
        visible,
        hide_index=True,
        height=480,
        alt="Current option premiums, positioning changes, volatility, and liquidity by strike",
        column_config={
            "strike": st.column_config.NumberColumn("Strike", format="%.2f"),
            "premium": st.column_config.NumberColumn("Premium", format="%.2f"),
            "premium_change": st.column_config.NumberColumn("Premium change (last tick)", format="%.2f"),
            "premium_change_window": st.column_config.NumberColumn("Premium change (period)", format="%.2f"),
            "open_interest": st.column_config.NumberColumn("Open interest", format="localized"),
            "oi_change": st.column_config.NumberColumn("OI change (last tick)", format="localized"),
            "oi_change_window": st.column_config.NumberColumn("OI change (period)", format="localized"),
            "spread_percent": st.column_config.NumberColumn("Bid-ask spread (%)", format="%.2f%%"),
            "iv_percent": st.column_config.NumberColumn("IV (%)", format="%.2f%%"),
        },
    )


@st.fragment(run_every="10s")
def _render_dashboard(
    underlying: str,
    benchmark_symbol: str,
    database_path: str,
    window: timedelta,
    period_label: str,
    liquid_only: bool,
) -> None:
    since = datetime.now(timezone.utc) - window
    try:
        data = load_dashboard_data(database_path, underlying, benchmark_symbol, since)
    except FileNotFoundError as exc:
        st.warning(str(exc))
        st.info("Start the market-data collector to create the database and populate live panels.")
        return

    snapshot = data["latest_snapshot"]
    if not snapshot:
        st.info("No option-chain snapshots are available yet. Start the collector during market hours.")
        return
    snapshot_time = (
        datetime.fromisoformat(snapshot["timestamp"]).astimezone(timezone.utc)
        if snapshot.get("timestamp")
        else None
    )
    if snapshot_time and datetime.now(timezone.utc) - snapshot_time > timedelta(seconds=60):
        st.warning(f"Latest option-chain snapshot is stale: {snapshot_time.strftime('%H:%M:%S UTC')}.")

    if not data["instrument_metadata_available"]:
        st.warning("This database predates instrument metadata. Restart the collector to enable futures and market-index history.")
    all_options = _option_frame(snapshot, data["option_history"])
    options = all_options
    if liquid_only and "liquidity" in options:
        options = options[options["liquidity"] == "good"]
    ticks = data["market_ticks"]
    expiries = (
        sorted(options["expiry"].dropna().unique())
        if "expiry" in options
        else []
    )
    price_action = snapshot.get("price_action", {})
    underlying_price = snapshot.get("underlying_price")
    vwap = price_action.get("vwap")
    vol, return_count = _realized_volatility(ticks)
    future_price, future_change, _ = _market_change(ticks, "future", "last_traded_price")
    future_oi, future_oi_change, _ = _market_change(ticks, "future", "open_interest")
    benchmark_price, benchmark_change, benchmark_percent = _market_change(
        ticks, "benchmark", "last_traded_price"
    )
    benchmark_ticks = [tick for tick in ticks if tick["instrument_kind"] == "benchmark"]
    benchmark_label = (
        benchmark_ticks[-1]["trading_symbol"] if benchmark_ticks else benchmark_symbol
    )

    atm_move = None
    if underlying_price and not all_options.empty:
        calls = all_options[all_options["option_type"] == "CE"]
        puts = all_options[all_options["option_type"] == "PE"]
        paired = calls.merge(puts, on="strike", suffixes=("_call", "_put"))
        if not paired.empty:
            atm = paired.iloc[(paired["strike"] - underlying_price).abs().argmin()]
            premium_sum = atm.get("premium_call")
            put_premium = atm.get("premium_put")
            if pd.notna(premium_sum) and pd.notna(put_premium):
                total_premium = float(premium_sum) + float(put_premium)
                atm_move = (
                    total_premium,
                    atm["strike"],
                    total_premium / underlying_price * 100,
                )

    vwap_bias = (
        (underlying_price / vwap - 1) * 100
        if underlying_price and vwap
        else None
    )
    benchmark_trend = (
        "Up" if benchmark_change is not None and benchmark_change > 0 else
        "Down" if benchmark_change is not None and benchmark_change < 0 else
        "Flat" if benchmark_change is not None else
        "Waiting for ticks"
    )
    st.caption(
        f"Selected window: {period_label}; option expiry: {', '.join(expiries) if expiries else 'unavailable'}. "
        "OI changes compare the first and latest observed contract ticks in this window; "
        "gaps reflect feed availability, not zero activity."
    )
    with st.container(horizontal=True):
        st.metric(
            "Underlying",
            _number(underlying_price),
            snapshot.get("underlying_change"),
            delta_description="since prior tick",
            border=True,
        )
        st.metric(
            "VWAP",
            _number(vwap),
            vwap_bias,
            delta_description="spot vs. VWAP (%)",
            border=True,
        )
        st.metric(
            "ATM straddle",
            _number(atm_move[0]) if atm_move else "—",
            atm_move[2] if atm_move else None,
            delta_color="off",
            delta_arrow="off",
            delta_description="of spot; rough expiry move" if atm_move else None,
            border=True,
        )
        st.metric(
            "Realized volatility",
            f"{vol:.2f}%" if vol is not None else "Warming up",
            return_count,
            delta_color="off",
            delta_arrow="off",
            delta_description="consecutive 1-min returns",
            border=True,
        )
        st.metric(
            "Underlying volume",
            _number(snapshot.get("underlying_volume"), 0),
            help="Reported session volume from the underlying feed.",
            border=True,
        )

    with st.container(horizontal=True):
        st.metric(
            "Nearest future",
            _number(future_price),
            future_change,
            delta_description="price change in selected window",
            border=True,
        )
        st.metric(
            "Futures OI",
            _number(future_oi, 0),
            future_oi_change,
            delta_description="change in selected window",
            border=True,
        )
        st.metric(
            benchmark_label,
            _number(benchmark_price),
            benchmark_change,
            delta_description=f"{benchmark_trend} · {_number(benchmark_percent)}%",
            border=True,
        )
        st.metric("Put-call OI ratio", _number(snapshot.get("oi_summary", {}).get("put_call_oi_ratio")), border=True)
        display_time = (
            snapshot_time.strftime("%H:%M:%S UTC")
            if snapshot_time
            else "—"
        )
        st.metric("Last snapshot", display_time, border=True)

    _render_charts(snapshot, options, ticks)
    _render_chain(options)
    st.caption(
        "ATM straddle premium is a rough expiry-move proxy, not a directional forecast. "
        "Realized volatility is calculated from consecutive observed one-minute spot prices and may cover only the collector's runtime."
    )


def main() -> None:
    st.set_page_config(page_title="Option-chain directional dashboard", page_icon="📈", layout="wide")
    settings = load_settings()
    st.title("Option-chain directional dashboard")
    st.caption("Live positioning context from Kotak Neo market data. This dashboard is analytical, not a trading recommendation.")
    filters = st.columns([2, 1, 1])
    with filters[0]:
        underlying = st.selectbox("Underlying", settings.underlyings)
    with filters[1]:
        period = st.selectbox(
            "History window",
            ["1 hour", "1 day", "5 days"],
        )
    with filters[2]:
        liquid_only = st.checkbox("Show only liquid options", value=False)
    window = {
        "1 hour": timedelta(hours=1),
        "1 day": timedelta(days=1),
        "5 days": timedelta(days=5),
    }[period]
    _render_dashboard(
        underlying,
        settings.benchmark_symbol,
        settings.db_path,
        window,
        period,
        liquid_only,
    )


if __name__ == "__main__":
    main()
