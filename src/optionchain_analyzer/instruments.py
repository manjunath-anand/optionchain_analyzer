from __future__ import annotations

import csv
import io
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Instrument:
    token: str
    exchange_segment: str
    trading_symbol: str
    underlying: str
    kind: str
    expiry: date | None = None
    strike: float | None = None
    option_type: str | None = None
    lot_size: int = 1

    def subscription_token(self) -> dict[str, str]:
        return {
            "instrument_token": self.token,
            "exchange_segment": self.exchange_segment,
        }


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower())


def _value(row: dict[str, str], *names: str) -> str:
    normalized = {_key(key): value.strip() for key, value in row.items() if key}
    for name in names:
        value = normalized.get(_key(name), "")
        if value:
            return value
    return ""


def _expiry(value: str) -> date | None:
    formats = (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d/%m/%Y",
        "%Y%m%d",
        "%d-%m-%Y",
        "%d%b%Y",
        "%d-%b-%y",
        "%d%b%y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).date()
    except (OSError, OverflowError, ValueError):
        pass
    return None


def _option_expiry(row: dict[str, str]) -> date | None:
    expiry = _expiry(
        _value(row, "readableExpiryDate", "readable_expiry_date")
        or _value(row, "pExpiryDate", "expiry", "expiry_date")
    )
    if expiry is None:
        return None

    trading_symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol").upper()
    encoded_expiry = re.search(
        r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)",
        trading_symbol,
    )
    if encoded_expiry is None:
        return expiry

    encoded_year = 2000 + int(encoded_expiry.group(1))
    encoded_month = datetime.strptime(encoded_expiry.group(2), "%b").month
    if expiry.month == encoded_month and expiry.year != encoded_year:
        try:
            return expiry.replace(year=encoded_year)
        except ValueError:
            return expiry
    return expiry


def parse_scrip_csv(csv_text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(csv_text)))


def _underlying_name(row: dict[str, str]) -> str:
    symbol = _value(row, "pSymbolName", "symbol_name", "underlying", "symbol")
    if symbol:
        return _key(symbol).upper()
    trading_symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol")
    normalized = re.sub(r"[-_](EQ|BE)$", "", trading_symbol.upper())
    return _key(normalized).upper()


def resolve_spot_instruments(
    rows: Iterable[dict[str, str]], requested_symbols: list[str]
) -> dict[str, Instrument]:
    requested = {_key(symbol).upper(): symbol.upper() for symbol in requested_symbols}
    found: dict[str, Instrument] = {}
    for row in rows:
        name = _underlying_name(row)
        if name not in requested:
            continue
        trading_symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol")
        instrument_type = _value(row, "pInstType", "instrument_type", "instrumenttype").upper()
        if instrument_type not in {"EQ", "STK", "EQUITY", ""}:
            continue
        token = _value(row, "pSymbol", "instrument_token", "token", "pScripRefKey")
        if token and name not in found:
            symbol = requested[name]
            found[name] = Instrument(
                token=token,
                exchange_segment="nse_cm",
                trading_symbol=trading_symbol or symbol,
                underlying=symbol,
                kind="spot",
            )
    missing = sorted(set(requested) - set(found))
    if missing:
        raise ValueError(f"Could not resolve NSE cash instruments for: {', '.join(missing)}")
    return found


