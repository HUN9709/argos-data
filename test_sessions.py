"""Synthetic minute bars and exchange dates only. No provider connections."""
from datetime import UTC, date, datetime, timedelta
import unittest

import sessions as s


DAY = "2026-12-21"
BAR = dict(symbol="AAPL", at=DAY + "T14:30:00Z", open="99.75", high="103",
           low="99", close="100", volume=10)


def bars(provider, *rows):
    return s.normalize(provider, "AAPL", DAY, list(rows))


class MarketIdentityTests(unittest.TestCase):
    def test_market_specific_symbols_and_currency(self):
        self.assertEqual(s.identity("KR", "005930"), ("KR", "005930", "KRW"))
        for ticker in ("A", "AAPL", "BRK.B", "BRK-B", "GOOGL"):
            self.assertEqual(s.identity("US", ticker), ("US", ticker, "USD"))
        self.assertEqual(s.DEFAULT_SOURCES["KR"], ("kiwoom",))
        self.assertEqual(set(s.DEFAULT_SOURCES["US"]), {"kiwoom", "alpaca"})

    def test_reject_ambiguous_or_unlisted_market_codes(self):
        for market, symbol in (("US", "005930"), ("KR", "AAPL"), ("KR", "A005930"),
                               ("KR", "００５９３０"), ("KR", 5930), ("JP", "AAPL"),
                               ("US", "aapl"), ("US", "BRK.BB"), ("US", "ABCDEF"),
                               ("US", "AAPL "), ("US", "*"), ("US", None)):
            with self.subTest(market=market, symbol=symbol), self.assertRaises(ValueError):
                s.identity(market, symbol)

    def test_watch_keeps_order_without_duplicates_or_overflow(self):
        self.assertEqual(s.watch(["MSFT", "A", "BRK.B"]), ["MSFT", "A", "BRK.B"])
        for values in ([], ["A", "B", "C", "D"], ["A", "A"], ["005930"], ("A",), "AAPL"):
            with self.subTest(values=values), self.assertRaises(ValueError):
                s.watch(values)

    def test_offsets_are_mandatory_and_preserve_the_same_instant(self):
        stamp = s.instant("2026-12-22T00:30:00+09:00")
        self.assertEqual(stamp, s.instant("2026-12-21T10:30:00-05:00"))
        self.assertEqual(stamp, datetime(2026, 12, 21, 15, 30, tzinfo=UTC))
        self.assertEqual(stamp.astimezone(s.zone("KR")).day, 22)
        self.assertEqual(stamp.astimezone(s.zone("US")).day, 21)
        for invalid in (None, "2026-12-21", "2026-12-21T15:30:00", "2026-12-21 15:30:00Z"):
            with self.assertRaises(ValueError):
                s.instant(invalid)


