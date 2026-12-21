"""Offline fixtures only. Exercise the Paper HTTP and IEX WebSocket boundaries."""
from datetime import datetime
import json
import ssl
import sys
import traceback
import types
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import alpaca_us as api


KEY, SECRET = "PK" + "X" * 18, "fixture0" * 5
DAY = "2026-12-21"
ACCOUNT = dict(account_number="PA00001", currency="USD", cash="2000.45",
               equity="2201.25", buying_power="8000", id="unused-provider-data")
POSITION = dict(asset_class="us_equity", symbol="AAPL", qty="1.25",
                current_price="210.15", avg_entry_price="201.1234")
BAR = dict(o=200, h=210, l=195, c=205.25, v=900, t=DAY + "T14:30:00Z")
TRADE = dict(T="t", S="AAPL", t=DAY + "T14:31:00.123456789Z", p=204.23, s=5)
QUOTE = dict(T="q", S="AAPL", t=DAY + "T14:31:01Z", bp=204, ap=204.34)
CONNECTED = dict(T="success", msg="connected")
AUTH = dict(T="success", msg="authenticated")
ACK = dict(T="subscription", trades=["AAPL"], quotes=["AAPL"])
OPEN_SOCKET = api._socket
TLS_CONTEXT = api._context


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(api, "HTTPSConnection"))
        self.socket = self.enterContext(patch.object(api, "_socket"))
        self.ws = self.socket.return_value.__enter__.return_value
        self.now = self.enterContext(patch.object(api, "_now", return_value=datetime.fromisoformat(
            DAY + "T14:32:23Z")))
        self.time = self.enterContext(patch.object(api, "time"))
        self.time.monotonic.return_value = 100
        self.enterContext(patch.object(api, "_next_call", 0))
        self.enterContext(patch.object(api, "_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
        self.guard = MagicMock(return_value=True)
        self.client = api.AlpacaUS(KEY, SECRET, guard=self.guard)
        self.replies = []
        self.http.return_value.getresponse.side_effect = self.replies
        self.events = []

    def reply(self, data, status=200):
        reply = MagicMock()
        reply.__enter__.return_value = reply
        reply.status = status
        reply.read.return_value = data if type(data) is bytes else json.dumps(data).encode()
        self.replies.append(reply)
        return reply

    def calendar(self, day=DAY, close="16:00"):
        self.reply([dict(date=day, open="09:30", close=close)])

    def frames(self, *rows):
        def receive(timeout):
            if frames:
                return json.dumps(frames.pop(0))
            self.time.monotonic.return_value += timeout
            raise TimeoutError
        frames = [x if isinstance(x, list) else [x] for x in rows]
        self.ws.recv.side_effect = receive

    def stream(self, symbols=("AAPL",), seconds=1):
        self.client.stream(symbols, seconds, self.events.append)

    def error(self, category, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except api.ProviderError as error:
            self.assertEqual(category, error.code)
            report = traceback.format_exc()
            for value in (KEY, SECRET, ACCOUNT["account_number"], ACCOUNT["id"]):
                self.assertNotIn(value, report)
        else:
            self.fail("expected " + category)

    def test_reject_wrong_keys_and_unknown_routes_without_io(self):
        for key, secret in (("AK" + KEY[2:], SECRET), ("X" * 20, SECRET), (KEY, SECRET + "\n"),
                            ("PK", SECRET), (KEY, " "), (None, SECRET), (KEY, None)):
            self.error("credentials", api.AlpacaUS, key, secret, guard=self.guard)
        for resource in ("orders", "/v2/account", "https://other.invalid", "account?foo=1"):
            self.error("response", self.client._get, resource)
        self.http.assert_not_called()
        self.socket.assert_not_called()

    def test_reject_bad_subscriptions_symbols_and_dates_locally(self):
        for symbol in ("../", "AAPL?x", "aapl", "*", "", "AAAAAA", None):
            self.error("symbol", self.client.bars, symbol, DAY)
            self.error("symbol", self.stream, [symbol])
        for symbols in (["A", "B", "C", "D"], [], ["A", "A"], "AAPL"):
            self.error("symbol", self.stream, symbols)
        for duration in (0, True, 61, float("nan")):
            self.error("subscription", self.stream, ["AAPL"], duration)
        for day in ("2026-02-29", "20260101", None):
            self.error("response", self.client.bars, "AAPL", day)
        self.http.assert_not_called()
        self.socket.assert_not_called()

    def test_account_whitelists_fields_and_never_treats_margin_as_cash(self):
        self.reply(ACCOUNT)
        self.reply([POSITION])
        self.assertEqual(self.client.account(), dict(
            account="PA00001", currency="USD", cash="2000.45", available=None, equity="2201.25",
            positions=[dict(symbol="AAPL", qty="1.25", price="210.15", avg="201.1234")]))
        requests = self.http.return_value.request.call_args_list
        self.assertEqual([r.args for r in requests], [("GET", "/v2/account"), ("GET", "/v2/positions")])
        for req, connection in zip(requests, self.http.call_args_list):
            self.assertEqual(connection.args, ("paper-api.alpaca.markets",))
            self.assertEqual(connection.kwargs["timeout"], 8)
            self.assertEqual(req.kwargs["headers"]["APCA-API-KEY-ID"], KEY)
            self.assertEqual(req.kwargs["headers"]["APCA-API-SECRET-KEY"], SECRET)
        self.assertAlmostEqual(self.time.sleep.call_args.args[0], 0.35)

    def test_suffix_is_checked_before_positions_and_case_insensitive(self):
        for suffix in ("", "1", "abc&", 1234):
            self.error("account_mismatch", self.client.account, suffix)
        self.http.assert_not_called()
        self.reply(ACCOUNT)
        self.error("account_mismatch", self.client.account, "0002")
        self.assertEqual(self.http.call_count, 1)
        self.reply(dict(ACCOUNT, account_number="PA00bC1D"))
        self.reply([])
        self.assertEqual(self.client.account(expected_suffix="Bc1d")["positions"], [])
        self.assertEqual(self.http.call_count, 3)

    def test_tls_verified_iex_socket_without_proxy_or_opening_secrets(self):
        connect = MagicMock()
        package = types.ModuleType("websockets")
        package.__version__ = "15.0.1"
        module = types.ModuleType("websockets.sync.client")
        module.connect = connect
        context = TLS_CONTEXT()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertIsNone(context.keylog_filename)
        with patch.dict(sys.modules, {"websockets": package, "websockets.sync.client": module}):
            OPEN_SOCKET()
            package.__version__ = "unsupported"
            self.error("dependency", OPEN_SOCKET)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(connect.call_args.args, ("wss://stream.data.alpaca.markets/v2/iex",))
        kwargs = connect.call_args.kwargs
        self.assertIsNone(kwargs["proxy"])
        self.assertTrue(kwargs["logger"].disabled)
        self.assertNotIn("additional_headers", kwargs)
        self.assertEqual(kwargs["open_timeout"], 8)

    def test_invalid_account_or_positions_never_yield_partial_results(self):
        for row in (dict(ACCOUNT, currency="KRW"), dict(ACCOUNT, cash="NaN"),
                    dict(ACCOUNT, account_number=None), dict(ACCOUNT, equity=True)):
            self.reply(row)
            self.error("response", self.client.account)
        for rows in ([POSITION, POSITION], [dict(POSITION, asset_class="crypto")],
                     [dict(POSITION, current_price="-20")], [dict(POSITION, qty=None)]):
            self.reply(ACCOUNT)
            self.reply(rows)
            self.error("response", self.client.account)

    def test_untrusted_error_bodies_and_redirects_never_forwarded(self):
        for status, code in ((401, "auth"), (403, "auth"), (429, "rate"),
                             (301, "network"), (307, "network"), (502, "network")):
            reply = self.reply({"message": SECRET}, status=status)
            self.error(code, self.client.account)
            reply.read.assert_not_called()
        self.assertEqual(self.http.call_count, 6)

    def test_transport_errors_are_sanitized(self):
        for failure, code in ((TimeoutError, "timeout"), (ssl.SSLError, "tls"), (OSError, "network")):
            self.http.return_value.request.side_effect = failure(SECRET)
            self.error(code, self.client.account)
        self.assertEqual(str(api.ProviderError(SECRET)), "response")

    def test_malformed_duplicate_nonfinite_and_oversized_responses(self):
        for raw in (b"bad", b'{"cash":0,"cash":1}', b'{"v":Infinity}', b" " * (api._MAX_BYTES + 1)):
            self.reply(raw)
            self.error("response", self.client.account)

    def test_guard_fail_closed_before_after_and_between_requests(self):
        self.guard.side_effect = RuntimeError(SECRET)
        self.error("cancelled", self.client.account)
        self.http.assert_not_called()
        self.guard.side_effect = None
        reply = self.reply(ACCOUNT)
        def interrupt(_):
            self.guard.return_value = False
            return json.dumps(ACCOUNT)
        reply.read.side_effect = interrupt
        self.error("cancelled", self.client.account)
        self.assertEqual(self.http.call_count, 1)
        self.http.return_value.close.assert_called_once()

    def test_winter_bars_pages_utc_raw_prices_and_closed_minutes(self):
        self.calendar()
        self.reply(dict(symbol="AAPL", bars=[dict(BAR, t=DAY + "T14:31:00Z")], next_page_token="a&b="))
        self.reply(dict(symbol="AAPL", bars=[dict(BAR, t=DAY + "T14:29:00Z"), BAR,
                                            dict(BAR, t=DAY + "T14:32:00Z")], next_page_token=None))
        result = self.client.bars("AAPL", DAY)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], dict(symbol="AAPL", at=BAR["t"], open="200", high="210",
                                         low="195", close="205.25", volume=900))
        self.assertEqual([c.args[0] for c in self.http.call_args_list],
                         ["paper-api.alpaca.markets", "data.alpaca.markets", "data.alpaca.markets"])
        request = self.http.return_value.request.call_args
        self.assertEqual(request.args[0], "GET")
        url = urlsplit(request.args[1])
        self.assertEqual(url.path, "/v2/stocks/AAPL/bars")
        query = parse_qs(url.query)
        self.assertEqual(query["start"], [DAY + "T14:30:00+00:00"])
        self.assertEqual(query["end"], [DAY + "T14:31:59+00:00"])
        self.assertEqual(query["page_token"], ["a&b="])
        self.assertEqual((query["feed"], query["timeframe"], query["adjustment"]),
                         (["iex"], ["1Min"], ["raw"]))

    def test_dst_early_close_and_holiday(self):
        day = "2025-07-03"
        self.calendar(day, "13:00")
        self.reply(dict(symbol="BRK.B", bars=[dict(BAR, t=day + "T" + at)
                                             for at in ("13:30:00Z", "16:59:00Z", "17:00:00Z")]))
        self.assertEqual(len(self.client.bars("BRK.B", day)), 2)
        self.reply([])
        self.assertEqual(self.client.bars("AAPL", "2025-07-04"), [])
        self.assertEqual(self.http.call_count, 3)

    def test_wrong_symbol_bad_ohlc_duplicate_minutes_and_pagination_loop(self):
        for rows in ([BAR, BAR], [dict(BAR, v=True)], [dict(BAR, h=190)], [dict(BAR, t="invalid")],
                     [dict(BAR, t=DAY + "T14:30:00.000000001Z")]):
            self.calendar()
            self.reply(dict(symbol="AAPL", bars=rows))
            self.error("response", self.client.bars, "AAPL", DAY)
        self.calendar()
        self.reply(dict(symbol="MSFT", bars=[BAR]))
        self.error("response", self.client.bars, "AAPL", DAY)
        self.calendar()
        for _ in range(2):
            self.reply(dict(symbol="AAPL", bars=[], next_page_token="same"))
        self.error("response", self.client.bars, "AAPL", DAY)

    def test_iex_batch_subscription_filters_times_and_one_sided_quotes(self):
        self.calendar()
        self.frames(CONNECTED, AUTH, ACK, [TRADE, dict(QUOTE, bp=0), dict(TRADE, S="MSFT"),
                    dict(TRADE, t=DAY + "T14:29:59Z"), dict(TRADE, t=DAY + "T21:00:00Z"), QUOTE])
        self.stream()
        self.assertEqual(self.events, [
            dict(kind="trade", at=TRADE["t"], symbol="AAPL", price="204.23", size=5),
            dict(kind="quote", at=QUOTE["t"], symbol="AAPL", bid="204", ask="204.34")])
        self.assertEqual([json.loads(c.args[0]) for c in self.ws.send.call_args_list], [
            dict(action="auth", key=KEY, secret=SECRET),
            dict(action="subscribe", trades=["AAPL"], quotes=["AAPL"])])
        self.socket.return_value.__exit__.assert_called_once()

    def test_stream_closed_market_and_handshake_timeout(self):
        self.reply([])
        self.error("closed", self.stream)
        self.socket.assert_not_called()
        self.calendar()
        self.frames()
        self.error("timeout", self.stream)
        self.ws.send.assert_not_called()

    def test_stream_reject_unauthorized_and_incomplete_ack(self):
        for frames, code in (([AUTH], "subscription"),
                             ([CONNECTED, dict(T="error", code=402, msg=SECRET)], "auth"),
                             ([CONNECTED, AUTH, dict(T="error", code=406, msg=SECRET)], "rate"),
                             ([CONNECTED, AUTH, dict(ACK, trades=["MSFT"])], "subscription")):
            self.calendar()
            self.frames(*frames)
            self.error(code, self.stream)
        self.assertFalse(self.events)

    def test_cancel_after_connection_prevents_authentication(self):
        self.calendar()
        def stop(*args):
            self.guard.return_value = False
            return self.ws
        self.socket.return_value.__enter__.side_effect = stop
        self.error("cancelled", self.stream)
        self.ws.send.assert_not_called()
        self.socket.return_value.__exit__.assert_called_once()

    def test_cancel_inside_a_batched_frame_suppresses_remaining_events(self):
        self.calendar()
        self.frames(CONNECTED, AUTH, ACK, [TRADE, QUOTE])
        def stop(row):
            self.events.append(row)
            self.guard.return_value = False
        self.error("cancelled", self.client.stream, ["AAPL"], 1, stop)
        self.assertEqual(len(self.events), 1)
        self.assertFalse(api._STREAM_LOCK.locked())

    def test_future_or_stale_wire_events_are_rejected(self):
        for clock in ("14:32:24Z", "14:30:22Z"):
            self.calendar()
            self.frames(CONNECTED, AUTH, ACK, dict(TRADE, t=DAY + "T" + clock))
            self.error("response", self.stream)
        self.assertFalse(self.events)

    def test_close_failure_is_sanitized_and_frees_stream_slot(self):
        self.calendar()
        self.frames(CONNECTED, AUTH, ACK)
        self.socket.return_value.__exit__.side_effect = RuntimeError(SECRET)
        self.error("network", self.stream)
        self.assertFalse(api._STREAM_LOCK.locked())


if __name__ == "__main__":
    unittest.main()
