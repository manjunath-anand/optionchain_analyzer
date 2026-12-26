from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    consumer_key: str
    mobile_number: str
    ucc: str
    mpin: str
    totp: str
    totp_secret: str
    underlyings: list[str]
    strike_count: int | None
    risk_free_rate: float
    history_bars: int
    db_path: str
    print_snapshots: bool = False
    benchmark_symbol: str = "NIFTY 50"


def load_settings(config_path: str = "config/watchlist.yaml") -> Settings:
    load_dotenv()
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Watchlist configuration not found: {path}")
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    market = raw.get("market", {})
    analytics = raw.get("analytics", {})
    underlyings = market.get("underlyings", [])
    if not isinstance(underlyings, list) or not underlyings:
        raise ValueError("market.underlyings must contain at least one symbol")

    return Settings(
        consumer_key=os.getenv("KOTAK_CONSUMER_KEY", ""),
        mobile_number=os.getenv("KOTAK_MOBILE_NUMBER", ""),
        ucc=os.getenv("KOTAK_UCC", ""),
        mpin=os.getenv("KOTAK_MPIN", ""),
        totp=os.getenv("KOTAK_TOTP", ""),
        totp_secret=os.getenv("KOTAK_TOTP_SECRET", ""),
        underlyings=[str(symbol).strip().upper() for symbol in underlyings],
        strike_count=(
            int(market["strikes_each_side"])
            if market.get("strikes_each_side") is not None
            else None
        ),
        risk_free_rate=float(analytics.get("risk_free_rate", 0.06)),
        history_bars=int(analytics.get("history_bars", 14)),
        db_path=os.getenv("DATABASE_PATH", str(raw.get("storage", {}).get("sqlite_path", "data/market.db"))),
        print_snapshots=os.getenv("PRINT_SNAPSHOTS", "false").strip().lower()
        in {"1", "true", "yes", "on"},
        benchmark_symbol=str(market.get("benchmark_symbol", "NIFTY 50")).strip().upper(),
    )


def validate_credentials(settings: Settings) -> None:
    missing = [
        name
        for name, value in (
            ("KOTAK_CONSUMER_KEY", settings.consumer_key),
            ("KOTAK_MOBILE_NUMBER", settings.mobile_number),
            ("KOTAK_UCC", settings.ucc),
            ("KOTAK_MPIN", settings.mpin),
        )
        if not value
    ]
    if not settings.totp and not settings.totp_secret:
        missing.append("KOTAK_TOTP_SECRET or KOTAK_TOTP")
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")
    if settings.totp and settings.totp_secret:
        raise ValueError("Set only one of KOTAK_TOTP_SECRET or KOTAK_TOTP")
    if settings.totp and (len(settings.totp) != 6 or not settings.totp.isascii() or not settings.totp.isdigit()):
        raise ValueError(
            "KOTAK_TOTP must be a six-digit numeric code; use KOTAK_TOTP_SECRET for a Base32 secret"
        )
