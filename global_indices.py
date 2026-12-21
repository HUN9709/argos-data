"""Read-only Alpaca indices and ECB-derived reference FX. No order or account routes."""
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from http.client import HTTPSConnection
import json
import logging
import re
import ssl
import time
from urllib.parse import urlencode
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfoNotFoundError

if __package__:
    from . import alpaca_us as wire, sessions
else:
    import alpaca_us as wire
    import sessions


ProviderError = wire.ProviderError
_INDICES = ("NDX", "SPX", "VIX", "DJX")
_INDEX_HOST = "data.alpaca.markets"
_INDEX_STREAM = "wss://stream.data.alpaca.markets/v1beta1/indices"
_ECB_HOST = "www.ecb.europa.eu"
_ECB_PATH = "/stats/eurofxref/eurofxref-hist-90d.xml"
_ENVELOPE = "{http://www.gesmes.org/xml/2002-08-01}Envelope"
_CUBE = "{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}Cube"
_MAX_XML = 512 * 1024


def _now():
    return datetime.now(UTC)


def _check(guard):
    try:
        if guard() is True:
            return
    except Exception:
        pass
    raise ProviderError("cancelled")


@contextmanager
def _io(guard):
    _check(guard)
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
        _check(guard)


def _read(host, path, headers, guard):
    # HTTPSConnection never follows redirects. No Alpaca headers may reach the ECB.
    if host == _ECB_HOST and path == _ECB_PATH and headers == {"Accept": "application/xml"}:
        cap = _MAX_XML
    elif host == _INDEX_HOST and path.startswith(("/v1beta1/indices/latest/values?", "/v1beta1/indices/bars?")):
        cap = wire._MAX_BYTES
    else:
        raise ProviderError("response")
    with _io(guard), closing(HTTPSConnection(host, timeout=wire._TIMEOUT, context=wire._context())) as conn:
        conn.set_debuglevel(0)
        _check(guard)
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as reply:
            if reply.status != 200:
                if reply.status == 429:
                    raise ProviderError("rate")
                if host == _INDEX_HOST and reply.status in (401, 403):
                    raise ProviderError("subscription" if reply.status == 403 else "auth")
                raise ProviderError("network")
            data = reply.read(cap + 1)
            wire._require(len(data) <= cap)
            return data


def _date(text):
    try:
        wire._require(type(text) is str and len(text) == 10)
        result = date.fromisoformat(text)
        wire._require(result.isoformat() == text)
        return result
    except ValueError:
        raise ProviderError("response") from None


def _hours(day):
    try:
        return sessions.session(day)
    except (ValueError, OverflowError):
        raise ProviderError("response") from None
    except ZoneInfoNotFoundError:
        raise ProviderError("dependency") from None


def _ecb_rates(data, stop):
    # Decode before filtering DTDs so alternate XML encodings cannot hide declarations.
    try:
        text = data.decode("utf-8-sig")
        wire._require("\0" not in text and "<!DOCTYPE" not in text and "<!ENTITY" not in text)
        root = ET.fromstring(text)
    except (ET.ParseError, UnicodeError, ValueError):
        raise ProviderError("response") from None
    groups = root.findall(_CUBE)
    wire._require(root.tag == _ENVELOPE and len(groups) == 1)
    days = groups[0].findall(_CUBE)
    wire._require(0 < len(days) <= 100)
    result = {}
    for item in days:
        day = _date(item.get("time"))
        if not 0 <= (stop - day).days < 45:
            continue
        wire._require(day not in result)
        rates = {}
        for observation in item.findall(_CUBE):
            code = observation.get("currency")
            if code not in ("USD", "KRW"):
                continue
            wire._require(code not in rates)
            rates[code] = Decimal(wire._decimal(observation.get("rate")))
        wire._require(len(rates) == 2)
        with localcontext() as ctx:
            ctx.prec = 64
            value = rates["KRW"] / rates["USD"]
            wire._require(0 < value < 1_000_000)
            rounded = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        wire._require(rounded > 0)
        result[day] = format(rounded, "f")
    return [dict(day=day.isoformat(), price=result[day]) for day in sorted(result)]


def daily(code, end_day, *, guard):
    """KRW per USD, derived from same-date ECB euro reference rates; never forward fill."""
    if code != "USDKRW":
        raise ProviderError("symbol")
    stop = _date(end_day)
    raw = _read(_ECB_HOST, _ECB_PATH, {"Accept": "application/xml"}, guard)
    rows = _ecb_rates(raw, stop)
    _check(guard)
    return rows


def _symbol(code):
    if type(code) is not str or code not in _INDICES:
        raise ProviderError("symbol")


def _index_value(row, code):
    wire._require(isinstance(row, dict) and row.get("S", code) == code)
    stamp = wire._stamp(row.get("t"))
    wire._require(stamp <= _now()+timedelta(seconds=1))
    return dict(at=row["t"], price=wire._decimal(row.get("v")))


def _candle(row):
    values = [wire._decimal(row.get(field)) for field in ("o", "h", "l", "c")]
    op, high, low, close = map(Decimal, values)
    wire._require(low <= op <= high and low <= close <= high)
    return dict(at=row["t"], open=values[0], high=values[1], low=values[2], close=values[3], volume=None)


def _socket(seconds):
    try:
        import websockets
        from websockets.sync.client import connect
    except ImportError:
        raise ProviderError("dependency") from None
    if websockets.__version__ != "15.0.1":
        raise ProviderError("dependency")
    logger = logging.Logger("argos.paper.indices")
    logger.disabled = True
    return connect(_INDEX_STREAM, ssl=wire._context(), proxy=None, logger=logger,
                   compression=None, ping_interval=None, open_timeout=min(seconds, wire._TIMEOUT),
                   close_timeout=2, max_size=wire._MAX_BYTES)


