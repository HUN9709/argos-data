"""Offline Kiwoom paper-market assumptions, not a live rate limiter or client."""
from dataclasses import dataclass
import re


def stock(code):
    """Only the demo's six-digit common stock identifiers, no ELW or ETN."""
    if not isinstance(code, str) or not re.fullmatch(r"A?[0-9]{6}", code):
        raise ValueError("unsupported instrument")
    return code[-6:]


def paper_price(symbol, quote_symbol, venue, price):
    if (stock(symbol) != stock(quote_symbol) or venue != "KRX"
            or type(price) is not int or price <= 0):
        raise ValueError("not an executable paper quote")
    return price


@dataclass(frozen=True)
class PaperQuote:
    symbol: str
    name: str
    price: int


def paper_quotes():
    """Fixed KRW fixtures owned by the data module, never browser-supplied prices."""
    return {
        symbol: PaperQuote(symbol, name, paper_price(symbol, source, "KRX", price))
        for symbol, source, name, price in (
            ("005930", "A005930", "삼성전자", 90_000),
            ("000660", "A000660", "SK하이닉스", 200_000),
        )
    }


def plan_soi(held, pending, unknown, candidates, interests, capacity=200):
    """Reserve slots for all account exposure before candidates and user interests."""
    if type(capacity) is not int or not 0 <= capacity <= 200:
        raise ValueError("invalid subscription capacity")
    required = sorted({stock(code) for group in (held, pending, unknown) for code in group})
    ranked = (stock(code) for group in (candidates, interests) for code in group)
    symbols = list(dict.fromkeys([*required, *ranked]))
    missing = required[capacity:]
    return dict(active=symbols[:capacity], waiting=symbols[capacity:],
                missing=missing, blocked=bool(missing))


def subscriptions(held, pending, candidates, capacity=200):
    """Compatibility API for callers that cannot consume a partial plan."""
    plan = plan_soi(held, pending, (), candidates, (), capacity)
    if plan["blocked"]:
        raise ValueError("insufficient capacity for account coverage")
    return plan["active"], plan["waiting"]


@dataclass(frozen=True)
class Request:
    kind: str
    tr: str
    expires: int
    latency: int = 1


def schedule(requests):
    """Plan one batch on a virtual clock. No actual sleeping or external calls.

    Each task represents one TR call ready at second zero. Reserve capacity for
    cancellations and reconciliation, then order by deadline within priority.
    """
    limits = {"query": 5, "order": 5}
    classes = {"cancel": ("order", 0), "reconcile": ("query", 0),
               "submit": ("order", 1), "backfill": ("query", 2)}
    for req in requests:
        if (req.kind not in classes or not isinstance(req.tr, str) or not req.tr
                or type(req.expires) is not int or type(req.latency) is not int
                or req.latency < 0):
            raise ValueError("invalid mock request")
    usage, next_tr = {}, {}
    slots = [None] * len(requests)
    for i in sorted(range(len(requests)), key=lambda j: (
            classes[requests[j].kind][1], requests[j].expires)):
        req = requests[i]
        pool = classes[req.kind][0]
        second = next_tr.get(req.tr, 0)
        while usage.get((pool, second), 0) >= limits[pool]:
            second += 1
        if second + req.latency >= req.expires:
            continue
        slots[i] = second
        usage[pool, second] = usage.get((pool, second), 0) + 1
        next_tr[req.tr] = second + 1
    return slots
