"""Replay the same arrival buffer under several different knowledge cutoffs."""
from copy import deepcopy
from unittest import TestCase

if __package__:
    from .point_in_time import plan_soi, snapshot
    from .run import demo
else:
    from point_in_time import plan_soi, snapshot
    from run import demo


A, B, C, D, E = "005930", "000660", "005380", "035420", "035720"
DAY = "2026-12-17"


def at(time):
    return f"{DAY}T{time}+09:00"


def event(kind, uid, occurred, **body):
    return dict(kind=kind, id=uid, symbol=A, market="KRX", day=DAY,
                occurred=at(occurred), collected=at(occurred), available=at(occurred), **body)


def bar(end):
    return event("bar", "bar-" + end, end, open=89_900, high=90_100, low=89_800,
                 close=90_000, volume=250, confirmed=True)


def tick(seq, when):
    return event("tick", str(seq), when, seq=seq, price=90_000, volume=1, source="stream")


class CoverageTests(TestCase):
    def test_required_union_wins_over_ranked_and_personal_interest(self):
        plan = plan_soi(["A" + A], [B, A], [C], [D, A, C], [B, D, E], 4)
        self.assertEqual(plan, dict(active=sorted([A, B, C]) + [D], waiting=[E],
                                    missing=[], blocked=False))
        # A disappeared from the selection, but it is still held.
        plan = plan_soi([A], [], [], [C], [D, E, C], 3)
        self.assertEqual(plan["active"], [A, C, D])
        self.assertEqual(plan["waiting"], [E])

    def test_overflow_retains_missing_exposures_and_blocks(self):
        plan = plan_soi([A], [B], [C], [D], [E], 2)
        self.assertTrue(plan["blocked"])
        self.assertEqual(set(plan["active"] + plan["missing"]), {A, B, C})
        self.assertEqual(plan["waiting"], plan["missing"] + [D, E])
        self.assertEqual(plan_soi([], [], [A], [], [], 0)["missing"], [A])
        for capacity in (-1, True, 201, 2.5):
            with self.subTest(capacity=capacity), self.assertRaises(ValueError):
                plan_soi([], [], [], [], [], capacity)

    def test_personal_slots_and_symbol_validation(self):
        empty = plan_soi([], [], [], [], ["A" + E, D, E], 1)
        self.assertEqual((empty["active"], empty["waiting"]), ([E], [D]))
        with self.assertRaises(ValueError):
            plan_soi([], [], [], [], ["Q" + E], 0)


