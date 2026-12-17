"""Offline market coverage and request scheduling demo."""

import json
import sys

if __package__:
    from .market import Request, paper_quotes, schedule
    from .point_in_time import plan_soi, snapshot
else:
    from market import Request, paper_quotes, schedule
    from point_in_time import plan_soi, snapshot


def _timeline():
    day = "2026-12-17"

    def stamp(hm):
        return f"{day}T{hm}:00+09:00"

    def event(kind, event_id, at, seen=None, **fields):
        return dict(kind=kind, id=event_id, symbol="005930", market="KRX", day=day,
                    occurred=stamp(at), collected=stamp(seen or at),
                    available=stamp(seen or at), **fields)

    events = [event("bar", end, end, open=90_000, high=90_100, low=89_900,
                    close=90_100, volume=250, confirmed=True)
              for end in ("09:55", "10:00", "10:05", "10:10")]
    events.extend([
        event("news", "n1", "09:58", "10:01", title="모의 공시"),
        event("tick", "s1", "09:59", seq=1, price=90_100, volume=2, source="stream"),
        event("tick", "b1", "09:59", "10:00", seq=1, price=90_100, volume=2, source="backfill"),
        event("tick", "s3", "10:04", seq=3, price=90_100, volume=3, source="stream"),
        event("tick", "b2", "10:02", "10:06", seq=2, price=90_000, volume=1, source="backfill"),
    ])
    result = []
    for at in ("10:00", "10:05", "10:10"):
        s = snapshot(events, "005930", stamp(at))
        result.append(dict(at=stamp(at), ready=s["ready"], reason=s["reason"],
                           duplicates=s["duplicates"], gaps=s["gaps"],
                           news=[n["id"] for n in s["news"]]))
    return result


def demo():
    plan = plan_soi(
        held=["005930"],
        pending=["A005930", "000660"],
        unknown=["000660"],
        candidates=["005380", "005930"],
        interests=["035420"],
        capacity=3,
    )
    active, deferred = plan["active"], plan["waiting"]
    quotes = paper_quotes()
    requests = [Request("backfill", "ka10080", expires=60) for _ in range(80)]
    slots = schedule(requests)
    missed = slots.count(None)
    return {
        "summary": (f"모의 구독 {len(active)}종목, 대기 {len(deferred)}종목. "
                    "10:05 체결 누락으로 판단 보류, 10:10 보충 확인 후 준비 완료."),
        "result": {
            "active": active,
            "deferred": deferred,
            "timeline": _timeline(),
            "quote": {"symbol": "005930", "venue": "KRX", "price_krw": quotes["005930"].price},
            "quotes": [{"symbol": q.symbol, "name": q.name, "venue": "KRX", "price_krw": q.price}
                       for q in quotes.values()],
            "requests": {"total": len(slots), "scheduled": len(slots) - missed, "expired": missed},
        },
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(demo(), ensure_ascii=False))
