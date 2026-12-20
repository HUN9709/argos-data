"""5.2 read-only KRX capture and replay, with a separate v1 archive reader."""
from copy import deepcopy
from datetime import datetime, timedelta
from math import ceil
from statistics import median

if __package__:
    from .quote_format import (Tape, normalize, plan, _check, _elapsed_ms, _floor, _kst,
                               _KST, _p95, _STEP, _validate_plan, _verified)
    from .quote_projection import Projection
else:
    from quote_format import (Tape, normalize, plan, _check, _elapsed_ms, _floor, _kst,
                              _KST, _p95, _STEP, _validate_plan, _verified)
    from quote_projection import Projection


__all__ = ["Tape", "normalize", "plan", "Projection", "replay", "replay_legacy", "demo"]


class _LegacyProjection:
    """Original v1 rules, exclusively for checking existing saved summaries."""

    def __init__(self, subscriptions, wait_ms=2000):
        _validate_plan(subscriptions)
        _check(type(wait_ms) is int and 0 <= wait_ms < 300000)
        self.plan = deepcopy(subscriptions)
        self.wait = timedelta(milliseconds=wait_ms)
        self.bars = {}
        self.live = {}
        self.gaps = []
        self.missing = set()
        self.connected_at = None
        self.previous = {}
        self.samples = []
        self.ready_samples = []
        self.stats = dict(events=0, ticks=0, duplicates=0, corrections=0)
        self.last = None

    def accept(self, event):
        """Apply the next Tape.append result. Persisted data must pass replay validation."""
        _check(type(event) is dict and type(event.get("seq")) is int
               and event["seq"] == self.stats["events"] + 1)
        self.stats["events"] += 1
        self.last = event["available"]
        if event["duplicate"]:
            self.stats["duplicates"] += 1
            return
        if event["version"] > 1:
            self.stats["corrections"] += 1
        if event["kind"] == "tick":
            self.stats["ticks"] += 1
            self._tick(event)
        elif event["kind"] == "bar":
            self._chart(event)
        else:
            self._control(event)

    def _seal(self, symbol, receipt):
        close, trades = self.live.pop(symbol)
        if (symbol, close) in self.missing:
            return
        prices = [t["price"] for t in trades.values()]
        available = _kst(receipt["available"])
        self.bars[symbol, close] = dict(
            symbol=symbol, occurred=close.isoformat(), collected=receipt["collected"],
            available=receipt["available"], historical=False, version=max(t["version"] for t in trades.values()),
            open=prices[0], high=max(prices), low=min(prices), close=prices[-1],
            volume=sum(t["volume"] for t in trades.values()),
            eligible=not self.plan["blocked"] and available <= close + self.wait,
        )

    def _chart(self, e):
        # A REST response can update the displayed historical chart, never a stream decision.
        key = e["symbol"], _kst(e["occurred"])
        if key not in self.bars or self.bars[key]["historical"]:
            self.bars[key] = dict(e, eligible=False)

    def _control(self, e):
        at = _kst(e["available"])
        kind = e["kind"]
        if kind in ("subscribed", "reconnect"):
            if self.gaps and self.gaps[-1]["end"] is None:
                self.gaps[-1]["end"] = e["available"]
            if not self.connected_at:
                self.connected_at = at
            return
        if kind == "disconnect" and (not self.gaps or self.gaps[-1]["end"] is not None):
            self.gaps.append(dict(start=e["available"], end=None))
        for symbol, (close, _) in list(self.live.items()):
            if at >= close and kind == "stop":
                self._seal(symbol, e)
            elif kind == "disconnect":
                self.missing.add((symbol, close))
        self.live.clear()
        self.previous.clear()
        self.connected_at = None

    def _tick(self, e):
        at, symbol = _kst(e["occurred"]), e["symbol"]
        if e["version"] == 1:
            self.samples.append(_elapsed_ms(e, "collected"))
            self.ready_samples.append(_elapsed_ms(e, "available"))
        if self.connected_at is None or at < self.connected_at:
            return
        start = _floor(at)
        close = start + _STEP
        previous = self.previous.get(symbol)
        old_close, trades = self.live.get(symbol, (None, {}))
        if e["version"] > 1:
            if close == old_close and e["cumulative"] in trades:
                trades[e["cumulative"]] = e
            return
        if previous and previous["day"] == e["day"]:
            if e["cumulative"] != previous["cumulative"] + e["volume"] or at < _kst(previous["occurred"]):
                self.missing.add((symbol, close))
                if old_close is not None:
                    self.missing.add((symbol, old_close))
        if old_close is not None and at >= old_close:
            self._seal(symbol, e)
        self.previous[symbol] = e
        if self.connected_at <= start and (symbol, close) not in self.missing:
            _, trades = self.live.setdefault(symbol, (close, {}))
            trades[e["cumulative"]] = e

    def snapshot(self):
        """Return a detached projection without closing a partial bucket or an open gap."""
        missing = self.missing.copy()
        for gap in self.gaps:
            start, end = _kst(gap["start"]), _kst(gap["end"] or self.last)
            # Count intersected five-minute windows only, not an invented number of trades.
            close = _floor(start) + _STEP
            while close - _STEP < end and close.date() == start.date():
                missing.update((s, close) for s in self.plan["active"])
                close += _STEP
        ready = _p95(self.ready_samples)
        suggestion = ceil(ready) if ready is not None and ceil(ready) < 300000 else None
        stats = dict(self.stats, missing=len(missing), gaps=len(self.gaps), bars=len(self.bars),
                     p50_ms=median(self.samples) if self.samples else None,
                     p95_ms=_p95(self.samples), suggested_wait_ms=suggestion)
        bars = sorted(self.bars.values(), key=lambda b: (b["occurred"], b["symbol"]))
        return deepcopy(dict(subscriptions=self.plan, stats=stats, bars=bars, gaps=self.gaps))


