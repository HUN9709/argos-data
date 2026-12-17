"""Run with python -B -m unittest discover from this directory."""

import unittest

if __package__:
    from .market import Request, paper_price, paper_quotes, schedule, stock, subscriptions
else:
    from market import Request, paper_price, paper_quotes, schedule, stock, subscriptions


class MarketTests(unittest.TestCase):
    def test_quote_universe_matches_order_codes(self):
        quotes = paper_quotes()
        self.assertEqual({k: q.price for k, q in quotes.items()}, {"005930": 90000, "000660": 200000})
        for symbol, quote in quotes.items():
            self.assertEqual(quote.symbol, symbol)
            self.assertTrue(quote.name)

    def test_instrument_and_venue(self):
        self.assertEqual(stock("A005930"), stock("005930"))
        self.assertEqual(paper_price("A005930", "005930", "KRX", 90000), 90000)
        for quote, venue in [("005930", "NXT"), ("000660", "KRX"), ("Q005930", "KRX")]:
            with self.assertRaises(ValueError):
                paper_price("005930", quote, venue, 90000)

    def test_mandatory_first_and_no_partial_coverage(self):
        args = (["005930"], ["A005930", "000660"], ["005380", "005930", "035420"])
        active, deferred = subscriptions(*args, capacity=3)
        self.assertEqual(active, ["000660", "005930", "005380"])
        self.assertEqual(deferred, ["035420"])
        with self.assertRaises(ValueError):
            subscriptions(*args, capacity=1)

    def test_one_tr_per_second_and_expiry_before_completion(self):
        slots = schedule([Request("backfill", "ka10080", 60)] * 80)
        self.assertEqual(slots, list(range(59)) + [None] * 21)

    def test_account_checks_get_first_slot_and_buckets_are_separate(self):
        batch = [Request("backfill", str(i), 2) for i in range(5)]
        batch += [Request("reconcile", "balance", 2), Request("cancel", "cancel", 2)]
        self.assertEqual(schedule(batch), [0, 0, 0, 0, None, 0, 0])
