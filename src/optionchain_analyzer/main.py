from __future__ import annotations

import asyncio
import json
import logging
import queue
import signal
import threading
from typing import Any

from .analytics import OptionAnalyzer
from .config import load_settings
from .instruments import Instrument, extract_records
from .kotak import KotakMarketData
from .storage import SQLiteStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


def _instrument_map(instruments: list[Instrument]) -> dict[str, Instrument]:
    return {item.token: item for item in instruments}


def run(config_path: str = "config/watchlist.yaml") -> None:
    settings = load_settings(config_path)
    feed = KotakMarketData(settings)
    feed.login()
    instruments = feed.build_instruments()
    analyzer = OptionAnalyzer(instruments, settings.risk_free_rate, settings.history_bars)
    by_token = _instrument_map(instruments)
    store = SQLiteStore(settings.db_path)
    store.save_instruments(instruments)
    messages: queue.Queue[Any] = queue.Queue()
    stopped = threading.Event()
    reconnect_requested = threading.Event()

    def on_message(message: Any) -> None:
        messages.put(message)

    def on_error(error: Any) -> None:
        logger.error("Market-data websocket error: %s", error)

    def on_close(message: Any = None) -> None:
        logger.warning("Market-data websocket closed: %s", message)

    def on_open() -> None:
        logger.info("Market-data websocket connected")

    def stop(signum: int, frame: Any) -> None:
        del signum, frame
        stopped.set()

    def start_feed() -> threading.Thread:
        def run_feed() -> None:
            try:
                asyncio.run(
                    feed.subscribe(
                        instruments,
                        on_message,
                        on_error,
                        on_close,
                        on_open,
                        stopped,
                    )
                )
            except Exception:
                logger.exception("Market-data websocket stopped unexpectedly")
            finally:
                reconnect_requested.set()

        thread = threading.Thread(target=run_feed, name="kotak-sfeed", daemon=True)
        thread.start()
        return thread

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    feed_thread = start_feed()
    try:
        logger.info("Monitoring %s; storing data in %s", ", ".join(settings.underlyings), settings.db_path)
        while not stopped.is_set():
            if reconnect_requested.wait(timeout=0):
                reconnect_requested.clear()
                if stopped.wait(2):
                    break
                logger.warning("Attempting to reconnect to market-data websocket")
                feed_thread = start_feed()
            try:
                message = messages.get(timeout=1)
            except queue.Empty:
                continue
            data = message.get("data", message) if isinstance(message, dict) else message
            for row in extract_records(data):
                token = str(row.get("tk", row.get("instrument_token", "")))
                if token not in by_token:
                    continue
                tick = dict(row)
                snapshot = analyzer.process(tick)
                store.save_tick(token, analyzer.latest[token])
                if snapshot:
                    store.save_snapshot(snapshot)
                    if settings.print_snapshots:
                        print(json.dumps(snapshot, separators=(",", ":")), flush=True)
    finally:
        stopped.set()
        feed_thread.join(timeout=5)
        store.close()
        logger.info("Analyzer stopped")


if __name__ == "__main__":
    run()
