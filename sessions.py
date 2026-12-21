"""Market-specific identities, exchange dates and regular US sessions, independent of the PC time zone."""
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
import re
from zoneinfo import ZoneInfo

SOURCES = ("kiwoom", "alpaca")
GOOD_FRIDAYS = dict(enumerate(("0325","0414","0330","0419","0410","0402","0415",
                               "0407","0329","0418","0403","0326","0414"), 2016))
DEFAULT_SOURCES = {"KR":("kiwoom",), "US":SOURCES}


def require(ok):
    if not ok:
        raise ValueError("시장, 거래일 또는 시세 형식을 확인하세요.")


def identity(market, symbol):
    require(type(symbol) is str and market in DEFAULT_SOURCES)
    require(re.fullmatch(r"[0-9]{6}" if market == "KR" else r"[A-Z]{1,5}(?:[.-][A-Z])?", symbol))
    return (market, symbol, "KRW" if market == "KR" else "USD")


def watch(symbols):
    require(type(symbols) is list and 1 <= len(symbols) <= 3)
    result = [identity("US", symbol)[1] for symbol in symbols]
    require(len(set(result)) == len(result))
    return result


def zone(market):
    require(market in DEFAULT_SOURCES)
    return ZoneInfo("America/New_York" if market == "US" else "Asia/Seoul")


def instant(value):
    require(type(value) is str and len(value) <= 40 and "T" in value)
    when = datetime.fromisoformat(value)
    require(when.tzinfo is not None)
    return when.astimezone(UTC)


def _observed(d):
    return d + timedelta(days={5:-1,6:1}.get(d.weekday(),0))


@lru_cache(maxsize=32)
def _dates(year):
    # Standard equity sessions. Flag exceptional dates explicitly. No inferred future calendars.
    def nth(month, weekday, n):
        start = date(year, month, 1)
        return start + timedelta(days=(weekday-start.weekday()) % 7 + 7*(n-1))
    jan = date(year,1,1)
    june = date(year,6,1)
    thanksgiving = nth(11,3,4)
    closures = {jan + timedelta(days=jan.weekday()==6), nth(1,0,3), nth(2,0,3),
                datetime.strptime(str(year)+GOOD_FRIDAYS[year], "%Y%m%d").date(),
                june - timedelta(days=june.weekday() or 7),
                _observed(date(year,7,4)), nth(9,0,1), thanksgiving, _observed(date(year,12,25)),
                date(2018,12,5), date(2025,1,9)}
    if year >= 2022:
        closures.add(_observed(date(year,6,19)))
    early = {thanksgiving+timedelta(days=1),date(year,12,24),date(year,7,3)}
    return closures, early


def session(day):
    """Half-open UTC bounds, or None when closed. Reject noncanonical dates."""
    require(type(day) is str and len(day) == 10)
    d = date.fromisoformat(day)
    require(d.isoformat() == day and d.year in GOOD_FRIDAYS)
    closed, short = _dates(d.year)
    if d.weekday() >= 5 or d in closed:
        return None
    return tuple(datetime.combine(d, t, zone("US")).astimezone(UTC)
                 for t in (time(9,30), time(13 if d in short else 16)))


def market_state(now):
    require(now.tzinfo is not None)
    d = now.astimezone(zone("US")).date()
    status = dict(day=d.isoformat(), open=False, label="뉴욕 거래일 확인 필요")
    if d.year not in GOOD_FRIDAYS:
        return status, ""
    window = session(d.isoformat())
    if window:
        active = window[0] <= now < window[1]
        status.update(open=active, label=("미국 정규장 진행 중" if active else "미국 정규장 외")
                      + (" · 13시 조기 마감" if (window[1]-window[0]).seconds == 12600 else ""))
    else:
        status["label"] = "미국 휴장일"
    for n in range(8):
        day = d - timedelta(days=n)
        if day.year not in GOOD_FRIDAYS:
            break
        bounds = session(day.isoformat())
        if bounds and now >= bounds[1]:
            return status, day.isoformat()
    return status, ""


def amount(value):
    require(type(value) is str and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?",value))
    require(Decimal(value) > 0)
    return format(Decimal(value),"f")


def normalize(provider, symbol, day, rows):
    identity("US", symbol)
    bounds = session(day)
    require(provider in SOURCES and bounds and type(rows) is list and 0 < len(rows) <= 2000)
    minutes = {}
    for row in rows:
        require(row["symbol"] == symbol and row.get("market","US") == "US"
                and row.get("provider",provider) == provider and row.get("currency","USD") == "USD"
                and row.get("day",day) == day and type(row["at"]) is str
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00(?:\.0{1,9})?(?:Z|[+-]\d{2}:\d{2})",row["at"]))
        at = instant(row["at"])
        require(not at.second and not at.microsecond and at.astimezone(zone("US")).date().isoformat() == day)
        if not bounds[0] <= at < bounds[1]:
            continue
        item = {field:amount(row[field]) for field in ("open","high","low","close")}
        o,h,l,c = map(Decimal,item.values())
        require(l <= min(o,c) <= max(o,c) <= h and type(row["volume"]) is int
                and 0 <= row["volume"] < 10**13)
        stamp = at.isoformat()
        item.update(provider=provider, market="US", symbol=symbol, currency="USD", at=stamp,
                    day=day, volume=row["volume"])
        require(minutes.setdefault(stamp,item) == item)
    require(len(minutes) > 0)
    return [minutes[key] for key in sorted(minutes)]


def _verified(bars):
    require(type(bars) is list and len(bars) > 0)
    first = bars[0]
    require(bars == normalize(first["provider"],first["symbol"],first["day"],bars))


def summary(bars):
    _verified(bars)
    first = bars[0]
    start,end = session(first["day"])
    return dict(provider=first["provider"],symbol=first["symbol"],day=first["day"],
                count=len(bars),missing=(end-start).seconds//60-len(bars),
                close=bars[-1]["close"],volume=sum(r["volume"] for r in bars))


def compare(left, right):
    """Only exact common minutes, with a consistent sign. No stitching between vendors."""
    _verified(left)
    _verified(right)
    a, b = left[0], right[0]
    require(a["provider"] == "kiwoom" and b["provider"] == "alpaca"
            and a["day"] == b["day"] and a["symbol"] == b["symbol"])
    lmap,rmap = ({row["at"]:row for row in rows} for rows in (left,right))
    common = sorted(lmap.keys() & rmap.keys())
    if not common:
        return None
    last = common[-1]
    gap = (Decimal(rmap[last]["close"])/Decimal(lmap[last]["close"])-1)*10000
    return dict(symbol=a["symbol"], day=a["day"], minutes=len(common), at=last,
                price_gap_bps=format(gap,".4f"),volume_gap=sum(rmap[k]["volume"]-lmap[k]["volume"] for k in common))
