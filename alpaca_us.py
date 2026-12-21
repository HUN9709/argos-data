"""Read-only Alpaca Paper account and IEX market data. No live trading API."""
from contextlib import closing, contextmanager, ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import HTTPSConnection
import json
import logging
import re
import ssl
from threading import Lock
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_PAPER = "paper-api.alpaca.markets"
_DATA = "data.alpaca.markets"
_STREAM = "wss://stream.data.alpaca.markets/v2/iex"
_TIMEOUT = 8
_MAX_BYTES = 2 * 1024 * 1024
_SYMBOL = re.compile(r"[A-Z]{1,5}(?:[.-][A-Z])?")
_REST_LOCK = Lock()
_STREAM_LOCK = Lock()
_next_call = 0
_CODES = {"credentials", "auth", "network", "rate", "tls", "timeout", "response",
          "dependency", "subscription", "symbol", "cancelled", "closed", "account_mismatch"}


class ProviderError(Exception):
    """Only a bounded category may cross the transport boundary."""

    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in _CODES else "response"
        super().__init__(self.code)


def validate_credentials(key, secret):
    # Paper IDs begin with PK. Lengths are local input bounds, not an auth check.
    if not (isinstance(key, str) and re.fullmatch(r"PK[A-Z0-9]{16,30}", key)
            and isinstance(secret, str) and re.fullmatch(r"[A-Za-z0-9]{32,64}", secret)):
        raise ProviderError("credentials")
    return True


def _now():
    return datetime.now(timezone.utc)


def _eastern():
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        raise ProviderError("dependency") from None


def _context():
    # Avoid enabling TLS key logging via SSLKEYLOGFILE.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_default_certs()
    return ctx


def _socket():
    try:
        import websockets
        from websockets.sync.client import connect
    except ImportError:
        raise ProviderError("dependency") from None
    if websockets.__version__ != "15.0.1":
        raise ProviderError("dependency")
    # websockets 15 sync performs a single handshake and rejects non-101 replies.
    # Authentication is sent only after receiving the connected message.
    logger = logging.Logger("argos.paper.iex")
    logger.disabled = True
    return connect(_STREAM, ssl=_context(), proxy=None, logger=logger, compression=None, ping_interval=None,
                   open_timeout=_TIMEOUT, close_timeout=2, max_size=_MAX_BYTES)


def _require(condition):
    if not condition:
        raise ProviderError("response")


def _unique(pairs):
    data = dict(pairs)
    _require(len(data) == len(pairs))
    return data


def _invalid_number(_):
    raise ProviderError("response")


def _decode(raw):
    _require(isinstance(raw, (bytes, str)) and len(raw) <= _MAX_BYTES)
    try:
        return json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal,
                          parse_constant=_invalid_number)
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        raise ProviderError("response") from None


def _decimal(value, *, signed=False):
    _require(type(value) in (str, int, Decimal))
    if isinstance(value, Decimal):
        _require(-18 <= value.as_tuple().exponent <= 18 and value.adjusted() < 20)
        value = format(value, "f")
    text = str(value)
    _require(re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,18})?", text))
    _require(signed or Decimal(text) > 0)
    return text


def _size(value):
    _require(type(value) is int and 0 < value < 2**53)
    return value


def _symbol(symbol):
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ProviderError("symbol")


