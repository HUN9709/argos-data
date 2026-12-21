"""Deterministic market context regressions using only local, synthetic observations."""
from datetime import datetime, timedelta
import unittest

import market_context as market


DAY = "2026-12-18"
KR = "kiwoom-kr"
ETF = "kiwoom-etf"
INDEX = "alpaca-index"
CSV = "code,day,price,available_at\n"
instant = datetime.fromisoformat
KR_OPEN = instant("2026-12-18T00:00:00Z")
KR_END = instant("2026-12-18T06:30:00Z")
US_OPEN = instant("2026-12-18T14:30:00Z")
US_END = instant("2026-12-18T21:00:00Z")
MINUTE = timedelta(minutes=1)


def bar(at, price="100", **fields):
    return {**dict(at=at.isoformat(), open=price, high=price, low=price, close=price), **fields}


def history(source, code, rows, day=DAY, received=US_END):
    points = market.minute_points(source, code, day, rows, received)
    batch = market.series(source, code, "history", points, received)
    return market.summary(batch, "fixture")


class TradingCalendarTests(unittest.TestCase):
    def test_kr_closures_weekends_and_unverified_years(self):
        for day in ("2025-12-30", "2026-01-01", "2026-02-17", "2026-06-03",
                    "2026-09-24", "2026-12-19", "2026-12-25", "2026-12-31",
                    "2027-01-01", "2027-09-15", "2027-12-31", "2028-01-04"):
            with self.subTest(day=day):
                self.assertIsNone(market.kr_session(day))
        for day in (None, 20261218, "20261218", "2026-12-8", "2026-02-29", "2026-W51-5"):
            with self.subTest(day=day), self.assertRaises(ValueError):
                market.kr_session(day)

    def test_kr_standard_late_and_exam_sessions_in_utc(self):
        self.assertEqual(market.kr_session(DAY), (KR_OPEN, KR_END))
        for day, close in (("2026-01-02", "06:30"), ("2027-01-04", "06:30"),
                           ("2026-11-19", "07:30"), ("2027-11-18", "07:30")):
            with self.subTest(day=day):
                self.assertEqual(market.kr_session(day), (
                    instant(day + "T01:00:00Z"), instant(day + "T" + close + ":00Z")))

    def test_kr_clock_tracks_live_status_separately_from_last_completed_day(self):
        self.assertEqual(market.clock(KR, instant("2026-01-02T11:00:00+09:00")), (True, ""))
        self.assertEqual(market.clock(KR, KR_OPEN - MINUTE), (False, "2026-12-17"))
        self.assertEqual(market.clock(KR, KR_OPEN), (True, "2026-12-17"))
        self.assertEqual(market.clock(KR, KR_END - MINUTE), (True, "2026-12-17"))
        self.assertEqual(market.clock(KR, KR_END), (False, DAY))
        self.assertEqual(market.clock(KR, instant("2026-12-21T08:59:59+09:00")), (False, DAY))
        self.assertEqual(market.clock(KR, instant("2026-12-25T10:00:00+09:00")),
                         (False, "2026-12-24"))

    def test_us_clock_follows_dst_and_early_close_and_ecb_uses_berlin(self):
        self.assertEqual(market.clock(ETF, US_OPEN), (True, "2026-12-17"))
        self.assertEqual(market.clock("alpaca-etf", US_END), (False, DAY))
        self.assertEqual(market.clock(INDEX, instant("2026-07-02T13:30:00Z")), (True, "2026-07-01"))
        self.assertEqual(market.clock(ETF, instant("2026-11-27T17:59:59Z")), (True, "2026-11-25"))
        self.assertEqual(market.clock(ETF, instant("2026-11-27T18:00:00Z")), (False, "2026-11-27"))
        self.assertEqual(market.clock("ecb", instant("2026-12-17T23:00:00Z")), (False, DAY))
        self.assertEqual(market.clock("ecb", instant("2026-07-01T22:00:00Z")), (False, "2026-07-02"))


