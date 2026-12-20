"""Independent tests for the 5.2 capture/replay contract. Synthetic KST events only."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from unittest import TestCase

if __package__:
    from .quote_tape import Projection, Tape, demo, normalize, plan, replay, replay_legacy
else:
    from quote_tape import Projection, Tape, demo, normalize, plan, replay, replay_legacy


A, B, C, D, E = "005930", "000660", "005380", "035420", "035720"
T = datetime.fromisoformat("2026-12-18T09:00:00+09:00")


def at(seconds, ms=0):
    return (T + timedelta(seconds=seconds, milliseconds=ms)).isoformat()


def control(kind, seconds):
    return dict(kind=kind, collected=at(seconds))


def tick(seconds=0, cumulative=1, price=10, lag=100, **kwargs):
    return dict(dict(kind="tick", symbol=A, price=price, volume=1, cumulative=cumulative,
                     occurred=at(seconds), collected=at(seconds, lag), available=at(seconds, lag + 10)), **kwargs)


def bar(seconds=300, **kwargs):
    return dict(dict(kind="bar", symbol=A, occurred=at(seconds), collected=at(900), available=at(900, 5),
                     open=10, high=11, low=9, close=10, volume=7), **kwargs)


class TapeTests(TestCase):
    def setUp(self):
        self.plan = plan(symbols=[A])

    def frames(self, *rows, **options):
        return replay(self.plan, normalize(self.plan, rows), **options)

    def test_momentum_control_preserves_legacy_and_gap_recordings(self):
        subscriptions = plan(symbols=[A, B])
        for momentum, expected in ((False, [12, 12, 9]), (True, [12, 16, 12])):
            events = demo(subscriptions, momentum=momentum)
            result = replay(subscriptions, events)
            for symbol in (A, B):
                bars = [d["bar"] for d in result["decisions"] if d["symbol"] == symbol]
                self.assertEqual([b["volume"] for b in bars], expected)
                self.assertTrue(all(b["eligible"] for b in bars))
                self.assertGreater(bars[1]["close"], bars[0]["close"])
        self.assertEqual(demo(subscriptions, "gap"), demo(subscriptions, "gap", momentum=True))
        self.assertEqual(demo(subscriptions), demo(subscriptions, momentum=False))
        with self.assertRaises(ValueError):
            demo(subscriptions, momentum=1)

    def test_invalid_volume_correction_and_price_only_control(self):
        prefix = [control("subscribed", -1), tick(), tick(1, 2)]
        invalid = self.frames(*prefix, tick(1, 2, volume=2, lag=200), tick(300, 3))
        self.assertFalse(any(b["eligible"] for b in invalid["bars"]))
        for change, expected in [(dict(volume=2), "correction_mismatch"), (dict(price=11), "eligible")]:
            run = self.frames(*prefix, tick(1, 2, lag=200, **change), tick(300, 3), control("clock", 302))
            decision, = run["decisions"]
            self.assertEqual(decision["reason"], expected)
            self.assertEqual(run["revisions"][0]["affected"], [at(300)])
            if expected == "eligible":
                self.assertEqual((decision["bar"]["volume"], decision["bar"]["close"]), (2, 11))
            else:
                self.assertIsNone(decision["bar"])
                self.assertGreater(run["stats"]["missing"], 0)

    def test_equal_tick_delays_produce_different_confirmation_delays(self):
        for second, delay, eligible in [(300, 110, True), (304, 4110, False)]:
            rows = [control("subscribed", -1), tick(), tick(second, 2)]
            if eligible:
                rows.append(control("clock", 302))
            run = self.frames(*rows)
            decision, = run["decisions"]
            quality = run["quality"][A]
            self.assertEqual(decision["eligible"], eligible)
            self.assertEqual(decision["cutoff_seq"], 3 if eligible else 2)
            self.assertEqual(decision["deadline"], at(302))
            self.assertEqual(quality["available"], dict(count=2, p50_ms=110, p95_ms=110))
            self.assertEqual(quality["confirmation"], dict(count=1, p50_ms=delay, p95_ms=delay))
            self.assertEqual((quality["observed"], quality["late"], quality["unconfirmed"]),
                             (1, int(not eligible), 0))
            self.assertEqual(quality["late_rate"], float(not eligible))
            self.assertIsNone(run["stats"]["suggested_wait_ms"])
            if not eligible:
                self.assertEqual(decision["reason"], "unconfirmed")
                self.assertIsNone(decision["bar"])
                self.assertFalse(run["bars"][0]["eligible"])

    def test_stop_and_chart_can_never_confirm_a_bucket(self):
        rows = [control("subscribed", -1), tick()]
        paused = self.frames(*rows, control("stop", 301))
        self.assertFalse(paused["bars"])
        self.assertFalse(paused["decisions"])
        self.assertEqual(paused["interruptions"][0]["reason"], "stopped")
        self.assertFalse(self.frames(*rows, bar(), control("stop", 1000), control("clock", 1111))["decisions"])
        expired = self.frames(*rows, control("clock", 302))
        self.assertEqual(expired["decisions"][0]["reason"], "unconfirmed")
        self.assertEqual(expired["quality"][A]["unconfirmed_rate"], 1)
        late = self.frames(*rows, tick(303, 2))
        self.assertEqual(expired["decisions"], late["decisions"])
        self.assertEqual(late["quality"][A]["late_rate"], 1)

    def test_clock_freezes_same_timestamp_sequence_even_if_suffix_changes(self):
        rows = [control("subscribed", -1), tick(), tick(300, 2, lag=1990),
                tick(price=11, lag=301990), tick(price=11, lag=301990), control("clock", 302)]
        expected = self.frames(*rows)["decisions"]
        decision, = expected
        self.assertEqual(decision["bar"]["close"], 11)
        self.assertEqual(decision["cutoff_seq"], 5)
        for price in (11, 15, 999):
            run = self.frames(*rows, tick(price=price, lag=301990), control("clock", 302))
            self.assertEqual(run["decisions"], expected)
            self.assertEqual(run["stats"]["duplicates"], 1 + (price == 11))
            self.assertEqual(run["bars"][0]["volume"], 1)
            if price != 11:
                self.assertTrue(run["revisions"][-1]["after_deadline"])
                self.assertEqual(run["revisions"][-1]["bar"]["close"], price)
        before = self.frames(*rows, cutoff_seq=5)
        self.assertFalse(before["decisions"])
        self.assertFalse(any(b["eligible"] for b in before["bars"]))

    def test_corrected_boundary_witness_invalidates_both_unfrozen_windows_only(self):
        prefix = [control("subscribed", -1), tick(), tick(300, 2)]
        changed = tick(300, 2, volume=2, lag=500)
        suffix = [tick(600, 3), control("clock", 602)]
        run = self.frames(*prefix, changed, *suffix)
        self.assertEqual([d["reason"] for d in run["decisions"]], ["correction_mismatch"] * 2)
        self.assertEqual(run["revisions"][0]["affected"], [at(300), at(600)])
        self.assertEqual(run["stats"]["missing"], 2)
        late = self.frames(*prefix, control("clock", 302), changed, *suffix)
        self.assertEqual([d["reason"] for d in late["decisions"]], ["eligible", "correction_mismatch"])
        self.assertTrue(late["revisions"][0]["after_deadline"])
        self.assertEqual(late["bars"][0]["volume"], 1)

    def test_conflict_between_expiry_and_witness_is_not_a_late_confirmation(self):
        rows = [control("subscribed", -1), tick(), tick(1, 2), control("clock", 302)]
        old = self.frames(*rows)
        result = self.frames(*rows, tick(1, 2, volume=2, lag=302000), tick(304, 3))
        self.assertEqual(result["decisions"], old["decisions"])
        self.assertFalse(result["bars"])
        self.assertEqual(result["quality"][A]["unconfirmed"], 1)
        self.assertEqual(result["quality"][A]["confirmation"]["count"], 0)
        self.assertEqual(result["revisions"][0]["reason"], "correction_mismatch")
        self.assertTrue(result["revisions"][0]["after_deadline"])

    def test_same_millisecond_confirmation_after_clock_is_late_by_sequence(self):
        result = self.frames(control("subscribed", -1), tick(), control("clock", 302), tick(300, 2, lag=1990))
        self.assertEqual(result["decisions"][0]["cutoff_seq"], 2)
        self.assertEqual(result["decisions"][0]["reason"], "unconfirmed")
        self.assertFalse(result["bars"][0]["eligible"])
        self.assertEqual(result["quality"][A]["late_rate"], 1)
        self.assertEqual(result["quality"][A]["confirmation"]["p95_ms"], 2000)

    def test_correction_cannot_move_trade_or_reverse_neighbour_order(self):
        rows = [control("subscribed", -1), tick(), tick(2, 2), tick(300, 3), tick(301, 2)]
        events = normalize(self.plan, rows)
        self.assertEqual(events[-1]["version"], 2)
        with self.assertRaises(ValueError):
            replay_legacy(self.plan, events)
        result = self.frames(*rows, tick(600, 4), control("clock", 602))
        self.assertEqual([d["reason"] for d in result["decisions"]], ["sequence_conflict"] * 2)
        self.assertEqual(result["revisions"][0]["affected"], [at(300), at(600)])
        reverse = self.frames(control("subscribed", -1), tick(10), tick(8, 2), tick(300, 3), control("clock", 302))
        self.assertEqual(reverse["decisions"][0]["reason"], "sequence_conflict")

    def test_first_daily_quantity_and_intraday_starting_balance(self):
        for start in (-1, 0):
            run = self.frames(control("subscribed", start), tick(1, 100), tick(300, 101), control("clock", 302))
            self.assertEqual(run["decisions"][0]["reason"], "volume_mismatch")
        joined = self.frames(control("subscribed", 180), tick(200, 100), tick(300, 101), tick(600, 102),
                             control("clock", 602))
        self.assertEqual([d["reason"] for d in joined["decisions"]], ["partial", "eligible"])
        self.assertEqual(joined["quality"][A]["observed"], 1)
        self.assertEqual(joined["bars"][0]["volume"], 1)

    def test_timer_for_silent_symbol_and_no_confirmation_across_skipped_window(self):
        p = plan(symbols=[A, B])
        session = Projection(p)
        self.assertIsNone(session.next_deadline)
        events = normalize(p, [control("subscribed", -3600), tick(), control("clock", 302),
                               tick(603, 2), control("stop", 610)])
        session.accept(events[0])
        self.assertEqual(session.next_deadline, T + timedelta(seconds=302))
        for event in events[1:]:
            session.accept(event)
        self.assertIsNone(session.next_deadline)
        run = session.snapshot()
        self.assertFalse(run["bars"])
        self.assertEqual([d["reason"] for d in run["decisions"] if d["symbol"] == A],
                         ["unconfirmed", "no_ticks"])
        silent = run["quality"][B]
        self.assertEqual((silent["observed"], silent["unconfirmed"], silent["unconfirmed_rate"]), (2, 2, 1))
        self.assertIsNone(silent["last_tick_at"])
        self.assertIsNone(silent["last_delay_ms"])
        self.assertIsNone(silent["received"]["p95_ms"])
        self.assertEqual(run["quality"][A]["last_tick_at"], at(603, 100))

    def test_gap_crossing_deadline_retains_only_later_complete_intervals(self):
        run = self.frames(control("subscribed", -1), tick(), tick(300, 2), control("disconnect", 301),
                          control("clock", 302), control("reconnect", 600), tick(600, 3), tick(900, 4),
                          control("clock", 902))
        self.assertEqual([d["reason"] for d in run["decisions"]], ["gap", "gap", "eligible"])
        self.assertEqual(run["stats"]["missing"], 2)

    def test_wait_recommendation_uses_twenty_bars_per_symbol_and_session_limit(self):
        for lag, expected in [(100.1, 4111), (60000, None)]:
            rows = [control("subscribed", -1), tick()]
            rows += [tick(300 * i + 4, i + 1, lag=lag) for i in range(1, 21)]
            short = self.frames(*rows[:-1])
            self.assertIsNone(short["stats"]["suggested_wait_ms"])
            run = self.frames(*rows)
            self.assertEqual(run["stats"]["suggested_wait_ms"], expected)
            self.assertEqual(run["quality"][A]["confirmation"]["count"], 20)
            self.assertEqual(run["quality"][A]["late_rate"], 1)
            self.assertFalse(any(d["eligible"] for d in run["decisions"]))
            self.assertEqual(run["decisions"][-1]["deadline"], at(6002))
        p = plan(symbols=[A, B])
        batch = replay(p, normalize(p, [control("subscribed", -1), tick(),
                                        *(tick(i * 300, i + 1) for i in range(1, 21)), control("clock", 6002)]))
        self.assertEqual(batch["quality"][A]["suggested_wait_ms"], 110)
        self.assertIsNone(batch["stats"]["suggested_wait_ms"])

    def test_daily_identity_resets_without_iterating_unobserved_years(self):
        later = 365 * 80 * 86400
        run = self.frames(control("subscribed", -1), tick(), tick(300, 2), control("clock", 302),
                          tick(later), tick(later + 300, 2), control("clock", later + 302))
        self.assertEqual(run["stats"]["duplicates"], 0)
        self.assertEqual(sum(d["eligible"] for d in run["decisions"]), 2)
        self.assertEqual(len(run["decisions"]), 79)
        self.assertEqual([d["day"] for d in run["decisions"] if d["eligible"]],
                         [at(0)[:10], at(later)[:10]])

    def test_required_first_and_all_reasons_preserved(self):
        p = plan([A, B], [C], [B], [D], [E, A], 3)
        self.assertEqual(p["active"] + p["missing"], sorted([A, B, C, D]))
        self.assertEqual(p["waiting"][-1], E)
        self.assertTrue(p["blocked"])
        self.assertEqual(p["reasons"][A], ["held", "interest"])
        self.assertEqual(p["reasons"][B], ["held", "unknown"])
        events = demo(p)
        self.assertTrue(events)
        self.assertFalse(any(b["eligible"] for b in replay(p, events)["bars"]))
        self.assertTrue(all(e["reasons"] == p["reasons"][e["symbol"]]
                            for e in events if e["symbol"]))

    def test_seq_incremental_roundtrip_matches_batch_and_generator(self):
        rows = [control("subscribed", -1), tick(), tick(299, 2, 11), tick(300, 3), control("stop", 310)]
        writer = Tape(self.plan)
        items = [writer.append(row) for row in rows]
        self.assertEqual([e["seq"] for e in items], [1, 2, 3, 4, 5])
        self.assertEqual(items, normalize(self.plan, rows))
        events = json.loads(json.dumps(items))
        self.assertEqual(replay(self.plan, iter(events)), replay(self.plan, items))
        self.assertEqual(events[1]["market"], "KRX")
        self.assertEqual(events[1]["day"], "2026-12-18")
        self.assertEqual(events[1]["reasons"], ["interest"])

    def test_partial_first_and_last_buckets_excluded(self):
        rows = [control("subscribed", 120), tick(150), tick(300, 2), tick(310, 3), tick(600, 4),
                control("stop", 654)]
        bars = self.frames(*rows)["bars"]
        self.assertEqual([b["occurred"] for b in bars], [at(600)])
        self.assertEqual(bars[0]["volume"], 2)

    def test_incremental_projection_matches_every_prefix_and_returns_isolated_snapshots(self):
        p = plan(symbols=[A, B])
        events = demo(p, "gap")
        live = Projection(p, 350)
        self.assertEqual(live.snapshot(), replay(p, [], wait_ms=350))
        for n, item in enumerate(events, 1):
            live.accept(item)
            expected = replay(p, events, wait_ms=350, cutoff_seq=n)
            frame = live.snapshot()
            self.assertEqual(frame, expected)
            frame["subscriptions"]["reasons"][A].clear()
            if frame["bars"]:
                frame["bars"][0]["close"] = 1
            if frame["gaps"]:
                frame["gaps"][-1]["end"] = None
            self.assertEqual(live.snapshot(), expected)
        with self.assertRaises(ValueError):
            live.accept(events[-1])

    def test_receipt_and_sequence_fences_exclude_future_ticks(self):
        rows = [control("subscribed", -1), tick(), tick(299, 2), tick(300, 3), control("clock", 300.110)]
        for options in [dict(cutoff_seq=3), dict(cutoff_seq=0), dict(as_of=at(300, 109.999))]:
            self.assertFalse(self.frames(*rows, **options)["bars"])
        bar_row, = self.frames(*rows, as_of=at(300, 110), wait_ms=110)["bars"]
        self.assertTrue(bar_row["eligible"])
        self.assertFalse(self.frames(*rows, wait_ms=109)["bars"][0]["eligible"])
        self.assertEqual(bar_row["collected"], at(300, 100))
        self.assertEqual(bar_row["available"], at(300, 110))

    def test_replayed_stream_ohlcv_volume_and_duplicates(self):
        rows = [control("subscribed", -1), tick(), tick(), tick(10, 3, 12, volume=2),
                tick(10, 4, 8), tick(299, 5, 11), tick(300, 6, 99)]
        result = self.frames(*rows)
        bar_row, = result["bars"]
        self.assertEqual([bar_row[f] for f in ("open", "high", "low", "close", "volume")],
                         [10, 12, 8, 11, 5])
        self.assertEqual(result["stats"]["duplicates"], 1)
        self.assertEqual(result["stats"]["missing"], 0)

    def test_live_correction_before_close_changes_version_and_after_cannot_rewrite(self):
        before = [control("subscribed", -1), tick(), tick(price=11, lag=200), tick(300, 2), control("clock", 302)]
        initial = self.frames(*before)
        bar_row, = initial["bars"]
        self.assertEqual((bar_row["close"], bar_row["version"]), (11, 2))
        late = self.frames(*before, tick(price=99, lag=302000))
        self.assertEqual(late["bars"], initial["bars"])
        self.assertEqual(late["stats"]["corrections"], 2)

    def test_late_chart_backfill_never_replaces_an_eligible_stream_close(self):
        stream = [control("subscribed", -1), tick(), tick(300, 2), control("clock", 302)]
        initial = self.frames(*stream)
        full = self.frames(*stream, bar(close=11), bar(close=9))
        self.assertEqual(initial["bars"], full["bars"])
        self.assertTrue(full["bars"][0]["eligible"])
        self.assertEqual(full["stats"]["corrections"], 1)

    def test_historical_chart_revision_never_eligible_or_used_to_size_wait(self):
        rows = [bar(), bar(), bar(close=11, collected=at(901), available=at(901, 10))]
        events = normalize(self.plan, rows)
        self.assertFalse(replay(self.plan, events, as_of=at(900))["bars"])
        self.assertEqual(replay(self.plan, events, cutoff_seq=2)["bars"][0]["version"], 1)
        result = replay(self.plan, events)
        bar_row, = result["bars"]
        self.assertEqual((bar_row["version"], bar_row["close"]), (2, 11))
        self.assertTrue(bar_row["historical"])
        self.assertFalse(bar_row["eligible"])
        stats = result["stats"]
        self.assertEqual((stats["duplicates"], stats["corrections"]), (1, 1))
        for name in ("p50_ms", "p95_ms", "suggested_wait_ms"):
            self.assertIsNone(stats[name])

    def test_delayed_availability_monotone_for_same_batch(self):
        rows = [tick(0, 1, lag=20), tick(0, 2, lag=10)]
        events = normalize(self.plan, rows)
        self.assertEqual(events[0]["available"], events[1]["available"])
        self.assertEqual(events[1]["collected"], at(0, 10))
        self.assertEqual(replay(self.plan, events, cutoff_seq=1)["stats"]["ticks"], 1)

    def test_cumulative_volume_jump_quarantines_live_bar(self):
        rows = [control("subscribed", -1), tick(), tick(25, 41), tick(300, 42), tick(600, 43)]
        result = self.frames(*rows)
        self.assertEqual(result["stats"]["missing"], 1)
        self.assertEqual([b["occurred"] for b in result["bars"]], [at(600)])

    def test_real_time_lag_excludes_duplicates_chart_and_control(self):
        rows = [control("subscribed", -1), tick(lag=11.001), tick(300, 2, lag=42.01),
                tick(300, 2, lag=9000), control("stop", 320), bar()]
        stats = self.frames(*rows)["stats"]
        self.assertAlmostEqual(stats["p50_ms"], 26.5055)
        self.assertAlmostEqual(stats["p95_ms"], 42.01)
        self.assertIsNone(stats["suggested_wait_ms"])
        v1 = replay_legacy(self.plan, normalize(self.plan, rows))
        self.assertEqual(v1["stats"]["suggested_wait_ms"], 53)
        self.assertIsNone(self.frames(tick(lag=300000))["stats"]["suggested_wait_ms"])

    def test_gap_reconnect_only_restores_full_buckets(self):
        rows = [control("subscribed", -1), tick(), control("disconnect", 25),
                control("reconnect", 30), tick(100, 2), tick(300, 3), tick(600, 4)]
        result = self.frames(*rows)
        self.assertEqual(result["gaps"], [dict(start=at(25), end=at(30))])
        self.assertEqual(self.frames(*rows, cutoff_seq=3)["gaps"][0]["end"], None)
        self.assertEqual(result["stats"]["missing"], 1)
        self.assertEqual([b["occurred"] for b in result["bars"]], [at(600)])

    def test_demo_restores_history_without_inserting_late_bar_into_decisions(self):
        p = plan(symbols=[A, B])
        normal = replay(p, demo(p))
        self.assertEqual(normal["stats"], dict(events=27, ticks=24, duplicates=0, corrections=0,
                                               bars=6, missing=0, gaps=0, p50_ms=200, p95_ms=350,
                                               suggested_wait_ms=None))
        self.assertEqual(len(normal["decisions"]), 6)
        self.assertTrue(all(d["eligible"] for d in normal["decisions"]))
        events = demo(p, "gap")
        before = replay(p, events, as_of=at(902))
        after = replay(p, events)
        self.assertEqual(after["stats"]["missing"], 2)
        self.assertEqual(after["stats"]["corrections"], 1)
        self.assertEqual(after["stats"]["duplicates"], 1)
        self.assertEqual([b for b in after["bars"] if b["eligible"]],
                         [dict(b, eligible=True) for b in before["bars"]])
        self.assertEqual([d["reason"] for d in after["decisions"]], ["eligible"] * 2 + ["gap"] * 2
                         + ["eligible"] * 2)
        self.assertEqual(sum(b["historical"] for b in after["bars"]), 2)

    def test_v1_demo_and_stop_only_session_still_reproduce_original_result(self):
        p = plan(symbols=[A, B])
        events = demo(p)
        with self.assertRaises(ValueError):
            replay_legacy(p, events)
        old_stop = dict(events[-1], seq=26, occurred=at(910), collected=at(910), available=at(910))
        normal = replay_legacy(p, [*events[:-2], old_stop])
        self.assertEqual(normal["stats"], dict(events=26, ticks=24, duplicates=0, corrections=0,
                                               bars=6, missing=0, gaps=0, p50_ms=200, p95_ms=350,
                                               suggested_wait_ms=365))
        self.assertEqual(set(normal), {"subscriptions", "stats", "gaps", "bars"})
        early = normalize(p, [control("subscribed", -1), tick(), control("stop", 301)])
        self.assertTrue(replay_legacy(p, early)["bars"][0]["eligible"])
        self.assertFalse(replay(p, early)["decisions"])

    def test_rejects_untrusted_rows_before_state_change(self):
        writer = Tape(self.plan)
        for bad in (None, {}, tick(cumulative=True), tick(volume=0), tick(cumulative=0),
                    tick(price=1.5), tick(available=at(-1)), tick(symbol=B), bar(low=12),
                    bar(volume=-1), bar(seconds=299), bar(seconds=905), bar(market="NXT"),
                    tick(extra="sensitive"), control("account", 0),
                    dict(kind="subscribed", collected="2026-12-18T09:00:00Z")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                writer.append(bad)
        self.assertEqual(writer.append(tick())["seq"], 1)

    def test_derived_field_tampering_and_foreign_plan_are_rejected(self):
        items = normalize(self.plan, [tick()])
        for bad in (dict(seq=2), dict(seq=True), dict(day="2026-11-10"), dict(extra=0),
                    dict(historical=1), dict(reasons=["held"]), dict(version=7), dict(duplicate=0)):
            with self.assertRaises(ValueError):
                replay(self.plan, [dict(items[0], **bad)])
        with self.assertRaises(ValueError):
            replay(plan(held=[A]), items)
        changed = deepcopy(self.plan)
        changed["reasons"][A] = ["other"]
        with self.assertRaises(ValueError):
            replay(changed, [])
        for opts in (dict(wait_ms=-1), dict(wait_ms=300000), dict(cutoff_seq=True), dict(as_of="")):
            with self.assertRaises(ValueError):
                replay(self.plan, items, **opts)
