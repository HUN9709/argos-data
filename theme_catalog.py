"""Offline instrument snapshots and per-scope logical SOI planning. Opens no feed."""
import re

if __package__:
    from .sessions import identity
else:
    from sessions import identity


# Deliberately small, local examples. Never represented as a live listing or a complete universe.
_EXAMPLES = {
    "KR": {
        "005930": "삼성전자", "000660": "SK하이닉스", "042700": "한미반도체",
        "035420": "NAVER", "035720": "카카오", "373220": "LG에너지솔루션",
        "006400": "삼성SDI", "277810": "레인보우로보틱스", "454910": "두산로보틱스",
        "096530": "씨젠", "005380": "현대차", "000270": "기아",
        "017670": "SK텔레콤", "030200": "KT", "032640": "LG유플러스",
    },
    "US": {
        "IONQ": "IonQ", "RGTI": "Rigetti Computing", "QBTS": "D-Wave Quantum",
        "QUBT": "Quantum Computing", "IBM": "IBM", "AAPL": "Apple", "MSFT": "Microsoft",
        "NVDA": "NVIDIA", "AMD": "AMD", "INTC": "Intel", "GOOGL": "Alphabet",
        "TSLA": "Tesla", "ISRG": "Intuitive Surgical", "ALB": "Albemarle",
        "QQQ": "QQQ", "ONEQ": "ONEQ", "SPY": "SPY", "DIA": "DIA",
    },
}
NAMES = {market + ":" + code: name for market, rows in _EXAMPLES.items() for code, name in rows.items()}
LIMITS = {"KR": 20, "US": 3}


def symbol(value):
    """Map a bare code to one exact market, rejecting account numbers and invalid prefixes."""
    if type(value) is not str or not 1 <= len(value) <= 10:
        raise ValueError("국내 6자리 종목코드나 미국 티커를 입력하세요.")
    prefix, _, code = value.strip().upper().rpartition(":")
    if not prefix:
        if ":" in value:
            raise ValueError("종목의 시장 구분을 확인하세요.")
        prefix = "KR" if re.fullmatch(r"[0-9]{6}", code) else "US"
    identity(prefix, code)
    return prefix + ":" + code


def codes(values):
    if type(values) is not list or len(values) > 40:
        raise ValueError("종목 목록은 최대 40개씩 입력하세요.")
    return list(dict.fromkeys(symbol(item) for item in values))


def plan(required, running, manual, applied, limits=None):
    """Within one entitlement scope prioritize exposure, then active instances, before interests.

    Only returns desired coverage. Waiting and assigned slots do not imply network activity.
    """
    limits = LIMITS if limits is None else limits
    if (type(limits) is not dict or limits.keys() != LIMITS.keys()
            or not all(type(n) is int and 0 <= n <= LIMITS[m] for m, n in limits.items())):
        raise ValueError("시장별 관심 종목 한도를 확인하세요.")
    watch = {}

    def add(key, reason, *, essential=False, pinned=False):
        if symbol(key) != key or type(reason) is not str or not reason:
            raise ValueError("관심 종목의 시장과 등록 사유를 확인하세요.")
        row = watch.setdefault(key, dict(symbol=key, name=NAMES.get(key, key.split(":")[1]),
                                        reasons=[], required=False, manual=False))
        if reason not in row["reasons"]:
            row["reasons"].append(reason)
        row["required"] |= essential
        row["manual"] |= pinned

    for key, reasons in sorted(required.items()):
        for reason in reasons:
            add(key, reason, essential=True)
    for key, ids in sorted(running.items()):
        for run_id in ids:
            add(key, "관찰 " + run_id)
    for key in manual:
        add(key, "직접 등록", pinned=True)
    for theme in applied:
        for key in theme["symbols"]:
            add(key, "테마 " + theme["name"] + " v" + theme["id"].split("@")[1])
    free = limits.copy()
    for key, row in watch.items():
        market = key.split(":")[0]
        row["waiting"] = free[market] <= 0
        free[market] -= 1
    return list(watch.values())