def resolve_option_instruments(
    rows: Iterable[dict[str, str]],
    spot_prices: dict[str, float],
    requested_symbols: list[str],
    strikes_each_side: int | None,
    today: date | None = None,
) -> list[Instrument]:
    today = today or date.today()
    requested = {_key(symbol).upper(): symbol.upper() for symbol in requested_symbols}
    candidates: dict[str, list[tuple[date, float, str, str, str, int]]] = {
        symbol: [] for symbol in requested
    }
    stats = {
        symbol: {
            "matched_rows": 0,
            "option_types": Counter(),
            "unrecognized_option_type": 0,
            "unparseable_expiry": 0,
            "expired": 0,
            "invalid_strike": 0,
            "missing_token": 0,
            "accepted": 0,
            "samples": [],
        }
        for symbol in requested
    }
    available_symbols: Counter[str] = Counter()
    headers: set[str] = set()
    row_count = 0

    for row in rows:
        row_count += 1
        headers.update(str(key) for key in row)
        name = _underlying_name(row)
        if name:
            available_symbols[name] += 1
        if name not in candidates:
            continue
        row_stats = stats[name]
        row_stats["matched_rows"] += 1
        option_type = _value(row, "pOptionType", "option_type", "optiontype").upper()
        raw_expiry = _value(row, "readableExpiryDate", "pExpiryDate", "expiry", "expiry_date")
        expiry = _option_expiry(row)
        raw_strike = _value(row, "dStrikePrice", "strike_price", "strike")
        token = _value(row, "pSymbol", "instrument_token", "token", "pScripRefKey")
        symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol")
        row_stats["option_types"][option_type or "<blank>"] += 1
        if len(row_stats["samples"]) < 2:
            row_stats["samples"].append(
                {
                    "pSymbolName": _value(row, "pSymbolName", "symbol_name", "underlying", "symbol"),
                    "pTrdSymbol": symbol,
                    "pOptionType": option_type,
                    "pExpiryDate": raw_expiry,
                    "dStrikePrice": raw_strike,
                    "pSymbol": token,
                }
            )
        if option_type not in {"CE", "PE"}:
            row_stats["unrecognized_option_type"] += 1
            continue
        if expiry is None:
            row_stats["unparseable_expiry"] += 1
            continue
        if expiry < today:
            row_stats["expired"] += 1
            continue
        try:
            strike = float(raw_strike)
            if any(key.strip().casefold() == "dstrikeprice;" for key in row):
                strike /= 100
        except (ValueError, TypeError):
            row_stats["invalid_strike"] += 1
            continue
        if not token or strike <= 0:
            row_stats["missing_token"] += 1
            continue
        try:
            lot_size = int(float(_value(row, "lLotSize", "lot_size", "lotSize") or "1"))
        except ValueError:
            lot_size = 1
        candidates[name].append((expiry, strike, option_type, token, symbol, lot_size))
        row_stats["accepted"] += 1

    instruments: list[Instrument] = []
    for name, underlying in requested.items():
        contracts = candidates[name]
        if not contracts:
            row_stats = stats[name]
            diagnostics = (
                f"F&O CSV rows={row_count}, headers={sorted(headers)!r}, "
                f"rows_matching_underlying={row_stats['matched_rows']}, "
                f"option_types={dict(row_stats['option_types'])!r}, "
                f"unrecognized_option_type={row_stats['unrecognized_option_type']}, "
                f"unparseable_expiry={row_stats['unparseable_expiry']}, "
                f"expired={row_stats['expired']}, "
                f"invalid_strike={row_stats['invalid_strike']}, "
                f"missing_token_or_nonpositive_strike={row_stats['missing_token']}, "
                f"available_underlyings={available_symbols.most_common(10)!r}, "
                f"matching_row_samples={row_stats['samples']!r}"
            )
            logger.error(
                "No future-dated NSE FO options resolved for %s. %s",
                underlying,
                diagnostics,
            )
            raise ValueError(
                f"No future-dated NSE FO options found for {underlying}. {diagnostics}"
            )
        nearest_expiry = min(item[0] for item in contracts)
        expiry_contracts = [item for item in contracts if item[0] == nearest_expiry]
        logger.info(
            "Resolved %d NSE FO contracts for %s across %d expiries; nearest expiry %s",
            len(contracts),
            underlying,
            len({item[0] for item in contracts}),
            nearest_expiry,
        )
        strikes = sorted({item[1] for item in expiry_contracts})
        if strikes_each_side is None:
            selected_strikes = set(strikes)
        else:
            spot = spot_prices[underlying]
            atm_index = min(range(len(strikes)), key=lambda index: abs(strikes[index] - spot))
            low = max(0, atm_index - strikes_each_side)
            high = min(len(strikes), atm_index + strikes_each_side + 1)
            selected_strikes = set(strikes[low:high])
        selected = [item for item in expiry_contracts if item[1] in selected_strikes]
        for expiry, strike, option_type, token, symbol, lot_size in selected:
            instruments.append(
                Instrument(
                    token=token,
                    exchange_segment="nse_fo",
                    trading_symbol=symbol,
                    underlying=underlying,
                    kind="option",
                    expiry=expiry,
                    strike=strike,
                    option_type=option_type,
                    lot_size=lot_size,
                )
            )
    return instruments


