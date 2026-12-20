"""Point-in-time collection of explicitly mapped disclosures, news and social posts."""
from collections import Counter, defaultdict
import hashlib
import re
import unicodedata

if __package__:
    from .point_in_time import _admitted, _kst, _sequence
else:
    from point_in_time import _admitted, _kst, _sequence


KINDS = ("disclosure", "news", "sns")
CLOCKS = ("occurred", "collected", "available")


def _text(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(unicodedata.category(c) in ("Cc", "Cs") for c in value)):
        raise ValueError("비어 있거나 잘못된 출처·원문 식별자·제목")
    return value.strip()


def _auto_id(symbol, day, title):
    # Never merge different symbols or publication dates based on a similar headline.
    key = " ".join(unicodedata.normalize("NFKC", title).casefold().split())
    digest = hashlib.sha256(f"{symbol}|{day}|{key}".encode()).hexdigest()
    return "auto-" + digest


def _record(item, cutoff, cutoff_seq=None):
    if not isinstance(item, dict):
        raise ValueError("원자료 형식 오류")
    # Test visibility before reading IDs or content. A delayed duplicate cannot
    # withdraw, change or add evidence to a decision already taken.
    clocks = []
    for name in CLOCKS:
        try:
            stamp = _kst(item.get(name))
        except ValueError:
            continue
        if stamp > cutoff or (name == "available" and not _admitted(item, stamp, cutoff, cutoff_seq)):
            return None
        clocks.append(stamp)
    if len(clocks) != len(CLOCKS):
        raise ValueError("사건 발생·수집·이용 가능 시각 형식 확인 필요")
    occurred, collected, available = clocks
    if not occurred <= collected <= available:
        raise ValueError("사건 발생·수집·이용 가능 시각 역전")
    symbol, kind = item.get("symbol"), item.get("kind")
    if not isinstance(symbol, str) or not re.fullmatch("[0-9]{6}", symbol):
        raise ValueError("단일 종목코드 확인 필요")
    if kind not in KINDS:
        raise ValueError("지원하지 않는 자료 유형")
    title = _text(item.get("title"), 512)
    key = (_text(item["event_id"], 128) if "event_id" in item
           else _auto_id(symbol, item["occurred"][:10], title))
    row = dict(id=_text(item.get("id"), 200), kind=kind, source=_text(item.get("source"), 100),
               symbol=symbol, title=title, event_id=key, **{field: item[field] for field in CLOCKS})
    if "ingest_seq" in item:
        row["ingest_seq"] = item["ingest_seq"]
    return row


def _reject(record, reason):
    def identifier(key):
        try:
            return _text(record.get(key), 200)
        except (AttributeError, ValueError):
            return ""
    return dict(id=identifier("id"), event_id=identifier("event_id"), reason=reason)


def _order(row):
    return (_kst(row["available"]), row.get("ingest_seq", -1),
            _kst(row["collected"]), _kst(row["occurred"]), row["kind"], row["source"], row["id"])


def collect(records, at, *, cutoff_seq=None):
    """Return one event per story, its distinct source records and reportable exclusions."""
    cutoff = _kst(at)
    if cutoff_seq is not None:
        _sequence(cutoff_seq)
    stories, origins = defaultdict(dict), defaultdict(set)
    conflicts = {}
    rejected = []
    counts = Counter()
    for item in records:
        try:
            row = _record(item, cutoff, cutoff_seq)
        except ValueError as exc:
            rejected.append(_reject(item, str(exc)))
            continue
        if row is None:
            continue
        key = row["event_id"]
        origin = row["kind"], row["source"], row["id"]
        origins[origin].add((key, row["symbol"], row["title"], _kst(row["occurred"])))
        sources = stories[key]
        if origin not in sources or _order(row) < _order(sources[origin]):
            sources[origin] = row
        counts[key] += 1
    for versions in origins.values():
        if len(versions) > 1:
            for key, *_ in versions:
                conflicts[key] = "동일 출처와 원문 ID의 내용 충돌"

    events = []
    for key, sources in stories.items():
        evidence = sorted(sources.values(), key=_order)
        if len({copy["symbol"] for copy in evidence}) > 1:
            conflicts[key] = "같은 사건에 상충하는 종목코드"
        if key in conflicts:
            rejected.append(_reject(evidence[0], conflicts[key]))
            continue
        events.append(dict(evidence[0], evidence=evidence))
    events.sort(key=_order)
    rejected.sort(key=lambda r: (r["event_id"], r["id"], r["reason"]))
    duplicates = sum(counts[e["event_id"]] - 1 for e in events)
    return dict(events=events, rejected=rejected, duplicates=duplicates)
