"""No network, real credentials, persistent profiles or files."""
from datetime import datetime
import json
import ssl
import traceback
import unittest
from unittest.mock import MagicMock, patch

import kr_indices as indices


NOW = datetime.fromisoformat("2026-12-21T11:07:12+09:00")
KEY, SECRET, TOKEN = "fixture-index-key", "fixture-index-secret", "fixture-index-token"
LOGIN = dict(trnm="LOGIN", return_code=0)
REG = dict(trnm="REG", return_code="0")
AUTH = dict(return_code=0, token_type="Bearer", token=TOKEN, expires_dt="20280101010000")
DAY = "2026-12-18"
BAR = dict(cntr_tm="20261218153000", open_pric="+249918", high_pric="252733",
           low_pric="-249918", cur_prc="-252127", trde_qty="393564")
INDEX = dict(type="0J", item="001", values={"20": "110710", "10": "-1757.42", "12": "-9.97"})
BREADTH = dict(type="0U", item="001", values={**INDEX["values"], "251": "1", "252": "46",
               "253": "166", "254": "16", "255": "204", "256": "416"})


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.auth = self.enterContext(patch.object(indices.kiwoom, "_request", return_value=(AUTH, NOW)))
        self.open_ws = self.enterContext(patch.object(indices.kiwoom, "_socket"))
        self.http = self.enterContext(patch.object(indices, "HTTPSConnection"))
        self.now = self.enterContext(patch.object(indices.kiwoom, "_now", return_value=NOW))
        self.timer = self.enterContext(patch.object(indices.time, "monotonic", return_value=100))
        self.sleep = self.enterContext(patch.object(indices.time, "sleep", side_effect=self.advance))
        self.enterContext(patch.dict(indices._NEXT, clear=True))
        self.replies = []
        self.http.return_value.getresponse.side_effect = self.replies
        self.send = self.http.return_value.request
        self.guard = MagicMock(return_value=True)
        self.adapter = indices.KRIndices(KEY, SECRET, guard=self.guard)

    def advance(self, seconds):
        self.timer.return_value += seconds

    def response(self, *, tr="ka20001", cursor="", status=200, raw=None, **data):
        reply = MagicMock(status=status)
        reply.__enter__.return_value = reply
        headers = {"api-id": tr, "next-key": cursor, "cont-yn": "Y" if cursor else "N"}
        reply.getheader.side_effect = headers.get
        reply.read.return_value = raw if raw is not None else json.dumps({"return_code": 0, **data}).encode()
        self.replies.append(reply)

    def candles(self, *rows, code="001", cursor=""):
        self.response(tr="ka20005", inds_cd=code, inds_min_pole_qry=rows, cursor=cursor)

    def frames(self, *frames):
        stream = iter(frames)

        def receive(timeout):
            frame = next(stream, None)
            if frame is None:
                self.advance(timeout)
                raise TimeoutError
            if callable(frame):
                frame = frame()
            return json.dumps(frame)

        ws = self.open_ws.return_value.__enter__.return_value
        ws.recv.side_effect = receive
        return ws

    def rejected(self, code, func, *args):
        try:
            func(*args)
        except indices.ProviderError as error:
            self.assertEqual((str(error), error.code), (code, code))
            report = traceback.format_exc()
            for private in (KEY, SECRET, TOKEN):
                self.assertNotIn(private, report)
            return
        self.fail("Expected rejection")

    def test_current_points_rates_and_limit_counting(self):
        self.response(cur_prc="-2394.49", flu_rt="-10.42", rising="17", stdns="183",
                      fall="130", lst="3", upl="0", trde_frmatn_stk_num="330")
        self.assertEqual(self.adapter.current("001"), dict(
            at="2026-12-21T02:07:12+00:00", price="2394.49", change_pct="-10.42",
            advances=17, declines=130, unchanged=183))
        self.assertEqual(self.auth.call_args.args[0], "/oauth2/token")
        self.assertEqual(self.http.call_args.args, ("mockapi.kiwoom.com",))
        tls = self.http.call_args.kwargs["context"]
        self.assertTrue(tls.check_hostname)
        self.assertEqual(tls.verify_mode, ssl.CERT_REQUIRED)
        method, path, body, head = self.send.call_args.args
        self.assertEqual((method, path), ("POST", "/api/dostk/sect"))
        self.assertEqual(json.loads(body), dict(mrkt_tp="0", inds_cd="001"))
        self.assertEqual((head["api-id"], head["authorization"]), ("ka20001", "Bearer " + TOKEN))

    def test_missing_counts_are_unknown_and_market_selection_is_explicit(self):
        for code, market in (("101", "1"), ("201", "2"), ("013", "0")):
            self.response(cur_prc="+102.20", rising="0", stdns="", fall=None)
            point = self.adapter.current(code)
            self.assertEqual((point["price"], point["advances"]), ("102.20", 0))
            self.assertIsNone(point["declines"])
            self.assertIsNone(point["unchanged"])
            self.assertIsNone(point["change_pct"])
            self.assertEqual(json.loads(self.send.call_args.args[2]), dict(mrkt_tp=market, inds_cd=code))
        self.auth.assert_called_once()
        self.assertEqual(self.sleep.call_count, 2)
        self.assertTrue(all(c.args[0] >= 1 for c in self.sleep.call_args_list))

    def test_bad_inputs_and_out_of_session_stream_never_authenticate(self):
        for code in ("000", "999", "01", "001_AL", "005930", "００１", 101, None):
            self.rejected("symbol", self.adapter.current, code)
        for day in ("20261218", "2026-12-21", "2026-12-20", "2026-12-22", "bad"):
            self.rejected("range", self.adapter.bars, "001", day)
        for codes in ([], ["001"] * 2, ["001", "101", "201", "013"], "001"):
            self.rejected("symbol", self.adapter.stream, codes, 1, MagicMock())
        for seconds in (0, -1, 61, True):
            self.rejected("range", self.adapter.stream, ["001"], seconds, MagicMock())
        for earlier in (NOW.replace(hour=8), NOW.replace(hour=16), NOW.replace(day=20)):
            self.now.return_value = earlier
            self.rejected("closed", self.adapter.stream, ["001"], 1, MagicMock())
        self.rejected("response", self.adapter._request, "kt10000", {})
        self.auth.assert_not_called()
        self.http.assert_not_called()
        self.open_ws.assert_not_called()

    def test_chart_response_latency_cannot_consume_next_slot(self):
        self.candles(BAR)
        self.candles(BAR)
        self.send.side_effect = lambda *a,**kw:self.advance(1.5)
        self.adapter.bars("001",DAY)
        self.adapter.bars("001",DAY)
        self.assertGreaterEqual(self.sleep.call_args.args[0],1.2)

    def test_one_minute_chart_scale_time_and_boundary_pagination(self):
        self.candles(dict(BAR, cntr_tm="20261218153100"), BAR, cursor="second")
        self.candles(BAR, dict(BAR, cntr_tm="20261218090000", trde_qty=""),
                     dict(BAR, cntr_tm="20261218085900"),
                     dict(BAR, cntr_tm="20261217153000"), cursor="earlier")
        rows = self.adapter.bars("001", DAY)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["at"], DAY + "T00:00:00+00:00")
        self.assertIsNone(rows[0]["volume"])
        self.assertEqual(rows[1], dict(at=DAY + "T06:30:00+00:00", open="2499.18",
                         high="2527.33", low="2499.18", close="2521.27", volume=393564))
        method, path, body, headers = self.send.call_args.args
        self.assertEqual((method, path), ("POST", "/api/dostk/chart"))
        self.assertEqual(json.loads(body), dict(inds_cd="001", tic_scope="1", base_dt="20261218"))
        self.assertEqual((headers["api-id"], headers["next-key"], headers["cont-yn"]),
                         ("ka20005", "second", "Y"))

    def test_empty_preceding_session_and_invalid_market_records(self):
        self.candles(dict(BAR, cntr_tm="20261217153000"))
        self.assertEqual(self.adapter.bars("001", DAY), [])
        self.candles(BAR, code="101")
        self.rejected("symbol", self.adapter.bars, "001", DAY)
        for field, value in (("cur_prc", "2521.27"), ("low_pric", "400000"),
                             ("trde_qty", "-1"), ("open_pric", "0"), ("cntr_tm", "bad")):
            self.candles(dict(BAR, **{field: value}))
            self.rejected("response", self.adapter.bars, "001", DAY)
        self.candles(dict(BAR, cntr_tm="20261218093301"))
        self.rejected("timestamp", self.adapter.bars, "001", DAY)

    def test_exchange_calendar_delayed_open_exam_and_ordinary_year(self):
        for day, start, end in (("2025-11-17", "090000", "153000"),
                                ("2026-01-02", "100000", "153000"),
                                ("2027-01-04", "100000", "153000"),
                                ("2026-11-19", "100000", "163000"),
                                ("2027-11-18", "100000", "163000")):
            with self.subTest(day=day):
                self.now.return_value = datetime.fromisoformat(day + "T16:31:00+09:00")
                compact = day.replace("-", "")
                self.candles(*(dict(BAR, cntr_tm=compact + stamp) for stamp in
                               ("163100", "163000", "153000", "100000", "090000", "085900")))
                rows = self.adapter.bars("001", day)
                stamps = [datetime.fromisoformat(row["at"]).astimezone(indices.kiwoom._KST)
                          .strftime("%H%M%S") for row in rows]
                self.assertEqual((stamps[0], stamps[-1]), (start, end))

    def test_closed_holiday_and_unfinished_exam_session(self):
        self.now.return_value = datetime.fromisoformat("2026-11-19T15:59:00+09:00")
        self.rejected("range", self.adapter.bars, "001", "2026-11-19")
        self.now.return_value = datetime.fromisoformat("2026-12-25T11:00:00+09:00")
        self.rejected("closed", self.adapter.stream, ["001"], 1, MagicMock())
        self.now.return_value = datetime.fromisoformat("2026-12-25T17:00:00+09:00")
        self.rejected("range", self.adapter.bars, "001", "2026-12-25")
        self.auth.assert_not_called()

    def test_exam_day_stream_open_until_1630(self):
        self.now.return_value = datetime.fromisoformat("2027-11-18T09:55:00+09:00")
        self.rejected("closed", self.adapter.stream, ["001"], 1, MagicMock())
        self.now.return_value = datetime.fromisoformat("2027-11-18T16:15:10+09:00")
        tick = dict(INDEX, values={**INDEX["values"], "20": "161510"})
        self.frames(LOGIN, REG, dict(trnm="REAL", data=[tick]))
        emit = MagicMock()
        self.adapter.stream(["001"], 1, emit)
        self.assertEqual(emit.call_args.args[1]["at"], "2027-11-18T07:15:10+00:00")

    def test_no_partial_results_on_cursor_cycle_conflict_or_budget_exhaustion(self):
        self.candles(BAR, cursor="cycle")
        self.candles(BAR, cursor="cycle")
        self.rejected("pagination", self.adapter.bars, "001", DAY)
        self.candles(BAR, dict(BAR, trde_qty="7"))
        self.rejected("pagination", self.adapter.bars, "001", DAY)
        for n in range(indices._MAX_PAGES):
            self.candles(BAR, cursor=f"page-{n}")
        self.rejected("pagination", self.adapter.bars, "001", DAY)
        self.assertEqual(self.send.call_count, 3 + indices._MAX_PAGES)

    def test_guard_before_auth_after_pacing_and_on_response(self):
        self.guard.side_effect = RuntimeError(SECRET)
        self.rejected("guard", self.adapter.current, "001")
        self.auth.assert_not_called()
        self.guard.side_effect = None
        self.response(cur_prc="2700")
        self.send.side_effect = lambda *_: setattr(self.guard, "return_value", False)
        self.rejected("guard", self.adapter.current, "001")
        self.guard.return_value = True
        self.sleep.side_effect = lambda _: setattr(self.guard, "return_value", False)
        self.rejected("guard", self.adapter.current, "001")
        self.send.assert_called_once()

    def test_reject_redirect_unsafe_payload_and_remote_text(self):
        for status, code in ((302, "network"), (401, "auth"), (429, "rate")):
            self.response(status=status, return_msg=SECRET)
            self.rejected(code, self.adapter.current, "001")
        self.response(return_code=12, return_msg=KEY + SECRET + TOKEN)
        self.rejected("response", self.adapter.current, "001")
        self.response(raw=b'{"return_code":0,"cur_prc":"1","cur_prc":"2"}')
        self.rejected("response", self.adapter.current, "001")
        self.response(cur_prc="NaN")
        self.rejected("response", self.adapter.current, "001")
        self.response(cur_prc="2000", rising="-1")
        self.rejected("response", self.adapter.current, "001")
        self.send.side_effect = TimeoutError(TOKEN)
        self.rejected("timeout", self.adapter.current, "001")

    def test_websocket_0j_and_0u_order_ping_and_timeout_cleanup(self):
        early = dict(INDEX, values={**INDEX["values"], "20": "085959"})
        ws = self.frames(LOGIN, dict(trnm="PING"), REG,
                         dict(trnm="REAL", data=[early, INDEX, BREADTH]))
        events = []
        self.adapter.stream(["001", "101", "201"], 1, lambda code, event: events.append((code, event)))
        self.assertEqual([json.loads(c.args[0]) for c in ws.send.call_args_list], [
            dict(trnm="LOGIN", token=TOKEN), dict(trnm="REG", grp_no="1", refresh="0",
                 data=[dict(item=["001", "101", "201"], type=["0J", "0U"])]), dict(trnm="PING")])
        self.assertEqual([code for code, _ in events], ["001", "001"])
        self.assertIsNone(events[0][1]["advances"])
        self.assertEqual(events[1][1], dict(at="2026-12-21T02:07:10+00:00", price="1757.42",
                         change_pct="-9.97", advances=46, declines=204, unchanged=166))
        self.open_ws.return_value.__exit__.assert_called_once()

    def test_ws_rejects_unsubscribed_future_or_unconfirmed_events(self):
        for event, code in ((dict(INDEX, item="013"), "symbol"),
                            (dict(INDEX, values={**INDEX["values"], "20": "110800"}), "timestamp")):
            self.frames(LOGIN, REG, dict(trnm="REAL", data=[event]))
            self.rejected(code, self.adapter.stream, ["001"], 1, MagicMock())
        self.frames(LOGIN)
        self.rejected("timeout", self.adapter.stream, ["001"], 1, MagicMock())
        self.frames(LOGIN, dict(trnm="REAL", data=[INDEX]))
        self.rejected("subscription", self.adapter.stream, ["001"], 1, MagicMock())

    def test_preserve_closing_second_and_stop_after_close(self):
        self.now.return_value = NOW.replace(hour=15, minute=30, second=0, microsecond=350000)
        auction = dict(INDEX, values={**INDEX["values"], "20": "153000"})

        def after_hours():
            self.now.return_value = self.now.return_value.replace(second=1)
            return {"trnm": "PING"}

        ws = self.frames(LOGIN, REG, dict(trnm="REAL", data=[auction]), after_hours)
        emit = MagicMock()
        self.adapter.stream(["001"], 60, emit)
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[1]["at"], "2026-12-21T06:30:00+00:00")
        self.assertEqual(ws.send.call_count, 2)

    def test_guard_revocation_drops_last_ws_payload_and_closes(self):
        def stop():
            self.guard.return_value = False
            return dict(trnm="REAL", data=[INDEX])

        self.frames(LOGIN, REG, stop)
        emit = MagicMock()
        self.rejected("guard", self.adapter.stream, ["001"], 1, emit)
        emit.assert_not_called()
        self.open_ws.return_value.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
