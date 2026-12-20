"""Point-in-time inputs for the local KRX five-minute replay.

The arrival buffer is append-only. Recompute from *visible* records only so a
late backfill or a conflicting future copy cannot alter a previous decision.
"""
from datetime import datetime, timedelta
from itertools import islice
import re

if __package__:
    from .market import plan_soi, stock
else:
    from market import plan_soi, stock


__all__ = ["plan_soi", "snapshot"]
_COMMON = ("kind", "id", "symbol", "market", "day", "occurred", "collected", "available")
_KEY = {"bar": "occurred", "news": "id", "tick": "seq"}
_FIELDS = {
    "bar": ("open", "high", "low", "close", "volume", "confirmed"),
    "tick": ("seq", "price", "volume", "source"),
    "news": ("title",),
}


def _kst(value):
    # fromisoformat would silently discard precision beyond six decimals.
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+09:00", value, re.ASCII):
        raise ValueError("expected ISO timestamp in KST, up to microseconds")
    return datetime.fromisoformat(value)


def _sequence(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("수신 순번은 0 이상 2^53 미만의 정수여야 합니다.")
    return value


def _input_window(close, input_cutoff, cutoff_seq):
    cutoff = close if input_cutoff is None else _kst(input_cutoff)
    if (cutoff.date() != close.date()
            or not timedelta(0) <= cutoff - close < timedelta(minutes=5)):
        raise ValueError("입력 마감은 같은 날 봉 마감 이상, 다음 5분 경계 미만이어야 합니다.")
    if cutoff_seq is not None:
        _sequence(cutoff_seq)
    return cutoff


def _admitted(row, available, cutoff, cutoff_seq):
    """Compare availability against the frozen receive boundary, before payload checks."""
    if available > cutoff:
        return False
    if "ingest_seq" in row:
        _sequence(row["ingest_seq"])
    if available == cutoff and cutoff_seq is not None:
        return "ingest_seq" in row and row["ingest_seq"] <= cutoff_seq
    return True


def _boundary(stamp):
    return stamp.minute % 5 == 0 and stamp.second == 0 and stamp.microsecond == 0


def _visible(event, symbol, close, cutoff, cutoff_seq):
    """Select one venue/session. Do not inspect unavailable payloads or IDs."""
    if not isinstance(event, dict):
        raise ValueError("invalid event")
    day = cutoff.date().isoformat()
    if (event.get("market") != "KRX" or event.get("day") != day
            or event.get("symbol") not in (symbol, "A" + symbol)):
        return None
    available = _kst(event["available"])
    if not _admitted(event, available, cutoff, cutoff_seq):
        return None
    occurred, collected = _kst(event["occurred"]), _kst(event["collected"])
    if occurred > cutoff or collected > cutoff:
        return None
    kind = event["kind"]
    if kind == "bar" and (occurred > close or event.get("confirmed") is False):
        return None
    if not (occurred.date() == cutoff.date() and occurred <= collected <= available):
        raise ValueError("invalid event times")
    if not isinstance(event["id"], str) or not event["id"].strip():
        raise ValueError("missing event ID")

    # Pass through only the fields belonging to this source, never future labels.
    row = {k: event[k] for k in (*_COMMON, *_FIELDS[kind])}
    row["symbol"] = symbol
    if "ingest_seq" in event:
        row["ingest_seq"] = event["ingest_seq"]
    if kind == "bar":
        row["occurred"] = occurred.isoformat()
        prices = [row[key] for key in ("open", "close", "high", "low")]
        if (row["confirmed"] is not True or not _boundary(occurred)
                or any(type(p) is not int or p <= 0 for p in prices)
                or min(prices) != row["low"] or max(prices) != row["high"]
                or type(row["volume"]) is not int or row["volume"] < 0):
            raise ValueError("invalid confirmed bar")
    elif kind == "tick":
        if (row["source"] not in ("backfill", "stream")
                or any(type(row[k]) is not int or row[k] <= 0 for k in ("seq", "price", "volume"))):
            raise ValueError("invalid trade")
    elif not isinstance(row["title"], str) or not row["title"].strip():
        raise ValueError("invalid headline")
    return row


def _payload(row):
    # Receipt ID, source and two transport clocks are not trade attributes.
    return (_kst(row["occurred"]), *(row[k] for k in _FIELDS[row["kind"]] if k != "source"))


def _arrival(row):
    return (_kst(row["available"]), row.get("ingest_seq", -1), _kst(row["collected"]),
            row.get("source") == "backfill",
            row["kind"], row["id"], _payload(row))


def _merge(visible):
    """Take the first usable copy, checking both receipt IDs and economic keys."""
    records = {kind: {} for kind in _FIELDS}
    receipts = {}
    duplicates = 0
    conflict = False
    for row in sorted(visible, key=_arrival):
        kind = row["kind"]
        identity = kind, row.get("source"), row["id"]
        payload = _payload(row)
        if receipts.setdefault(identity, payload) != payload:
            conflict = True
        previous = records[kind].setdefault(row[_KEY[kind]], row)
        if previous is not row:
            if _payload(previous) != payload:
                conflict = True
            else:
                duplicates += 1
    return records, duplicates, conflict


def _gaps(ticks):
    previous = 0
    for row in ticks:
        yield from range(previous + 1, row["seq"])
        previous = row["seq"]


def snapshot(events, symbol, at, *, input_cutoff=None, cutoff_seq=None):
    """Get the symbol's as-of view. A healthy stream cannot replace a missing bar."""
    symbol, close = stock(symbol), _kst(at)
    cutoff = _input_window(close, input_cutoff, cutoff_seq)
    visible = []
    invalid = False
    for event in events:
        try:
            row = _visible(event, symbol, close, cutoff, cutoff_seq)
        except (KeyError, ValueError, TypeError):
            invalid = True
            continue
        if row is not None:
            visible.append(row)

    records, duplicates, conflict = _merge(visible)
    bars = sorted(records["bar"].values(), key=lambda row: row["occurred"])
    ticks = sorted(records["tick"].values(), key=lambda row: row["seq"])
    news = list(records["news"].values())
    # Bound diagnostics even for a corrupt source claiming an enormous sequence.
    gaps = list(islice(_gaps(ticks), 100))
    gap_count = ticks[-1]["seq"] - len(ticks) if ticks else 0
    reason = ""
    if invalid:
        reason = "원자료 형식 또는 수집 시각 오류"
    elif conflict or any(_kst(a["occurred"]) > _kst(b["occurred"]) for a, b in zip(ticks, ticks[1:])):
        reason = "중복 원자료 또는 체결 순서 충돌"
    elif gaps:
        reason = "체결 순번 누락 · 과거 데이터 보충 필요"
    stream_ok = not reason
    if stream_ok:
        if not _boundary(close) or not bars or bars[-1]["occurred"] != close.isoformat():
            reason = "최신 5분봉 미확정 또는 지연"
        elif len(bars) < 2 or bars[-2]["occurred"] != (close - timedelta(minutes=5)).isoformat():
            reason = "직전 5분봉 누락 · 과거 데이터 보충 필요"
    result = dict(bars=bars, ticks=ticks, news=news, ready=not reason,
                  stream_ok=stream_ok, reason=reason,
                  duplicates=duplicates, gaps=gaps, gap_count=gap_count)
    if input_cutoff is not None or cutoff_seq is not None:
        result.update(input_cutoff=input_cutoff or at, cutoff_seq=cutoff_seq)
    return result