def _stamp(text):
    _require(isinstance(text, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|\+00:00)", text))
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ProviderError("response") from None


def _session(day, calendar):
    _require(isinstance(calendar, list) and len(calendar) <= 1)
    if not calendar:
        return None
    row = calendar[0]
    _require(isinstance(row, dict) and row.get("date") == day)
    times = []
    for key in ("open", "close"):
        hhmm = row.get(key)
        _require(isinstance(hhmm, str) and re.fullmatch(r"[0-9]{2}:[0-5][0-9]", hhmm))
        _require("09:30" <= hhmm <= "16:00")
        local = datetime.fromisoformat(day + "T" + hhmm).replace(tzinfo=_eastern())
        times.append(local.astimezone(timezone.utc))
    _require(times[0].weekday() < 5 and times[0] < times[1])
    return tuple(times)


def _position(row):
    _require(isinstance(row, dict) and row.get("asset_class") == "us_equity")
    symbol = row.get("symbol")
    _require(isinstance(symbol, str) and _SYMBOL.fullmatch(symbol))
    qty = _decimal(row.get("qty"), signed=True)
    _require(Decimal(qty) != 0)
    return dict(symbol=symbol, qty=qty, price=_decimal(row.get("current_price")),
                avg=_decimal(row.get("avg_entry_price")))


def _bar(row, symbol):
    prices = [_decimal(row.get(field)) for field in ("o", "h", "l", "c")]
    op, high, low, close = map(Decimal, prices)
    _require(low <= op <= high and low <= close <= high)
    return dict(symbol=symbol, at=row["t"], open=prices[0], high=prices[1],
                low=prices[2], close=prices[3], volume=_size(row.get("v")))


def _event(row, symbols, start, end):
    kind = row.get("T")
    if kind not in ("t", "q") or row.get("S") not in symbols:
        return None  # Including automatic trade corrections and cancellations.
    stamp = _stamp(row.get("t"))
    if not start <= stamp < end:
        return None
    _require(timedelta(0) <= _now() - stamp <= timedelta(minutes=2))
    # Keep wire precision (up to nanoseconds) for event ordering.
    fields = dict(symbol=row["S"], at=row["t"])
    if kind == "t":
        return dict(fields, kind="trade", price=_decimal(row.get("p")), size=_size(row.get("s")))
    bid, ask = (_decimal(row.get(k), signed=True) for k in ("bp", "ap"))
    if not 0 < Decimal(bid) <= Decimal(ask):
        return None  # IEX may send an empty side when a quote is withdrawn.
    return dict(fields, kind="quote", bid=bid, ask=ask)


def _frame(raw):
    rows = _decode(raw)
    _require(isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows))
    for row in rows:
        if row.get("T") == "error":
            code = row.get("code")
            if code in (401, 402, 403, 404):
                raise ProviderError("auth")
            raise ProviderError("rate" if code in (405, 406, 429) else "subscription")
    return rows


