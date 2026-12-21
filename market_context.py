"""Market observations, kept distinct from instruments that can be traded."""
import csv
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
import io
import re
from zoneinfo import ZoneInfo

if __package__:
    from . import sessions
else:
    import sessions


KR = {"001":"코스피", "101":"코스닥", "201":"코스피 200", "013":"전기·전자 (013)"}
ETF = {"ONEQ":"나스닥 종합 추종", "QQQ":"나스닥 100 추종", "SPY":"S&P 500 추종", "DIA":"다우 추종"}
INDEX = {"NDX":"나스닥 100", "SPX":"S&P 500", "VIX":"VIX", "DJX":"다우 지수의 1/100"}
FX = {"USDKRW":"원/달러"}
IMPORT = {**INDEX, **FX, "COMP":"나스닥 종합", "DJIA":"다우 산업평균",
          **{k:KR[k] for k in ("001","101","201")}}
SOURCES = {
    "kiwoom-kr":("키움 국내 모의",KR,("current","history","stream")),
    "kiwoom-etf":("키움 미국 모의 ETF",ETF,("history","stream")),
    "alpaca-etf":("Alpaca IEX ETF",ETF,("history","stream")),
    "alpaca-index":("Alpaca 지수 · 구독 필요",INDEX,("current","history","stream")),
    "ecb":("European Central Bank (ECB) · 유로 교차환율",FX,("daily",)),
    "csv":("사용자 CSV",IMPORT,("import",)),
    "demo":("합성 예제",{**KR, **ETF, **FX},("demo",))
}
INTERVALS = dict(history="1m",current="tick",stream="tick",daily="1d",demo="1m")
INTERVALS["import"] = "1d"
# KRX sessions for the initial research window. No unverified open defaults outside it.
CLOSED = {2026:set("0101 0216 0217 0218 0302 0501 0505 0525 0603 0717 0817 0924 0925 1005 1009 1225 1231".split()),
          2027:set("0101 0208 0209 0301 0503 0505 0513 0719 0816 0914 0915 0916 1004 1011 1227 1231".split())}
LATE = {"2026-01-02","2027-01-04"}
EXAM = {"2026-11-19","2027-11-18"}


def check(condition):
    if not condition:
        raise ValueError("시장 자료의 종목, 시각 또는 값이 올바르지 않습니다.")


def day_value(day):
    check(type(day) is str and len(day)==10)
    d = date.fromisoformat(day)
    check(d.isoformat()==day)
    return d


def kr_session(day):
    d = day_value(day)
    if d.year not in CLOSED or d.weekday() > 4 or day[5:].replace("-","") in CLOSED[d.year]:
        return None
    hours = time(10 if day in LATE or day in EXAM else 9),time(16 if day in EXAM else 15,30)
    return tuple(datetime.combine(d,h,sessions.zone("KR")).astimezone(UTC) for h in hours)


def clock(source, now):
    if source == "ecb":
        return False, now.astimezone(ZoneInfo("Europe/Berlin")).date().isoformat()
    if source != "kiwoom-kr":
        market,day = sessions.market_state(now)
        return market["open"],day
    today = now.astimezone(sessions.zone("KR")).date()
    window = kr_session(today.isoformat())
    opened = bool(window and window[0] <= now < window[1])
    for offset in range(14):
        day = (today-timedelta(days=offset)).isoformat()
        bounds = kr_session(day)
        if bounds and now >= bounds[1]:
            return opened,day
    return opened,""


def identity(source,code):
    check(type(code) is str and source in SOURCES)
    label, names, _ = SOURCES[source]
    if code not in names:
        check(source == "kiwoom-kr" and re.fullmatch("[012][0-9]{2}",code) and code not in ("000","100","200"))
    name = names.get(code,"국내 업종 "+code)
    kind,unit = "지수","pt"
    if code in ETF:
        kind,unit = "추종 ETF","USD"
    elif code in FX:
        kind,unit = "환율","원/USD"
    elif code.isdigit() and code not in ("001","101","201"):
        kind = "업종지수"
    elif code=="VIX":
        kind = "변동성지수"
    return dict(source=source,code=code,label=label,name=name,kind=kind,unit=unit)


