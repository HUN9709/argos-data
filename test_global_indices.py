"""Synthetic HTTP/WS and ECB samples only. Never read Windows credentials or contact a provider."""
from datetime import datetime
import json
import ssl
import sys
import traceback
import types
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import global_indices as api


DAY = "2026-12-18"
KEY = "PK" + "M"*18
SECRET = "synthetic9"*4
AT = DAY+"T14:30:00.123456789Z"
VALUE = dict(t=AT, v=19995.1234)
BAR = dict(t=DAY+"T14:30:00Z", o=19990, h=20001.25, l=19989, c=19995.1234)
HELLO = dict(T="success", msg="connected")
AUTH = dict(T="success", msg="authenticated")
ACK = dict(T="subscription", values=["NDX"])
POINT = dict(T="v", S="NDX", **VALUE)
SOCKET = api._socket


def xml(*days):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" '
            'xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">'
            '<Cube>'+''.join(days)+'</Cube></gesmes:Envelope>').encode()


def rates(day, usd="1.1", krw="1450.01"):
    return (f'<Cube time="{day}"><Cube currency="USD" rate="{usd}"/>'
            f'<Cube currency="JPY" rate="150"/><Cube currency="KRW" rate="{krw}"/></Cube>')


class GlobalIndexTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(api, "_now",
                                                    return_value=datetime.fromisoformat(DAY+"T14:32:05Z")))
        self.http = self.enterContext(patch.object(api, "HTTPSConnection"))
        self.enterContext(patch.object(api.wire, "_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
        self.enterContext(patch.object(api.wire, "_next_call", 0))
        self.time = self.enterContext(patch.object(api, "time"))
        self.time.monotonic.return_value = 0
        self.socket = self.enterContext(patch.object(api, "_socket"))
        self.ws = self.socket.return_value.__enter__.return_value
        self.guard = MagicMock(return_value=True)
        self.client = api.AlpacaIndices(KEY, SECRET, guard=self.guard)
        self.replies = []
        self.http.return_value.getresponse.side_effect = self.replies
        self.events = []

    def reply(self, content, status=200):
        res = MagicMock()
        res.status = status
        res.read.return_value = content if isinstance(content, bytes) else json.dumps(content).encode()
        res.__enter__.return_value = res
        self.replies.append(res)
        return res

    def expect(self, category, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except api.ProviderError as error:
            self.assertEqual(category, error.code)
            message = traceback.format_exc()
            self.assertNotIn(KEY, message)
            self.assertNotIn(SECRET, message)
        else:
            self.fail("expected " + category)

    def frames(self, *rows):
        frames = [item if isinstance(item, list) else [item] for item in rows]

        def receive(timeout):
            if frames:
                return json.dumps(frames.pop(0))
            self.time.monotonic.return_value += timeout
            raise TimeoutError

        self.ws.recv.side_effect = receive

    def stream(self, codes=("NDX",), seconds=1):
        self.client.stream(codes, seconds, lambda code, point:self.events.append((code, point)))

    def daily(self, code="USDKRW", end_day=DAY):
        return api.daily(code, end_day, guard=self.guard)

    def test_wrong_key_or_unapproved_symbol_never_sent(self):
        self.expect("credentials", api.AlpacaIndices, "AK"+KEY[2:], SECRET, guard=self.guard)
        for code in ("NDX?symbols=SPX", "../orders", "*", "ndx", "QQQ", "NASDAQCOM", [], None):
            self.expect("symbol", self.client.current, code)
            self.expect("symbol", self.client.bars, code, DAY)
            self.expect("symbol", self.stream, [code])
        self.expect("symbol", self.daily, "NASDAQCOM")
        self.expect("response", api._read, "other.invalid", "/v1beta1/indices/bars?", {}, self.guard)
        self.expect("response", api._read, api._ECB_HOST, api._ECB_PATH, {"Secret":SECRET}, self.guard)
        self.expect("response", self.client._get, "orders", {"symbols":"NDX"})
        self.assertFalse(hasattr(self.client, "account"))
        self.http.assert_not_called()
        self.socket.assert_not_called()

    def test_latest_each_symbol_exact_host_and_index_scale(self):
        for code in ("NDX","SPX","VIX","DJX"):
            self.reply({"values":{code:VALUE}})
            self.assertEqual(self.client.current(code), dict(at=AT, price="19995.1234"))
            self.assertEqual(self.http.call_args.args, ("data.alpaca.markets",))
            request = self.http.return_value.request.call_args
            self.assertEqual(request.args, ("GET", "/v1beta1/indices/latest/values?symbols="+code))
            self.assertEqual(request.kwargs["headers"]["APCA-API-KEY-ID"], KEY)

    def test_missing_or_crossed_latest_never_substituted(self):
        for data in ({}, {"values":{}}, {"values":{"SPX":VALUE}}, {"values":{"NDX":dict(VALUE,S="SPX")}},
                     {"values":{"NDX":dict(VALUE,v=-1)}}, {"values":{"NDX":dict(VALUE,v=True)}},
                     {"values":{"NDX":dict(VALUE,t="2026-12-19T10:00:00Z")}},
                     b'{"values":{"NDX":{"v":NaN}}}', b'{"values": {}, "values": {}}'):
            self.reply(data)
            self.expect("response", self.client.current, "NDX")

    def test_403_subscription_no_redirect_no_error_body_no_fallback(self):
        for status,category in ((301,"network"),(307,"network"),(401,"auth"),(403,"subscription"),
                                (429,"rate"),(500,"network")):
            res = self.reply({"message":SECRET},status)
            self.expect(category,self.client.current,"NDX")
            res.read.assert_not_called()
        self.assertEqual(self.http.call_count,6)
        self.socket.assert_not_called()

    def test_transport_failures_do_not_echo_sensitive_data(self):
        for fault,category in ((TimeoutError(SECRET),"timeout"),(ssl.SSLError(SECRET),"tls"),
                               (RuntimeError(KEY),"network")):
            self.http.side_effect = fault
            self.expect(category,self.client.current,"SPX")

    def test_bars_are_paginated_sorted_without_volume(self):
        self.reply(dict(bars={"NDX":[dict(BAR,t=DAY+"T14:31:00Z")]},next_page_token="x +/y"))
        self.reply(dict(bars={"NDX":[BAR]},next_page_token=None))
        rows = self.client.bars("NDX",DAY)
        self.assertEqual(rows[0],dict(at=BAR["t"],open="19990",high="20001.25",
                                      low="19989",close="19995.1234",volume=None))
        self.assertEqual(rows[1]["at"],DAY+"T14:31:00Z")
        request = self.http.return_value.request.call_args
        uri = urlsplit(request.args[1])
        self.assertEqual(uri.path,"/v1beta1/indices/bars")
        args = parse_qs(uri.query)
        self.assertEqual(args["start"],[DAY+"T14:30:00+00:00"])
        self.assertEqual(args["end"],[DAY+"T14:31:59+00:00"])
        self.assertEqual(args["timeframe"],["1Min"])
        self.assertEqual(args["page_token"],["x +/y"])

    def test_half_day_and_dst_exclude_after_hours(self):
        self.reply({"bars":{}})
        self.assertEqual(self.client.bars("VIX","2026-11-27"),[])
        args = parse_qs(urlsplit(self.http.return_value.request.call_args.args[1]).query)
        self.assertEqual(args["end"],["2026-11-27T17:59:59+00:00"])
        self.reply({"bars":{}})
        self.assertEqual(self.client.bars("SPX","2026-10-15"),[])
        args = parse_qs(urlsplit(self.http.return_value.request.call_args.args[1]).query)
        self.assertEqual(args["start"],["2026-10-15T13:30:00+00:00"])

    def test_wrong_dates_and_closed_sessions_are_local(self):
        for bad in ("2026-12-32","20261218",None,[]):
            self.expect("response",self.client.bars,"NDX",bad)
            self.expect("response",self.daily,"USDKRW",bad)
        self.assertEqual(self.client.bars("NDX","2026-12-25"),[])
        self.assertEqual(self.client.bars("NDX","2026-12-21"),[])
        self.clock.return_value = datetime.fromisoformat(DAY+"T21:00:00Z")
        self.expect("closed",self.stream)
        self.socket.assert_not_called()
        self.http.assert_not_called()

    def test_malformed_page_never_yields_partial_session(self):
        for row in (dict(BAR,t=DAY+"T14:30:00.000000001Z"),dict(BAR,c=21000),dict(BAR,S="QQQ"),
                    dict(BAR,t=DAY+"T14:32:00Z"),dict(BAR,t="2026-12-17T14:30:00Z"),dict(BAR,o="NaN")):
            self.reply({"bars":{"NDX":[row]}})
            self.expect("response",self.client.bars,"NDX",DAY)
        for bars in ({"QQQ":[BAR]}, {"NDX":[BAR,BAR]}):
            self.reply({"bars":bars})
            self.expect("response",self.client.bars,"NDX",DAY)
        for _ in range(2):
            self.reply({"bars":{},"next_page_token":"repeated"})
        self.expect("response",self.client.bars,"NDX",DAY)

    def test_subscription_validation_and_shared_socket_lock(self):
        for codes in ([],("NDX","NDX"),"*"):
            self.expect("symbol",self.stream,codes)
        for seconds in (0,-1,True,61,float("nan")):
            self.expect("subscription",self.stream,["NDX"],seconds)
        with api.wire._STREAM_LOCK:
            self.expect("subscription",self.stream)
        self.socket.assert_not_called()

    def test_socket_endpoint_no_proxy_no_credentials_in_handshake(self):
        connect = MagicMock()
        stubs = {"websockets":types.SimpleNamespace(__version__="15.0.1"),
                 "websockets.sync.client":types.SimpleNamespace(connect=connect)}
        with patch.dict(sys.modules,stubs):
            SOCKET(1)
        self.assertEqual(connect.call_args.args,("wss://stream.data.alpaca.markets/v1beta1/indices",))
        self.assertTrue(connect.call_args.kwargs["logger"].disabled)
        self.assertIsNone(connect.call_args.kwargs["proxy"])
        self.assertNotIn("additional_headers",connect.call_args.kwargs)

    def test_stream_explicit_values_preserve_nanos(self):
        self.frames(HELLO,AUTH,dict(ACK,values=["VIX","NDX"]),[POINT,dict(POINT,S="VIX",v=12.8)])
        self.stream(["NDX","VIX"])
        self.assertEqual(self.events,[("NDX",dict(at=AT,price="19995.1234")),("VIX",dict(at=AT,price="12.8"))])
        self.assertEqual(json.loads(self.ws.send.call_args.args[0]),dict(action="subscribe",values=["NDX","VIX"]))
        self.assertLessEqual(self.time.monotonic.return_value,1)
        self.http.assert_not_called()

    def test_ws409_and_wrong_subscription_terminate_without_fallback(self):
        for frames in ((HELLO,dict(T="error",code=409,msg=SECRET)),
                       (HELLO,AUTH,dict(T="error",code=409,msg=SECRET)),
                       (HELLO,AUTH,dict(ACK,values=["QQQ"])),
                       (HELLO,AUTH,ACK,dict(POINT,S="QQQ"))):
            self.frames(*frames)
            self.expect("subscription",self.stream)
        self.http.assert_not_called()
        self.assertEqual(self.events,[])

    def test_guard_revoked_between_subscription_and_event(self):
        self.frames(HELLO,AUTH,ACK,[POINT,POINT])
        def cancel(code,point):
            self.events.append((code,point))
            self.guard.return_value = False
        self.expect("cancelled",self.client.stream,["NDX"],1,cancel)
        self.assertEqual(len(self.events),1)
        self.socket.return_value.__exit__.assert_called_once()

    def test_guard_revoked_before_or_after_request(self):
        self.guard.return_value = False
        self.expect("cancelled",self.stream)
        self.expect("cancelled",self.daily)
        self.expect("cancelled",self.client.current,"VIX")
        self.http.assert_not_called()
        self.guard.return_value = True
        res = self.reply({"values":{"NDX":VALUE}})
        def response(limit):
            self.guard.return_value = False
            return json.dumps({"values":{"NDX":VALUE}}).encode()
        res.read.side_effect = response
        self.expect("cancelled",self.client.current,"NDX")

    def test_ecb_cross_rate_dates_precision_and_no_credential_header(self):
        self.reply(xml(rates("2026-12-19"), rates(DAY), rates("2026-11-04","2","2200.0001"),
                       rates("2026-11-03")))
        self.assertEqual(self.daily(),[dict(day="2026-11-04",price="1100.0001"),
                                        dict(day=DAY,price="1318.1909")])
        self.assertEqual(self.http.call_args.args,("www.ecb.europa.eu",))
        request = self.http.return_value.request.call_args
        self.assertEqual(request.args,("GET","/stats/eurofxref/eurofxref-hist-90d.xml"))
        self.assertEqual(request.kwargs["headers"],{"Accept":"application/xml"})

    def test_ecb_rejects_corruption_missing_side_and_entity_declarations(self):
        sample = xml(rates(DAY))
        for data in (b"<html/>",b"\xff",b"<!DOCTYPE fake>"+sample,b"\0"+sample,
                     xml(rates(DAY),rates(DAY)),sample.replace(b"KRW",b"JPY"),
                     sample.replace(b"JPY",b"USD"),xml(rates(DAY,"0")),xml(rates(DAY,krw="-1")),
                     xml(rates("2026-02-29")),b"!"*(api._MAX_XML+1)):
            self.reply(data)
            self.expect("response",self.daily)
        bad = self.reply(b"redirect",302)
        self.expect("network",self.daily)
        bad.read.assert_not_called()