class AlpacaUS:
    """Per-session credentials, process-wide call spacing and one streaming slot."""

    def __init__(self, key, secret, *, guard):
        validate_credentials(key, secret)
        if not callable(guard):
            raise ProviderError("cancelled")
        self._key, self._secret = key, secret
        self._guard = guard

    def _check(self):
        try:
            if self._guard() is True:
                return
        except Exception:
            pass
        raise ProviderError("cancelled")

    @contextmanager
    def _io(self):
        self._check()
        try:
            yield
        except ProviderError:
            raise
        except ssl.SSLError:
            raise ProviderError("tls") from None
        except TimeoutError:
            raise ProviderError("timeout") from None
        except Exception:
            raise ProviderError("network") from None
        finally:
            self._check()

    def _get(self, resource, query=None, *, symbol=None):
        global _next_call
        if resource in ("account", "positions", "calendar"):
            host, path = _PAPER, "/v2/" + resource
        elif resource == "bars":
            _symbol(symbol)
            host, path = _DATA, f"/v2/stocks/{symbol}/bars"
        else:
            raise ProviderError("response")
        if query:
            path += "?" + urlencode(query)
        headers = {"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret,
                   "Accept": "application/json"}
        with _REST_LOCK:
            delay = _next_call - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            with self._io(), closing(HTTPSConnection(host, timeout=_TIMEOUT, context=_context())) as conn:
                conn.set_debuglevel(0)
                self._check()
                _next_call = time.monotonic() + 0.35
                conn.request("GET", path, headers=headers)
                with conn.getresponse() as reply:
                    if reply.status == 429:
                        raise ProviderError("rate")
                    if reply.status in (401, 403):
                        raise ProviderError("auth")
                    if reply.status != 200:
                        raise ProviderError("network")
                    raw = reply.read(_MAX_BYTES + 1)
        return _decode(raw)

    def account(self, expected_suffix=None):
        if expected_suffix is not None and not (isinstance(expected_suffix, str)
                                                and re.fullmatch("[A-Za-z0-9]{4}", expected_suffix)):
            raise ProviderError("account_mismatch")
        data = self._get("account")
        _require(isinstance(data, dict) and data.get("currency") == "USD")
        account = data.get("account_number")
        _require(isinstance(account, str) and re.fullmatch(r"[A-Za-z0-9-]{5,64}", account))
        if expected_suffix is not None and not account.upper().endswith(expected_suffix.upper()):
            raise ProviderError("account_mismatch")
        cash = _decimal(data.get("cash"), signed=True)
        equity = None if data.get("equity") is None else _decimal(data["equity"], signed=True)
        rows = self._get("positions")
        _require(isinstance(rows, list))
        positions = [_position(row) for row in rows]
        _require(len({p["symbol"] for p in positions}) == len(positions))
        # buying_power can include margin and is not a cash-only order limit.
        return dict(account=account, cash=cash, available=None, equity=equity,
                    positions=positions, currency="USD")

    def _hours(self, day):
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            raise ProviderError("response")
        try:
            date.fromisoformat(day)
        except ValueError:
            raise ProviderError("response") from None
        return _session(day, self._get("calendar", dict(start=day, end=day)))

    def bars(self, symbol, day):
        """One exchange day, closed raw minutes only. Never fill missing IEX bars."""
        _symbol(symbol)
        hours = self._hours(day)
        if not hours:
            return []
        start, close = hours
        end = min(close, _now().replace(second=0, microsecond=0))
        if end <= start:
            return []
        # REST 'end' is inclusive. Exclude the first after-hours minute.
        query = dict(timeframe="1Min", feed="iex", adjustment="raw", asof="-",
                     start=start.isoformat(), end=(end - timedelta(seconds=1)).isoformat(),
                     limit=1000, sort="asc")
        seen, result = set(), {}
        for _ in range(16):
            page = self._get("bars", query, symbol=symbol)
            _require(isinstance(page, dict) and page.get("symbol") == symbol)
            rows = page.get("bars")
            _require(isinstance(rows, list) and len(rows) <= 1000)
            for row in rows:
                _require(isinstance(row, dict))
                stamp = _stamp(row.get("t"))
                if not start <= stamp < end:
                    continue
                # datetime truncates fractional seconds after six digits.
                _require(stamp.second == 0 and stamp.microsecond == 0 and stamp not in result
                         and not re.search(r"\.[0-9]*[1-9]", row["t"]))
                result[stamp] = _bar(row, symbol)
            token = page.get("next_page_token")
            if token is None:
                return [result[t] for t in sorted(result)]
            _require(isinstance(token, str) and 0 < len(token) <= 2048 and token not in seen)
            seen.add(token)
            query["page_token"] = token
        raise ProviderError("response")

    def _receive(self, ws, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with self._io():
                try:
                    raw = ws.recv(timeout=min(remaining, 0.25))
                except TimeoutError:
                    continue
            return _frame(raw)

    def _confirm(self, ws, msg, symbols=None):
        rows = self._receive(ws, time.monotonic() + _TIMEOUT)
        if rows is None:
            raise ProviderError("timeout")
        row = rows[0]
        if len(rows) != 1:
            raise ProviderError("subscription")
        if symbols is None:
            if row.get("T") != "success" or row.get("msg") != msg:
                raise ProviderError("subscription")
        else:
            if row.get("T") != "subscription":
                raise ProviderError("subscription")
            for field in ("trades", "quotes"):
                active = row.get(field)
                if not (isinstance(active, list) and len(active) == len(symbols)
                        and all(symbol in active for symbol in symbols)):
                    raise ProviderError("subscription")

    @contextmanager
    def _connected(self):
        # Always release the socket, even if guard() revokes access during the handshake.
        stack = ExitStack()
        try:
            with self._io():
                ws = stack.enter_context(_socket())
            yield ws
        finally:
            try:
                stack.close()
            except Exception:
                raise ProviderError("network") from None

    def stream(self, symbols, seconds, emit):
        if not isinstance(symbols, (list, tuple)) or not 1 <= len(symbols) <= 3:
            raise ProviderError("symbol")
        symbols = tuple(symbols)
        for symbol in symbols:
            _symbol(symbol)
        if len(set(symbols)) != len(symbols):
            raise ProviderError("symbol")
        if type(seconds) not in (float, int) or not 0 < seconds <= 60 or not callable(emit):
            raise ProviderError("subscription")
        if not _STREAM_LOCK.acquire(blocking=False):
            raise ProviderError("subscription")
        try:
            hours = self._hours(_now().astimezone(_eastern()).date().isoformat())
            if not hours or not hours[0] <= _now() < hours[1]:
                raise ProviderError("closed")
            with self._connected() as ws:
                self._confirm(ws, "connected")
                with self._io():
                    ws.send(json.dumps(dict(action="auth", key=self._key, secret=self._secret)))
                self._confirm(ws, "authenticated")
                with self._io():
                    ws.send(json.dumps(dict(action="subscribe", trades=symbols, quotes=symbols)))
                self._confirm(ws, "subscription", symbols)
                deadline = time.monotonic() + min(seconds, (hours[1] - _now()).total_seconds())
                while (rows := self._receive(ws, deadline)) is not None:
                    for row in rows:
                        if time.monotonic() >= deadline:
                            return
                        self._check()
                        event = _event(row, symbols, *hours)
                        if event:
                            emit(event)
        finally:
            _STREAM_LOCK.release()
