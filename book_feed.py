"""5.7.8 KRX 0B/0D mock-only adapter. Quote data is never an account update."""
from contextlib import closing
from datetime import timedelta
from functools import lru_cache
import re

if __package__:
    from . import kiwoom, market_context
else:
    import kiwoom
    import market_context


@lru_cache(maxsize=16)
def _bounds(day):
    """Exclude the closing call auction, where resting prices can legitimately cross."""
    session = market_context.kr_session(day)
    return (session[0], session[1] - timedelta(minutes=10)) if session else None


def remaining(at):
    local = at.astimezone(kiwoom._KST)
    session = _bounds(local.date().isoformat())
    return (session[1]-local).total_seconds() if session and session[0] <= local < session[1] else 0


class _SessionStop:
    """Stop even on an idle connection when the continuous session ends."""

    def __init__(self, owner):
        self.owner = owner
        now = kiwoom._now()
        self.window = _bounds(now.astimezone(kiwoom._KST).date().isoformat())
        if self.window is None or not self.window[0] <= now < self.window[1]:
            raise kiwoom.KiwoomError("closed")

    def is_set(self):
        return self.owner.is_set() or not self.window[0] <= kiwoom._now() < self.window[1]


def _levels(fields, offset, sign):
    levels = []
    ended = False
    for i in range(offset, offset + 10):
        p = fields.get(str(i))
        q = fields.get(str(i+20))
        try:
            price = 0 if p is None or p == "" else kiwoom._number(p)
            amount = 0 if q is None or q == "" else kiwoom._number(q, signed=False)
        except kiwoom.KiwoomError:
            raise kiwoom.KiwoomError("depth") from None
        if not price and not amount:
            ended = True
            continue
        if (ended or not price or not amount
                or levels and (price - levels[-1][0]) * sign <= 0):
            raise kiwoom.KiwoomError("depth")
        levels.append([price, amount])
    return levels


def _events(frame, symbols, collected):
    rows = frame.get("data")
    if not isinstance(rows, list):
        raise kiwoom.KiwoomError("response")
    day = collected.astimezone(kiwoom._KST).strftime("%Y%m%d")
    for row in rows:
        if not isinstance(row, dict):
            raise kiwoom.KiwoomError("response")
        kind = row.get("type")
        if kind not in ("0B", "0D"):
            continue
        symbol, fields = row.get("item"), row.get("values")
        if not isinstance(symbol, str) or not isinstance(fields, dict):
            raise kiwoom.KiwoomError("response")
        symbol = symbol.removeprefix("A")
        if symbol not in symbols or fields.get("9081", "KRX") != "KRX":
            continue
        hhmmss = fields.get("20" if kind == "0B" else "21")
        if type(hhmmss) is not str or not re.fullmatch("[0-9]{6}", hhmmss):
            raise kiwoom.KiwoomError("timestamp")
        try:
            exchange = kiwoom._stamp(day + hhmmss)
        except kiwoom.KiwoomError:
            raise kiwoom.KiwoomError("timestamp") from None
        # The feed clock is whole seconds and can lead the PC near a boundary.
        # Keep the original stamps. Use local availability and sequence for replay.
        if exchange-collected >= timedelta(seconds=1):
            raise kiwoom.KiwoomError("timestamp")
        if not remaining(exchange):
            continue
        if kind == "0B":
            price = kiwoom._number(fields.get("10"), positive=True)
            volume = kiwoom._number(fields.get("15"), positive=True)
            cumulative = kiwoom._number(fields.get("13"), positive=True, signed=False)
            if cumulative < volume:
                raise kiwoom.KiwoomError("response")
            data = dict(kind="tick", price=price, volume=volume, cumulative=cumulative,
                        side=1 if int(fields["15"]) > 0 else -1)
        else:
            asks = _levels(fields, 41, 1)
            bids = _levels(fields, 51, -1)
            if not asks or not bids or bids[0][0] >= asks[0][0]:
                raise kiwoom.KiwoomError("depth")
            data = dict(kind="book", bids=bids, asks=asks)
        available = kiwoom._now()
        if available < collected:
            raise kiwoom.KiwoomError("timestamp")
        yield dict(data, symbol=symbol, ts=int(available.timestamp()*1000),
                   exchange_ts=int(exchange.timestamp()*1000))


def stream(client, symbols, stop):
    """One subscription, no retry. The caller owns the stop event and any duration limit."""
    if not isinstance(symbols, (tuple, list)) or not 1 <= len(symbols) <= 20:
        raise kiwoom.KiwoomError("symbol")
    if stop.is_set():
        return
    guard = _SessionStop(stop)
    last = 0
    with closing(client._stream_quotes(tuple(symbols), guard, depth_parser=_events)) as source:
        for event in source:
            if event["kind"] == "subscribed":
                continue
            if event["ts"] < last:
                raise kiwoom.KiwoomError("timestamp")
            last = event["ts"]
            yield event
