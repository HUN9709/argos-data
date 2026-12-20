"""Single-writer, point-in-time KRX stream aggregation for the v2 tape."""
from collections import Counter, deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil

if __package__:
    from .quote_format import _check, _floor, _STEP, _validate_plan
else:
    from quote_format import _check, _floor, _STEP, _validate_plan


_MIN_BARS = 20
_MAX_WAIT_MS = 60_000
_MICROSECOND = timedelta(microseconds=1)


def _metrics(samples):
    """Exact median and nearest-rank P95 over a histogram of integer microseconds."""
    n = samples.total()
    if not n:
        return dict(count=0, p50_ms=None, p95_ms=None)
    left, right, upper = (n + 1) // 2, n // 2 + 1, (95 * n + 99) // 100
    seen = middle = 0
    for delay, count in sorted(samples.items()):
        if seen < left <= seen + count:
            middle += delay
        if seen < right <= seen + count:
            middle += delay
        seen += count
        if seen >= upper:
            return dict(count=n, p50_ms=middle / 2000, p95_ms=delay / 1000)


def _opening(stamp):
    return stamp.replace(hour=9, minute=0, second=0, microsecond=0)


def _closing(stamp):
    return stamp.replace(hour=15, minute=30, second=0, microsecond=0)


def _window(symbol, close, wait):
    return dict(symbol=symbol, day=close.date().isoformat(), start=(close - _STEP).isoformat(),
                occurred=close.isoformat(), deadline=(close + wait).isoformat())


@dataclass(slots=True)
class _Trade:
    at: datetime
    close: datetime
    cumulative: int
    volume: int
    price: int
    previous: int | None
    following: int | None = None


def _conflict(left, right):
    if right.at < left.at or right.cumulative <= left.cumulative:
        return "sequence_conflict"
    if right.cumulative - left.cumulative != right.volume:
        return "volume_mismatch"
    return None


class _Day:
    """Indexed neighbours keep reconciliation independent of the number of ticks."""

    def __init__(self):
        self.trades = {}
        self.buckets = {}
        self.last = None
        self.versions = Counter()

    def append(self, at, close, event):
        previous = self.last
        trade = _Trade(at, close, event["cumulative"], event["volume"], event["price"],
                       previous.cumulative if previous else None)
        if previous:
            previous.following = trade.cumulative
        self.last = trade
        self.trades[trade.cumulative] = trade
        self.buckets.setdefault(close, []).append(trade)
        return previous, trade

    def correct(self, trade, event, at, close):
        before = self.trades.get(trade.previous)
        after = self.trades.get(trade.following)
        if trade.at != at:
            # Never move a trade between intervals. Keep the original ordering
            # and quarantine the proposed destination and any broken evidence.
            affected = {trade.close, close}
            if before and (before.at > at or before.close != trade.close):
                affected.add(before.close)
            if after and after.at < at:
                affected.add(after.close)
            return affected, "sequence_conflict"
        changed_volume = event["volume"] != trade.volume
        trade.price, trade.volume = event["price"], event["volume"]
        self.versions[trade.close] += 1
        affected = {trade.close}
        # An unidentified opening balance cannot justify a revised first quantity.
        invalid = before is None and changed_volume
        for left, right in ((before, trade), (trade, after)):
            if left and right and _conflict(left, right):
                invalid = True
                affected.update((left.close, right.close))
        return affected, "correction_mismatch" if invalid else "correction"

    def bar(self, close, event):
        trades = self.buckets[close]
        return dict(symbol=event["symbol"], occurred=close.isoformat(), collected=event["collected"],
                    available=event["available"], historical=False, version=1 + self.versions[close],
                    open=trades[0].price, high=max(t.price for t in trades),
                    low=min(t.price for t in trades), close=trades[-1].price,
                    volume=sum(t.volume for t in trades), eligible=False)