class ObservationTests(unittest.TestCase):
    def test_identity_keeps_indices_proxies_and_fx_distinct(self):
        for source, code, kind, unit in (
                (KR, "001", "지수", "pt"), (KR, "013", "업종지수", "pt"),
                (KR, "123", "업종지수", "pt"), (INDEX, "VIX", "변동성지수", "pt"),
                (INDEX, "NDX", "지수", "pt"), ("csv", "DJIA", "지수", "pt"),
                (ETF, "QQQ", "추종 ETF", "USD"), ("alpaca-etf", "ONEQ", "추종 ETF", "USD"),
                ("ecb", "USDKRW", "환율", "원/USD")):
            with self.subTest(source=source, code=code):
                meta = market.identity(source, code)
                self.assertEqual((meta["source"], meta["code"], meta["kind"], meta["unit"]),
                                 (source, code, kind, unit))

    def test_reject_unlisted_codes_crossed_sources_and_disallowed_actions(self):
        for source, code in ((KR, "000"), (KR, "200"), (KR, "300"), (KR, "００１"), (KR, 1),
                             (KR, "005930"), (KR, "QQQ"), (ETF, "NDX"), ("alpaca-etf", "AAPL"),
                             (INDEX, "QQQ"), ("ecb", "SPX"), ("csv", "QQQ"), ("other", "001")):
            with self.subTest(source=source, code=code), self.assertRaises(ValueError):
                market.identity(source, code)
        point = market.quote(KR, "001", dict(at=KR_OPEN.isoformat(), price="1"), KR_OPEN)
        for source, code, action in ((KR, "001", "daily"), (ETF, "QQQ", "current"),
                                     ("csv", "SPX", "history"), ("ecb", "USDKRW", "stream"),
                                     ("demo", "001", "history")):
            with self.subTest(source=source, action=action), self.assertRaises(ValueError):
                market.series(source, code, action, [point], US_END)

    def test_strict_decimal_prices_and_signed_pct(self):
        self.assertEqual(market.decimal("00001.0200"), "1.0200")
        self.assertEqual(market.decimal("-0.12", signed=True), "-0.12")
        self.assertEqual(market.decimal("0.000000000001"), "0.000000000001")
        for value in ("0", "-0", "-1", "+2", "NaN", "Infinity", "1e2", " 1", "１", ".5",
                      "0.0000000000001", "10000000000000", 1, 1.0, True, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                market.decimal(value)

    def test_reject_invalid_timestamps_future_ticks_and_wrong_symbols(self):
        for stamp in ("2026-12-18", "2026-12-18T00:00:00", "2026-12-18 00:00:00Z",
                      "2026-12-18T10:00:00+09:60", "2026-12-18T00:00:00+24:00",
                      "2026-12-18T00:00:01Z", None):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                market.quote(KR, "001", dict(at=stamp, price="100"), KR_OPEN)
        with self.assertRaises(ValueError):
            market.quote(ETF, "SPY", dict(symbol="QQQ", at=US_OPEN.isoformat(), price="1"), US_OPEN)

    def test_same_second_breadth_update_retains_its_own_availability(self):
        row = dict(at="2026-12-18T09:00:00+09:00", price="2500.1", change_pct="-0.12")
        first = market.quote(KR, "001", row, KR_OPEN)
        second = market.quote(KR, "001", dict(row, advances=0, declines=50, unchanged=1), KR_OPEN + MINUTE)
        self.assertIsNone(first["advances"])
        self.assertEqual(first["at"], KR_OPEN.isoformat())
        self.assertEqual(second["at"], first["at"])
        batch = market.series(KR, "001", "stream", [first, second], KR_OPEN + MINUTE)
        result = market.summary(batch, "fixture")
        self.assertEqual(result["available_at"], (KR_OPEN + MINUTE).isoformat())
        self.assertEqual((result["advances"], result["declines"], result["unchanged"]), (0, 50, 1))
        self.assertEqual((result["count"], result["change_pct"]), (2, "-0.12"))
        self.assertIsNone(result["volatility_pct"])
        for key in ("advances", "declines", "unchanged"):
            for value in (-1, True, 100001, "1"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    market.quote(KR, "001", {**row, key: value}, KR_OPEN)

    def test_series_requires_observation_then_publication_then_receipt_and_sorted_time(self):
        early = market.quote(KR, "001", dict(at=KR_OPEN.isoformat(), price="1"), KR_OPEN)
        late = market.quote(KR, "001", dict(at=KR_END.isoformat(), price="2"), KR_END)
        for points in ([], [early] * 20001, [late, early], [dict(early, available_at=US_END.isoformat())],
                       [dict(late, available_at=KR_OPEN.isoformat())], [dict(early, price="-1")]):
            with self.assertRaises(ValueError):
                market.series(KR, "001", "stream", points, KR_END)
        with self.assertRaises(ValueError):
            market.series(KR, "001", "history", [early, early], KR_END)

    def test_freshness_excludes_future_unpublished_stale_and_demo_observations(self):
        for interval, limit in (("tick", MINUTE), ("1m", 3 * MINUTE), ("1d", timedelta(days=5))):
            with self.subTest(interval=interval):
                row = dict(at=KR_OPEN.isoformat(), source=KR, interval=interval)
                self.assertTrue(market.fresh(row, KR_OPEN + limit))
                self.assertFalse(market.fresh(row, KR_OPEN + limit + timedelta(microseconds=1)))
                self.assertFalse(market.fresh(row, KR_OPEN - MINUTE))
                self.assertFalse(market.fresh(dict(row, source="demo"), KR_OPEN))
                known = dict(row, available_at=(KR_OPEN + MINUTE).isoformat())
                self.assertFalse(market.fresh(known, KR_OPEN))
                self.assertTrue(market.fresh(known, KR_OPEN + MINUTE))

    def test_kr_current_with_receipt_time_is_stale_when_closed(self):
        def current(at):
            point = market.quote(KR, "001", dict(at=at.isoformat(), price="2"), at)
            batch = market.series(KR, "001", "current", [point], at)
            return market.summary(batch, "fixture")

        self.assertTrue(market.fresh(current(KR_OPEN), KR_OPEN))
        self.assertFalse(market.fresh(current(KR_END), KR_END))
        self.assertFalse(market.fresh(current(US_END), US_END))


class MinuteTests(unittest.TestCase):
    def test_kr_expected_382_including_auction_and_only_real_missing_minutes(self):
        rows = [bar(KR_OPEN + i * MINUTE) for i in range(381)]
        rows[0].update(open="98", low="98")
        rows.append(bar(KR_END, "107.8"))
        result = history(KR, "001", rows)
        self.assertEqual((result["count"], result["missing"], result["change_pct"]),
                         (382, 0, "10.000000"))
        self.assertEqual((result["at"], result["available_at"]), (KR_END.isoformat(), US_END.isoformat()))
        self.assertEqual(history(KR, "001", rows[:-1])["missing"], 1)
        partial = history(KR, "001", rows[1:])
        self.assertEqual(partial["missing"], 1)
        self.assertIsNone(partial["change_pct"])
        # An off-grid auction observation cannot make up for another missing minute.
        incomplete = rows[:20] + rows[21:] + [bar(KR_END - MINUTE)]
        self.assertEqual(history(KR, "001", incomplete)["missing"], 1)

    def test_kr_delayed_sessions_and_closing_price_excluded_from_volatility(self):
        for day, end, expected in ((DAY, KR_END, 382),
                                   ("2026-01-02", instant("2026-01-02T06:30:00Z"), 322),
                                   ("2026-11-19", instant("2026-11-19T07:30:00Z"), 382)):
            with self.subTest(day=day):
                rows = [bar(end - n * MINUTE, p) for n, p in
                        ((12, "100"), (11, "110"), (10, "99"), (0, "1000"))]
                result = history(KR, "101", rows, day, end)
                self.assertEqual((result["price"], result["missing"]), ("1000", expected - len(rows)))
                self.assertEqual(result["volatility_pct"], "10.000000")
                self.assertIsNone(result["change_pct"])

    def test_us_minutes_are_half_open_normal_and_short_session(self):
        for day, duration in ((DAY, 390), ("2026-11-27", 210)):
            with self.subTest(day=day):
                start = instant(day + "T14:30:00Z")
                end = start + duration * MINUTE
                rows = [bar(start + i * MINUTE, volume=i + 1) for i in range(-1, duration + 1)]
                rows[-1] = bar(end, "200", volume=1)
                result = history(ETF, "QQQ", rows, day, end)
                self.assertEqual((result["count"], result["missing"], result["price"]),
                                 (duration, 0, "100"))
                self.assertEqual(result["at"], (end - MINUTE).isoformat())
                partial = history("alpaca-etf", "QQQ", rows[2:], day, end)
                self.assertEqual(partial["missing"], 1)
                self.assertIsNone(partial["change_pct"])

    def test_sort_and_deduplicate_only_agreeing_points_across_offsets(self):
        start = bar(KR_OPEN, volume=0)
        duplicate = dict(start, at=DAY + "T09:00:00.000000000+09:00")
        rows = [bar(KR_END + MINUTE), bar(KR_END), duplicate, start, bar(KR_OPEN - MINUTE)]
        points = market.minute_points(KR, "201", DAY, rows, KR_END)
        self.assertEqual([p["at"] for p in points], [KR_OPEN.isoformat(), KR_END.isoformat()])
        self.assertEqual([p["volume"] for p in points], [0, None])
        with self.assertRaises(ValueError):
            market.minute_points(KR, "201", DAY, [start, dict(duplicate, volume=1)], KR_END)

    def test_reject_incomplete_future_closed_empty_and_oversized_sessions(self):
        for day, rows, received in (
                (DAY, [bar(KR_OPEN)], KR_END - timedelta(microseconds=1)),
                ("2026-12-21", [bar(KR_OPEN + timedelta(days=3))], KR_END),
                ("2026-12-25", [bar(KR_OPEN + timedelta(days=7))], KR_END + timedelta(days=8)),
                (DAY, [], KR_END), (DAY, [bar(KR_OPEN)] * 2001, KR_END),
                (DAY, [bar(KR_OPEN - MINUTE), bar(KR_END + MINUTE)], KR_END)):
            with self.subTest(day=day, size=len(rows), received=received), self.assertRaises(ValueError):
                market.minute_points(KR, "013", day, rows, received)

    def test_reject_wrong_symbol_day_subminute_and_invalid_ohlcv(self):
        for field, value in (
                ("symbol", "DIA"), ("day", "2026-12-17"), ("at", "2026-12-17T14:30:00Z"),
                ("at", DAY + "T14:30:01Z"), ("at", DAY + "T14:30:00.000000001Z"),
                ("open", "99"), ("close", "101"), ("high", "99"), ("low", "101"),
                ("low", "0"), ("high", "Infinity"), ("volume", 10**14),
                ("volume", True), ("volume", -1), ("volume", "12")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                row = dict(bar(US_OPEN, volume=10), **{field: value})
                market.minute_points(ETF, "SPY", DAY, [row], US_END)

    def test_index_volume_remains_unknown_even_when_a_trade_proxy_exists(self):
        points = market.minute_points(INDEX, "NDX", DAY, [bar(US_OPEN)], US_END)
        self.assertIsNone(points[0]["volume"])
        with self.assertRaises(ValueError):
            market.minute_points(INDEX, "NDX", DAY, [bar(US_OPEN, volume=0)], US_END)


class DailyAndDemoTests(unittest.TestCase):
    def test_bom_csv_grouping_price_change_and_publication_clock(self):
        data = "\ufeff" + CSV + (
            "SPX,2026-12-18,99,2026-12-18T16:00:00-05:00\n"
            "001,2026-12-18,2550,2026-12-18T15:31:00+09:00\n"
            "SPX,2026-12-16,100,2026-12-16T22:00:00Z\n"
            "SPX,2026-12-17,110,2026-12-17T21:00:00Z\n")
        groups = market.import_daily(data, US_END)
        self.assertEqual(set(groups), {"001", "SPX"})
        self.assertEqual(groups["001"][0]["at"], KR_END.isoformat())
        self.assertEqual(groups["001"][0]["available_at"], (KR_END + MINUTE).isoformat())
        self.assertEqual([row["price"] for row in groups["SPX"]], ["100", "110", "99"])
        batch = market.series("csv", "SPX", "import", groups["SPX"], US_END)
        result = market.summary(batch, "fixture")
        self.assertEqual((result["day"], result["at"]), (DAY, US_END.isoformat()))
        self.assertEqual((result["change_pct"], result["volatility_pct"]), ("-10.000000", "10.000000"))
        self.assertIsNone(result["missing"])

    def test_berlin_fx_reference_date_is_distinct_from_publication(self):
        for day, at in ((DAY, "2026-12-17T23:00:00Z"), ("2026-07-02", "2026-07-01T22:00:00Z")):
            with self.subTest(day=day):
                start = instant(at)
                public = start + timedelta(hours=16)
                point = market.daily_point("USDKRW", day, "1350.25", public)
                self.assertEqual((point["at"], point["available_at"]), (start.isoformat(), public.isoformat()))
                batch = market.series("ecb", "USDKRW", "daily", [point], public)
                self.assertEqual(market.summary(batch, "fixture")["day"], day)
                with self.assertRaises(ValueError):
                    market.daily_point("USDKRW", day, "1350.25", start - MINUTE)

    def test_csv_reject_future_closed_and_premature_publication_dates(self):
        for row in (
                "001,2026-12-18,1,2026-12-18T06:29:59Z",
                "VIX,2026-12-18,1,2026-12-18T20:59:59Z",
                "DJIA,2026-12-18,1,2026-12-18T21:00:01Z",
                "SPX,2026-12-21,1,2026-12-18T21:00:00Z",
                "USDKRW,2026-12-21,1,2026-12-18T21:00:00Z",
                "USDKRW,2026-12-12,1,2026-12-18T21:00:00Z",
                "001,2026-09-24,1,2026-12-18T21:00:00Z",
                "COMP,2026-11-26,1,2026-12-18T21:00:00Z",
                "001,2026-12-18,1,2026-12-18T15:30:00",
                "001,2026-12-18,1,2026-12-18T17:00:00+09:60"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                market.import_daily(CSV + row, US_END)

    def test_csv_reject_malformed_oversized_duplicate_and_unapproved_rows_as_a_batch(self):
        good = "SPX,2026-12-18,100,2026-12-18T21:00:00Z\n"
        for text in ("", CSV, "day,code,price,available_at\n" + good, CSV + good + good,
                     CSV + good + '"unfinished', CSV + good + "SPX,2026-12-18,1",
                     CSV + good + good.replace("SPX", "QQQ"), CSV + good.replace("100", "=1+1"),
                     CSV + good + "x" * (256 * 1024)):
            with self.subTest(size=len(text)), self.assertRaises(ValueError):
                market.import_daily(text, US_END)

    def test_csv_maximum_row_count(self):
        rows = []
        day = instant("2022-01-03T15:00:00Z")
        while len(rows) < 1001:
            if day.weekday() < 5:
                rows.append(f"USDKRW,{day.date()},1300,{day.isoformat()}\n")
            day += timedelta(days=1)
        self.assertEqual(len(market.import_daily(CSV + "".join(rows[:-1]), US_END)["USDKRW"]), 1000)
        with self.assertRaises(ValueError):
            market.import_daily(CSV + "".join(rows), US_END)

    def test_demo_is_reproducible_complete_but_always_marked_stale(self):
        batches = market.demo(US_END)
        self.assertEqual(batches, market.demo(US_END))
        results = {b["code"]: market.summary(b, "fixture") for b in batches}
        self.assertEqual(set(results), {"001", "QQQ", "USDKRW"})
        for code, count, missing, interval in (("001", 382, 0, "1m"), ("QQQ", 390, 0, "1m"),
                                                ("USDKRW", 1, None, "1d")):
            result = results[code]
            self.assertEqual((result["source"], result["day"]), ("demo", DAY))
            self.assertEqual((result["count"], result["missing"], result["interval"]),
                             (count, missing, interval))
            self.assertFalse(market.fresh(result, US_END))
        self.assertEqual(results["001"]["at"], KR_END.isoformat())
        self.assertEqual(results["QQQ"]["at"], (US_END - MINUTE).isoformat())

    def test_demo_uses_last_finished_market_dates_independently(self):
        batches = market.demo(KR_END)
        days = {b["code"]: market.summary(b, "fixture")["day"] for b in batches}
        self.assertEqual((days["001"], days["QQQ"]), (DAY, "2026-12-17"))


class VolatilityTests(unittest.TestCase):
    def test_no_tick_or_insufficient_return_estimate_and_last_twenty_returns_only(self):
        rows = [dict(at=(KR_OPEN + i * MINUTE).isoformat(), price="1" if i == 0 else "100")
                for i in range(22)]
        self.assertIsNone(market.volatility(rows, "tick"))
        self.assertIsNone(market.volatility(rows[:2], "1m"))
        self.assertEqual(market.volatility(rows, "1m"), "0.000000")
        self.assertEqual(market.volatility(rows, "1d"), "0.000000")

    def test_gaps_restart_the_contiguous_minute_return_window(self):
        rows = [dict(at=(KR_OPEN + i * MINUTE).isoformat(), price=p)
                for i, p in ((0, "1"), (1, "400"), (2, "1"), (4, "100"), (5, "110"), (6, "99"))]
        self.assertIsNone(market.volatility(rows[:-1], "1m"))
        self.assertEqual(market.volatility(rows, "1m"), "10.000000")


if __name__ == "__main__":
    unittest.main()
