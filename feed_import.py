"""Import one explicitly mapped local file, stdin stream or public HTTPS feed."""
import argparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from xml.etree import ElementTree as ET

if __package__:
    from .public_feed import MAX_BYTES, fetch
    from .sources import CLOCKS, KINDS, _record
else:
    from public_feed import MAX_BYTES, fetch
    from sources import CLOCKS, KINDS, _record


KST = timezone(timedelta(hours=9))
FORMATS = ("json", "jsonl", "rss", "atom")


def _time(value, *, rss=False, xml=False):
    if not isinstance(value, str):
        raise ValueError("게시 시각 누락")
    if rss:
        stamp = parsedate_to_datetime(value)
    else:
        if re.search(r"[.,][0-9]{7}", value):
            raise ValueError("마이크로초보다 정밀한 시각은 지원하지 않습니다.")
        stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if stamp.utcoffset() is None:
        raise ValueError("게시 시각의 시간대 누락")
    # Preserve the legacy Atom publication rule only. Never round the
    # collector's reception/availability clocks or a captured JSON event.
    if xml and stamp.microsecond:
        stamp = stamp.replace(microsecond=0) + timedelta(seconds=1)
    return stamp.astimezone(KST).isoformat()


def _xml(text, atom):
    if (re.search(r"<!DOCTYPE|<!ENTITY", text, re.IGNORECASE) or "\x00" in text
            or any(ord(c) < 32 and c not in "\r\n\t" for c in text)):
        raise ValueError("지원하지 않는 XML 요소")
    root = ET.fromstring(text)
    if atom:
        if root.tag not in ("feed", "{http://www.w3.org/2005/Atom}feed"):
            raise ValueError("Atom 형식 오류")
        items = root.findall("{*}entry")
    else:
        if root.tag != "rss":
            raise ValueError("RSS 형식 오류")
        items = root.findall("channel/item")
    for item in items:
        title = item.find("{*}title")
        if title is None:
            raise ValueError("제목 누락")
        headline = " ".join("".join(title.itertext()).split())
        if atom:
            # Only the current revision is present. Do not backdate an edited post.
            dates = [item.findtext("{*}published"), item.findtext("{*}updated")]
            occurred = max(_time(d, xml=True) for d in dates if d)
            identifier = item.findtext("{*}id")
        else:
            occurred = _time(item.findtext("pubDate"), rss=True)
            identifier = item.findtext("guid")
        # Do not pass feed links or their query strings on to selection providers.
        raw_id = identifier or occurred + "|" + headline
        yield dict(id=sha256(raw_id.encode()).hexdigest(), title=headline, occurred=occurred)


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("중복된 JSON 필드")
    return row


def _rows(text, fmt):
    if fmt == "json":
        data = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(data, list):
            raise ValueError("JSON 배열 필요")
        return data
    if fmt == "jsonl":
        return (json.loads(line, object_pairs_hook=_unique) for line in text.splitlines() if line.strip())
    if fmt in ("rss", "atom"):
        return _xml(text, fmt == "atom")
    raise ValueError("피드 형식 오류")


def parse(raw, fmt, *, source, kind, symbol, captured, archive=False):
    """Canonicalize one feed. Only local archives may supply transport clocks."""
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("비어 있거나 너무 큰 입력입니다.")
    captured = _time(captured)
    mapping = dict(symbol=symbol, source=source, kind=kind)
    result = []
    for item in _rows(raw.decode("utf-8-sig"), fmt):
        if not isinstance(item, dict) or any(item.get(k, v) != v for k, v in mapping.items()):
            raise ValueError("출처 또는 종목 매핑 불일치")
        event = dict(item, **mapping)
        if archive and ("collected" in item or "available" in item):
            for field in CLOCKS:
                event[field] = _time(item.get(field))
        else:
            event.update(occurred=_time(item.get("occurred")), collected=captured, available=captured)
        if not archive:
            event.pop("event_id", None)  # Cross-source identity requires an explicit local mapping.
            event.pop("ingest_seq", None)  # The publisher cannot assign our local receipt order.
        row = _record(event, datetime.fromisoformat(captured))
        if row is None:
            raise ValueError("수집 시각 이후의 입력")
        result.append(row)
    if not result:
        raise ValueError("수집 가능한 사건 없음")
    return result


def _read(path):
    with Path(path).open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


def merge(paths, captured):
    """Combine canonical records without doing a premature cross-source merge."""
    result = []
    cutoff = datetime.fromisoformat(_time(captured))
    for path in paths:
        raw = _read(path)
        if len(raw) > MAX_BYTES:
            raise ValueError("피드 파일이 너무 큽니다.")
        for item in _rows(raw.decode("utf-8-sig"), "json"):
            record = _record(item, cutoff)
            if record is None:
                raise ValueError("기준 시각 이후의 원문")
            result.append(record)
    if not result:
        raise ValueError("합칠 자료가 없습니다.")
    return result


def main():
    parser = argparse.ArgumentParser(description="종목별 공개 자료를 ARGOS 사건 목록으로 변환")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--file", help="로컬 파일 또는 표준입력(-)")
    inputs.add_argument("--url", help="인증 정보와 쿼리 없는 공개 HTTPS 피드")
    inputs.add_argument("--merge", nargs="+", help="표준화된 JSON 배열 파일들을 연결")
    parser.add_argument("--captured", help="로컬 파일에만 사용할 수 있는 수집 기준 시각")
    parser.add_argument("--format", choices=FORMATS)
    parser.add_argument("--kind", choices=KINDS)
    parser.add_argument("--source")
    parser.add_argument("--symbol")
    parser.add_argument("--output", type=Path, help="새로 쓸 JSON 경로, 생략 시 표준출력")
    args = parser.parse_args()
    if args.merge and any(x is not None for x in (args.kind, args.source, args.symbol, args.format)):
        parser.error("합칠 때는 원문에 저장된 출처와 종목코드를 사용합니다.")
    if not args.merge and (not re.fullmatch("[0-9]{6}", args.symbol or "") or not args.kind
                          or not (args.source or "").strip() or not args.format):
        parser.error("--format, --kind, --source, --symbol을 확인하세요.")
    if args.url is not None and args.captured is not None:
        parser.error("공개 피드 수집 시각은 지정할 수 없습니다.")
    try:
        if args.merge:
            records = merge(args.merge, args.captured or datetime.now(KST).isoformat())
        else:
            if args.url is not None:
                raw = fetch(args.url)
            elif args.file == "-":
                raw = sys.stdin.buffer.read(MAX_BYTES + 1)
            else:
                raw = _read(args.file)
            captured = args.captured or datetime.now(KST).isoformat()
            records = parse(raw, args.format, source=args.source, kind=args.kind, symbol=args.symbol,
                            captured=captured, archive=args.file is not None)
        payload = json.dumps(records, ensure_ascii=False, allow_nan=False)
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(payload + "\n")
        else:
            sys.stdout.reconfigure(encoding="utf-8")
            print(payload)
    except (OSError, ValueError, TypeError, ET.ParseError, OverflowError, RecursionError):
        parser.error("피드 입력, 시각, 연결 상태 또는 출력 파일 경로를 확인하세요.")


if __name__ == "__main__":
    main()