def replay_legacy(subscriptions, events, *, wait_ms=2000, as_of=None, cutoff_seq=None):
    session = _LegacyProjection(subscriptions, wait_ms)
    for event in _verified(subscriptions, events, as_of, cutoff_seq, legacy=True):
        session.accept(event)
    return session.snapshot()


def replay(subscriptions, events, *, wait_ms=2000, as_of=None, cutoff_seq=None):
    session = Projection(subscriptions, wait_ms)
    for event in _verified(subscriptions, events, as_of, cutoff_seq):
        session.accept(event)
    return session.snapshot()


def demo(subscriptions, scenario="normal", *, momentum=False):
    """Deterministic multi-symbol stream; the gap scenario also includes a late chart correction."""
    _check(scenario in ("normal", "gap") and type(momentum) is bool)
    base = datetime(2026, 12, 18, 9, tzinfo=_KST)

    def stamp(seconds, ms=0):
        return (base + timedelta(seconds=seconds, milliseconds=ms)).isoformat()

    rows = [dict(kind="subscribed", collected=stamp(-1))]
    symbols = subscriptions["active"]
    for n, second in enumerate((0, 80, 160, 299, 300, 360, 520, 599, 600, 800, 899, 900)):
        if scenario == "gap" and second == 360:
            rows.append(dict(kind="disconnect", collected=stamp(350)))
            rows.append(dict(kind="reconnect", collected=stamp(485)))
            continue
        for index, symbol in enumerate(symbols):
            price = 90000 + index * 1000 + n * 100
            lag = (50, 150, 250, 350)[n % 4]
            # An optional rising-volume control for the two-bar baseline.
            extra = int(momentum and scenario == "normal" and n >= 4)
            row = dict(kind="tick", symbol=symbol, occurred=stamp(second), collected=stamp(second, lag),
                       available=stamp(second, lag + 15), price=price, volume=3 + extra,
                       cumulative=(n + 1) * 3 + extra * (n - 3))
            rows.append(row)
            if scenario == "gap" and second == 80 and not index:
                rows.append(dict(row, collected=stamp(second, 600), available=stamp(second, 610)))
    if scenario == "gap":
        for index, symbol in enumerate(symbols):
            price = 90000 + index * 1000
            chart = dict(kind="bar", symbol=symbol, occurred=stamp(600), collected=stamp(905),
                         available=stamp(905, 10), open=price + 400, high=price + 700, low=price + 400,
                         close=price + 700, volume=12)
            rows.append(chart)
        if symbols:
            rows.append(dict(chart, collected=stamp(906), available=stamp(906, 10), volume=13))
    # Wait out even the maximum supported delay before the next interval ends.
    rows.append(dict(kind="clock", collected=stamp(1199, 999)))
    rows.append(dict(kind="stop", collected=stamp(1199, 999)))
    return normalize(subscriptions, rows)
