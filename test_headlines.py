"""Small synthetic feeds. No real company statements or network requests."""
from datetime import datetime
import unittest
from unittest.mock import patch
import headlines as h


NOW = "2026-12-20T10:15:00+09:00"


def rss(*titles, stamp="Sun, 20 Dec 2026 10:10:00 +09:00"):
    items = (f"<item><title>{t}</title><pubDate>{stamp}</pubDate>"
             "<description>private description</description><link>https://example.invalid/</link></item>"
             for t in titles)
    return ("<rss><channel>"+"".join(items)+"</channel></rss>").encode()


class Headlines(unittest.TestCase):
    def test_colon_timezone_preserved_and_syndication_deduplicated(self):
        title = "삼성전자 투자 가정"
        data = h.parse(rss(title, title, "SK하이닉스의 변화"), "news", NOW)
        self.assertEqual((data["received"], data["skipped"], data["invalid"]), (3,1,0))
        self.assertEqual([r["symbol"] for r in data["stories"]], ["005930","000660"])
        self.assertNotIn("private", str(data))
        self.assertNotIn("example.invalid", str(data))
        for row in data["stories"]:
            self.assertEqual(row["occurred"], "2026-12-20T10:10:00+09:00")
            self.assertEqual(row["available"], NOW)

    def test_unknown_compounds_ambiguous_and_manual_link(self):
        data = h.parse(rss("삼성전자와 현대차", "카카오뱅크", "증시 소식", "삼성전자우"), "news", NOW)
        self.assertTrue(all(row["symbol"] is None for row in data["stories"]))
        row = data["stories"][0]
        linked = h.link(row, "005930")
        self.assertNotEqual(row["id"], linked["id"])
        self.assertEqual(linked["mapping"], "manual")
        self.assertIsNone(row["symbol"])
        with self.assertRaises(ValueError):
            h.link(row, "123456")
        with self.assertRaises(ValueError):
            h.link(linked, "000660")

    def test_disclosure_issuer_only_and_empty_sunday(self):
        rows = h.parse(rss("(유가)현대차 - 삼성전자와의 계약", "(코스닥)다른기업 - 기아와의 계약"),
                       "disclosure", NOW)["stories"]
        self.assertEqual([r["symbol"] for r in rows], ["005380", None])
        self.assertEqual(h.parse(rss(), "disclosure", NOW)["stories"], [])

    def test_reject_untrusted_xml_time_and_path(self):
        for raw in (b"<!DOCTYPE x><rss><channel/></rss>", b"not XML", b"x"*(h.MAX_BYTES+1),
                    b"<rss/>", b"<rss><channel/><channel/></rss>", b"<rss><channel>\x00</channel></rss>"):
            with self.assertRaises(ValueError):
                h.parse(raw, "news", NOW)
        for stamp in ("Sun, 20 Dec 2026 10:30:00 +0900", "", "Sun, 20 Dec 2026 10:10:00"):
            self.assertEqual(h.parse(rss("삼성전자 가정",stamp=stamp), "news", NOW)["invalid"], 1)
        with patch.object(h,"fetch") as get:
            with self.assertRaises(ValueError):
                h.read("https://example.invalid/")
            h.read("demo")
            get.assert_not_called()

    def test_one_fixed_feed_and_bounded_output(self):
        with patch.object(h, "fetch", return_value=rss(*(f"대역 {i}" for i in range(800)))) as get:
            result = h.read("news", clock=lambda:datetime.fromisoformat(NOW))
            get.assert_called_once_with("https://www.mk.co.kr/rss/50200011/", rss=True)
            self.assertEqual((result["received"],result["skipped"],len(result["stories"])), (800,700,100))
