"""Offline market coverage and request scheduling demo."""

import json
import sys

if __package__:
    from .market import Request, paper_quotes, schedule, subscriptions
else:
    from market import Request, paper_quotes, schedule, subscriptions


def demo():
    active, deferred = subscriptions(
        held=["005930"],
        pending=["A005930", "000660"],
        candidates=["005380", "005930", "035420"],
        capacity=3,
    )
    quotes = paper_quotes()
    requests = [Request("backfill", "ka10080", expires=60) for _ in range(80)]
    slots = schedule(requests)
    missed = slots.count(None)
    return {
        "summary": (f"모의 구독 {len(active)}종목, 대기 {len(deferred)}종목. "
                    f"과거 봉 요청 {len(slots)}건 중 {len(slots) - missed}건이 기한 내 완료 가능합니다."),
        "result": {
            "active": active,
            "deferred": deferred,
            "quote": {"symbol": "005930", "venue": "KRX", "price_krw": quotes["005930"].price},
            "quotes": [{"symbol": q.symbol, "name": q.name, "venue": "KRX", "price_krw": q.price}
                       for q in quotes.values()],
            "requests": {"total": len(slots), "scheduled": len(slots) - missed, "expired": missed},
        },
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(demo(), ensure_ascii=False))
