"""Read-only Kiwoom US paper account, one-minute candles and FE quotes.

Wire fields follow Kiwoom-Securities/Kiwoom-REST-API, kiwoom/_data/kiwoom_api_spec.json
(ka00001, ust21110, ust21070, usa10098, usa06011, FE). The caller enforces
the exchange holiday/early-close calendar and owns the raw account number.
"""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import HTTPSConnection
import json
import logging
import re
import ssl
from threading import Lock
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if __package__:
    from . import kiwoom as common
else:
    import kiwoom as common


_HOST = "mockapi.kiwoom.com"
_WS = f"wss://{_HOST}:10000/api/us/websocket"
_READS = {
    "au10001": "/oauth2/token",
    "ka00001": "/api/dostk/acnt",
    "ust21110": "/api/us/acnt",
    "ust21070": "/api/us/acnt",
    "usa10098": "/api/us/stkinfo",
    "usa06011": "/api/us/chart",
}
_ERRORS = {
    "credentials", "guard", "auth", "rate", "tls", "timeout", "network",
    "response", "dependency", "subscription", "symbol", "account", "exchange",
    "pagination", "timestamp", "range", "account_mismatch",
}
_TIMEOUT = 8
_MAX_BYTES = 2 * 1024 * 1024
_UTC = timezone.utc


class ProviderError(Exception):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in _ERRORS else "response"
        super().__init__(self.code)


def _require(ok, code="response"):
    if not ok:
        raise ProviderError(code)


@contextmanager
def _transport():
    """Limit exception translation to provider I/O. Never forward remote text."""
    try:
        yield
    except ProviderError:
        raise
    except common.KiwoomError as error:
        raise ProviderError(error.code) from None
    except ssl.SSLError:
        raise ProviderError("tls") from None
    except TimeoutError:
        raise ProviderError("timeout") from None
    except Exception:
        raise ProviderError("network") from None


def _socket():
    # The pinned sync client performs a single handshake and rejects redirects.
    try:
        import websockets
        from websockets.sync.client import connect
    except ImportError:
        raise ProviderError("dependency") from None
    _require(websockets.__version__ == "15.0.1", "dependency")
    logger = logging.Logger("argos.us.mock")
    logger.disabled = True
    return connect(_WS, ssl=common._context(), proxy=None, logger=logger,
                   compression=None, max_size=_MAX_BYTES, ping_interval=None,
                   open_timeout=_TIMEOUT, close_timeout=2)


def _ny():
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        raise ProviderError("dependency") from None


def _now():
    return datetime.now(_UTC)


def _regular(at):
    return at.weekday() < 5 and 570 <= at.hour * 60 + at.minute < 960


def _stamp(raw, zone):
    _require(isinstance(raw, str) and re.fullmatch("[0-9]{14}", raw), "timestamp")
    try:
        return datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=zone)
    except ValueError:
        raise ProviderError("timestamp") from None


def _ticker(symbol):
    _require(isinstance(symbol, str) and re.fullmatch("[A-Z]{1,5}(?:[.-][A-Z])?", symbol),
             "symbol")
    return symbol


def _rows(page, field="result_list"):
    rows = page.get(field)
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows))
    return rows


def _decimal(value, *, price=False):
    _require(type(value) in (str, int))
    value = str(value).strip()
    _require(re.fullmatch(r"[+-]?[0-9]{1,18}(?:[.][0-9]{1,8})?", value))
    number = Decimal(value)
    if price:
        # Direction signs on quotes do not indicate a negative USD unit price.
        number = number.copy_abs()
        _require(number > 0)
    return format(number, "f")


def _quantity(value, *, trade=False):
    _require(type(value) in (str, int))
    text = str(value).strip()
    _require(re.fullmatch(r"[+-]?[0-9]{1,18}", text))
    n = abs(int(text)) if trade else int(text)
    _require(int(trade) <= n < 2**53)
    return n


def _candle(row, symbol, at):
    op, high, low, close = (_decimal(row.get(key), price=True)
                            for key in ("open_pric", "high_pric", "low_pric", "cur_prc"))
    _require(all(Decimal(low) <= Decimal(v) <= Decimal(high) for v in (op, close)))
    return dict(symbol=symbol, at=at.astimezone(_UTC).isoformat(),
                open=op, high=high, low=low, close=close,
                volume=_quantity(row.get("trde_qty")))