class SessionClockTests(unittest.TestCase):
    def test_both_daylight_saving_transitions(self):
        for day, start, end in (("2026-03-06", "14:30", "21:00"),
                                ("2026-03-09", "13:30", "20:00"),
                                ("2026-10-30", "13:30", "20:00"),
                                ("2026-11-02", "14:30", "21:00")):
            with self.subTest(day=day):
                self.assertEqual(s.session(day), tuple(
                    datetime.fromisoformat(day + "T" + clock + ":00Z") for clock in (start, end)))

    def test_nyse_weekday_closures_and_early_closes_2026_to_2028(self):
        # Independent expectations from https://www.nyse.com/trade/hours-calendars
        for year, closures, short in (
                (2026, "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225", "1127 1224"),
                (2027, "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224", "1126"),
                (2028, "0117 0221 0414 0529 0619 0704 0904 1123 1225", "0703 1124")):
            days_off, short_days = [], []
            day = date(year, 1, 1)
            while day.year == year:
                bounds = s.session(day.isoformat())
                if day.weekday() >= 5:
                    self.assertIsNone(bounds, day)
                elif not bounds:
                    days_off.append(day.strftime("%m%d"))
                elif bounds[1] - bounds[0] == timedelta(minutes=210):
                    short_days.append(day.strftime("%m%d"))
                else:
                    self.assertEqual(bounds[1] - bounds[0], timedelta(minutes=390), day)
                day += timedelta(days=1)
            self.assertEqual(days_off, closures.split(), year)
            self.assertEqual(short_days, short.split(), year)

    def test_exceptional_closures_and_juneteenth_start(self):
        for day in ("2018-12-05", "2025-01-09", "2022-06-20"):
            self.assertIsNone(s.session(day))
        self.assertIsNotNone(s.session("2021-06-18"))
        self.assertIsNotNone(s.session("2027-12-31"))

    def test_invalid_or_uncovered_dates_do_not_imply_an_open_market(self):
        for day in (None, "20261221", "2026-02-29", "2026-W52-1", "2015-12-31", "2029-01-03"):
            with self.assertRaises(ValueError):
                s.session(day)
        status, completed = s.market_state(datetime.fromisoformat("2029-01-03T16:00:00Z"))
        self.assertFalse(status["open"])
        self.assertEqual(completed, "")
        with self.assertRaises(ValueError):
            s.market_state(datetime(2026, 12, 21, 15))

    def test_last_completed_day_at_open_close_and_korean_midnight(self):
        for stamp, active, completed in (("2026-12-21T23:29:59+09:00", False, "2026-12-18"),
                                         ("2026-12-21T23:30:00+09:00", True, "2026-12-18"),
                                         ("2026-12-22T00:00:00+09:00", True, "2026-12-18"),
                                         ("2026-12-22T06:00:00+09:00", False, DAY)):
            with self.subTest(stamp=stamp):
                state, last = s.market_state(datetime.fromisoformat(stamp))
                self.assertEqual((state["day"], state["open"], last), (DAY, active, completed))

    def test_short_day_and_holiday_weekend(self):
        for stamp, opened, completed in (("2026-11-27T17:59:59Z", True, "2026-11-25"),
                                        ("2026-11-27T18:00:00Z", False, "2026-11-27"),
                                        ("2026-11-29T15:00:00Z", False, "2026-11-27")):
            state, last = s.market_state(datetime.fromisoformat(stamp))
            self.assertEqual((state["open"], last), (opened, completed))


