"""One explicitly selected feed. Bound all outside input and keep unlinked stories separate."""
from datetime import datetime, timedelta
from hashlib import sha256
import re
from unicodedata import normalize
from xml.etree import ElementTree as ET

if __package__:
    from .feed_import import KST, _time
    from .public_feed import fetch, MAX_BYTES
    from .sources import collect
else:
    from feed_import import KST, _time
    from public_feed import fetch, MAX_BYTES
    from sources import collect


FEEDS = {
    "news": ("매일경제 증권", "https://www.mk.co.kr/rss/50200011/"),
    "disclosure": ("DART 최근공시", "https://dart.fss.or.kr/api/todayRSS.xml"),
}
# Small explicit research universe, not a full exchange master or a fuzzy ticker lookup.
COMPANIES = {
    "005930": "삼성전자", "000660": "SK하이닉스", "005380": "현대차", "000270": "기아",
    "035420": "NAVER", "035720": "카카오", "051910": "LG화학", "373220": "LG에너지솔루션",
    "006400": "삼성SDI", "207940": "삼성바이오로직스", "068270": "셀트리온", "105560": "KB금융",
    "055550": "신한지주", "086790": "하나금융지주", "005490": "POSCO홀딩스", "042660": "한화오션",
    "012450": "한화에어로스페이스", "034020": "두산에너빌리티", "028260": "삼성물산",
    "066570": "LG전자", "017670": "SK텔레콤", "042700": "한미반도체", "009150": "삼성전기",
    "267260": "HD현대일렉트릭", "064350": "현대로템", "329180": "HD현대중공업",
}
_ALIASES = {**{v: k for k, v in COMPANIES.items()}, "네이버": "035420", "현대자동차": "005380",
            "포스코홀딩스": "005490"}
_SUFFIX = r"(?:의|가|은|는|이|에|서|에서|를|을|도|와|과|로|으로|만|까지|보다|주가|주식)?(?![\w])"
_NAMES = [(re.compile(r"(?<![\w])" + re.escape(name) + _SUFFIX, re.I), code)
          for name, code in _ALIASES.items()]
_MAX_ITEMS = 500
MAX_STORIES = 100


def _resolve(title, kind):
    text = normalize("NFKC", title)
    if kind == "disclosure":
        # Do not infer the issuer from counterparties mentioned in a filing title.
        issuer = re.sub(r"^\s*[\[(](?:유가|코스닥|코넥스|기타|유|코|넥)[\])]\s*", "", text)
        issuer = re.split(r"\s+-\s+", issuer, maxsplit=1)[0].strip()
        return _ALIASES.get(issuer)
    matches = {symbol for regex, symbol in _NAMES if regex.search(text)}
    return next(iter(matches)) if len(matches) == 1 else None


def link(story, symbol):
    """Map a local copy to an explicit known company. The new ID invalidates old results."""
    if story["symbol"] or symbol not in COMPANIES:
        raise ValueError("연결할 종목을 확인하세요.")
    rid = sha256((story["id"] + "|" + symbol).encode()).hexdigest()[:32]
    return dict(story, symbol=symbol, name=COMPANIES[symbol], id=rid, event_id=rid, mapping="manual")


def parse(raw, kind, stamp):
    if kind not in FEEDS or not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("지원하지 않는 피드입니다.")
    text = raw.decode("utf-8-sig")
    if re.search(r"<!DOCTYPE|<!ENTITY|\x00", text, re.I):
        raise ValueError("허용되지 않은 피드 항목입니다.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise ValueError("피드 형식을 확인하세요.") from None
    channel = root.find("channel")
    if root.tag != "rss" or channel is None or len(root.findall("channel")) != 1:
        raise ValueError("RSS 채널을 확인하세요.")
    items = channel.findall("item")
    captured = datetime.fromisoformat(stamp)
    mapped, unknown, rejected, seen = [], [], 0, set()
    for item in items[:_MAX_ITEMS]:
        try:
            title = " ".join((item.findtext("title") or "").split())
            if not 1 <= len(title) <= 512 or not title.isprintable():
                raise ValueError
            # Some Korean publishers write "+09:00", which RFC 2822 parses as naive.
            published = (item.findtext("pubDate") or "").strip()
            when = _time(re.sub(r"([+-]\d\d):(\d\d)$", r"\1\2", published), rss=True)
            if datetime.fromisoformat(when) > captured:
                raise ValueError
            symbol = _resolve(title, kind)
            key = "|".join([kind, when[:10], normalize("NFKC", title).casefold()])
            rid = sha256(key.encode()).hexdigest()[:32]
            if rid in seen:
                continue
            seen.add(rid)
            row = dict(id=rid, event_id=rid, title=title, kind=kind, occurred=when, collected=stamp,
                       available=stamp, symbol=symbol, source=FEEDS[kind][0])
            if symbol:
                mapped.append(row)
            else:
                unknown.append(dict(row, name="종목 미연결", mapping="unlinked"))
        except (ValueError, TypeError, OverflowError, IndexError):
            rejected += 1
    grouped = collect(mapped, stamp)
    linked = [dict({k: v for k, v in row.items() if k != "evidence"},
                   name=COMPANIES[row["symbol"]], mapping="name") for row in grouped["events"]]
    ranked = sorted(linked, key=lambda r: r["occurred"], reverse=True)
    ranked.extend(sorted(unknown, key=lambda r: r["occurred"], reverse=True))
    return dict(stories=ranked[:MAX_STORIES], received=len(items),
                skipped=len(items)-len(ranked[:MAX_STORIES]), invalid=rejected+len(grouped["rejected"]))


def read(source, *, clock=lambda: datetime.now(KST)):
    if source == "demo":
        stamp = clock()
        stories = []
        for i, (kind, symbol, title) in enumerate([
            ("news", "005930", "삼성전자 신규 반도체 설비 투자 발표"),
            ("disclosure", "000660", "SK하이닉스 공급 계약 정정 공시"),
            ("sns", "035420", "네이버 신제품 출시설 · 원문 확인 필요"),
            ("news", None, "반도체 업종 전반 거래량 증가"),
        ]):
            when = (stamp - timedelta(seconds=i+1)).isoformat()
            rid = sha256((title + when).encode()).hexdigest()[:32]
            stories.append(dict(id=rid, event_id=rid, title=title, kind=kind, occurred=when,
                                source="합성 자료", collected=stamp.isoformat(), available=stamp.isoformat(),
                                symbol=symbol, name=COMPANIES.get(symbol, "종목 미연결"),
                                mapping="demo" if symbol else "unlinked"))
        return dict(stories=stories, received=len(stories), skipped=0, invalid=0)
    if source not in FEEDS:
        raise ValueError("공개 피드를 선택하세요.")
    data = fetch(FEEDS[source][1], rss=True)
    return parse(data, source, clock().isoformat())
