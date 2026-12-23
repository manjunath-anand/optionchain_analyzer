from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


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
