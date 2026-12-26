import asyncio
import os
import threading
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from optionchain_analyzer.analytics import (
    OptionAnalyzer,
    UnderlyingState,
    black_scholes_price,
    implied_volatility,
    option_flow,
)
from optionchain_analyzer.config import Settings, load_settings, validate_credentials
from optionchain_analyzer.instruments import Instrument
from optionchain_analyzer.instruments import (
    resolve_benchmark_instrument,
    resolve_future_instruments,
    resolve_option_instruments,
    resolve_spot_instruments,
)
from optionchain_analyzer.kotak import KotakMarketData, current_totp


class AnalyticsTests(unittest.TestCase):
    def test_snapshot_printing_is_opt_in(self) -> None:
        with (
            patch("optionchain_analyzer.config.load_dotenv"),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertFalse(load_settings().print_snapshots)

        with patch.dict(os.environ, {"PRINT_SNAPSHOTS": "true"}):
            self.assertTrue(load_settings().print_snapshots)

    def test_current_totp_generates_six_digit_code_from_unpadded_base32_secret(self) -> None:
        with patch("optionchain_analyzer.kotak.time.time", return_value=59):
            self.assertEqual(current_totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"), "287082")

    def test_current_totp_rejects_invalid_secret(self) -> None:
        with self.assertRaisesRegex(ValueError, "valid Base32"):
            current_totp("not a valid seed!")

    def test_validate_credentials_accepts_secret_or_six_digit_code(self) -> None:
        credentials = {
            "consumer_key": "consumer",
            "mobile_number": "mobile",
            "ucc": "ucc",
            "mpin": "mpin",
            "totp": "",
            "totp_secret": "secret",
            "underlyings": ["RELIANCE"],
            "strike_count": None,
            "risk_free_rate": 0.06,
            "history_bars": 14,
            "db_path": "data/market.db",
        }
        validate_credentials(Settings(**credentials))
        credentials["totp_secret"] = ""
        credentials["totp"] = "123456"
        validate_credentials(Settings(**credentials))

    def test_validate_credentials_rejects_secret_in_code_variable(self) -> None:
        credentials = {
            "consumer_key": "consumer",
            "mobile_number": "mobile",
            "ucc": "ucc",
            "mpin": "mpin",
            "totp": "BASE32SEED",
            "totp_secret": "",
            "underlyings": ["RELIANCE"],
            "strike_count": None,
            "risk_free_rate": 0.06,
            "history_bars": 14,
            "db_path": "data/market.db",
        }
        with self.assertRaisesRegex(ValueError, "KOTAK_TOTP_SECRET"):
            validate_credentials(Settings(**credentials))

    def test_scrip_master_finds_case_insensitive_filename_with_query_string(self) -> None:
        class FakeClient:
            def scrip_master(self) -> dict[str, list[str]]:
                return {"filesPaths": ["https://example.test/masters/NSE_CM.CSV?token=hidden"]}

        market_data = KotakMarketData.__new__(KotakMarketData)
        market_data.client = FakeClient()
        with patch("optionchain_analyzer.kotak.requests.get") as get:
            get.return_value.text = "pSymbol,pSymbolName\n123,RELIANCE\n"
            rows = market_data._master_csv("nse_cm")

        get.assert_called_once_with(
            "https://example.test/masters/NSE_CM.CSV?token=hidden",
            timeout=30,
        )
        self.assertEqual(rows, [{"pSymbol": "123", "pSymbolName": "RELIANCE"}])

    def test_scrip_master_finds_versioned_cash_filename(self) -> None:
        class FakeClient:
            def scrip_master(self) -> dict[str, list[str]]:
                return {
                    "filesPaths": [
                        "https://example.test/masters/bse_cm-v1.csv",
                        "https://example.test/masters/nse_cm-v1.csv?token=hidden",
                        "https://example.test/masters/nse_com.csv",
                        "https://example.test/masters/nse_fo.csv",
                    ]
                }

        market_data = KotakMarketData.__new__(KotakMarketData)
        market_data.client = FakeClient()
        with patch("optionchain_analyzer.kotak.requests.get") as get:
            get.return_value.text = "pSymbol,pSymbolName\n123,RELIANCE\n"
            rows = market_data._master_csv("nse_cm")

        get.assert_called_once_with(
            "https://example.test/masters/nse_cm-v1.csv?token=hidden",
            timeout=30,
        )
        self.assertEqual(rows, [{"pSymbol": "123", "pSymbolName": "RELIANCE"}])

    def test_scrip_master_error_reports_available_filenames(self) -> None:
        class FakeClient:
            def scrip_master(self) -> dict[str, list[str]]:
                return {"filesPaths": ["https://example.test/masters/NSE_FO.CSV"]}

        market_data = KotakMarketData.__new__(KotakMarketData)
        market_data.client = FakeClient()
        with self.assertRaisesRegex(RuntimeError, "available files: NSE_FO.CSV"):
            market_data._master_csv("nse_cm")

    def test_build_instruments_accepts_kotak_quote_list_with_exchange_token(self) -> None:
        class FakeClient:
            def quotes(self, instrument_tokens: list[dict[str, str]], quote_type: str) -> list[dict[str, str]]:
                self.instrument_tokens = instrument_tokens
                self.quote_type = quote_type
                return [
                    {
                        "exchange_token": "1594",
                        "display_symbol": "RELIANCE-EQ",
                        "exchange": "nse_cm",
                        "ltp": "123.4500",
                    }
                ]

        settings = Settings(
            consumer_key="consumer",
            mobile_number="mobile",
            ucc="ucc",
            mpin="mpin",
            totp="123456",
            totp_secret="",
            underlyings=["RELIANCE"],
            strike_count=0,
            risk_free_rate=0.06,
            history_bars=14,
            db_path="data/market.db",
        )
        market_data = KotakMarketData.__new__(KotakMarketData)
        market_data.settings = settings
        market_data.client = FakeClient()
        cash_rows = [
            {
                "pSymbol": "1594",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-EQ",
                "pInstType": "EQ",
            },
            {
                "pSymbol": "26000",
                "pSymbolName": "NIFTY 50",
                "pTrdSymbol": "NIFTY 50",
                "pInstType": "INDEX",
            },
        ]
        option_rows = [
            {
                "pSymbol": f"RELIANCE-120-{option_type}",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": f"RELIANCE-120-{option_type}",
                "pExpiryDate": "2030-01-03",
                "dStrikePrice": "120",
                "pOptionType": option_type,
            }
            for option_type in ("CE", "PE")
        ]
        option_rows.append(
            {
                "pSymbol": "future-token",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-FUT",
                "pExpiryDate": "2030-01-03",
                "pInstType": "FUTSTK",
            }
        )
        with patch.object(market_data, "_master_csv", side_effect=[cash_rows, option_rows]):
            instruments = market_data.build_instruments()

        self.assertEqual(
            market_data.client.instrument_tokens,
            [{"instrument_token": "1594", "exchange_segment": "nse_cm"}],
        )
        self.assertEqual(market_data.client.quote_type, "ltp")
        self.assertEqual(len(instruments), 5)
        self.assertEqual(
            {(item.kind, item.underlying) for item in instruments if item.kind in {"future", "benchmark"}},
            {("future", "RELIANCE"), ("benchmark", "NIFTY 50")},
        )

    def test_subscribe_uses_async_sfeed_and_maps_market_fields(self) -> None:
        stopped = threading.Event()
        received: list[dict[str, object]] = []
        events: list[str] = []

        class FakeMessage:
            def model_dump(self) -> dict[str, object]:
                return {
                    "instrument_token": "123",
                    "last_traded_price": 99.5,
                    "volume_traded_today": 1000,
                    "buy": [{"price": 99.4}],
                    "sell": [{"price": 99.6}],
                }

        class FakeWebsocket:
            async def __aenter__(self) -> "FakeWebsocket":
                self.on_connect()
                return self

            async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
                del exc_type, exc, traceback
                return None

            async def subscribe_depth(self, tokens: list[object]) -> None:
                self.tokens = tokens

            async def __anext__(self) -> FakeMessage:
                stopped.set()
                return FakeMessage()

        websocket = FakeWebsocket()

        class FakeClient:
            def create_websocket(self) -> FakeWebsocket:
                return websocket

        market_data = KotakMarketData.__new__(KotakMarketData)
        market_data.client = FakeClient()
        asyncio.run(
            market_data.subscribe(
                [Instrument("123", "nse_fo", "RELIANCE-CE", "RELIANCE", "option")],
                received.append,
                lambda error: events.append(str(error)),
                lambda message: events.append(str(message)),
                lambda: events.append("connected"),
                stopped,
            )
        )

        self.assertEqual(events, ["connected"])
        self.assertEqual(len(websocket.tokens), 1)
        self.assertEqual(
            received,
            [
                {
                    "instrument_token": "123",
                    "last_traded_price": 99.5,
                    "volume_traded_today": 1000,
                    "buy": [{"price": 99.4}],
                    "sell": [{"price": 99.6}],
                    "volume": 1000,
                    "buy_price": 99.4,
                    "sell_price": 99.6,
                }
            ],
        )

    def test_implied_volatility_round_trip(self) -> None:
        theoretical = black_scholes_price(100, 100, 30 / 365, 0.06, 0.25, "CE")
        result = implied_volatility(theoretical, 100, 100, 30 / 365, 0.06, "CE")
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result or 0, 0.25, delta=1e-4)

    def test_option_flow_uses_underlying_confirmation(self) -> None:
        call = option_flow("CE", 10, 2, 1)
        put = option_flow("PE", 10, 2, -1)
        self.assertEqual(call, {"activity": "long_build_up", "underlying_confirmation": "confirmed"})
        self.assertEqual(put, {"activity": "long_build_up", "underlying_confirmation": "confirmed"})

    def test_analyzer_reports_option_oi_and_concentration(self) -> None:
        spot = Instrument("spot", "nse_cm", "RELIANCE", "RELIANCE", "spot")
        option = Instrument(
            "call",
            "nse_fo",
            "RELIANCE-CE",
            "RELIANCE",
            "option",
            date.today(),
            100,
            "CE",
        )
        analyzer = OptionAnalyzer([spot, option], 0.06, 14)
        analyzer.process({"tk": "spot", "ltp": 101, "v": 1000})
        analyzer.process({"tk": "call", "ltp": 4, "oi": 500, "v": 200, "bp": 3.9, "sp": 4.1})
        analyzer.process({"tk": "call", "ltp": 4.2, "oi": 550, "v": 250, "bp": 4.1, "sp": 4.3})
        snapshot = analyzer.snapshot("RELIANCE")
        self.assertEqual(snapshot["oi_summary"]["call_oi"], 550)
        self.assertEqual(snapshot["options"][0]["oi_change"], 50)
        self.assertAlmostEqual(snapshot["options"][0]["premium_change"], 0.2)
        self.assertEqual(snapshot["options"][0]["premium_direction"], "rising")
        self.assertEqual(snapshot["options"][0]["oi_concentration_percent"], 100)

    def test_analyzer_includes_nearest_future_and_benchmark_changes(self) -> None:
        instruments = [
            Instrument("spot", "nse_cm", "RELIANCE", "RELIANCE", "spot"),
            Instrument("future", "nse_fo", "RELIANCE-FUT", "RELIANCE", "future"),
            Instrument("index", "nse_cm", "NIFTY 50", "NIFTY 50", "benchmark"),
        ]
        analyzer = OptionAnalyzer(instruments, 0.06, 14)
        analyzer.process({"tk": "spot", "ltp": 100, "v": 1000})
        analyzer.process({"tk": "future", "ltp": 101, "oi": 2000})
        analyzer.process({"tk": "future", "ltp": 102, "oi": 2050})
        analyzer.process({"tk": "index", "ltp": 24000})
        analyzer.process({"tk": "index", "ltp": 24100})
        snapshot = analyzer.process({"tk": "spot", "ltp": 101, "v": 1100})

        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["futures"]["price"], 102)
        self.assertEqual(snapshot["futures"]["oi_change"], 50)
        self.assertEqual(snapshot["market_direction"]["change"], 100)
        self.assertAlmostEqual(snapshot["market_direction"]["change_percent"], 100 / 24000 * 100)

    def test_future_and_benchmark_resolvers_select_configured_live_contracts(self) -> None:
        rows = [
            {
                "pSymbol": "future-later",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-FUT-LATER",
                "pInstType": "FUTSTK",
                "pExpiryDate": "2030-01-10",
            },
            {
                "pSymbol": "future-nearest",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-FUT-NEAR",
                "pInstType": "FUTSTK",
                "pExpiryDate": "2030-01-03",
            },
        ]
        futures = resolve_future_instruments(rows, ["RELIANCE"], today=date(2030, 1, 1))
        benchmark = resolve_benchmark_instrument(
            [
                {
                    "pSymbol": "nifty-token",
                    "pSymbolName": "NIFTY 50",
                    "pTrdSymbol": "NIFTY 50",
                    "pInstType": "INDEX",
                }
            ],
            "NIFTY 50",
        )

        self.assertEqual(futures[0].token, "future-nearest")
        self.assertEqual(futures[0].kind, "future")
        self.assertEqual(benchmark.token, "nifty-token")
        self.assertEqual(benchmark.kind, "benchmark")

    def test_instrument_resolver_selects_nearest_expiry_and_atm_range(self) -> None:
        spot_rows = [
            {
                "pSymbol": "spot-token",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-EQ",
                "pInstType": "EQ",
            }
        ]
        spot = resolve_spot_instruments(spot_rows, ["RELIANCE"])
        self.assertEqual(spot["RELIANCE"].token, "spot-token")
        rows = []
        for expiry in ("2030-01-03", "2030-01-10"):
            for strike in (90, 100, 110):
                for option_type in ("CE", "PE"):
                    rows.append(
                        {
                            "pSymbol": f"{expiry}-{strike}-{option_type}",
                            "pSymbolName": "RELIANCE",
                            "pTrdSymbol": f"RELIANCE-{strike}-{option_type}",
                            "pExpiryDate": expiry,
                            "dStrikePrice": str(strike),
                            "pOptionType": option_type,
                            "pLotSize": "250",
                        }
                    )
        options = resolve_option_instruments(
            rows,
            {"RELIANCE": 101},
            ["RELIANCE"],
            strikes_each_side=1,
            today=date(2030, 1, 1),
        )
        self.assertEqual(len(options), 6)
        self.assertEqual({option.expiry for option in options}, {date(2030, 1, 3)})
        self.assertEqual({option.strike for option in options}, {90, 100, 110})

    def test_instrument_resolver_accepts_epoch_second_expiry_from_scrip_master(self) -> None:
        expiry = str(
            int(datetime(2030, 1, 3, tzinfo=timezone.utc).timestamp())
        )
        rows = [
            {
                "pSymbol": f"RELIANCE-{option_type}",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": f"RELIANCE-100-{option_type}",
                "pExpiryDate": expiry,
                "dStrikePrice;": "10000",
                "pOptionType": option_type,
            }
            for option_type in ("CE", "PE")
        ]

        options = resolve_option_instruments(
            rows,
            {"RELIANCE": 100},
            ["RELIANCE"],
            strikes_each_side=None,
        )

        self.assertEqual({option.expiry for option in options}, {date(2030, 1, 3)})
        self.assertEqual({option.strike for option in options}, {100})
        self.assertEqual({option.option_type for option in options}, {"CE", "PE"})

    def test_instrument_resolver_corrects_epoch_year_from_kotak_trading_symbol(self) -> None:
        rows = [
            {
                "pSymbol": "144276",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE26DEC1460PE",
                "pExpiryDate": "1483021800",
                "readableExpiryDate": "29-Dec-2016",
                "dStrikePrice;": "146000",
                "pOptionType": "PE",
            }
        ]

        options = resolve_option_instruments(
            rows,
            {"RELIANCE": 1460},
            ["RELIANCE"],
            strikes_each_side=None,
            today=date(2026, 12, 23),
        )

        self.assertEqual(options[0].expiry, date(2026, 12, 29))
        self.assertEqual(options[0].strike, 1460)
        self.assertEqual(options[0].option_type, "PE")

    def test_instrument_resolver_includes_filter_diagnostics_when_no_options_match(self) -> None:
        rows = [
            {
                "pSymbol": "bad-expiry",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-100-CE",
                "pExpiryDate": "not-a-date",
                "dStrikePrice": "100",
                "pOptionType": "CE",
            },
            {
                "pSymbol": "future-contract",
                "pSymbolName": "RELIANCE",
                "pTrdSymbol": "RELIANCE-FUT",
                "pExpiryDate": "2030-01-03",
                "dStrikePrice": "100",
                "pOptionType": "XX",
            },
            {
                "pSymbol": "other-symbol",
                "pSymbolName": "TCS",
                "pTrdSymbol": "TCS-100-CE",
                "pExpiryDate": "2030-01-03",
                "dStrikePrice": "100",
                "pOptionType": "CE",
            },
        ]

        with self.assertRaisesRegex(
            ValueError,
            r"rows_matching_underlying=2.*unrecognized_option_type=1.*"
            r"unparseable_expiry=1.*available_underlyings=.*TCS",
        ):
            resolve_option_instruments(
                rows,
                {"RELIANCE": 100},
                ["RELIANCE"],
                strikes_each_side=None,
                today=date(2029, 1, 1),
            )

    def test_vwap_and_atr_do_not_claim_unobserved_history(self) -> None:
        state = UnderlyingState(history_bars=2)
        state.update({"last_traded_price": 100, "volume": 1000})
        state.update({"last_traded_price": 101, "volume": 1100})
        self.assertEqual(state.summary(2)["vwap"], 101)
        self.assertIsNone(state.summary(2)["atr"])


if __name__ == "__main__":
    unittest.main()
