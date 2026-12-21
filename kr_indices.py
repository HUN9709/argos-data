"""Read-only Korean indices via Kiwoom mock ka20001, ka20005, 0J and 0U."""
from contextlib import closing, contextmanager, ExitStack
from datetime import date, datetime, time as clock, timezone
from decimal import Decimal
from http.client import HTTPSConnection
import json
import re
import ssl
from threading import Lock
import time

if __package__:
    from . import kiwoom, market_context
else:
    import kiwoom
    import market_context


_PATHS = {"ka20001": "/api/dostk/sect", "ka20005": "/api/dostk/chart"}
_ERRORS = {"credentials", "guard", "auth", "rate", "timeout", "network", "tls",
           "response", "dependency", "subscription", "symbol", "range", "pagination",
           "closed", "timestamp"}
_REST, _STREAM = Lock(), Lock()
_NEXT = {}
_MAX_PAGES = 5
_OPEN, _CLOSE = clock(9), clock(15, 30)


class ProviderError(Exception):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in _ERRORS else "response"
        super().__init__(self.code)


def _require(ok, code="response"):
    if not ok:
        raise ProviderError(code)


@contextmanager
def _transport():
    """Only stable categories cross the adapter boundary."""
    try:
        yield
    except ProviderError:
        raise
    except kiwoom.KiwoomError as exc:
        code = "auth" if exc.code in ("token", "token_type", "expiry", "renew") else exc.code
        raise ProviderError(code) from None
    except ssl.SSLError:
        raise ProviderError("tls") from None
    except TimeoutError:
        raise ProviderError("timeout") from None
    except Exception:
        raise ProviderError("network") from None


def _market(code):
    _require(type(code) is str and re.fullmatch("[012][0-9]{2}", code)
             and code not in ("000", "100", "200"), "symbol")
    return code[0]


def _iso(t):
    return t.astimezone(timezone.utc).isoformat()


def _session(day):
    if day.year in market_context.CLOSED:
        return market_context.kr_session(day.isoformat())
    if day.weekday() < 5:
        return tuple(datetime.combine(day, t, kiwoom._KST) for t in (_OPEN, _CLOSE))
    return None


def _regular(t):
    # FID 20 has one-second resolution, including the closing auction.
    bounds = _session(t.astimezone(kiwoom._KST).date())
    return bool(bounds and bounds[0] <= t.replace(microsecond=0) <= bounds[1])


def _price(value):
    _require(type(value) in (str, int))
    text = str(value).strip()
    _require(re.fullmatch(r"[+-]?[0-9]{1,12}(?:[.][0-9]{1,4})?", text))
    price = Decimal(text).copy_abs()
    _require(price > 0)
    return format(price, "f")


def _optional_int(value):
    if value is None or value == "":
        return None
    with _transport():
        return kiwoom._number(value, signed=False)


def _snapshot(at, price, rate, up, down, flat):
    if rate not in (None, ""):
        _require(type(rate) in (int, str))
        text = str(rate).strip()
        _require(re.fullmatch(r"[+-]?[0-9]{1,6}(?:[.][0-9]{1,4})?", text))
        rate = format(Decimal(text), "f")
    else:
        rate = None
    return dict(at=_iso(at), price=_price(price), change_pct=rate,
                advances=_optional_int(up), declines=_optional_int(down),
                unchanged=_optional_int(flat))


def _candle(row, at):
    # Only the chart encodes index points as an integer scaled by 100.
    with _transport():
        op, high, low, close = (kiwoom._number(row.get(k), positive=True)
                                for k in ("open_pric", "high_pric", "low_pric", "cur_prc"))
    _require(low <= op <= high and low <= close <= high)

    def points(raw):
        return f"{raw // 100}.{raw % 100:02d}"

    return dict(at=_iso(at), open=points(op), high=points(high), low=points(low),
                close=points(close), volume=_optional_int(row.get("trde_qty")))