def decimal(value,signed=False):
    check(type(value) is str and re.fullmatch(r"-?[0-9]{1,13}(?:\.[0-9]{1,12})?",value))
    check(signed or Decimal(value)>0)
    return format(Decimal(value),"f")


def _instant(text):
    check(type(text) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",text))
    try:
        return sessions.instant(text)
    except OverflowError:
        raise ValueError("시각 범위를 확인하세요.") from None


def _point(at,price,available,**values):
    check(at <= available)
    return dict(at=at.isoformat(),available_at=available.isoformat(),price=decimal(price),**values)


def quote(source,code,row,received):
    identity(source,code)
    check(row.get("symbol",code)==code)
    at = _instant(row["at"])
    extras = {}
    if source == "kiwoom-kr":
        for k in ("advances","declines","unchanged"):
            n = row.get(k)
            check(n is None or (type(n) is int and 0 <= n <= 100000))
            extras[k] = n
        if row.get("change_pct") is not None:
            extras["change_pct"] = decimal(row["change_pct"],True)
    return _point(at,row["price"],received,**extras)


def minute_points(source,code,day,rows,received):
    identity(source,code)
    kr = code.isdigit()
    bounds = kr_session(day) if kr else sessions.session(day)
    check(bounds)
    start,end = bounds
    check(received >= end and type(rows) is list and 0 < len(rows) <= 2000)
    minutes = {}
    for row in rows:
        check(row.get("symbol",code)==code and row.get("day",day)==day)
        check(type(row["at"]) is str and not re.search(r"\.\d*[1-9]",row["at"]))
        at = _instant(row["at"])
        check(at.second==at.microsecond==0 and at.astimezone(sessions.zone("KR" if kr else "US")).date().isoformat()==day)
        # A closing-auction sample exactly at 15:30 KST is not the 15:29 minute.
        if at < start or at > end or (not kr and at == end):
            continue
        raw = {k:decimal(row[k]) for k in ("open","high","low","close")}
        o,h,l,c = map(Decimal,raw.values())
        check(l <= min(o,c) <= max(o,c) <= h)
        v = row.get("volume")
        check(v is None or type(v) is int and 0 <= v < 10**14)
        check(code in ETF or source!="alpaca-index" or v is None)
        point = _point(at,raw["close"],received,volume=v,**raw)
        check(minutes.setdefault(at,point)==point)
    check(minutes)
    return [minutes[x] for x in sorted(minutes)]


def daily_point(code,day,price,available):
    d = day_value(day)
    check(d.weekday() < 5)
    if code in FX:
        at = datetime.combine(d,time(),ZoneInfo("Europe/Berlin")).astimezone(UTC)
        check(available.astimezone(ZoneInfo("Europe/Berlin")).date()>=d)
    else:
        window = kr_session(day) if code.isdigit() else sessions.session(day)
        check(window)
        at = window[1]
    return _point(at,price,available,day=day)


def import_daily(text,received):
    check(type(text) is str and 0 < len(text.encode("utf8")) <= 256*1024)
    try:
        reader = csv.reader(io.StringIO(text.removeprefix("\ufeff"),newline=""),strict=True)
        check(next(reader,None)==["code","day","price","available_at"])
        groups = {}
        for i,row in enumerate(reader):
            check(i < 1000 and len(row)==4)
            code,day,price,public = row
            identity("csv",code)
            # Reject unrepresentable publication precision instead of rounding backward.
            check(not re.search(r"\.[0-9]{6}[0-9]*[1-9]",public))
            known = _instant(public)
            check(known<=received)
            group = groups.setdefault(code,{})
            check(day not in group)
            group[day] = daily_point(code,day,price,known)
        check(groups)
        return {k:[d[t] for t in sorted(d)] for k,d in groups.items()}
    except csv.Error:
        raise ValueError from None


def series(source,code,action,points,received):
    meta = identity(source,code)
    check(action in SOURCES[source][2] and points and len(points)<=20000)
    interval = "1d" if action=="demo" and code in FX else INTERVALS[action]
    prev = None
    for row in points:
        at,known = _instant(row["at"]),_instant(row["available_at"])
        check(at <= known <= received and (prev is None or prev <= at))
        check(interval=="tick" or prev != at)
        decimal(row["price"])
        prev = at
    return dict(**meta,interval=interval,action=action,received_at=received.isoformat(),points=points)


def percent(value,base):
    return format((Decimal(value)/Decimal(base)-1)*100,".6f")


def volatility(points,interval):
    if interval=="tick" or len(points)<3:
        return None
    with localcontext() as ctx:
        ctx.prec=36
        returns = []
        window = points[-21:]
        for a,b in zip(window,window[1:]):
            if interval=="1m" and _instant(b["at"])-_instant(a["at"])!=timedelta(minutes=1):
                returns.clear()
                continue
            returns.append(Decimal(b["price"])/Decimal(a["price"])-1)
        if len(returns)<2:
            return None
        mean=sum(returns)/len(returns)
        return format((sum((r-mean)**2 for r in returns)/len(returns)).sqrt()*100,".6f")


def summary(batch,rid):
    points = batch["points"]
    row,code,interval = points[-1],batch["code"],batch["interval"]
    at = _instant(row["at"])
    day = row.get("day") or at.astimezone(sessions.zone("KR" if code.isdigit() else "US")).date().isoformat()
    missing,change = None,row.get("change_pct")
    window = points
    if interval=="1m":
        start,end = kr_session(day) if code.isdigit() else sessions.session(day)
        if code.isdigit():
            if at==end:
                window = points[:-1]
            # 15:21–15:29 are auction minutes, not nine missing continuous samples.
            expected = {start+timedelta(minutes=n) for n in range((end-start).seconds//60-9)}
            expected.add(end)
            missing = len(expected.difference(_instant(r["at"]) for r in points))
        else:
            missing = (end-start).seconds//60-len(points)
        if _instant(points[0]["at"]) == start:
            change = percent(row["price"],points[0]["open"])
    elif interval=="1d" and len(points)>1:
        change = percent(row["price"],points[-2]["price"])
    return dict(identity(batch["source"],code),id=rid,interval=interval,action=batch["action"],day=day,
                at=row["at"],available_at=row["available_at"],price=row["price"],
                count=len(points),missing=missing,change_pct=change,
                volatility_pct=volatility(window,interval),exportable=True,
                **{k:row.get(k) for k in ("advances","declines","unchanged")})


def fresh(row,stamp):
    age = stamp-_instant(row["at"])
    limit = {"1m":timedelta(minutes=3),"tick":timedelta(seconds=60),"1d":timedelta(days=5)}
    if row.get("action")=="current" and row["source"]=="kiwoom-kr" and not clock("kiwoom-kr",stamp)[0]:
        return False
    return (row["source"]!="demo" and timedelta() <= age <= limit[row["interval"]]
            and _instant(row.get("available_at",row["at"]))<=stamp)


def demo(received):
    batches = []
    for code in ("001","QQQ","USDKRW"):
        kr = code=="001"
        day = clock("kiwoom-kr" if kr else "alpaca-etf",received)[1]
        check(day)
        if code in FX:
            points = [daily_point(code,day,"1300.00",received)]
        else:
            start,end = kr_session(day) if kr else sessions.session(day)
            base = 2500 if kr else 400
            rows = []
            duration = int((end-start).total_seconds()//60)
            minutes = [*range(duration-9),duration] if kr else range(duration)
            for n in minutes:
                price = str(Decimal(base)+Decimal(n%13)/10)
                rows.append(dict(at=(start+timedelta(minutes=n)).isoformat(),open=price,
                                 high=price,low=price,close=price,volume=100+n if not kr else None))
            points = minute_points("demo",code,day,rows,received)
        batches.append(series("demo",code,"demo",points,received))
    return batches