def resolve_future_instruments(
    rows: Iterable[dict[str, str]],
    requested_symbols: list[str],
    today: date | None = None,
) -> list[Instrument]:
    today = today or date.today()
    requested = {_key(symbol).upper(): symbol.upper() for symbol in requested_symbols}
    candidates: dict[str, list[tuple[date, str, str]]] = {
        symbol: [] for symbol in requested
    }

    for row in rows:
        name = _underlying_name(row)
        if name not in candidates:
            continue
        instrument_type = _value(row, "pInstType", "instrument_type", "instrumenttype").upper()
        if not instrument_type.startswith("FUT"):
            continue
        expiry = _option_expiry(row)
        token = _value(row, "pSymbol", "instrument_token", "token", "pScripRefKey")
        trading_symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol")
        if expiry and expiry >= today and token:
            candidates[name].append((expiry, token, trading_symbol))

    instruments = []
    for name, underlying in requested.items():
        contracts = candidates[name]
        if not contracts:
            raise ValueError(f"No future-dated NSE FO futures found for {underlying}")
        expiry, token, trading_symbol = min(contracts, key=lambda contract: contract[0])
        instruments.append(
            Instrument(
                token=token,
                exchange_segment="nse_fo",
                trading_symbol=trading_symbol or underlying,
                underlying=underlying,
                kind="future",
                expiry=expiry,
            )
        )
    return instruments


def resolve_benchmark_instrument(
    rows: Iterable[dict[str, str]], benchmark_symbol: str
) -> Instrument:
    requested = _key(benchmark_symbol).upper()
    for row in rows:
        name = _key(_value(row, "pSymbolName", "symbol_name", "underlying", "symbol")).upper()
        trading_symbol = _value(row, "pTrdSymbol", "trading_symbol", "tradingsymbol")
        instrument_type = _value(row, "pInstType", "instrument_type", "instrumenttype").upper()
        if requested not in {name, _key(trading_symbol).upper()}:
            continue
        if instrument_type and instrument_type not in {"INDEX", "INDICES", "IDX"}:
            continue
        token = _value(row, "pSymbol", "instrument_token", "token", "pScripRefKey")
        if token:
            return Instrument(
                token=token,
                exchange_segment="nse_cm",
                trading_symbol=trading_symbol or benchmark_symbol,
                underlying=benchmark_symbol,
                kind="benchmark",
            )
    raise ValueError(f"Could not resolve NSE cash benchmark instrument for: {benchmark_symbol}")


def extract_records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        try:
            import json

            payload = json.loads(payload)
        except ValueError:
            return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "quotes", "result"):
            nested = payload.get(key)
            if isinstance(nested, (list, dict)):
                records = extract_records(nested)
                if records:
                    return records
        return [payload] if any(key in payload for key in ("ltp", "last_traded_price", "tk")) else []
    return []


def extract_ltp(payload: Any) -> dict[str, float]:
    prices: dict[str, float] = {}
    for row in extract_records(payload):
        token = str(row.get("tk") or row.get("instrument_token") or row.get("exchange_token") or "")
        value = row.get("ltp", row.get("last_traded_price"))
        try:
            if token and value is not None and math.isfinite(float(value)):
                prices[token] = float(value)
        except (TypeError, ValueError):
            continue
    return prices
