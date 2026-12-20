"""Six synthetic KRX sessions for offline training and chronological evaluation."""
from datetime import datetime, timedelta
from random import Random
import re

if __package__:
    from .market import stock
    from .point_in_time import _admitted, _boundary, _input_window, _kst
else:
    from market import stock
    from point_in_time import _admitted, _boundary, _input_window, _kst


UNIVERSE = {"005930": "삼성전자", "000660": "SK하이닉스", "035420": "NAVER",
            "035720": "카카오", "005380": "현대차", "051910": "LG화학"}
_INITIAL = {"005930": 90000, "000660": 200000, "035420": 160000,
            "035720": 49000, "005380": 210000, "051910": 300000}
_SESSIONS = (("2026-12-07", "train"), ("2026-12-08", "train"), ("2026-12-09", "train"),
             ("2026-12-10", "validation"), ("2026-12-11", "test"), ("2026-12-14", "test"))
_GAPS = {"2026-12-08", "2026-12-10", "2026-12-11"}
_OHLCV = ("open", "high", "low", "close", "volume")
_COMMON = ("id", "symbol", "market", "day", "kind", "occurred", "collected", "available")


def _quote(code, stamp, kind, key, **fields):
    return dict(id=f"{code}-{key}-{stamp}", kind=kind, symbol=code, market="KRX",
                day=stamp[:10], occurred=stamp, collected=stamp, available=stamp, **fields)


def _aggregate(block):
    """Called only on five complete consecutive minutes of the same instrument."""
    return _quote(block[-1]["symbol"], block[-1]["occurred"], "bar", "5m", confirmed=True,
                  open=block[0]["open"], close=block[-1]["close"],
                  high=max(b["high"] for b in block), low=min(b["low"] for b in block),
                  volume=sum(b["volume"] for b in block))