class TemporalTests(TestCase):
    def setUp(self):
        self.bars = [bar("09:55:00"), bar("10:00:00")]
        self.news = event("news", "n1", "09:58:00", title="모의 공시")
        self.now = at("10:00:00")

    def test_separate_input_cutoff_and_fractional_seq_boundary(self):
        cutoff = at("10:00:00.960")
        latest = dict(self.bars[1], collected=at("10:00:00.01"), available=cutoff, ingest_seq=12)
        conflict = dict(latest, volume=0, available=at("10:00:00.960000"), ingest_seq=13)
        events = [conflict, latest, self.bars[0]]
        self.assertFalse(snapshot(events, A, self.now)["ready"])
        def view(seq):
            return snapshot(events, A, self.now, input_cutoff=cutoff, cutoff_seq=seq)
        self.assertFalse(view(11)["ready"])
        self.assertTrue(view(12)["ready"])
        self.assertEqual(view(12)["bars"][-1], latest)
        self.assertFalse(view(13)["stream_ok"])
        events[1].pop("ingest_seq")
        self.assertFalse(view(12)["ready"])

    def test_input_bounds_and_sequence_are_validated(self):
        for value in ("09:59:59.999999", "10:05:00", "10:00:00.0000001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                snapshot(self.bars, A, self.now, input_cutoff=at(value))
        for value in (-1, False, 0.5, 2**53):
            with self.subTest(value=value), self.assertRaises(ValueError):
                snapshot(self.bars, A, self.now, cutoff_seq=value)

    def test_fractional_tick_observation_is_not_a_bar_boundary(self):
        post = tick(1, "10:00:00.000001")
        s = snapshot(self.bars + [post], A, post["available"])
        self.assertTrue(s["stream_ok"])
        self.assertFalse(s["ready"])
        self.assertEqual(s["ticks"], [post])

    def test_delayed_headline_and_partial_bar_never_leak(self):
        supplied = self.bars + [
            dict(self.news, collected=at("10:01:00"), available=at("10:01:00")),
            dict(self.news, id="n2", available=at("10:02:00")),
            dict(self.bars[-1], confirmed=False, close=90_100),
            bar("10:05:00"),
        ]
        self.assertEqual(snapshot(supplied, A, self.now), snapshot(self.bars, A, self.now))
        at_1001 = snapshot(supplied, A, at("10:01:00"))
        self.assertEqual([n["id"] for n in at_1001["news"]], ["n1"])
        self.assertEqual(len(snapshot(supplied, A, at("10:05:00"))["news"]), 2)

    def test_visible_inputs_retain_source_clocks_without_extra_labels(self):
        news = dict(self.news, collected=at("09:59:31"), available=self.now)
        supplied = self.bars + [dict(news, symbol="A" + A, next_return=0.77)]
        before = deepcopy(supplied)
        s = snapshot(supplied, "A" + A, self.now)
        self.assertEqual(s["news"], [news])
        s["bars"][0]["volume"] = 0
        self.assertEqual(supplied, before)

    def test_future_corruption_does_not_change_earlier_snapshot(self):
        first = tick(1, "09:57:00")
        future = [dict(first, price=0, available=at("10:03:00")),
                  dict(first, id="clash", price=99, available=at("10:02:00")),
                  dict(first, id="impossible", collected=at("10:03:00"), available=self.now)]
        now = self.bars + [first]
        self.assertEqual(snapshot(now + future, A, self.now), snapshot(now, A, self.now))
        self.assertFalse(snapshot(now + future, A, at("10:05:00"))["stream_ok"])

    def test_market_day_and_instrument_are_part_of_the_key(self):
        mixed = [dict(self.bars[-1], market="NXT"), dict(self.bars[-1], symbol=B),
                 dict(self.bars[-1], day="2026-12-16")]
        s = snapshot(self.bars[:1] + mixed, A, self.now)
        self.assertEqual(s["bars"], self.bars[:1])
        self.assertFalse(s["ready"])
        self.assertEqual(snapshot(mixed, B, self.now)["bars"][0]["symbol"], B)

    def test_two_consecutive_closed_bars_are_required(self):
        self.assertTrue(snapshot(self.bars, A, self.now)["ready"])
        for rows in ([], self.bars[1:], self.bars[:1], [bar("09:50:00"), self.bars[1]],
                     [self.bars[0], dict(self.bars[1], confirmed=False)]):
            with self.subTest(rows=rows):
                s = snapshot(rows, A, self.now)
                self.assertFalse(s["ready"])
                self.assertTrue(s["stream_ok"])
                self.assertTrue(s["reason"])

    def test_late_previous_bar_repairs_only_the_next_decision(self):
        buffer = [self.bars[0], dict(self.bars[1], available=at("10:01:00")), bar("10:05:00")]
        self.assertFalse(snapshot(buffer, A, self.now)["ready"])
        self.assertTrue(snapshot(buffer, A, at("10:05:00"))["ready"])
        self.assertFalse(snapshot(buffer, A, self.now)["ready"])

    def test_non_boundary_trade_can_be_healthy_even_when_not_a_new_decision(self):
        post = tick(1, "10:00:01")
        s = snapshot(self.bars + [post], A, post["available"])
        self.assertTrue(s["stream_ok"])
        self.assertFalse(s["ready"])
        self.assertEqual(s["ticks"], [post])
        self.assertFalse(snapshot([], A, at("10:00:01"))["ready"])

    def test_receipt_times_are_strict_kst(self):
        for bad in ("10:00", self.now[:-6], self.now[:-6] + "Z", self.now.replace("T", " "), None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                snapshot(self.bars, A, bad)
        bad = [dict(self.news, collected=at("09:57:00")),
               dict(self.news, available=at("09:57:00")),
               dict(self.news, occurred="2026-12-16T09:58:00+09:00"),
               dict(self.news, available="2026-12-17T01:00:00Z")]
        for row in bad:
            self.assertFalse(snapshot(self.bars + [row], A, self.now)["stream_ok"])

    def test_invalid_visible_payload_blocks_and_leaves_no_bad_price(self):
        base = self.bars[0]
        trade = tick(1, "09:59:00")
        bad = [dict(base, open=True), dict(base, low=90_000), dict(base, confirmed=1),
               bar("09:55:01"), dict(base, close=0), dict(base, volume=-1),
               dict(trade, price=0), dict(trade, seq=False), dict(trade, source="synthetic"),
               dict(trade, volume=1.0), dict(self.news, title=""), dict(self.news, id=""),
               dict(self.news, kind="unknown"), None]
        for event_row in bad:
            with self.subTest(row=event_row):
                s = snapshot(self.bars + [event_row], A, self.now)
                self.assertFalse(s["ready"] or s["stream_ok"])
                self.assertEqual((s["bars"], s["ticks"], s["news"]), (self.bars, [], []))

    def test_backfill_overlap_preserves_feed_volume_and_first_available_copy(self):
        live = tick(1, "09:59:00")
        backfill = dict(live, id="b1", source="backfill", collected=self.now, available=self.now)
        concurrent = tick(2, "09:59:00")
        buffer = [backfill, self.bars[0], concurrent, self.bars[1], live]
        s = snapshot(buffer, A, self.now)
        self.assertEqual(s, snapshot(reversed(buffer), A, self.now))
        self.assertTrue(s["ready"])
        self.assertEqual(s["ticks"], [live, concurrent])
        self.assertEqual(s["duplicates"], 1)
        self.assertEqual(s["bars"], self.bars)

    def test_gap_is_not_repaired_before_backfill_becomes_available(self):
        missing = dict(tick(2, "09:57:00"), source="backfill",
                       collected=at("10:00:01"), available=at("10:00:02"))
        buffer = [*self.bars, bar("10:05:00"), tick(1, "09:56:00"), tick(3, "09:58:00"), missing]
        s = snapshot(buffer, A, self.now)
        self.assertEqual(s["gaps"], [2])
        self.assertFalse(s["ready"] or s["stream_ok"])
        self.assertFalse(snapshot(buffer, A, missing["collected"])["stream_ok"])
        self.assertTrue(snapshot(buffer, A, missing["available"])["stream_ok"])
        self.assertTrue(snapshot(buffer, A, at("10:05:00"))["ready"])

    def test_large_sequence_diagnostic_is_bounded(self):
        s = snapshot([tick(10**12, "09:59:00")], A, self.now)
        self.assertFalse(s["stream_ok"])
        self.assertEqual(s["gaps"], list(range(1, 101)))
        self.assertEqual(s["gap_count"], 10**12 - 1)

    def test_news_and_confirmed_bars_are_deduplicated(self):
        buffer = self.bars + [self.news, dict(self.news, available=self.now),
                              dict(self.bars[0], id="second-copy"), self.bars[1]]
        s = snapshot(buffer, A, self.now)
        self.assertTrue(s["ready"])
        self.assertEqual(s["duplicates"], 3)
        self.assertEqual((s["bars"], s["news"]), (self.bars, [self.news]))

    def test_conflicting_event_identity_or_reversed_sequence_stops_feed(self):
        live = tick(1, "09:59:00")
        for bad in (dict(live, source="backfill", id="b1", price=91_000),
                    tick(2, "09:58:59"), dict(self.news, title="다른 내용"),
                    dict(self.bars[0], id="other-bar", volume=400),
                    dict(self.bars[0], id=self.bars[1]["id"])):
            with self.subTest(bad=bad):
                buffer = self.bars + [self.news, live, bad]
                s = snapshot(buffer, A, self.now)
                self.assertEqual(s, snapshot(reversed(buffer), A, self.now))
                self.assertFalse(s["stream_ok"] or s["ready"])
                self.assertIn("충돌", s["reason"])

    def test_offline_demo_is_reproducible(self):
        rows = demo()["result"]["timeline"]
        self.assertEqual(rows, demo()["result"]["timeline"])
        self.assertEqual([r["ready"] for r in rows], [True, False, True])
        self.assertEqual([r["news"] for r in rows], [[], ["n1"], ["n1"]])
        self.assertEqual([r["gaps"] for r in rows], [[], [2], []])
