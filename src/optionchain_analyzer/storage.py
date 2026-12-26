from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .instruments import Instrument


class SQLiteStore:
    def __init__(self, path: str):
        db_path = Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(db_path, check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS ticks (
                id INTEGER PRIMARY KEY,
                received_at TEXT NOT NULL,
                instrument_token TEXT NOT NULL,
                payload TEXT NOT NULL
            )"""
        )
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                underlying TEXT NOT NULL,
                payload TEXT NOT NULL
            )"""
        )
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS instruments (
                token TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                underlying TEXT NOT NULL,
                trading_symbol TEXT NOT NULL,
                expiry TEXT,
                strike REAL,
                option_type TEXT
            )"""
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS ticks_token_received_at ON ticks (instrument_token, received_at)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS snapshots_underlying_timestamp ON snapshots (underlying, timestamp)"
        )
        self.connection.commit()

    def save_instruments(self, instruments: list[Instrument]) -> None:
        self.connection.executemany(
            """INSERT INTO instruments
                (token, kind, underlying, trading_symbol, expiry, strike, option_type)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    kind=excluded.kind,
                    underlying=excluded.underlying,
                    trading_symbol=excluded.trading_symbol,
                    expiry=excluded.expiry,
                    strike=excluded.strike,
                    option_type=excluded.option_type""",
            [
                (
                    item.token,
                    item.kind,
                    item.underlying,
                    item.trading_symbol,
                    item.expiry.isoformat() if item.expiry else None,
                    item.strike,
                    item.option_type,
                )
                for item in instruments
            ],
        )
        self.connection.commit()

    def save_tick(self, token: str, payload: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO ticks (received_at, instrument_token, payload) VALUES (?, ?, ?)",
            (payload["received_at"], token, json.dumps(payload, separators=(",", ":"))),
        )
        self.connection.commit()

    def save_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO snapshots (timestamp, underlying, payload) VALUES (?, ?, ?)",
            (snapshot["timestamp"], snapshot["underlying"], json.dumps(snapshot, separators=(",", ":"))),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()
