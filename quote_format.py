"""Shared KRX event normalization and replay validation."""
from datetime import timedelta, timezone
from itertools import islice
from math import ceil

if __package__:
    from .market import plan_soi, stock
    from .point_in_time import _kst
else:
    from market import plan_soi, stock
    from point_in_time import _kst


_STEP = timedelta(minutes=5)
_KST = timezone(timedelta(hours=9))
_REASONS = ("held", "pending", "unknown", "risk", "interest")
_CONTROL = ("subscribed", "disconnect", "reconnect", "stop", "clock")
_VALUES = {"tick": ("price", "volume", "cumulative"), "bar": ("open", "high", "low", "close", "volume")}
_META = ("kind", "symbol", "occurred", "collected", "available")


def _check(condition):
    if not condition:
        raise ValueError("시세 수집 순서와 원자료 형식을 확인하세요.")


def plan(held=(), pending=(), unknown=(), risk=(), symbols=(), capacity=200):
    """Freeze the subscription set and preserve every reason, including overlaps."""
    reasons = {}
    groups = []
    for reason, group in zip(_REASONS, (held, pending, unknown, risk, symbols)):
        codes = list(dict.fromkeys(stock(s) for s in group))
        groups.append(codes)
        for code in codes:
            reasons.setdefault(code, []).append(reason)
    held, pending, unknown, risk, symbols = groups
    result = plan_soi(held, pending, unknown + risk, (), symbols, capacity)
    return dict(result, reasons=reasons, capacity=capacity)


def _validate_plan(p):
    _check(type(p) is dict and type(p.get("reasons")) is dict and type(p.get("blocked")) is bool)
    _check(type(p.get("active")) is list and type(p.get("waiting")) is list)
    codes = p["active"] + p["waiting"]
    _check(all(isinstance(s, str) and type(p["reasons"].get(s)) is list for s in codes))
    groups = [[s for s in codes if reason in p["reasons"][s]] for reason in _REASONS]
    _check(p == plan(*groups, capacity=p.get("capacity")))


def _floor(stamp):
    return stamp.replace(minute=stamp.minute // 5 * 5, second=0, microsecond=0)


class Tape:
    """Incremental recorder. Store only append() results, never raw transport messages."""

    def __init__(self, subscriptions, *, _legacy=False):
        _validate_plan(subscriptions)
        self.reasons = {s: tuple(subscriptions["reasons"][s]) for s in subscriptions["active"]}
        self.seen = {}
        self._legacy = _legacy
        self._tick_days = []
        self.seq = 0
        self.watermark = None

    def append(self, row):
        _check(type(row) is dict and type(row.get("kind")) is str)
        kind = row["kind"]
        control = kind in _CONTROL
        _check((control or kind in _VALUES) and not (self._legacy and kind == "clock"))
        fields = ("kind", "collected") if control else (*_META, *_VALUES[kind])
        _check(set(row) == set(fields))
        collected = _kst(row["collected"])
        occurred = collected if control else _kst(row["occurred"])
        available = collected if control else _kst(row["available"])
        _check(occurred <= collected <= available)
        # A delayed batch may have an earlier receive clock than the last committed packet.
        # Do not admit it before the previous sequence number becomes visible.
        available = max(self.watermark, available) if self.watermark else available
        symbol = None if control else stock(row["symbol"])
        day = occurred.date().isoformat()
        duplicate, version, values = False, 1, {}
        if not control:
            _check(symbol in self.reasons)
            values = {k: row[k] for k in _VALUES[kind]}
            _check(all(type(v) is int and 0 <= v < 2**53 for v in values.values()))
            if kind == "bar":
                _check(_floor(occurred) == occurred)
                _check(0 < row["low"] <= min(row["open"], row["close"])
                       <= max(row["open"], row["close"]) <= row["high"])
                identity = occurred
            else:
                _check(0 < row["volume"] <= row["cumulative"] and row["price"] > 0)
                identity = row["cumulative"]
                # Rotation of physical batches must not reset this index. Retain
                # the prior trade day too, for delayed duplicates and revisions.
                if not self._legacy and day not in self._tick_days:
                    _check(len(self._tick_days) < 2 or day > self._tick_days[0])
                    self._tick_days = sorted([*self._tick_days, day])[-2:]
                    if len(self._tick_days) == 2:
                        self.seen = {k: v for k, v in self.seen.items()
                                     if k[0] != "tick" or k[2] in self._tick_days}
            key = kind, symbol, day, identity
            payload = (occurred, *values.values())
            if key in self.seen:
                previous, version = self.seen[key]
                duplicate = previous == payload
                if not duplicate:
                    # V2 retains the contradictory receipt for quarantine. V1
                    # rejected it outright, so it can never be valid in a v1 log.
                    _check(not self._legacy or previous[0] == occurred)
                    version += 1
            self.seen[key] = payload, version
        self.seq += 1
        self.watermark = available
        return dict(seq=self.seq, kind=kind, market="KRX", day=day, symbol=symbol,
                    reasons=list(self.reasons.get(symbol, ())), occurred=occurred.isoformat(),
                    collected=collected.isoformat(), available=available.isoformat(),
                    historical=kind == "bar", version=version, duplicate=duplicate, **values)


def normalize(subscriptions, rows):
    writer = Tape(subscriptions)
    return [writer.append(row) for row in rows]


def _verified(subscriptions, events, as_of, cutoff_seq, *, legacy=False):
    """Replay a contiguous prefix. Never inspect the payload of an unavailable suffix."""
    writer = Tape(subscriptions, _legacy=legacy)
    boundary = _kst(as_of) if as_of is not None else None
    if cutoff_seq is not None:
        _check(type(cutoff_seq) is int and 0 <= cutoff_seq < 2**53)
        events = islice(events, cutoff_seq)
    for stored in events:
        _check(type(stored) is dict and type(stored.get("kind")) is str)
        if boundary and _kst(stored.get("available")) > boundary:
            break
        kind = stored["kind"]
        fields = (*_META, *_VALUES[kind]) if kind in _VALUES else ("kind", "collected")
        event = writer.append({k: stored.get(k) for k in fields})
        _check(event == stored and all(type(v) is type(stored[k]) for k, v in event.items()))
        yield event


def _elapsed_ms(event, clock):
    delta = _kst(event[clock]) - _kst(event["occurred"])
    return delta // timedelta(microseconds=1) / 1000


def _p95(samples):
    return sorted(samples)[ceil(.95 * len(samples)) - 1] if samples else None