def _move(price, bps):
    return max(1, (price * (10000 + bps) + 5000) // 10000)


def _session(day, split, prices):
    # Randomness belongs to the market tape, never to the strategy or training seed.
    rng = Random("argos-market-v1/" + day)
    start = datetime.fromisoformat(day + "T09:45:00+09:00")
    times = [(start + timedelta(minutes=m)).isoformat() for m in range(15, 135, 5)]
    bars1 = {code: [] for code in prices}
    bars5 = {code: [] for code in prices}
    ticks = []
    momentum = dict.fromkeys(prices, 0)
    for minute in range(135):
        if minute % 15 == 0:
            # Shared regimes with independent stock shocks and occasional reversals.
            drift = rng.randint(-15, 15)
            volatility = rng.choice((12, 20, 32, 55))
            persistence = rng.choice((-3, 2, 4, 5))
        market = drift + rng.randint(-volatility, volatility) // 2
        begin = start + timedelta(minutes=minute)
        stamp = (begin + timedelta(minutes=1)).isoformat()
        for offset, code in enumerate(prices, 1):
            opening = _move(prices[code], rng.randint(-9, 9))
            size = rng.randint(12, 65)
            if minute >= 15 and minute % 5 == 0:
                # The first executable trade is sampled before the minute's close.
                when = (begin + timedelta(seconds=offset)).isoformat()
                ticks.append(_quote(code, when, "tick", "print", seq=(minute-15)//5 + 1,
                                    price=opening, volume=size, source="stream"))
            shock = rng.randint(-volatility, volatility)
            move = market + shock + persistence * momentum[code] // 10
            momentum[code] = move
            price = prices[code] = _move(opening, move)
            bars1[code].append(_quote(
                code, stamp, "bar", "1m", confirmed=True, open=opening, close=price,
                high=_move(max(opening, price), rng.randint(0, volatility)),
                low=_move(min(opening, price), -rng.randint(0, volatility)),
                volume=size + rng.randint(20, 300) + abs(move) * 3))
            if (minute + 1) % 5 == 0:
                bars5[code].append(_aggregate(bars1[code][-5:]))
    return dict(day=day, split=split, times=times, bars1=bars1, bars5=bars5, ticks=ticks)


def generate(scenario="normal"):
    """Build a fresh, reproducible tape; a gap changes visibility, never the price path."""
    if scenario not in ("normal", "gap"):
        raise ValueError("시장 시나리오를 확인하세요.")
    prices = _INITIAL.copy()
    sessions = [_session(day, split, prices) for day, split in _SESSIONS]
    if scenario == "gap":
        for session in sessions:
            # This test requires coverage of the same symbol on every day,
            # regardless of which sessions will later encounter a gap.
            session["required"] = ["005930"]
            if session["day"] in _GAPS:
                lost = session["day"] + "T10:35:00+09:00"
                for key in ("bars1", "bars5"):
                    rows = session[key]["005930"]
                    session[key]["005930"] = [b for b in rows if b["occurred"] != lost]
    return dict(universe=UNIVERSE.copy(), sessions=sessions)


def _window(rows, code, close, interval, cutoff, cutoff_seq):
    # The input deadline may move. The three expected bar ends never do.
    wanted = [(close - timedelta(minutes=interval*i)).isoformat() for i in (2, 1, 0)]
    found, ids = {}, {}
    for row in rows:
        end = row.get("occurred")
        if isinstance(end, str) and "." in end:
            # A zero fraction denotes the same close as a whole-second stamp.
            end = re.sub(r"\.0{1,6}(?=\+09:00$)", "", end)
        if (end not in wanted or row.get("confirmed") is False or row.get("market") != "KRX"
                or row.get("day") != wanted[-1][:10] or row.get("symbol") != code):
            continue
        available = _kst(row["available"])
        if not _admitted(row, available, cutoff, cutoff_seq):
            continue
        collected = _kst(row["collected"])
        if collected > cutoff:
            continue
        if (row["kind"] != "bar" or row["confirmed"] is not True
                or not isinstance(row["id"], str) or not row["id"].strip()
                or end[:10] != row["day"] or not _kst(end) <= collected <= available):
            raise ValueError
        values = tuple(row[key] for key in _OHLCV)
        opening, high, low, close, volume = values
        if (any(type(n) is not int for n in values) or volume < 0
                or not 0 < low <= min(opening, close) <= max(opening, close) <= high):
            raise ValueError
        if ids.setdefault(row["id"], end) != end:
            raise ValueError
        if end in found and found[end][1] != values:
            raise ValueError
        arrival = available, row.get("ingest_seq", -1), collected, row["id"]
        if end not in found or arrival < found[end][0]:
            found[end] = (arrival, values, row)
    # A raw input may also contain labels or next prices. Expose only known fields.
    result = []
    for end in wanted:
        if end in found:
            row = found[end][2]
            bar = {k: row[k] for k in (*_COMMON, *_OHLCV, "confirmed")}
            bar["occurred"] = end
            if "ingest_seq" in row:
                bar["ingest_seq"] = row["ingest_seq"]
            result.append(bar)
    return result


def observe(session, symbol, at, *, input_cutoff=None, cutoff_seq=None):
    """Return only the current symbol's confirmed, contemporaneous 1m and 5m windows."""
    code, close = stock(symbol), _kst(at)
    cutoff = _input_window(close, input_cutoff, cutoff_seq)
    result = dict(symbol=code, at=at, bars=[], minutes=[], ready=False, reason="")
    if input_cutoff is not None or cutoff_seq is not None:
        result.update(input_cutoff=input_cutoff or at, cutoff_seq=cutoff_seq)
    if session.get("day") != at[:10] or not _boundary(close):
        return dict(result, reason="같은 거래일의 5분 경계가 아닙니다.")
    try:
        bars = _window(session["bars5"].get(code, ()), code, close, 5, cutoff, cutoff_seq)
        minutes = _window(session["bars1"].get(code, ()), code, close, 1, cutoff, cutoff_seq)
    except (KeyError, TypeError, ValueError, AttributeError):
        return dict(result, reason="확정 봉의 시각·가격·중복 정보를 확인하세요.")
    if len(bars) < 3 or len(minutes) < 3:
        return dict(result, bars=bars, minutes=minutes, reason="연속된 확정 1분봉·5분봉 각 3개 필요")
    last = bars[-1]
    if (last["close"] != minutes[-1]["close"] or max(m["high"] for m in minutes) > last["high"]
            or min(m["low"] for m in minutes) < last["low"]
            or sum(m["volume"] for m in minutes) > last["volume"]):
        return dict(result, reason="동일 시각 1분봉과 5분봉 불일치")
    return dict(result, bars=bars, minutes=minutes, ready=True)


if __name__ == "__main__":
    import json
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    tape = generate("gap")
    day = tape["sessions"][1]
    example = [observe(day, "005930", t) for t in day["times"][6:11]]
    print(json.dumps(dict(sessions=len(tape["sessions"]), day=day["day"],
                          windows={v["at"]: v["ready"] for v in example}), ensure_ascii=False))
