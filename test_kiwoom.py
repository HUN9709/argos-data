"""No network traffic or credential files. Mock only the HTTP and WebSocket boundaries."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import ssl
import sys
from threading import Event
import traceback
import types
import unittest
from unittest.mock import MagicMock, patch

import kiwoom


NOW = datetime.fromisoformat("2026-12-18T10:00:03.456+09:00")
SYMBOL = "005930"
KEY, SECRET, TOKEN = "fixture-AppKey", "fixture-private-key", "fixture-only-token"
AUTH = dict(return_code=0, token_type="bearer", expires_dt="20261218103000", token=TOKEN)
BAR = dict(cntr_tm="20261218095500", open_pric="+92000", high_pric="93000",
           low_pric="-91500", cur_prc="-91900", trde_qty="1234")
CHART = dict(return_code=0, stk_cd=SYMBOL, stk_min_pole_chart_qry=[BAR])
LOGIN = dict(trnm="LOGIN", return_code=0)
REG = dict(trnm="REG", return_code="0")
TICK = {"20": "100002", "10": "-91900", "15": "-23", "13": "153171", "9081": "KRX"}
QUOTE = dict(type="0B", item=SYMBOL, values=TICK)
FRAME = dict(trnm="REAL", data=[QUOTE])


class Socket:
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout):
        frame = next(self.frames)
        if isinstance(frame, Exception):
            raise frame
        return json.dumps(frame)


class KiwoomTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(kiwoom, "_now", return_value=NOW))
        self.timer = self.enterContext(patch.object(kiwoom.time, "monotonic", return_value=1))
        self.sleep = self.enterContext(patch.object(kiwoom.time, "sleep"))
        self.http = self.enterContext(patch.object(kiwoom, "HTTPSConnection"))
        self.ws = self.enterContext(patch.object(kiwoom, "_socket"))
        self.client = kiwoom.KiwoomMock(KEY, SECRET)
        self.stop = Event()
        self.responses = []
        self.http.return_value.getresponse.side_effect = self.responses

    def reply(self, data, status=200, name=None):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.getheader.return_value = name or "ka10080"
        response.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.responses.append(response)

    def check_error(self, code, fn, *args):
        try:
            fn(*args)
        except kiwoom.KiwoomError as error:
            self.assertEqual(error.code, code)
            printed = traceback.format_exc()
            for secret in (KEY, SECRET, TOKEN):
                self.assertNotIn(secret, printed)
            return
        self.fail(f"expected {code}")

    def stream(self, *frames):
        self.ws.return_value = Socket(*frames)
        return self.client.stream([SYMBOL], self.stop)

    def test_secret_validation_and_endpoints_are_closed(self):
        for invalid in (None, True, [], "가" * 10, "header\r\ninjection", "", "x" * 1025):
            self.check_error("credentials", kiwoom.KiwoomMock, invalid, SECRET)
        for path, tr in (("/api/dostk/ordr", "kt10000"), ("/api/dostk/acnt", "ka00001"),
                         ("/api/dostk/chart", "kt10000"), ("https://other.invalid/", "ka10080")):
            self.check_error("response", kiwoom._request, path, {}, {"api-id": tr})
        self.http.assert_not_called()
        self.ws.assert_not_called()

    def test_invalid_symbol_or_limits_never_contact_server(self):
        for symbol in ("A005930", "005930_NX", "005930_AL", "００５９３０", 5930, "005930\n"):
            self.check_error("symbol", self.client.bars, symbol)
        for n in (0, -1, True, 901):
            self.check_error("symbol", self.client.bars, SYMBOL, n)
        for symbols in ([], SYMBOL, [SYMBOL] * 2, [None], [str(i).zfill(6) for i in range(201)]):
            self.check_error("symbol", next, self.client.stream(symbols, self.stop))
        self.stop.set()
        self.assertEqual(list(self.stream()), [])
        self.http.assert_not_called()
        self.ws.assert_not_called()

    def test_token_reuse_and_preexpiry_rotation(self):
        self.reply(AUTH)
        self.reply(dict(AUTH, token="replacement", expires_dt="20261219102900"))
        for _ in range(2):
            self.assertEqual(self.client.authenticate(), "2026-12-18T10:30:00.000+09:00")
        self.assertEqual(self.http.call_count, 1)
        host = self.http.call_args.args[0]
        tls = self.http.call_args.kwargs["context"]
        self.assertEqual(host, "mockapi.kiwoom.com")
        self.assertTrue(tls.check_hostname)
        self.assertEqual(tls.verify_mode, ssl.CERT_REQUIRED)
        method, path, raw, headers = self.http.return_value.request.call_args.args
        self.assertEqual((method, path), ("POST", "/oauth2/token"))
        self.assertNotIn("authorization", headers)
        self.assertEqual(json.loads(raw), dict(grant_type="client_credentials", appkey=KEY, secretkey=SECRET))
        self.clock.return_value = NOW.replace(minute=29)
        self.assertEqual(self.client.authenticate(), "2026-12-19T10:29:00.000+09:00")
        self.assertEqual(self.http.call_count, 2)
        self.assertNotIn(KEY, repr(self.client))

    def test_errors_redact_provider_text_and_transport_failures(self):
        for data, status, code in (
                (dict(return_code=3, return_msg=SECRET), 200, "auth"),
                (dict(return_code=3, return_msg="[1700:" + KEY + "]"), 200, "rate"),
                (dict(AUTH, expires_dt="20261218100100"), 200, "expiry"),
                (dict(AUTH, token=TOKEN + "\r\n"), 200, "token"),
                (dict(AUTH, token_type="other"), 200, "token_type"),
                (dict(AUTH, expires_dt="20260230000000"), 200, "expiry"),
                (dict(AUTH, return_code=False), 200, "response"),
                (b'{"return_code":0,"return_code":0}', 200, "response"),
                (b"\0", 200, "response"),
                (b"Z" * (kiwoom._MAX_BYTES + 1), 200, "response"),
                (AUTH, 302, "network"), (AUTH, 403, "auth"), (AUTH, 429, "rate")):
            self.reply(data, status)
            self.check_error(code, self.client.authenticate)
        self.assertEqual(self.http.call_count, len(self.responses))
        for exc, code in ((ssl.SSLError(SECRET), "tls"), (OSError(KEY), "network"),
                          (TimeoutError(TOKEN), "timeout")):
            self.http.return_value.request.side_effect = exc
            self.check_error(code, self.client.authenticate)

    def test_only_known_provider_diagnostics_survive(self):
        for status, code, msg, safe in ((200, 3, "[8030:", "8030"), (403, 3, "CODE=8001 ", "8001"),
                                        (401, 8010, "", "8010"), (403, 3, "[1234:", None),
                                        (200, 3, "CODE=8001234", None)):
            self.reply(dict(return_code=code, return_msg=msg + SECRET), status)
            with self.assertRaises(kiwoom.KiwoomError) as cm:
                self.client.authenticate()
            self.assertEqual((cm.exception.code, cm.exception.provider_code), ("auth", safe))
            self.assertNotIn(SECRET, str(cm.exception))

        for code in ("8030", "8031"):
            self.assertIn("‘모의투자 APP KEY 관리’에서 발급한 두 값을 ‘키 붙여넣기’로 교체하세요.",
                          str(kiwoom.KiwoomError("auth", code)))

    def test_five_minute_end_time_absolute_prices_and_closed_bars_only(self):
        self.reply(AUTH)
        self.reply(dict(CHART, stk_min_pole_chart_qry=[
            dict(BAR, cntr_tm="20261218100000"), BAR, dict(BAR, cntr_tm="20261218095000")]))
        bars = self.client.bars(SYMBOL)
        method, path, raw, headers = self.http.return_value.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/dostk/chart"))
        self.assertEqual(headers["api-id"], "ka10080")
        self.assertEqual(headers["authorization"], "Bearer " + TOKEN)
        self.assertEqual(json.loads(raw), dict(stk_cd=SYMBOL, tic_scope="5", upd_stkpc_tp="0"))
        self.assertEqual([b["occurred"][11:16] for b in bars], ["09:55", "10:00"])
        self.assertEqual(bars[-1], dict(kind="bar", symbol=SYMBOL, open=92000, high=93000, low=91500,
                                        close=91900, volume=1234, occurred="2026-12-18T10:00:00.000+09:00",
                                        collected=NOW.isoformat(timespec="milliseconds"),
                                        available=NOW.isoformat(timespec="milliseconds")))
        self.reply(dict(CHART, stk_min_pole_chart_qry=[]))
        self.assertEqual(self.client.bars(SYMBOL), [])
        self.assertGreaterEqual(self.sleep.call_args.args[0], 1)
        self.assertEqual(self.http.call_count, 3)

    def test_reject_inconsistent_bars(self):
        self.reply(AUTH)
        for row in (dict(BAR, cntr_tm="20261218095100"), dict(BAR, high_pric="0"),
                    dict(BAR, low_pric="93001"), dict(BAR, cur_prc="1.2"), dict(BAR, trde_qty=False)):
            self.reply(dict(CHART, stk_min_pole_chart_qry=[row]))
            self.check_error("response", self.client.bars, SYMBOL)
        self.reply(dict(CHART, stk_cd="005930_NX"))
        self.check_error("response", self.client.bars, SYMBOL)
        self.reply(CHART, name="kt10000")
        self.check_error("response", self.client.bars, SYMBOL)
        self.reply(dict(return_code=3, return_msg="[8005:" + TOKEN + "]"))
        self.check_error("auth", self.client.bars, SYMBOL)

    def test_websocket_login_register_ping_and_quote_filtering(self):
        self.reply(AUTH)
        ping = dict(trnm="PING")
        others = dict(trnm="REAL", data=[dict(type="00"), dict(QUOTE, item="000660"),
                                         dict(QUOTE, values={**TICK, "9081":"NXT"})])
        with closing(self.stream(LOGIN, ping, REG, TimeoutError(), others, FRAME)) as events:
            self.assertEqual(next(events), dict(kind="subscribed", collected=NOW.isoformat(timespec="milliseconds")))
            self.assertEqual(next(events), dict(kind="tick", symbol=SYMBOL, price=91900, volume=23,
                                               cumulative=153171, occurred="2026-12-18T10:00:02.000+09:00",
                                               collected=NOW.isoformat(timespec="milliseconds"),
                                               available=NOW.isoformat(timespec="milliseconds")))
            self.stop.set()
            self.assertEqual(list(events), [])
        self.assertEqual(self.ws.return_value.sent, [
            dict(trnm="LOGIN", token=TOKEN),
            dict(trnm="REG", grp_no="1", refresh="0", data=[dict(type=["0B"], item=[SYMBOL])]),
            ping])
        self.assertTrue(self.ws.return_value.closed)

    def test_stream_errors_require_new_subscription(self):
        self.reply(AUTH)
        self.reply(AUTH)
        for reply, code in (((REG,), "subscription"), ((dict(LOGIN, return_code=1),), "auth"),
                            ((LOGIN, dict(REG, return_code=1)), "subscription"),
                            ((LOGIN, dict(trnm="SYSTEM", return_msg=SECRET)), "subscription"),
                            ((OSError(KEY),), "network"), ((ssl.SSLError(TOKEN),), "tls")):
            self.check_error(code, next, self.stream(*reply))
            self.assertTrue(self.ws.return_value.closed)
        self.assertEqual(self.http.call_count, 2)

    def test_subscription_deadline(self):
        self.reply(AUTH)
        self.client.authenticate()
        self.timer.side_effect = [0, 10]
        self.check_error("timeout", next, self.stream())

    def test_invalid_and_future_ticks_fail_closed(self):
        self.reply(AUTH)
        for field, value in (("20", "100004"), ("20", "999999"), ("15", ""), ("13", "2")):
            malformed = dict(FRAME, data=[dict(QUOTE, values={**TICK, field:value})])
            events = self.stream(LOGIN, REG, malformed)
            next(events)
            self.check_error("response", next, events)

    def test_single_session_and_renewal(self):
        self.reply(AUTH)
        events = self.stream(LOGIN, REG)
        next(events)
        self.check_error("subscription", next, self.client.stream([SYMBOL], self.stop))
        self.clock.return_value += timedelta(minutes=29)
        self.check_error("renew", next, events)
        self.assertTrue(self.ws.return_value.closed)
        self.reply(dict(AUTH, token="new", expires_dt="20261219103000"))
        with closing(self.stream(LOGIN, REG)) as events:
            self.assertEqual(next(events)["kind"], "subscribed")
            self.assertEqual(self.ws.return_value.sent[0]["token"], "new")


class SocketBoundaryTests(unittest.TestCase):
    def test_only_mock_tls_no_proxies_or_frame_logs(self):
        module = types.ModuleType("websockets.sync.client")
        module.connect = MagicMock()
        with patch.dict(sys.modules, {"websockets.sync.client": module}):
            kiwoom._socket()
        self.assertEqual(module.connect.call_args.args, ("wss://mockapi.kiwoom.com:10000/api/websocket",))
        options = module.connect.call_args.kwargs
        self.assertIsNone(options["proxy"])
        self.assertTrue(options["logger"].disabled)
        self.assertEqual(options["ssl"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(options["ssl"].check_hostname)

    def test_websocket_module_required_only_for_streaming(self):
        with patch.dict(sys.modules, {"websockets.sync.client": None}), self.assertRaises(kiwoom.KiwoomError) as cm:
            kiwoom._socket()
        self.assertEqual(cm.exception.code, "dependency")


if __name__ == "__main__":
    unittest.main()
