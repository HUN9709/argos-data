"""Synthetic paper fixtures only. Replace both network boundaries before use."""
from datetime import datetime
import json
import ssl
import sys
import traceback
import types
import unittest
from unittest.mock import MagicMock, patch

import kiwoom_us as api


KEY = "sample-key-local"
SECRET = "sample-private-local"
TOKEN = "sample-token-local"
ACCOUNT = "0000123456"
DAY = "2026-12-21"
NOW = datetime.fromisoformat(DAY + "T14:33:02+00:00")
AUTH = dict(token_type="Bearer", token=TOKEN, expires_dt="20261222000500")
USD = dict(crnc_code="USD", fc_entra="0012.3400", fc_ord_alowa="5.6789",
           fc_pymn_alowa="99")
POSITION = dict(crnc_code="USD", stk_cd="AAPL", poss_qty="000000000002",
                qty="000000000001", now_pric="210.1111", frgn_stk_book_uv="202.1200")
BAR = dict(cntr_tm="20261221093000", bus_dt="20261221", open_pric="210.1234",
           high_pric="211.0000", low_pric="209.8888", cur_prc="210.9999", trde_qty="0157")
FE = dict(type="FE", item="AAPL", stexTp="ND", values={
    "10": "-210.1111", "15": "-234", "27": "+210.2000", "28": "-210.1100",
    "50001": "20261221", "51020": "093301", "20": "233301", "22": "20261221"})
LOGIN = dict(trnm="LOGIN", return_code=0)
REG = dict(trnm="REG", return_code="0")


class KiwoomUSTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(api, "HTTPSConnection"))
        self.socket = self.enterContext(patch.object(api, "_socket"))
        self.now = self.enterContext(patch.object(api, "_now", return_value=NOW))
        self.timer = self.enterContext(patch.object(api.time, "monotonic", return_value=50.0))
        self.sleep = self.enterContext(patch.object(api.time, "sleep", side_effect=self.advance))
        self.replies = []
        self.sent = self.http.return_value.request
        self.http.return_value.getresponse.side_effect = self.replies
        self.guard = MagicMock(return_value=True)
        self.api = api.KiwoomUS(KEY, SECRET, guard=self.guard)

    def advance(self, seconds):
        self.timer.return_value += seconds

    def reply(self, tr, *, cursor="", status=200, raw=None, **payload):
        resp = MagicMock(status=status)
        resp.__enter__.return_value = resp
        headers = {"api-id": tr, "cont-yn": "Y" if cursor else "N", "next-key": cursor}
        resp.getheader.side_effect = headers.get
        data = {"return_code": 0, **payload}
        resp.read.return_value = raw if raw is not None else json.dumps(data).encode()
        self.replies.append(resp)
        return resp

    def auth(self):
        self.reply("au10001", **AUTH)

    def listing(self, symbol="AAPL", market="ND"):
        self.reply("usa10098", list=[dict(stk_cd=symbol, stex_tp=market)])

    def frames(self, *frames):
        values = iter(frames)

        def receive(timeout):
            item = next(values, None)
            if item is None:
                self.advance(timeout)
                raise TimeoutError
            if callable(item):
                item = item()
            return json.dumps(item)

        ws = self.socket.return_value
        ws.recv.side_effect = receive
        return ws

    def assert_failure(self, code, func, *args):
        try:
            func(*args)
        except api.ProviderError as error:
            self.assertEqual((error.code, str(error)), (code, code))
            report = traceback.format_exc()
            for private in (KEY, SECRET, TOKEN, ACCOUNT):
                self.assertNotIn(private, report)
            return
        self.fail("Expected rejection")

    def test_reject_before_any_network(self):
        for invalid in (None, "", "short", "header\nattack", "a" * 1025):
            with self.assertRaises(api.ProviderError):
                api.KiwoomUS(invalid, SECRET, guard=self.guard)
        for invalid in ("AAA/B", "aapl", "ABC@X", "ＡＡ", "AAPL\n", "005930"):
            self.assert_failure("symbol", self.api.bars, invalid, DAY)
        for day in ("20261221", "2026-12-20", "2026-12-22", "bad"):
            self.assert_failure("range", self.api.bars, "AAPL", day)
        for symbols in ([], ["AAPL"] * 2, ["A", "B", "C", "D"], "AAPL"):
            self.assert_failure("symbol", self.api.stream, symbols, 1, print)
        self.assert_failure("account_mismatch", self.api.account, "abcd")
        self.assert_failure("response", self.api._post, "ust20000", {})
        self.http.assert_not_called()
        self.socket.assert_not_called()

    def test_mock_only_tls_and_account_fields(self):
        self.auth()
        self.reply("ka00001", acctNo=ACCOUNT)
        self.reply("ust21110", result_list=[dict(crnc_code="KRW"), USD])
        self.reply("ust21070", crnc_code="USD", result_list=[POSITION],
                   tot_evlt_amt="420.2222", cursor="next")
        self.reply("ust21070", result_list=[dict(POSITION, stk_cd="B", poss_qty="0")])
        self.assertEqual(self.api.account("1234"), dict(account=ACCOUNT, cash="12.3400",
                         available="5.6789", currency="USD", equity=None, positions=[
                             dict(symbol="AAPL", qty="2", price="210.1111", avg="202.1200")]))
        self.assertEqual([req.args[1] for req in self.sent.call_args_list],
                         ["/oauth2/token", "/api/dostk/acnt"] + ["/api/us/acnt"] * 3)
        for call in self.http.call_args_list:
            self.assertEqual(call.args, ("mockapi.kiwoom.com",))
            ctx = call.kwargs["context"]
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(0 < call.kwargs["timeout"] <= 10)
        self.assertNotIn("authorization", self.sent.call_args_list[0].args[3])
        for request in self.sent.call_args_list[1:]:
            self.assertEqual(request.args[0], "POST")
            self.assertEqual(request.args[3]["authorization"], "Bearer " + TOKEN)
        self.assertGreaterEqual(self.sleep.call_args.args[0], 1)

    def test_account_mismatch_never_fetches_cash_or_positions(self):
        self.auth()
        self.reply("ka00001", acctNo=ACCOUNT)
        self.assert_failure("account_mismatch", self.api.account, "3456")
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(self.sent.call_args.args[3]["api-id"], "ka00001")

    def test_empty_positions_and_absent_available(self):
        self.auth()
        self.reply("ka00001", acctNo=ACCOUNT[:8])
        self.reply("ust21110", result_list=[dict(crnc_code="USD", fc_entra="0")])
        self.reply("ust21070", result_list=[])
        result = self.api.account()
        self.assertEqual(result["positions"], [])
        self.assertIsNone(result["available"])

    def test_account_currency_ambiguity_and_wrong_holdings(self):
        self.auth()
        for rows in ([], [USD, USD], [dict(USD, crnc_code="KRW")]):
            self.reply("ka00001", acctNo=ACCOUNT)
            self.reply("ust21110", result_list=rows)
            self.assert_failure("account", self.api.account)
        for rows in ([dict(POSITION, crnc_code="EUR")], [POSITION, POSITION]):
            self.reply("ka00001", acctNo=ACCOUNT)
            self.reply("ust21110", result_list=[USD])
            self.reply("ust21070", result_list=rows)
            self.assert_failure("account", self.api.account)

    def test_guard_cancels_before_and_after_provider_call(self):
        self.guard.side_effect = RuntimeError(SECRET)
        self.assert_failure("guard", self.api.account)
        self.guard.side_effect = None
        self.guard.return_value = False
        self.assert_failure("guard", self.api.account)
        self.http.assert_not_called()
        self.guard.return_value = True
        self.auth()
        self.sent.side_effect = lambda *_: setattr(self.guard, "return_value", False)
        self.assert_failure("guard", self.api.account)
        self.assertEqual(self.sent.call_count, 1)

    def test_reject_redirect_errors_and_private_server_content(self):
        for status, code in [(302, "network"), (429, "rate"), (403, "auth"), (500, "network")]:
            self.reply("au10001", status=status, return_msg=SECRET)
            self.assert_failure(code, self.api.account)
        self.reply("au10001", return_code=123, return_msg=ACCOUNT + TOKEN + SECRET)
        self.assert_failure("auth", self.api.account)
        self.reply("au10001", raw=b'{"return_code":1,"return_code":0}')
        self.assert_failure("response", self.api.account)
        self.reply("au10001", raw=b"x" * (api._MAX_BYTES + 1))
        self.assert_failure("response", self.api.account)
        self.assertEqual(self.sent.call_count, 7)
        for error, code in [(ssl.SSLError, "tls"), (TimeoutError, "timeout"), (OSError, "network")]:
            self.sent.side_effect = error(SECRET)
            self.assert_failure(code, self.api.account)

    def test_candle_pagination_dst_and_closed_minutes(self):
        self.auth()
        self.listing()
        last = dict(BAR, cntr_tm="20261221093200")
        self.reply("usa06011", result_list=[dict(BAR, cntr_tm="20261221093300"), last], cursor="f2")
        self.reply("usa06011", result_list=[last, BAR, dict(BAR, cntr_tm="20261221092900")])
        bars = self.api.bars("AAPL", DAY)
        self.assertEqual([b["at"] for b in bars], [DAY + "T14:30:00+00:00", DAY + "T14:32:00+00:00"])
        self.assertEqual((bars[0]["volume"], bars[0]["low"]), (157, "209.8888"))
        method, path, body, headers = self.sent.call_args.args
        self.assertEqual((method, path), ("POST", "/api/us/chart"))
        self.assertEqual(json.loads(body), dict(stex_tp="ND", stk_cd="AAPL", strt_dt="20261221",
                                              tic_scope="1", upd_stkpc_tp="0", exrt_appl_tp="0"))
        self.assertEqual((headers["cont-yn"], headers["next-key"]), ("Y", "f2"))
        self.listing("BRK.B", "NY")
        self.reply("usa06011", result_list=[
            dict(BAR, cntr_tm="20260622160000", bus_dt="20260622"),
            dict(BAR, cntr_tm="20260622093000", bus_dt="20260622")])
        self.assertEqual(self.api.bars("BRK.B", "2026-06-22")[0]["at"], "2026-06-22T13:30:00+00:00")

    def test_exchange_cursor_and_ohlcv_mismatches(self):
        self.auth()
        self.listing(market="OTC")
        self.assert_failure("exchange", self.api.bars, "AAPL", DAY)
        self.listing()
        for _ in range(2):
            self.reply("usa06011", result_list=[BAR], cursor="cycle")
        self.assert_failure("pagination", self.api.bars, "AAPL", DAY)
        for change, code in [(dict(low_pric="999"), "response"), (dict(cur_prc="NaN"), "response"),
                             (dict(trde_qty="-1"), "response"), (dict(bus_dt="20261222"), "timestamp"),
                             (dict(cntr_tm="20261221093001"), "timestamp")]:
            self.listing()
            self.reply("usa06011", result_list=[dict(BAR, **change)])
            self.assert_failure(code, self.api.bars, "AAPL", DAY)

    def test_login_ping_fe_and_top_of_book(self):
        self.auth()
        self.listing()
        self.listing("SPY", "NA")
        early = dict(FE, values={**FE["values"], "51020": "092959"})
        ws = self.frames(LOGIN, dict(trnm="PING"), REG, dict(trnm="REAL", data=[early, FE]))
        events = []
        self.api.stream(["AAPL", "SPY"], 1, events.append)
        sent = [json.loads(c.args[0]) for c in ws.send.call_args_list]
        self.assertEqual(sent, [dict(trnm="LOGIN", token=TOKEN),
                         dict(trnm="REG", grp_no="1", refresh="0", data=[dict(
                             item=[dict(jmcode="AAPL", stex_tp="ND"), dict(jmcode="SPY", stex_tp="NA")],
                             type=["FE"])]), dict(trnm="PING")])
        at = DAY + "T14:33:01+00:00"
        self.assertEqual(events, [dict(kind="quote", symbol="AAPL", at=at, bid="210.1100",
                                      ask="210.2000"), dict(kind="trade", symbol="AAPL", at=at,
                                                           price="210.1111", size=234)])
        ws.close.assert_called_once()

    def test_guard_stops_ws_without_emission(self):
        self.auth()
        self.listing()

        def revoked():
            self.guard.return_value = False
            return dict(trnm="REAL", data=[FE])

        ws = self.frames(LOGIN, REG, revoked)
        emit = MagicMock()
        self.assert_failure("guard", self.api.stream, ["AAPL"], 1, emit)
        emit.assert_not_called()
        ws.close.assert_called_once()

    def test_wrong_exchange_bad_price_and_stale_stream(self):
        self.auth()
        for row, code in [(dict(FE, stexTp="NY"), "exchange"),
                          (dict(FE, values={**FE["values"], "27": "+199"}), "response"),
                          (dict(FE, values={**FE["values"], "51020": "093000"}), "timestamp")]:
            self.listing()
            self.frames(LOGIN, REG, dict(trnm="REAL", data=[row]))
            emit = MagicMock()
            self.assert_failure(code, self.api.stream, ["AAPL"], 1, emit)
            emit.assert_not_called()
        self.listing()
        self.frames(LOGIN)
        self.assert_failure("timeout", self.api.stream, ["AAPL"], 1, emit)


class SocketTests(unittest.TestCase):
    def test_pinned_sync_socket_no_proxy_no_log(self):
        client = types.ModuleType("websockets.sync.client")
        client.connect = MagicMock()
        package = types.ModuleType("websockets")
        package.__version__ = "15.0.1"
        with patch.dict(sys.modules, {"websockets": package, "websockets.sync.client": client}):
            api._socket()
        args = client.connect.call_args
        self.assertEqual(args.args, ("wss://mockapi.kiwoom.com:10000/api/us/websocket",))
        self.assertTrue(args.kwargs["ssl"].check_hostname)
        self.assertIsNone(args.kwargs["proxy"])
        self.assertTrue(args.kwargs["logger"].disabled)


if __name__ == "__main__":
    unittest.main()
