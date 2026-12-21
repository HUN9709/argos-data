import unittest

import theme_catalog as catalog


class Catalog(unittest.TestCase):
    def test_market_identity(self):
        for raw, code in [("005930", "KR:005930"), ("us:ionq", "US:IONQ"),
                          ("IONQ", "US:IONQ"), ("brk.b", "US:BRK.B")]:
            self.assertEqual(catalog.symbol(raw), code)
        self.assertEqual(catalog.codes(["005930", "KR:005930", "ionq"]), ["KR:005930", "US:IONQ"])

    def test_reject_invalid_codes(self):
        for code in ("", [], "KR:IONQ", "US:005930", "12345678", "  :IONQ", ":IONQ",
                     "NY:TSLA", "US:US:AAA", "AAPL,IBM", "００５９３０"):
            with self.assertRaises(ValueError):
                catalog.symbol(code)
        for rows in ([1], {}, ["US:IONQ"] * 41):
            with self.assertRaises(ValueError):
                catalog.codes(rows)

    def test_fixtures_are_canonical(self):
        for code, name in catalog.NAMES.items():
            self.assertEqual(catalog.symbol(code), code)
            self.assertTrue(name)

    def test_preserves_overlapping_reasons(self):
        key = "KR:005930"
        applied = [dict(id="t-1@3", name="반도체", symbols=[key]),
                   dict(id="t-2@1", name="AI 반도체", symbols=[key])]
        watch = catalog.plan({key:["보유", "미확인"]}, {key:["obs-1"]}, [key], applied)
        self.assertEqual(len(watch), 1)
        self.assertTrue(watch[0]["required"] and watch[0]["manual"])
        self.assertEqual(watch[0]["reasons"], ["보유","미확인","관찰 obs-1","직접 등록",
                                               "테마 반도체 v3","테마 AI 반도체 v1"])

    def test_priority_and_separate_capacities(self):
        held = {"US:IONQ": ["미체결"], "KR:005930":["보유"]}
        runs = {"US:MSFT":["obs-1"]}
        applied = [dict(id="t-3@1", name="첨단기술", symbols=["US:NVDA", "KR:000660"])]
        rows = catalog.plan(held, runs, ["US:AAPL"], applied)
        self.assertEqual([r["symbol"] for r in rows if r["waiting"]], ["US:NVDA"])
        rows = catalog.plan(held, runs, ["US:AAPL"], applied, {"KR":0, "US":2})
        self.assertEqual([r["symbol"] for r in rows if not r["waiting"]], ["US:IONQ","US:MSFT"])
        self.assertEqual([r["symbol"] for r in rows if r["waiting"] and r["required"]], ["KR:005930"])

    def test_invalid_capacity_or_noncanonical_id(self):
        for bad in ({"US":True, "KR":0}, {"US":4,"KR":20}, {"US":1}):
            with self.assertRaises(ValueError):
                catalog.plan({}, {}, [], [], bad)
        with self.assertRaises(ValueError):
            catalog.plan({}, {}, ["ionq"], [])
