"""Point-in-time and tape consistency tests for the offline learning experiment."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest

from lab_data import generate, observe


SYMBOL = "005930"


class MarketTape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tape = generate()

    def test_deterministic_json_and_chronological_splits(self):
        self.assertEqual(generate("normal"), json.loads(json.dumps(self.tape)))
        self.assertEqual(len(self.tape["universe"]), 6)
        sessions = self.tape["sessions"]
        self.assertEqual([s["split"] for s in sessions],
                         ["train"]*3 + ["validation"] + ["test"]*2)
        for left, right in zip(sessions, sessions[1:]):
            self.assertLess(left["times"][-1], right["times"][0])
        for session in sessions:
            start = datetime.fromisoformat(session["day"]+"T10:00:00+09:00")
            self.assertEqual(session["times"],
                             [(start + timedelta(minutes=5*i)).isoformat() for i in range(24)])
        with self.assertRaises(ValueError):
            generate("live")

    def test_every_five_minute_candle_is_aggregated_from_the_same_minutes(self):
        for session in self.tape["sessions"]:
            for code in self.tape["universe"]:
                minutes = session["bars1"][code]
                bars = session["bars5"][code]
                self.assertEqual((len(minutes), len(bars)), (135, 27))
                for i, bar in enumerate(bars):
                    block = minutes[5*i:5*i+5]
                    self.assertEqual(bar["occurred"], block[-1]["occurred"])
                    self.assertEqual(bar["open"], block[0]["open"])
                    self.assertEqual(bar["close"], block[-1]["close"])
                    self.assertEqual(bar["high"], max(m["high"] for m in block))
                    self.assertEqual(bar["low"], min(m["low"] for m in block))
                    self.assertEqual(bar["volume"], sum(m["volume"] for m in block))

    def test_first_trade_occurs_after_the_decision_and_opens_the_next_minute(self):
        for session in self.tape["sessions"]:
            self.assertEqual(len(session["ticks"]), 144)
            self.assertEqual(len({t["id"] for t in session["ticks"]}), 144)
            for i, at in enumerate(session["times"]):
                ticks = session["ticks"][i*6:i*6+6]
                self.assertEqual({t["symbol"] for t in ticks}, set(self.tape["universe"]))
                for offset, tick in enumerate(ticks, 1):
                    next_minute = session["bars1"][tick["symbol"]][15+5*i]
                    expected = datetime.fromisoformat(at) + timedelta(seconds=offset)
                    self.assertEqual(tick["occurred"], expected.isoformat())
                    self.assertLessEqual(tick["occurred"], tick["collected"])
                    self.assertLessEqual(tick["collected"], tick["available"])
                    self.assertLess(tick["available"], next_minute["occurred"])
                    self.assertEqual(tick["price"], next_minute["open"])
                    self.assertLessEqual(tick["volume"], next_minute["volume"])
                    self.assertEqual((tick["seq"], tick["source"]), (i+1, "stream"))

    def test_same_universe_and_detected_gaps_in_each_partition(self):
        damaged = generate("gap")
        self.assertEqual(damaged["universe"], self.tape["universe"])
        gaps = []
        for base, gap in zip(self.tape["sessions"], damaged["sessions"]):
            self.assertEqual(gap["required"], [SYMBOL])
            self.assertEqual(base["ticks"], gap["ticks"])
            for at in base["times"]:
                for symbol in self.tape["universe"]:
                    expected = observe(base, symbol, at)
                    self.assertTrue(expected["ready"])
                    actual = observe(gap, symbol, at)
                    if not actual["ready"]:
                        gaps.append((gap["day"], at[11:16], symbol))
                        self.assertTrue(actual["reason"])
                        self.assertLess(len(actual["bars"]), 3)
                    else:
                        self.assertEqual(actual, expected)
        self.assertEqual(gaps, [(day, instant, SYMBOL)
                                for day in ("2026-12-08", "2026-12-10", "2026-12-11")
                                for instant in ("10:35", "10:40", "10:45")])

    def test_one_second_latency_at_each_frequency_and_delayed_input_cutoff(self):
        for keys in (("bars1",), ("bars5",), ("bars1", "bars5")):
            with self.subTest(delayed=keys):
                sessions = deepcopy(self.tape["sessions"])
                ready = {"train": 0, "validation": 0, "test": 0}
                for session in sessions:
                    for key in keys:
                        for bars in session[key].values():
                            for bar in bars:
                                stamp = datetime.fromisoformat(bar["occurred"]) + timedelta(seconds=1)
                                bar["available"] = bar["collected"] = stamp.isoformat()
                    for at in session["times"]:
                        cutoff = (datetime.fromisoformat(at) + timedelta(seconds=2)).isoformat()
                        for symbol in self.tape["universe"]:
                            self.assertFalse(observe(session, symbol, at)["ready"])
                            view = observe(session, symbol, at, input_cutoff=cutoff)
                            ready[session["split"]] += int(view["ready"])
                            self.assertEqual(view["bars"][-1]["occurred"], at)
                            self.assertEqual(view["minutes"][-1]["occurred"], at)
                self.assertEqual(ready, {"train":432, "validation":144, "test":288})


class ObservationWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = generate()["sessions"][0]

    def setUp(self):
        self.at = self.base["times"][0]
        self.session = dict(self.base)
        for key in ("bars1", "bars5"):
            self.session[key] = {SYMBOL: deepcopy(self.base[key][SYMBOL])}

    def view(self):
        return observe(self.session, SYMBOL, self.at)

    def test_input_sequence_boundary_excludes_later_conflicting_copy(self):
        cutoff = self.at.replace("00+09", "00.960+09")
        latest = self.session["bars5"][SYMBOL][2]
        latest.update(available=cutoff, ingest_seq=8)
        self.session["bars5"][SYMBOL].append(dict(latest, ingest_seq=9, volume=0))
        def view(seq):
            return observe(self.session, SYMBOL, self.at, input_cutoff=cutoff, cutoff_seq=seq)
        self.assertFalse(view(7)["ready"])
        self.assertTrue(view(8)["ready"])
        self.assertEqual(view(8)["bars"][-1]["ingest_seq"], 8)
        self.assertFalse(view(9)["ready"])
        del latest["ingest_seq"]
        self.assertFalse(view(8)["ready"])

    def test_waiting_does_not_move_one_minute_window(self):
        cutoff = self.at.replace("10:00", "10:04")
        view = observe(self.session, SYMBOL, self.at, input_cutoff=cutoff)
        self.assertEqual(view["minutes"], self.view()["minutes"])
        self.assertEqual(view["at"], self.at)
        self.assertEqual(view["input_cutoff"], cutoff)
        self.assertFalse(observe(self.session, SYMBOL, self.at.replace("00+09", "00.1+09"))["ready"])

    def test_three_consecutive_closed_bars_at_each_frequency_and_kst_only(self):
        view = self.view()
        for key, step in (("bars", 5), ("minutes", 1)):
            times = [(datetime.fromisoformat(self.at)-timedelta(minutes=i*step)).isoformat()
                     for i in (2, 1, 0)]
            self.assertEqual([m["occurred"] for m in view[key]], times)
            self.assertTrue(all(m["confirmed"] and m["available"] <= self.at for m in view[key]))
        self.assertFalse(observe(self.session, SYMBOL, self.at.replace("10:00", "10:01"))["ready"])
        self.assertFalse(observe(self.session, SYMBOL, self.at.replace("12-07", "12-08"))["ready"])
        with self.assertRaises(ValueError):
            observe(self.session, SYMBOL, self.at.replace("+09:00", "+00:00"))

    def test_arbitrary_new_symbol_has_no_warmup_beyond_the_required_windows(self):
        view = self.view()
        fresh = {"day": self.session["day"]}
        for target, key in (("bars1", "minutes"), ("bars5", "bars")):
            fresh[target] = {"123456": [dict(r, symbol="123456") for r in reversed(view[key])]}
        new = observe(fresh, "123456", self.at)
        self.assertTrue(new["ready"])
        self.assertEqual(new["symbol"], "123456")
        fresh["bars1"]["123456"].pop()
        self.assertFalse(observe(fresh, "123456", self.at)["ready"])

    def test_future_and_unconfirmed_payloads_never_affect_current_view(self):
        expected = self.view()
        self.session["ticks"] = None
        for key, pos in (("bars1", 14), ("bars5", 2)):
            rows = self.session[key][SYMBOL]
            for row in rows[pos+1:]:
                row.update(close=0, id=rows[pos]["id"])
            rows[pos]["future_label"] = 9000
            rows.append(dict(rows[pos], confirmed=False, low=0, close=0))
            rows.append(dict(rows[pos], available=self.base["times"][1], high=-1))
            rows.reverse()
        self.assertEqual(self.view(), expected)

    def test_duplicates_are_idempotent_but_conflicts_fail_closed(self):
        expected = self.view()
        rows = self.session["bars1"][SYMBOL]
        rows.append(dict(rows[14], id="retry"))
        self.assertEqual(self.view(), expected)
        rows[-1]["volume"] += 1
        self.assertFalse(self.view()["ready"])
        rows.pop()
        rows[13]["id"] = rows[14]["id"]
        self.assertFalse(self.view()["ready"])

    def test_missing_minutes_or_delayed_five_minute_bar_cannot_be_filled_with_older_data(self):
        self.session["bars1"][SYMBOL][13]["confirmed"] = False
        self.assertEqual(len(self.view()["minutes"]), 2)
        self.assertFalse(self.view()["ready"])
        self.session["bars1"][SYMBOL][13]["confirmed"] = True
        self.session["bars5"][SYMBOL][2]["available"] = self.base["times"][1]
        self.assertFalse(self.view()["ready"])
        self.assertEqual(len(self.view()["bars"]), 2)
        self.assertTrue(observe(self.session, SYMBOL, self.base["times"][1])["ready"])

    def test_invalid_input_and_mismatched_prices_do_not_pass(self):
        for key in ("bars5", "bars1"):
            rows = self.session[key][SYMBOL]
            i = 2 if key == "bars5" else 14
            original = rows[i]
            for field, value in (("low", 0), ("market", "other"), ("symbol", "000660"),
                                 ("volume", True), ("volume", -1), ("id", ""), ("confirmed", 1),
                                 ("confirmed", False), ("collected", rows[0]["occurred"]),
                                 ("day", "2026-12-08"), ("kind", "tick")):
                rows[i] = dict(original, **{field:value})
                self.assertFalse(self.view()["ready"], (key, field))
            rows[i] = original
        self.session["bars5"][SYMBOL][2]["volume"] = 1
        self.assertFalse(self.view()["ready"])

    def test_observation_is_a_copy(self):
        view = self.view()
        view["bars"][-1]["close"] = 1
        view["minutes"][-1]["volume"] = 0
        self.assertEqual(self.view(), observe(self.base, SYMBOL, self.at))
