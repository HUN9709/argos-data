"""5.7.8. Integer-only KRX tape. Each part is independently seekable and sealed by the host."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from itertools import groupby
from pathlib import Path
import re

KST = timezone(timedelta(hours=9))
COMMON = ("kind", "symbol", "ts", "exchange_ts")
TICK = ("price", "volume", "cumulative", "side")
BOOK = ("bids", "asks")
FIELDS = {
    "tick": ("seq", "ts", "exchange_ts", *TICK),
    "book": ("seq", "ts", "exchange_ts", "snapshot", "bid_count", "ask_count", "changes"),
    "bar": ("bucket_ms", "start_ms", "last_ms", "first_px", "high_px", "low_px", "last_px", "vol", "trades"),
}


def require(valid):
    if not valid:
        raise ValueError("체결·호가 열, 종목, 수신 순서와 가격·잔량을 확인하세요.")


def day(ts):
    return datetime.fromtimestamp(ts / 1000, KST).date().isoformat()


def positive(n, bound=10**12):
    return type(n) is int and 0 < n <= bound


def validate(rows):
    require(type(rows) is list and 1 <= len(rows) <= 100_000)
    symbol = date = None
    last = 0
    for row in rows:
        require(type(row) is dict and row.get("kind") in ("tick", "book"))
        tick = row["kind"] == "tick"
        require(set(row) == set(COMMON + (TICK if tick else BOOK)))
        ts, exchange = row["ts"], row["exchange_ts"]
        require(positive(ts, 4_102_444_800_000) and ts >= max(last, 946684800000)
                and positive(exchange, ts+999) and day(ts) == day(exchange))
        require(isinstance(row["symbol"], str) and re.fullmatch("[0-9]{6}", row["symbol"]))
        if not symbol:
            symbol, date = row["symbol"], day(ts)
        require(row["symbol"] == symbol and day(ts) == date)
        if tick:
            require(positive(row["price"], 10**10) and positive(row["volume"])
                    and positive(row["cumulative"], 2**53-1) and row["cumulative"] >= row["volume"]
                    and type(row["side"]) is int and row["side"] in (-1, 1))
        else:
            for name, direction in (("bids", -1), ("asks", 1)):
                levels = row[name]
                require(type(levels) is list and 1 <= len(levels) <= 10)
                previous = None
                for item in levels:
                    require(type(item) is list and len(item) == 2 and positive(item[0], 10**10)
                            and positive(item[1]) and (previous is None or direction*(item[0]-previous) > 0))
                    previous = item[0]
            require(row["bids"][0][0] < row["asks"][0][0])
        last = ts
    return symbol, date


def sample(rows, levels, sample_ms):
    validate(rows)
    require(type(levels) is int and levels in (1, 5, 10)
            and type(sample_ms) is int and sample_ms in (0, 100, 500, 1000))
    last = 0
    for row in rows:
        if row["kind"] == "tick":
            yield row
        elif row["ts"]-last >= sample_ms:
            last = row["ts"]
            yield dict(row, bids=row["bids"][:levels], asks=row["asks"][:levels])


def columns(rows):
    ticks, books, bars = [], [], []
    last_full, previous = 0, []
    for i, row in enumerate(rows):
        ts = row["ts"]
        common = (i, ts, row["exchange_ts"])
        if row["kind"] == "tick":
            ticks.append(common + tuple(row[k] for k in TICK))
            continue
        # Store only changed (slot, price, size) triples. Explicit lengths handle removals.
        bids, asks = row["bids"], row["asks"]
        levels = bids + asks
        full = ts-last_full >= 30000
        if full:
            last_full = ts
        changes = [n for j, level in enumerate(levels)
                   if full or j >= len(previous) or previous[j] != level for n in (j, *level)]
        books.append(common + (int(full), len(bids), len(asks), changes))
        previous = levels
    # Per-part aggregates, including boundary fragments. Replay always rebuilds completed bars.
    for width in (1000, 60000):
        for bucket, items in groupby(ticks, lambda r: r[1]//width*width):
            group = list(items)
            prices = [r[3] for r in group]
            bars.append((width, bucket, group[-1][1], prices[0], max(prices), min(prices),
                         prices[-1], sum(r[4] for r in group), len(group)))
    return dict(tick=ticks, book=books, bar=bars)


@contextmanager
def engine():
    import _duckdb
    with _duckdb.connect(config={"threads": 2, "enable_external_access": True,
                                  "autoinstall_known_extensions": False,
                                  "autoload_known_extensions": False}) as db:
        yield db


def _name(path):
    path = str(Path(path).absolute())
    require(not any(c in path for c in "*?[]"))
    return "'" + path.replace("'", "''") + "'"


def write(db, path, kind, records, codec):
    require(codec in ("none", "zstd") and records and not path.exists())
    cols = ", ".join("unnest(?::BIGINT" + ("[][]" if name == "changes" else "[]") + ") AS " + name
                     for name in FIELDS[kind])
    compression = "ZSTD" if codec == "zstd" else "UNCOMPRESSED"
    db.execute(f"COPY (SELECT {cols}) TO {_name(path)} (FORMAT PARQUET, COMPRESSION {compression})",
               [list(col) for col in zip(*records)])
    require(read(db, path, kind) == records)


def read(db, path, kind):
    order = "bucket_ms,start_ms" if kind == "bar" else "seq"
    fields = ",".join(FIELDS[kind])
    return db.execute(f"SELECT {fields} FROM read_parquet({_name(path)}) ORDER BY {order}").fetchall()


def restore(parts, symbol):
    """Accept only complete, internally ordered tape parts with an independent first snapshot."""
    require(type(parts) is dict and parts.keys() <= FIELDS.keys())
    for kind in ("tick", "book"):
        group = parts.get(kind, [])
        require(type(group) is list and len(group) <= 100_000)
        previous = -1
        for record in group:
            require(type(record) in (list, tuple) and len(record) == len(FIELDS[kind])
                    and type(record[0]) is int and previous < record[0] < 100_000)
            previous = record[0]
    records = {}
    for seq, ts, exch, price, vol, cum, side in parts.get("tick", []):
        records[seq] = dict(kind="tick", symbol=symbol, ts=ts, exchange_ts=exch, price=price,
                            volume=vol, cumulative=cum, side=side)
    levels, last_full = [], 0
    for seq, ts, exch, full, nb, na, changes in parts.get("book", []):
        require(seq not in records and type(changes) is list and len(changes)%3 == 0
                and type(nb) is int and type(na) is int and 1 <= nb <= 10 and 1 <= na <= 10
                and type(full) is int and full in (0,1) and type(ts) is int
                and (full or levels and ts-last_full < 30000))
        if full:
            levels = []
            last_full = ts
        levels = (levels + [None]*(nb+na))[:nb+na]
        previous = -1
        for i in range(0, len(changes), 3):
            require(type(changes[i]) is int and previous < changes[i] < len(levels))
            previous = changes[i]
            levels[changes[i]] = changes[i+1:i+3]
        records[seq] = dict(kind="book", symbol=symbol, ts=ts, exchange_ts=exch,
                            bids=levels[:nb], asks=levels[nb:])
    require(all(i in records for i in range(len(records))))
    rows = [records[i] for i in range(len(records))]
    validate(rows)
    return rows