def _ticks(frame, codes, received):
    data = frame.get("data")
    _require(isinstance(data, list))
    for row in data:
        _require(isinstance(row, dict))
        kind, code = row.get("type"), row.get("item")
        if kind not in ("0J", "0U"):
            continue
        _require(code in codes, "symbol")
        values = row.get("values")
        _require(isinstance(values, dict))
        hhmmss = values.get("20")
        _require(type(hhmmss) is str and re.fullmatch("[0-9]{6}", hhmmss), "timestamp")
        with _transport():
            at = kiwoom._stamp(received.strftime("%Y%m%d") + hhmmss)
        if not _regular(at):
            continue
        _require(at <= received, "timestamp")
        # 252 and 255 already include limit moves. Do not add 251 or 254.
        counts = (values.get("252"), values.get("255"), values.get("253")) if kind == "0U" else (None,) * 3
        yield code, _snapshot(at, values.get("10"), values.get("12"), *counts)


class KRIndices:
    """Mock only. Synchronous requests, no auto-reconnect or background work."""

    def __init__(self, key, secret, *, guard):
        _require(callable(guard), "guard")
        self._guard = guard
        with _transport():
            self._client = kiwoom.KiwoomMock(key, secret)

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

    def _pace(self, tr):
        self._check()
        delay = _NEXT.get(tr, 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._check()
        _NEXT[tr] = time.monotonic() + 1.05

    def _authorize(self):
        client = self._client
        if client._token and kiwoom._now() + kiwoom._RENEW < client._expiry:
            self._check()
            return
        self._pace("token")
        with self._io():
            client.authenticate()

    def _request(self, tr, payload, cursor=""):
        _require(tr in _PATHS)
        with _REST:
            self._authorize()
            headers = {"Content-Type": "application/json;charset=UTF-8", "api-id": tr,
                       "authorization": "Bearer " + self._client._token,
                       "cont-yn": "Y" if cursor else "N", "next-key": cursor}
            raw = json.dumps(payload).encode("ascii")
            with _transport(), closing(HTTPSConnection(
                    kiwoom._HOST, timeout=kiwoom._TIMEOUT, context=kiwoom._context())) as conn:
                conn.set_debuglevel(0)
                self._pace(tr)
                with self._io():
                    conn.request("POST", _PATHS[tr], raw, headers)
                    with conn.getresponse() as reply:
                        _require(reply.status != 429, "rate")
                        _require(reply.status not in (401, 403), "auth")
                        _require(reply.status == 200, "network")
                        _require(reply.getheader("api-id") == tr)
                        more = reply.getheader("cont-yn", "N")
                        key = reply.getheader("next-key", "")
                        raw = reply.read(kiwoom._MAX_BYTES + 1)
                        received = kiwoom._now()
                        # Measure the next mock slot from the completed response. Chart
                        # transfer time and the TLS handshake must not consume the gap.
                        _NEXT[tr] = time.monotonic()+1.25
                _require(len(raw) <= kiwoom._MAX_BYTES)
                data = kiwoom._decode(raw)
                kiwoom._success(data, "response")
                _require(data.get("inds_cd", payload["inds_cd"]) == payload["inds_cd"], "symbol")
                if tr == "ka20005":
                    _require(more in ("Y", "N"), "pagination")
                    if more == "Y":
                        _require(isinstance(key, str) and key.strip() and re.fullmatch("[ -~]{1,50}", key),
                                 "pagination")
                return data, received, key if more == "Y" else ""

    def current(self, code):
        """The summary has no trading date. 'at' is the REST receipt time."""
        data, received, _ = self._request("ka20001", dict(inds_cd=code, mrkt_tp=_market(code)))
        return _snapshot(received, data.get("cur_prc"), data.get("flu_rt"),
                         data.get("rising"), data.get("fall"), data.get("stdns"))

    def bars(self, code, day_yyyy_mm_dd):
        """One finished regular session, preserving the 15:30 closing auction."""
        _market(code)
        try:
            day = date.fromisoformat(day_yyyy_mm_dd)
        except (ValueError, TypeError):
            raise ProviderError("range") from None
        bounds = _session(day)
        _require(day.isoformat() == day_yyyy_mm_dd and bounds and bounds[1] <= kiwoom._now(), "range")
        payload = dict(inds_cd=code, tic_scope="1", base_dt=day.strftime("%Y%m%d"))
        result, seen, cursor = {}, set(), ""
        for _ in range(_MAX_PAGES):
            data, _, cursor = self._request("ka20005", payload, cursor)
            rows = data.get("inds_min_pole_qry")
            _require(isinstance(rows, list) and (data.get("inds_cd") == code or not rows))
            _require(cursor not in seen, "pagination")
            earlier = False
            for row in rows:
                _require(isinstance(row, dict))
                with _transport():
                    at = kiwoom._stamp(row.get("cntr_tm"))
                if at.date() < day:
                    earlier = True
                if not bounds[0] <= at <= bounds[1]:
                    continue
                _require(not at.second, "timestamp")
                candle = _candle(row, at)
                _require(at not in result or result[at] == candle, "pagination")
                result[at] = candle
            self._check()
            if not cursor or earlier or bounds[0] in result:
                return [result[t] for t in sorted(result)]
            seen.add(cursor)
        raise ProviderError("pagination")

    def stream(self, codes, seconds, emit):
        _require(type(codes) in (list, tuple) and 1 <= len(codes) <= 3, "symbol")
        codes = tuple(codes)
        for code in codes:
            _market(code)
        _require(len(set(codes)) == len(codes), "symbol")
        _require(type(seconds) in (int, float) and 0 < seconds <= 60 and callable(emit), "range")
        _require(_regular(kiwoom._now()), "closed")
        _require(_STREAM.acquire(blocking=False), "subscription")
        try:
            with _REST:
                self._authorize()
                token, expiry = self._client._token, self._client._expiry
            with _transport(), ExitStack() as stack:
                if not _regular(kiwoom._now()):
                    return
                with self._io():
                    ws = stack.enter_context(kiwoom._socket())
                self._listen(ws, codes, seconds, emit, token, expiry)
        finally:
            _STREAM.release()

    def _listen(self, ws, codes, seconds, emit, token, expiry):
        if not _regular(kiwoom._now()):
            return
        with self._io():
            ws.send(json.dumps(dict(trnm="LOGIN", token=token)))
        phase, deadline = "LOGIN", time.monotonic() + kiwoom._TIMEOUT
        while _regular(kiwoom._now()):
            _require(kiwoom._now() + kiwoom._RENEW < expiry, "auth")
            left = deadline - time.monotonic()
            if left <= 0:
                _require(phase == "REAL", "timeout")
                return
            with self._io():
                try:
                    raw = ws.recv(timeout=min(left, 0.25))
                except TimeoutError:
                    continue
            received = kiwoom._now()
            if not _regular(received):
                return
            frame = kiwoom._decode(raw)
            name = frame.get("trnm")
            if name == "PING":
                with self._io():
                    ws.send(raw)
                continue
            _require(name == phase, "subscription")
            if name == "LOGIN":
                kiwoom._success(frame, "auth")
                reg = dict(trnm="REG", grp_no="1", refresh="0",
                           data=[dict(item=codes, type=["0J", "0U"])])
                with self._io():
                    ws.send(json.dumps(reg))
                phase, deadline = "REG", time.monotonic() + kiwoom._TIMEOUT
            elif name == "REG":
                kiwoom._success(frame, "subscription")
                phase, deadline = "REAL", time.monotonic() + seconds
            else:
                for code, tick in _ticks(frame, codes, received):
                    self._check()
                    emit(code, tick)