class MinuteTests(unittest.TestCase):
    def test_regular_minutes_are_sorted_and_deduplicated_in_utc(self):
        result = bars("alpaca", dict(BAR, at=DAY + "T16:00:00-05:00"),
                      dict(BAR, at="2026-12-22T05:59:00+09:00", volume=7),
                      BAR, dict(BAR, at=DAY + "T09:30:00-05:00"), dict(BAR, at=DAY + "T14:29:00Z"))
        self.assertEqual([r["at"] for r in result], [DAY + "T14:30:00+00:00", DAY + "T20:59:00+00:00"])
        self.assertEqual((result[0]["market"], result[0]["currency"]), ("US", "USD"))
        self.assertEqual(s.summary(result), dict(day=DAY, symbol="AAPL", provider="alpaca",
                                                count=2, missing=388, volume=17, close="100"))

    def test_short_day_does_not_count_after_hours_or_invent_missing_bars(self):
        day = "2028-07-03"
        rows = [dict(BAR, at=day + "T" + clock + ":00Z") for clock in ("13:30", "16:59", "17:00")]
        summary = s.summary(s.normalize("kiwoom", "AAPL", day, rows))
        self.assertEqual((summary["count"], summary["missing"]), (2, 208))

    def test_no_valid_rows_and_conflicting_duplicates_are_rejected(self):
        for rows in ([], [BAR] * 2001, [dict(BAR, at=DAY + "T21:00:00Z")],
                     [BAR, dict(BAR, close="102")], [BAR, dict(BAR, volume=100)]):
            with self.assertRaises(ValueError):
                s.normalize("kiwoom", "AAPL", DAY, rows)
        with self.assertRaises(ValueError):
            s.normalize("alpaca", "AAPL", "2026-12-25", [BAR])

    def test_symbol_market_window_prices_and_volume_must_be_valid(self):
        for changes in (dict(symbol="MSFT"), dict(at="2026-12-22T14:30:00Z"),
                        dict(at=DAY + "T14:30:01Z"), dict(at=DAY + "T14:30:00.000001Z"),
                        dict(low="101"), dict(high="98"), dict(volume=-1), dict(volume=True),
                        dict(volume=10**13), dict(volume="10"), dict(close="NaN"),
                        dict(close=100), dict(open="1e2"), dict(low="0"), dict(open="100.0000000000001")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                bars("kiwoom", dict(BAR, **changes))
        with self.assertRaises(ValueError):
            bars("unsupported", BAR)

    def test_normalization_never_relabels_a_different_source_or_currency(self):
        for conflict in (dict(provider="alpaca"), dict(market="KR"), dict(currency="KRW"),
                         dict(day="2026-12-22"), dict(at=DAY + "T14:30:00.000000001Z")):
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                bars("kiwoom", dict(BAR, **conflict))
        exact = dict(BAR, at=DAY + "T14:30:00.000000000Z", market="US", currency="USD",
                     day=DAY, provider="kiwoom")
        self.assertEqual(bars("kiwoom", exact), bars("kiwoom", BAR))

    def test_summary_and_comparison_verify_every_row_on_both_sides(self):
        later = dict(BAR, at=DAY + "T14:31:00Z")
        left, right = bars("kiwoom", BAR, later), bars("alpaca", BAR, later)
        for changes in (dict(symbol="TSLA"), dict(currency="KRW"), dict(market="KR"),
                        dict(provider="alpaca"), dict(day="2026-12-22")):
            with self.subTest(changes=changes):
                mixed = [left[0], dict(left[1], **changes)]
                with self.assertRaises(ValueError):
                    s.summary(mixed)
                with self.assertRaises(ValueError):
                    s.compare(mixed, right)
        with self.assertRaises(ValueError):
            s.compare(left, [right[0], left[1]])

    def test_summary_and_comparison_require_nonempty_ordered_unique_minutes(self):
        left = bars("kiwoom", BAR, dict(BAR, at=DAY + "T14:31:00Z"))
        right = bars("alpaca", BAR)
        for invalid in ([], left[::-1], left + [left[-1]]):
            with self.assertRaises(ValueError):
                s.summary(invalid)
            with self.assertRaises(ValueError):
                s.compare(invalid, right)
        with self.assertRaises(ValueError):
            s.compare(left, [])

    def test_compare_uses_only_shared_minutes_and_the_last_common_close(self):
        later = dict(BAR, at=DAY + "T14:31:00Z")
        left = bars("kiwoom", BAR, later, dict(BAR, at=DAY + "T14:32:00Z", volume=100))
        right = bars("alpaca", dict(BAR, close="99", volume=9), dict(later, close="100.25", volume=7),
                     dict(BAR, at=DAY + "T14:33:00Z", volume=900))
        self.assertEqual(s.compare(left, right), dict(
            symbol="AAPL", day=DAY, minutes=2, at=DAY + "T14:31:00+00:00",
            price_gap_bps="25.0000", volume_gap=-4))
        self.assertEqual(s.compare(left[:1], right[:1])["price_gap_bps"], "-100.0000")
        self.assertIsNone(s.compare(left[:1], right[1:]))

    def test_compare_requires_the_same_day_symbol_and_provider_order(self):
        left, right = bars("kiwoom", BAR), bars("alpaca", BAR)
        other = s.normalize("alpaca", "MSFT", DAY, [dict(BAR, symbol="MSFT")])
        next_day = s.normalize("alpaca", "AAPL", "2026-12-22", [dict(BAR, at="2026-12-22T14:30:00Z")])
        for lhs, rhs in ((right, left), (left, left), (left, other), (left, next_day)):
            with self.assertRaises(ValueError):
                s.compare(lhs, rhs)


if __name__ == "__main__":
    unittest.main()
