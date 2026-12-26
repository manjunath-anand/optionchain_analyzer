from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import re
import struct
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from .config import Settings, validate_credentials
from .instruments import (
    Instrument,
    extract_ltp,
    parse_scrip_csv,
    resolve_benchmark_instrument,
    resolve_future_instruments,
    resolve_option_instruments,
    resolve_spot_instruments,
)

logger = logging.getLogger(__name__)


def current_totp(secret: str) -> str:
    normalized_secret = "".join(secret.split()).upper()
    if not normalized_secret:
        raise ValueError("KOTAK_TOTP_SECRET must be a valid Base32 TOTP secret")
    padded_secret = normalized_secret + "=" * (-len(normalized_secret) % 8)
    try:
        key = base64.b32decode(padded_secret, casefold=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("KOTAK_TOTP_SECRET must be a valid Base32 TOTP secret") from exc
    if not key:
        raise ValueError("KOTAK_TOTP_SECRET must be a valid Base32 TOTP secret")
    counter = int(time.time() // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def _check_response(response: Any, step: str) -> None:
    error_keys = ("error", "Error", "Error Message")
    if isinstance(response, dict):
        failed = any(response.get(key) for key in error_keys)
    elif isinstance(response, list):
        failed = any(
            not isinstance(item, dict) or any(item.get(key) for key in error_keys)
            for item in response
        )
    else:
        failed = True
    if failed:
        raise RuntimeError(f"Kotak Neo {step} failed: {response!r}")


class KotakMarketData:
    def __init__(self, settings: Settings):
        validate_credentials(settings)
        from neo_api_client import NeoAPI

        self.settings = settings
        self.client = NeoAPI(
            environment="prod",
            access_token=None,
            neo_fin_key=None,
            consumer_key=settings.consumer_key,
        )

    def login(self) -> None:
        view_response = self.client.totp_login(
            mobile_number=self.settings.mobile_number,
            ucc=self.settings.ucc,
            totp=(
                current_totp(self.settings.totp_secret)
                if self.settings.totp_secret
                else self.settings.totp
            ),
        )
        _check_response(view_response, "TOTP login")
        session_response = self.client.totp_validate(mpin=self.settings.mpin)
        _check_response(session_response, "TOTP validation")
        logger.info("Kotak Neo session authenticated")

    def _master_csv(self, segment: str) -> list[dict[str, str]]:
        response = self.client.scrip_master()
        _check_response(response, "scrip master")
        paths = response.get("filesPaths", []) if isinstance(response, dict) else []
        expected_filename = f"{segment}.csv"
        path_filenames = [
            (
                path,
                urlsplit(path).path.rstrip("/").rsplit("/", 1)[-1],
            )
            for path in paths
            if isinstance(path, str)
        ]
        url = next(
            (
                path
                for path, filename in path_filenames
                if filename.casefold() == expected_filename.casefold()
            ),
            None,
        )
        if url is None:
            versioned_paths = []
            for path, filename in path_filenames:
                match = re.fullmatch(
                    rf"{re.escape(segment)}-v(\d+)\.csv",
                    filename,
                    re.IGNORECASE,
                )
                if match:
                    versioned_paths.append((int(match.group(1)), path))
            if versioned_paths:
                url = max(versioned_paths, key=lambda item: item[0])[1]
        if not url:
            available_files = sorted(
                {filename for _, filename in path_filenames}
            )
            available = ", ".join(available_files) or "none"
            raise RuntimeError(
                f"Kotak Neo scrip master did not provide {expected_filename}; "
                f"available files: {available}"
            )
        result = requests.get(url, timeout=30)
        result.raise_for_status()
        return parse_scrip_csv(result.text)

    def build_instruments(self) -> list[Instrument]:
        cash_rows = self._master_csv("nse_cm")
        fo_rows = self._master_csv("nse_fo")
        spots = resolve_spot_instruments(cash_rows, self.settings.underlyings)
        quote_request = [instrument.subscription_token() for instrument in spots.values()]
        quote_response = self.client.quotes(instrument_tokens=quote_request, quote_type="ltp")
        _check_response(quote_response, "spot quotes")
        latest = extract_ltp(quote_response)
        spot_prices = {
            underlying: latest[instrument.token]
            for underlying, instrument in spots.items()
            if instrument.token in latest
        }
        missing = sorted(set(self.settings.underlyings) - set(spot_prices))
        if missing:
            raise RuntimeError(f"No LTP returned for configured underlyings: {', '.join(missing)}")
        options = resolve_option_instruments(
            fo_rows,
            spot_prices,
            self.settings.underlyings,
            self.settings.strike_count,
        )
        futures = resolve_future_instruments(fo_rows, self.settings.underlyings)
        benchmark = resolve_benchmark_instrument(cash_rows, self.settings.benchmark_symbol)
        return [*spots.values(), benchmark, *options, *futures]

    async def subscribe(
        self,
        instruments: list[Instrument],
        on_message: Any,
        on_error: Any,
        on_close: Any,
        on_open: Any,
        stopped: threading.Event,
    ) -> None:
        from neo_api_client.websocket.feed import WsToken

        tokens = [
            WsToken(instrument.exchange_segment, instrument.token)
            for instrument in instruments
        ]
        if len(tokens) > 3000:
            raise ValueError(f"Subscription has {len(tokens)} tokens; Kotak Neo SDK limit is 3000")
        websocket = self.client.create_websocket()
        websocket.on_error = on_error
        websocket.on_connect = on_open
        websocket.on_disconnect = lambda: on_close("SFeed disconnected; reconnecting")

        async def wait_until_stopped() -> None:
            while not stopped.is_set():
                await asyncio.sleep(0.1)

        async with websocket:
            logger.info("Subscribing to %d instruments", len(tokens))
            await websocket.subscribe_depth(tokens)
            stop_task = asyncio.create_task(wait_until_stopped())
            try:
                while not stopped.is_set():
                    message_task = asyncio.create_task(websocket.__anext__())
                    done, _ = await asyncio.wait(
                        (message_task, stop_task),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if stop_task in done:
                        message_task.cancel()
                        await asyncio.gather(message_task, return_exceptions=True)
                        break
                    try:
                        message = message_task.result()
                    except StopAsyncIteration:
                        on_close("SFeed reconnect attempts exhausted")
                        return
                    payload = message.model_dump()
                    payload["volume"] = payload.get("volume_traded_today")
                    buy_levels = payload.get("buy", [])
                    sell_levels = payload.get("sell", [])
                    if buy_levels:
                        payload["buy_price"] = buy_levels[0]["price"]
                    if sell_levels:
                        payload["sell_price"] = sell_levels[0]["price"]
                    on_message(payload)
            finally:
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)
