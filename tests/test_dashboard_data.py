import tempfile
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from optionchain_analyzer.dashboard import _realized_volatility
from optionchain_analyzer.dashboard_data import load_dashboard_data
from optionchain_analyzer.instruments import Instrument
from optionchain_analyzer.storage import SQLiteStore


class DashboardDataTests(unittest.TestCase):
    def test_read_only_loader_returns_windowed_option_and_market_history(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = str(Path(temporary_directory) / "market.db")
            instruments = [
                Instrument("spot", "nse_cm", "RELIANCE", "RELIANCE", "spot"),
                Instrument("future", "nse_fo", "RELIANCE-FUT", "RELIANCE", "future"),
                Instrument("benchmark", "nse_cm", "NIFTY 50", "NIFTY 50", "benchmark"),
                Instrument(
                    "call",
                    "nse_fo",
                    "RELIANCE-100-CE",
                    "RELIANCE",
                    "option",
                    strike=100,
                    option_type="CE",
                ),
            ]
            store = SQLiteStore(database_path)
            store.save_instruments(instruments)
            first_time = datetime.now(timezone.utc) - timedelta(minutes=2)
            for token, price, oi, kind in (
                ("spot", "101", "1000", "spot"),
                ("future", "102", "2000", "future"),
                ("benchmark", "24000", None, "benchmark"),
                ("call", "4", "50", "option"),
            ):
                store.save_tick(
                    token,
                    {
                        "received_at": first_time.isoformat(),
                        "instrument_kind": kind,
                        "last_traded_price": price,
                        "open_interest": oi,
                    },
                )
            latest_time = datetime.now(timezone.utc)
            store.save_tick(
                "call",
                {
                    "received_at": latest_time.isoformat(),
                    "instrument_kind": "option",
                    "last_traded_price": "4.5",
                    "open_interest": "75",
                },
            )
            store.save_snapshot(
                {
                    "timestamp": latest_time.isoformat(),
                    "underlying": "RELIANCE",
                    "options": [{"symbol": "RELIANCE-100-CE", "open_interest": 75}],
                }
            )
            store.close()

            data = load_dashboard_data(
                database_path,
                "RELIANCE",
                "NIFTY 50",
                datetime.now(timezone.utc) - timedelta(hours=1),
            )

            self.assertEqual(data["latest_snapshot"]["underlying"], "RELIANCE")
            self.assertTrue(data["instrument_metadata_available"])
            self.assertEqual(data["option_history"]["RELIANCE-100-CE"]["first"]["open_interest"], 50)
            self.assertEqual(data["option_history"]["RELIANCE-100-CE"]["last"]["open_interest"], 75)
            self.assertEqual(
                {tick["instrument_kind"] for tick in data["market_ticks"]},
                {"spot", "future", "benchmark"},
            )

    def test_missing_database_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            missing = str(Path(temporary_directory) / "missing.db")
            with self.assertRaisesRegex(FileNotFoundError, "Market database not found"):
                load_dashboard_data(
                    missing,
                    "RELIANCE",
                    "NIFTY 50",
                    datetime.now(timezone.utc),
                )

    def test_snapshot_metadata_is_readable_without_market_tick_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = str(Path(temporary_directory) / "market.db")
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    """CREATE TABLE snapshots (
                        id INTEGER PRIMARY KEY,
                        timestamp TEXT NOT NULL,
                        underlying TEXT NOT NULL,
                        payload TEXT NOT NULL
                    )"""
                )
                connection.execute(
                    "INSERT INTO snapshots (timestamp, underlying, payload) VALUES (?, ?, ?)",
                    (
                        datetime.now(timezone.utc).isoformat(),
                        "RELIANCE",
                        '{"timestamp":"2026-01-01T00:00:00+00:00","underlying":"RELIANCE","options":[]}',
                    ),
                )
                connection.commit()
            finally:
                connection.close()

            data = load_dashboard_data(
                database_path,
                "RELIANCE",
                "NIFTY 50",
                datetime.now(timezone.utc) - timedelta(hours=1),
            )

            self.assertIsNotNone(data["latest_snapshot"])
            self.assertFalse(data["instrument_metadata_available"])
            self.assertEqual(data["market_ticks"], [])

    def test_realized_volatility_requires_consecutive_observations(self) -> None:
        start = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        ticks = [
            {
                "instrument_kind": "spot",
                "received_at": (start + timedelta(minutes=index)).isoformat(),
                "last_traded_price": 100 + index / 10,
            }
            for index in range(31)
        ]
        volatility, count = _realized_volatility(ticks)

        self.assertIsNotNone(volatility)
        self.assertEqual(count, 30)
        self.assertEqual(_realized_volatility(ticks[:10]), (None, 9))


if __name__ == "__main__":
    unittest.main()