def _events(frame, exchanges, received):
    # FE supplies the best bid and ask *at trade time*. FT lacks a dated
    # exchange-local timestamp, so we don't invent a date for FT updates.
    for row in _rows(frame, "data"):
        if row.get("type") != "FE":
            continue
        symbol = _ticker(row.get("item"))
        _require(symbol in exchanges and row.get("stexTp") == exchanges[symbol], "exchange")
        values = row.get("values")
        _require(isinstance(values, dict))
        day = values.get("50001") or values.get("22")
        clock = values.get("51020")
        _require(isinstance(day, str) and len(day) == 8 and isinstance(clock, str), "timestamp")
        at = _stamp(day + clock, _ny())
        if not _regular(at) or values.get("290") == "3":
            continue
        _require(timedelta(0) <= received - at <= timedelta(minutes=2), "timestamp")
        base = dict(symbol=symbol, at=at.astimezone(_UTC).isoformat())
        trade = dict(**base, kind="trade", price=_decimal(values.get("10"), price=True),
                     size=_quantity(values.get("15"), trade=True))
        if all(values.get(k) not in (None, "") for k in ("27", "28")):
            bid, ask = (_decimal(values[k], price=True) for k in ("28", "27"))
            _require(Decimal(bid) <= Decimal(ask))
            yield dict(**base, kind="quote", bid=bid, ask=ask)
        yield trade


