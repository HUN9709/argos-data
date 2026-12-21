"""The fixed 0B and 0D subscription uses a fake socket and never reaches a broker."""
from contextlib import closing
from datetime import datetime, timedelta
from threading import Event
import unittest
from unittest.mock import patch

import book_feed as feed
import kiwoom
from test_kiwoom import Socket, TICK, QUOTE, NOW, LOGIN, REG, SYMBOL, KEY, SECRET, TOKEN


def book(depth=10):
    fields = {"21":"100003"}
    for i in range(depth):
        fields.update({str(41+i):f"+{92000+100*i}", str(51+i):f"-{91900-100*i}",
                       str(61+i):str(i+2), str(71+i):str(i+3)})
    return dict(type="0D", item="A"+SYMBOL, values=fields)


class Tests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(kiwoom,"_now",return_value=NOW))
        self.socket = self.enterContext(patch.object(kiwoom,"_socket"))
        self.client = kiwoom.KiwoomMock(KEY,SECRET)
        self.client._expiry = NOW+timedelta(hours=2)
        self.client._token = TOKEN
        self.stop = Event()

    def events(self, *rows):
        return list(feed._events({"data":list(rows)}, [SYMBOL], NOW))

    def test_subscription_pair_and_fields(self):
        frame = dict(trnm="REAL",data=[book(),QUOTE])
        ping = dict(trnm="PING")
        ws = self.socket.return_value = Socket(LOGIN,REG,ping,frame)
        with closing(feed.stream(self.client,[SYMBOL],self.stop)) as stream:
            full, tick = next(stream), next(stream)
            self.assertEqual(tick, dict(kind="tick",symbol=SYMBOL,side=-1,price=91900,volume=23,
                                       cumulative=153171,ts=int(NOW.timestamp()*1000),
                                       exchange_ts=int(NOW.timestamp())*1000-1000))
            self.assertEqual(full["bids"][9], [91000, 12])
            self.assertEqual(full["asks"][9], [92900, 11])
            self.assertEqual(full["ts"]-full["exchange_ts"],456)
            self.assertEqual(ws.sent,[dict(trnm="LOGIN",token=TOKEN),
                            dict(trnm="REG",grp_no="1",refresh="0",data=[dict(item=[SYMBOL],type=["0B","0D"])]),ping])
            with self.assertRaises(kiwoom.KiwoomError):
                next(self.client.stream([SYMBOL],self.stop))
            self.stop.set()
            self.assertEqual(list(stream),[])
        self.assertTrue(ws.closed)

    def test_filter_and_order(self):
        other = book()
        other["values"]["9081"]="NXT"
        before = book()
        before["values"]["21"]="085959"
        trade = dict(QUOTE,values={**TICK,"15":"+12"})
        rows = self.events(dict(type="00"),dict(book(),item="000660"),other,before,trade,book(1),book(5))
        self.assertEqual([x["kind"] for x in rows],["tick","book","book"])
        self.assertEqual(rows[0]["side"],1)
        self.assertEqual(len(rows[1]["asks"]),1)
        self.assertEqual(len(rows[2]["bids"]),5)

    def test_malformed_level(self):
        for field,value in (("51","92000"),("61","-32"),("41",True),("43","91999"),("51","0"),
                            ("72",""),("61",None),("42",None),("70",str(2**53))):
            data = book()
            data["values"][field] = value
            with self.subTest(field=field),self.assertRaises(kiwoom.KiwoomError):
                self.events(data)
        with self.assertRaises(kiwoom.KiwoomError):
            self.events(book(0))

    def test_time_validation(self):
        for field, value in (("21",None),("21","100005"),("21","086000"),("20","")):
            data = book() if field=="21" else dict(QUOTE,values=TICK.copy())
            data["values"][field]=value
            with self.assertRaises(kiwoom.KiwoomError) as e:
                self.events(data)
            self.assertEqual(e.exception.code,"timestamp")

    def test_minor_clock_offset_preserves_receipt_time(self):
        row = book()
        row["values"]["21"] = "100004"
        item, = self.events(row)
        self.assertEqual(item["exchange_ts"] - item["ts"], 544)

    def test_guard(self):
        for bad in ([SYMBOL]*2,[SYMBOL+"_NX"],False,[str(i).zfill(6) for i in range(21)]):
            with self.assertRaises(kiwoom.KiwoomError):
                next(feed.stream(self.client,bad,self.stop))
        for date in ("2026-12-20T10:01","2026-12-18T08:59","2026-12-18T15:20","2026-12-25T10:01"):
            self.clock.return_value = datetime.fromisoformat(date+"+09:00")
            with self.assertRaises(kiwoom.KiwoomError):
                next(feed.stream(self.client,[SYMBOL],self.stop))
        self.stop.set()
        self.assertEqual(list(feed.stream(self.client,[SYMBOL],self.stop)),[])
        self.socket.assert_not_called()

    def test_session_end_closes_socket_even_without_a_new_trade(self):
        frame = dict(trnm="REAL",data=[book()])
        ws = self.socket.return_value = Socket(LOGIN, REG, frame)
        with closing(feed.stream(self.client,[SYMBOL],self.stop)) as stream:
            self.assertEqual(next(stream)["kind"], "book")
            self.clock.return_value = NOW.replace(hour=15, minute=20, second=0)
            self.assertEqual(list(stream), [])
        self.assertTrue(ws.closed)
        self.assertFalse(self.stop.is_set())

    def test_cumulative_volume_and_missing_trade_fields(self):
        for change in ({"13":"22"}, {"13":"-1"}, {"10":"0"}, {"15":None}, {"15":"0"}):
            with self.subTest(change=change), self.assertRaises(kiwoom.KiwoomError):
                self.events(dict(QUOTE,values={**TICK,**change}))