class Projection:
    """Accept Tape.append results in order and snapshot under the same owner's lock."""

    def __init__(self, subscriptions, wait_ms=2000):
        _validate_plan(subscriptions)
        _check(type(wait_ms) is int and 0 <= wait_ms < 300000)
        self.plan = deepcopy(subscriptions)
        self.wait = timedelta(milliseconds=wait_ms)
        self.stats = dict(events=0, ticks=0, duplicates=0, corrections=0)
        self.gaps = []
        self.interruptions = []
        self.revisions = []
        self.connected_at = None
        self._next_close = None
        self._deferred_charts = deque()
        self._days = {}
        self._issues = {}
        self._charts = {}
        self._confirmed = {}
        self._decisions = {}
        self._received = {s: Counter() for s in self.plan["active"]}
        self._available = {s: Counter() for s in self.plan["active"]}
        self._last_tick = {}

    @property
    def next_deadline(self):
        return self._next_close + self.wait if self._next_close else None

    def accept(self, event):
        _check(type(event) is dict and type(event.get("seq")) is int
               and event["seq"] == self.stats["events"] + 1)
        kind = event["kind"]
        now = datetime.fromisoformat(event["available"])
        if kind == "bar":
            # REST data neither advances the live clock nor counts as confirmation.
            if self.next_deadline and now > self.next_deadline:
                self._deferred_charts.append(now)
        elif kind != "stop":
            self._advance(now, inclusive=kind == "clock")
        self.stats["events"] += 1
        if event["duplicate"]:
            self.stats["duplicates"] += 1
            return
        if event["version"] > 1:
            self.stats["corrections"] += 1
        if kind == "tick":
            self.stats["ticks"] += 1
            self._tick(event, now)
        elif kind == "bar":
            key = event["symbol"], datetime.fromisoformat(event["occurred"])
            self._charts[key] = dict(event, eligible=False)
            if event["version"] > 1 or key in self._decisions:
                self._revision(event, key, "historical", {key[1]}, self._charts[key])
        elif kind != "clock":
            self._control(event, now)

    def _advance(self, now, inclusive):
        # All events before this receipt were already observed. When the time
        # ties, only an explicit timer seals the preceding sequence prefix.
        while self._next_close:
            close = self._next_close
            deadline = close + self.wait
            if now < deadline or (now == deadline and not inclusive):
                break
            while self._deferred_charts and self._deferred_charts[0] <= deadline:
                self._deferred_charts.popleft()
            cutoff = self.stats["events"] - len(self._deferred_charts)
            for symbol in self.plan["active"]:
                self._freeze(symbol, close, cutoff)
            if close < _closing(close):
                self._next_close += _STEP
            else:
                # Never enumerate unobserved calendar days after a sleep or a
                # bad wall-clock jump. The connection gap remains in the tape.
                self._next_close = _opening(max(now, close + timedelta(days=1))) + _STEP

    def _freeze(self, symbol, close, cutoff):
        key = symbol, close
        if self.connected_at is None:
            self._quarantine(symbol, {close}, "gap")
        day = self._days.get((symbol, close.date().isoformat()))
        bar = self._confirmed.get(key)
        reason = self._issues.get(key)
        if not reason:
            if not day or close not in day.buckets:
                reason = "no_ticks"
            elif not bar:
                reason = "unconfirmed"
            elif self.plan["blocked"]:
                reason = "blocked"
            else:
                reason = "eligible"
        eligible = reason == "eligible"
        if bar:
            bar = self._confirmed[key] = dict(bar, eligible=eligible)
        self._decisions[key] = dict(_window(symbol, close, self.wait), cutoff_seq=cutoff,
                                    eligible=eligible, reason=reason, bar=bar)

    def _pending(self, now):
        close = self._next_close
        while close and close <= _closing(close) and close - _STEP <= now:
            yield close
            close += _STEP

    def _control(self, event, now):
        kind = event["kind"]
        if kind == "stop":
            # A stop is never proof that a deadline actually ran.
            for close in self._pending(now):
                for symbol in self.plan["active"]:
                    self.interruptions.append(dict(_window(symbol, close, self.wait), reason="stopped",
                                                   seq=event["seq"], available=event["available"]))
            self._next_close = self.connected_at = None
            self._days.clear()
            self._deferred_charts.clear()
            return
        if kind == "disconnect":
            if not self.gaps or self.gaps[-1]["end"] is not None:
                self.gaps.append(dict(start=event["available"], end=None))
            self._mark_gaps(now)
            for day in self._days.values():
                day.last = None
            self.connected_at = None
            return
        if self.gaps and self.gaps[-1]["end"] is None:
            self._mark_gaps(now, reconnect=True)
            self.gaps[-1]["end"] = event["available"]
        if self.connected_at is not None:
            return
        self.connected_at = now
        if not self._next_close:
            start = max(_opening(now), _floor(now))
            if start >= _closing(now):
                start = _opening(now + timedelta(days=1))
            self._next_close = start + _STEP
            if now > start:
                for symbol in self.plan["active"]:
                    self._issues[symbol, self._next_close] = "partial"

    def _mark_gaps(self, now, *, reconnect=False):
        for close in self._pending(now):
            if reconnect and close - _STEP == now:
                continue
            for symbol in self.plan["active"]:
                self._quarantine(symbol, {close}, "gap")

    def _quarantine(self, symbol, closes, reason):
        for close in closes:
            key = symbol, close
            if key not in self._decisions:
                self._confirmed.pop(key, None)
            # Frozen decisions stay intact. A conflict discovered afterwards
            # must still disqualify this interval from new late confirmations.
            if reason == "gap" or key not in self._issues:
                self._issues[key] = reason

    def _revision(self, event, key, reason, affected, bar=None):
        self.revisions.append(dict(symbol=key[0], day=event["day"], occurred=key[1].isoformat(),
                                   available=event["available"], seq=event["seq"], version=event["version"],
                                   after_deadline=any((key[0], c) in self._decisions for c in affected),
                                   reason=reason,
                                   affected=[c.isoformat() for c in sorted(affected)], bar=bar))

    def _tick(self, event, now):
        symbol = event["symbol"]
        at = datetime.fromisoformat(event["occurred"])
        collected = datetime.fromisoformat(event["collected"])
        delay = (collected - at) // _MICROSECOND
        self._last_tick[symbol] = event["collected"], delay / 1000
        if event["version"] == 1:
            self._received[symbol][delay] += 1
            self._available[symbol][(now - at) // _MICROSECOND] += 1
        close = _floor(at) + _STEP
        key = symbol, close
        day_key = symbol, event["day"]
        day = self._days.get(day_key)
        if event["version"] > 1:
            trade = day.trades.get(event["cumulative"]) if day else None
            if not trade:
                self._revision(event, key, "unobserved", {close})
                return
            affected, reason = day.correct(trade, event, at, close)
            bar = None
            if reason != "correction":
                self._quarantine(symbol, affected, reason)
            elif key in self._confirmed and key not in self._issues:
                bar = day.bar(close, event)
                if key not in self._decisions:
                    self._confirmed[key] = bar
            self._revision(event, key, reason, affected, bar)
            return
        if (not self.connected_at or at < self.connected_at or at < _opening(at)
                or at >= _closing(at) + _STEP):
            return
        if not day:
            day = self._days[day_key] = _Day()
            dates = sorted({d for _, d in self._days})
            if len(dates) > 2:
                self._days = {k: v for k, v in self._days.items() if k[1] >= dates[-2]}
        previous, trade = day.append(at, close, event)
        if not previous:
            if self.connected_at <= _opening(at) and trade.volume != trade.cumulative:
                self._quarantine(symbol, {close}, "volume_mismatch")
                self._revision(event, key, "volume_mismatch", {close})
            return
        conflict = _conflict(previous, trade)
        if conflict:
            affected = {previous.close, close}
            self._quarantine(symbol, affected, conflict)
            self._revision(event, key, conflict, affected)
            return
        prior = symbol, previous.close
        if previous.close + _STEP == close and prior not in self._issues and prior not in self._confirmed:
            bar = self._confirmed[prior] = day.bar(previous.close, event)
            if prior in self._decisions:
                self._revision(event, prior, "late_confirmation", {previous.close}, bar)

    def _quality(self):
        observed, late = Counter(), Counter()
        delays = {s: Counter() for s in self.plan["active"]}
        for key, decision in self._decisions.items():
            if decision["reason"] == "partial":
                continue
            symbol, close = key
            observed[symbol] += 1
            bar = self._confirmed.get(key)
            if bar:
                if not decision["bar"]:
                    late[symbol] += 1
                delay = datetime.fromisoformat(bar["available"]) - close
                delays[symbol][delay // _MICROSECOND] += 1
        result = {}
        for symbol, samples in delays.items():
            confirmation = _metrics(samples)
            count = observed[symbol]
            unconfirmed = count - confirmation["count"]
            suggestion = None
            if confirmation["count"] >= _MIN_BARS and confirmation["p95_ms"] <= _MAX_WAIT_MS:
                suggestion = ceil(confirmation["p95_ms"])
            last_at, last_delay = self._last_tick.get(symbol, (None, None))
            result[symbol] = dict(received=_metrics(self._received[symbol]),
                                  available=_metrics(self._available[symbol]),
                                  confirmation=confirmation, observed=count, late=late[symbol],
                                  unconfirmed=unconfirmed, late_rate=late[symbol] / count if count else None,
                                  unconfirmed_rate=unconfirmed / count if count else None,
                                  suggested_wait_ms=suggestion, last_tick_at=last_at, last_delay_ms=last_delay)
        return result

    def snapshot(self):
        """Return detached data. Reading a snapshot never advances the clock."""
        quality = self._quality()
        suggestions = [q["suggested_wait_ms"] for q in quality.values()]
        suggestion = max(suggestions) if suggestions and None not in suggestions else None
        samples = Counter()
        for received in self._received.values():
            samples.update(received)
        delay = _metrics(samples)
        bars = sorted({**self._charts, **self._confirmed}.values(), key=lambda b: (b["occurred"], b["symbol"]))
        stats = dict(self.stats, gaps=len(self.gaps), bars=len(bars), p50_ms=delay["p50_ms"],
                     p95_ms=delay["p95_ms"], suggested_wait_ms=suggestion,
                     missing=sum(reason != "partial" for reason in self._issues.values()))
        return deepcopy(dict(subscriptions=self.plan, stats=stats, gaps=self.gaps, bars=bars,
                             decisions=list(self._decisions.values()), quality=quality,
                             revisions=self.revisions, interruptions=self.interruptions))