class KiwoomUS:
    """One instance per mock account. No files, persistent state or write TRs."""

    def __init__(self, key, secret, *, guard):
        _require(all(isinstance(v, str) and re.fullmatch("[!-~]{8,1024}", v)
                     for v in (key, secret)), "credentials")
        _require(callable(guard), "guard")
        self._key, self._secret, self._guard = key, secret, guard
        self._token = self._expires = None
        self._rest, self._stream = Lock(), Lock()
        self._next = {}

    def _check(self):
        try:
            allowed = self._guard()
        except Exception:
            raise ProviderError("guard") from None
        _require(allowed is True, "guard")

    @contextmanager
    def _io(self):
        self._check()
        try:
            with _transport():
                yield
        finally:
            self._check()

    def _post(self, tr, payload, cursor=""):
        _require(tr in _READS)
        headers = {"Content-Type": "application/json;charset=UTF-8"}
        if tr != "au10001":
            headers.update({"api-id": tr, "authorization": "Bearer " + self._token,
                            "cont-yn": "Y" if cursor else "N", "next-key": cursor})
        body = json.dumps(payload).encode("ascii")
        self._check()
        delay = self._next.get(tr, 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        with _transport(), closing(HTTPSConnection(
                _HOST, timeout=_TIMEOUT, context=common._context())) as conn:
            conn.set_debuglevel(0)
            with self._io():
                self._next[tr] = time.monotonic() + 1.05
                conn.request("POST", _READS[tr], body, headers)
                with conn.getresponse() as reply:
                    _require(reply.status != 429, "rate")
                    _require(reply.status not in (401, 403), "auth")
                    _require(reply.status == 200, "network")
                    if tr != "au10001":
                        _require(reply.getheader("api-id") == tr)
                    more = reply.getheader("cont-yn", "N")
                    key = reply.getheader("next-key", "")
                    _require(more in ("N", "Y"), "pagination")
                    if more == "Y":
                        _require(isinstance(key, str) and key.strip() and
                                 re.fullmatch("[ -~]{1,50}", key), "pagination")
                    raw = reply.read(_MAX_BYTES + 1)
        _require(len(raw) <= _MAX_BYTES)
        with _transport():
            data = common._decode(raw)
            common._success(data, "auth" if tr == "au10001" else "response")
        return data, key if more == "Y" else ""

    def _authorize(self):
        self._check()
        if self._token and self._expires > _now() + timedelta(minutes=1):
            return
        data, _ = self._post("au10001", dict(grant_type="client_credentials",
                                             appkey=self._key, secretkey=self._secret))
        token = data.get("token")
        _require(isinstance(token, str) and re.fullmatch("[!-~]{1,993}", token)
                 and str(data.get("token_type")).lower() == "bearer", "auth")
        expiry = _stamp(data.get("expires_dt"), timezone(timedelta(hours=9)))
        _require(expiry > _now() + timedelta(minutes=1), "auth")
        self._token, self._expires = token, expiry

    def _pages(self, tr, payload):
        cursor, seen = "", set()
        for _ in range(20):
            self._authorize()
            try:
                data, cursor = self._post(tr, payload, cursor)
            except ProviderError as error:
                if error.code == "auth":
                    self._token = None
                raise
            _require(cursor not in seen, "pagination")
            yield data
            if not cursor:
                return
            seen.add(cursor)
        raise ProviderError("pagination")

    def account(self, expected_suffix=None):
        """Compare the last four digits on the eight-digit mock account card.

        ka00001 may append two internal classification digits to that number.
        Never request funds or holdings if the displayed account doesn't match.
        """
        _require(expected_suffix is None or (isinstance(expected_suffix, str)
                 and re.fullmatch("[0-9]{4}", expected_suffix)), "account_mismatch")
        with self._rest:
            ids = list(self._pages("ka00001", {}))
            number = ids[0].get("acctNo")
            _require(len(ids) == 1 and isinstance(number, str)
                     and re.fullmatch("[0-9]{8}(?:[0-9]{2})?", number.strip()), "account")
            if expected_suffix is not None:
                _require(number.strip()[4:8] == expected_suffix, "account_mismatch")
            usd = [r for page in self._pages("ust21110", {}) for r in _rows(page)
                   if r.get("crnc_code") == "USD"]
            _require(len(usd) == 1, "account")
            cash = _decimal(usd[0].get("fc_entra"))
            available = usd[0].get("fc_ord_alowa")
            available = None if available in (None, "") else _decimal(available)
            positions = {}
            for page in self._pages("ust21070", dict(stex_tp="", stk_cd="")):
                _require(page.get("crnc_code", "USD") == "USD", "account")
                for row in _rows(page):
                    _require(row.get("crnc_code") == "USD", "account")
                    qty = _quantity(row.get("poss_qty"))
                    if not qty:
                        continue
                    symbol = _ticker(row.get("stk_cd"))
                    _require(symbol not in positions, "account")
                    positions[symbol] = dict(symbol=symbol, qty=str(qty),
                                             price=_decimal(row.get("now_pric"), price=True),
                                             avg=_decimal(row.get("frgn_stk_book_uv"), price=True))
            self._check()
            # tot_evlt_amt is securities value, not net liquidation equity.
            return dict(account=number.strip(), cash=cash, available=available, equity=None,
                        positions=list(positions.values()), currency="USD")

    def _exchange(self, symbol):
        rows = [row for page in self._pages("usa10098", {"stk_cd": symbol})
                for row in _rows(page, "list") if row.get("stk_cd") == symbol]
        _require(len(rows) == 1 and rows[0].get("stex_tp") in ("ND", "NY", "NA"), "exchange")
        return rows[0]["stex_tp"]

    def bars(self, symbol, day):
        _ticker(symbol)
        try:
            target = date.fromisoformat(day)
        except (ValueError, TypeError):
            raise ProviderError("range") from None
        zone = _ny()
        _require(target.isoformat() == day and target.weekday() < 5
                 and target <= _now().astimezone(zone).date(), "range")
        business = target.strftime("%Y%m%d")
        result = {}
        with self._rest:
            request = dict(stex_tp=self._exchange(symbol), stk_cd=symbol, strt_dt=business,
                           tic_scope="1", upd_stkpc_tp="0", exrt_appl_tp="0")
            for page in self._pages("usa06011", request):
                _require(page.get("stk_cd", symbol) == symbol, "symbol")
                collected = _now()
                reached_previous = False
                for row in _rows(page):
                    at = _stamp(row.get("cntr_tm"), zone)
                    _require(at.second == 0, "timestamp")
                    if at.date() < target:
                        reached_previous = True
                    if at.date() != target or not _regular(at):
                        continue
                    _require(row.get("bus_dt") == business, "timestamp")
                    if at + timedelta(minutes=1) > collected:
                        continue
                    bar = _candle(row, symbol, at)
                    _require(at not in result or result[at] == bar, "pagination")
                    result[at] = bar
                if reached_previous or len(result) == 390:
                    break
            self._check()
            return [result[at] for at in sorted(result)]

    def stream(self, symbols, seconds, emit):
        _require(type(seconds) in (int, float) and 0 < seconds <= 86400 and callable(emit), "range")
        _require(isinstance(symbols, (tuple, list)) and 1 <= len(symbols) <= 3, "symbol")
        symbols = tuple(_ticker(s) for s in symbols)
        _require(len(set(symbols)) == len(symbols), "symbol")
        _require(self._stream.acquire(blocking=False), "subscription")
        try:
            with self._rest:
                exchanges = {s: self._exchange(s) for s in symbols}
                token, expiry = self._token, self._expires
            ws = None
            try:
                with self._io():
                    ws = _socket()
                self._listen(ws, exchanges, seconds, emit, token, expiry)
            finally:
                if ws is not None:
                    with _transport():
                        ws.close()
        finally:
            self._stream.release()

    def _listen(self, ws, exchanges, seconds, emit, token, expiry):
        with self._io():
            ws.send(json.dumps(dict(trnm="LOGIN", token=token)))
        phase, deadline = "LOGIN", time.monotonic() + _TIMEOUT
        while True:
            self._check()
            _require(expiry > _now() + timedelta(minutes=1), "auth")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _require(phase == "REAL", "timeout")
                return
            with self._io():
                try:
                    raw = ws.recv(timeout=min(remaining, 0.25))
                except TimeoutError:
                    continue
            received = _now()
            with _transport():
                frame = common._decode(raw)
                name = frame.get("trnm")
                if name == "PING":
                    with self._io():
                        ws.send(raw)
                    continue
                _require(name == phase, "subscription")
                if name == "LOGIN":
                    common._success(frame, "auth")
                    items = [dict(jmcode=s, stex_tp=e) for s, e in exchanges.items()]
                    reg = dict(trnm="REG", grp_no="1", refresh="0",
                               data=[dict(item=items, type=["FE"])])
                    with self._io():
                        ws.send(json.dumps(reg))
                    phase, deadline = "REG", time.monotonic() + _TIMEOUT
                elif name == "REG":
                    common._success(frame, "subscription")
                    phase, deadline = "REAL", time.monotonic() + seconds
                else:
                    for event in _events(frame, exchanges, received):
                        self._check()
                        emit(event)