class AlpacaIndices:
    """Paper credentials. Index subscription failure is terminal. No IEX/ETF substitution."""

    def __init__(self, key, secret, *, guard):
        wire.validate_credentials(key, secret)
        if not callable(guard):
            raise ProviderError("cancelled")
        self._key, self._secret, self._guard = key, secret, guard

    def _get(self, resource, query):
        wire._require(resource in ("latest/values", "bars"))
        path = "/v1beta1/indices/" + resource + "?" + urlencode(query)
        headers = {"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret,
                   "Accept": "application/json"}
        with wire._REST_LOCK:
            _check(self._guard)
            delay = wire._next_call - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            wire._next_call = time.monotonic() + 0.35
            data = _read(_INDEX_HOST, path, headers, self._guard)
        response = wire._decode(data)
        wire._require(isinstance(response, dict))
        return response

    def current(self, code):
        """Last published point, possibly from an earlier trading day."""
        _symbol(code)
        values = self._get("latest/values", {"symbols": code}).get("values")
        wire._require(isinstance(values, dict) and set(values) == {code})
        result = _index_value(values[code], code)
        _check(self._guard)
        return result

    def bars(self, code, day):
        """Only completed minutes in one US regular equity session."""
        _symbol(code)
        _check(self._guard)
        hours = _hours(day)
        if hours is None:
            return []
        start, close = hours
        end = min(close, _now().replace(second=0, microsecond=0))
        if end <= start:
            return []
        query = dict(symbols=code, timeframe="1Min", start=start.isoformat(),
                     end=(end-timedelta(seconds=1)).isoformat(), limit=1000, sort="asc")
        seen, result = set(), {}
        for _ in range(16):
            page = self._get("bars", query)
            bars = page.get("bars")
            wire._require(isinstance(bars, dict) and set(bars) <= {code})
            rows = bars.get(code, [])
            wire._require(isinstance(rows, list) and len(rows) <= 1000)
            for row in rows:
                wire._require(isinstance(row, dict) and row.get("S", code) == code)
                stamp = wire._stamp(row.get("t"))
                wire._require(start <= stamp < end and stamp not in result and not stamp.second
                              and not re.search(r"\.[0-9]*[1-9]", row["t"]))
                result[stamp] = _candle(row)
            token = page.get("next_page_token")
            if token is None:
                _check(self._guard)
                return [result[stamp] for stamp in sorted(result)]
            wire._require(isinstance(token, str) and 0 < len(token) <= 2048 and token not in seen)
            seen.add(token)
            query["page_token"] = token
        raise ProviderError("response")

    def _receive(self, ws, deadline):
        while (left := deadline - time.monotonic()) > 0:
            with _io(self._guard):
                try:
                    payload = ws.recv(timeout=min(left, 0.25))
                except TimeoutError:
                    continue
            if time.monotonic() < deadline:
                return wire._frame(payload)
        return None

    def _confirm(self, ws, deadline, msg, codes=None):
        rows = self._receive(ws, min(deadline, time.monotonic() + wire._TIMEOUT))
        if not rows:
            raise ProviderError("timeout")
        row = rows[0]
        if len(rows) != 1:
            raise ProviderError("subscription")
        if codes is None:
            if row.get("T") != "success" or row.get("msg") != msg:
                raise ProviderError("subscription")
        else:
            active = row.get("values")
            if (row.get("T") != "subscription" or not isinstance(active, list)
                    or len(active) != len(codes) or not all(code in active for code in codes)):
                raise ProviderError("subscription")

    def _send(self, ws, deadline, payload):
        if time.monotonic() >= deadline:
            raise ProviderError("timeout")
        with _io(self._guard):
            ws.send(json.dumps(payload))

    def stream(self, codes, seconds, emit):
        if not isinstance(codes, (tuple, list)) or not 1 <= len(codes) <= len(_INDICES):
            raise ProviderError("symbol")
        codes = tuple(codes)
        for code in codes:
            _symbol(code)
        if len(set(codes)) != len(codes):
            raise ProviderError("symbol")
        if type(seconds) not in (int, float) or not 0 < seconds <= 60 or not callable(emit):
            raise ProviderError("subscription")
        _check(self._guard)
        now = _now()
        hours = _hours(now.astimezone(wire._eastern()).date().isoformat())
        if not hours or not hours[0] <= now < hours[1]:
            raise ProviderError("closed")
        seconds = min(seconds, (hours[1] - now).total_seconds())
        deadline = time.monotonic() + seconds
        if not wire._STREAM_LOCK.acquire(blocking=False):
            raise ProviderError("subscription")
        try:
            with _io(self._guard), _socket(seconds) as ws:
                self._confirm(ws, deadline, "connected")
                self._send(ws, deadline, dict(action="auth", key=self._key, secret=self._secret))
                self._confirm(ws, deadline, "authenticated")
                self._send(ws, deadline, dict(action="subscribe", values=codes))
                self._confirm(ws, deadline, "subscription", codes)
                while (rows := self._receive(ws, deadline)) is not None:
                    for row in rows:
                        if time.monotonic() >= deadline:
                            return
                        _check(self._guard)
                        if row.get("T") != "v" or row.get("S") not in codes:
                            raise ProviderError("subscription")
                        code = row["S"]
                        point = _index_value(row, code)
                        stamp = wire._stamp(point["at"])
                        if hours[0] <= stamp < hours[1]:
                            emit(code, point)
        finally:
            wire._STREAM_LOCK.release()
