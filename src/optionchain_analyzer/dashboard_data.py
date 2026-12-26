from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any


def _as_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _decode_tick(row: sqlite3.Row) -> dict[str, Any]:
    tick = json.loads(row["payload"])
    for field in (
        "last_traded_price",
        "open_interest",
        "volume",
        "buy_price",
        "sell_price",
    ):
        if field in tick:
            tick[field] = _as_float(tick[field])
    tick.update(
        {
            "received_at": row["received_at"],
            "instrument_kind": row["kind"],
            "underlying": row["underlying"],
            "trading_symbol": row["trading_symbol"],
            "expiry": row["expiry"],
            "strike": row["strike"],
            "option_type": row["option_type"],
        }
    )
    return tick


def load_dashboard_data(
    database_path: str,
    underlying: str,
    benchmark_symbol: str,
    since: datetime,
) -> dict[str, Any]:
    path = Path(database_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Market database not found: {path}")

    uri = f"{path.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        latest_row = connection.execute(
            """SELECT payload FROM snapshots
               WHERE underlying = ?
               ORDER BY timestamp DESC, id DESC
               LIMIT 1""",
            (underlying,),
        ).fetchone()
        metadata_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'instruments'"
        ).fetchone() is not None

        option_history: dict[str, dict[str, Any]] = {}
        market_ticks: list[dict[str, Any]] = []
        if metadata_exists:
            start = since.isoformat()
            history_rows = connection.execute(
                """SELECT trading_symbol, received_at, payload, open_rank, recent_rank
                   FROM (
                       SELECT i.trading_symbol, t.received_at, t.payload,
                           ROW_NUMBER() OVER (
                               PARTITION BY t.instrument_token
                               ORDER BY t.received_at, t.id
                           ) AS open_rank,
                           ROW_NUMBER() OVER (
                               PARTITION BY t.instrument_token
                               ORDER BY t.received_at DESC, t.id DESC
                           ) AS recent_rank
                       FROM ticks AS t
                       JOIN instruments AS i ON i.token = t.instrument_token
                       WHERE i.kind = 'option'
                         AND i.underlying = ?
                         AND t.received_at >= ?
                   )
                   WHERE open_rank = 1 OR recent_rank = 1""",
                (underlying, start),
            ).fetchall()
            for row in history_rows:
                item = option_history.setdefault(
                    row["trading_symbol"],
                    {"first": None, "last": None},
                )
                value = json.loads(row["payload"])
                observation = {
                    "timestamp": row["received_at"],
                    "open_interest": _as_float(value.get("open_interest")),
                    "premium": _as_float(value.get("last_traded_price")),
                }
                if row["open_rank"] == 1:
                    item["first"] = observation
                if row["recent_rank"] == 1:
                    item["last"] = observation

            tick_rows = connection.execute(
                """SELECT received_at, payload, kind, underlying, trading_symbol,
                          expiry, strike, option_type
                   FROM (
                       SELECT t.received_at, t.payload, i.kind, i.underlying,
                              i.trading_symbol, i.expiry, i.strike, i.option_type,
                              ROW_NUMBER() OVER (
                                  PARTITION BY t.instrument_token, substr(t.received_at, 1, 16)
                                  ORDER BY t.received_at DESC, t.id DESC
                              ) AS minute_rank
                       FROM ticks AS t
                       JOIN instruments AS i ON i.token = t.instrument_token
                       WHERE t.received_at >= ?
                         AND (
                             (i.underlying = ? AND i.kind IN ('spot', 'future'))
                             OR (i.underlying = ? AND i.kind = 'benchmark')
                         )
                   )
                   WHERE minute_rank = 1
                   ORDER BY received_at
                   LIMIT 30000""",
                (start, underlying, benchmark_symbol),
            ).fetchall()
            market_ticks = [_decode_tick(row) for row in tick_rows]

    latest_snapshot = json.loads(latest_row["payload"]) if latest_row else None
    return {
        "latest_snapshot": latest_snapshot,
        "option_history": option_history,
        "market_ticks": market_ticks,
        "instrument_metadata_available": metadata_exists,
    }
