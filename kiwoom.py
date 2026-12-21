"""Read-only KRX feed. The only possible destination is Kiwoom's mock service."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
import json
import logging
import re
import ssl
from threading import Lock
import time


_HOST = "mockapi.kiwoom.com"
_WS = f"wss://{_HOST}:10000/api/websocket"
_KST = timezone(timedelta(hours=9))
_MAX_BYTES = 2 * 1024 * 1024
_TIMEOUT = 8
_RENEW = timedelta(seconds=60)
_MESSAGES = {
    "credentials": "모의투자 키 두 개의 형식을 확인하세요.",
    "auth": "키움 모의 인증에 실패했습니다. 모의 전용 키와 허용 IP, 참가 상태를 확인하세요.",
    "token_type": "키움 모의 접근 토큰 종류를 확인할 수 없습니다.",
    "token": "키움 모의 접근 토큰 형식을 확인할 수 없습니다.",
    "expiry": "키움 모의 접근 토큰 만료 시각과 PC 시계를 확인하세요.",
    "rate": "키움 모의 서버의 호출 한도에 도달했습니다. 잠시 후 다시 시도하세요.",
    "network": "키움 모의 서버 연결을 확인하세요.",
    "timeout": "키움 모의 서버 응답 시간이 초과됐습니다.",
    "tls": "키움 모의 서버의 보안 연결을 확인할 수 없습니다.",
    "response": "키움 모의 서버 응답의 형식 또는 시각을 확인하세요.",
    "dependency": "실시간 시세 구독에 필요한 WebSocket 모듈이 없습니다.",
    "subscription": "키움 모의 실시간 구독 상태와 중복 접속 여부를 확인하세요.",
    "renew": "접근 토큰 갱신을 위해 모의 시세를 다시 연결하세요.",
    "symbol": "구독할 국내주식 6자리 종목코드와 수량을 확인하세요.",
    "timestamp": "호가와 체결의 거래소 시각 또는 PC 수신 시각을 확인하세요.",
    "depth": "호가의 정렬, 잔량과 양쪽 가격을 확인하세요.",
    "closed": "국내 정규장 연속 매매 시간에만 호가를 수집할 수 있습니다.",
}
_RATES = {"1700", "1701", "1702"}
_PROVIDER = _RATES | {
    "8001", "8002", "8003", "8005", "8006", "8009", "8010", "8011", "8012",
    "8015", "8016", "8020", "8030", "8031", "8040", "8050", "8103", "8104",
}


class KiwoomError(RuntimeError):
    """Safe to surface. Never forward response text, credential data or nested errors."""

    def __init__(self, code, provider_code=None):
        self.code = code if code in _MESSAGES else "response"
        self.provider_code = provider_code if provider_code in _PROVIDER else None
        why = _MESSAGES[self.code]
        if self.provider_code in ("8030", "8031"):
            why = "발급 환경이 다릅니다. ‘모의투자 APP KEY 관리’에서 발급한 두 값을 ‘키 붙여넣기’로 교체하세요."
        elif self.provider_code in ("8001", "8002", "8011", "8012"):
            why = "키움 모의 키와 시크릿 조합을 확인하세요."
        elif self.provider_code in ("8010", "8040", "8050", "8103"):
            why = "키움 모의 서버의 허용 IP와 단말기 인증 상태를 확인하세요."
        elif self.provider_code == "8104":
            why = "키움 모의 서버에서 이 요청을 지원하지 않습니다."
        super().__init__(why + (f" (키움 {self.provider_code})" if self.provider_code else ""))


def _now():
    return datetime.now(_KST)


def _iso(when):
    return when.isoformat(timespec="milliseconds")


def _context():
    # Do not opt into TLS session key logging even when SSLKEYLOGFILE is set.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_default_certs()
    return ctx


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError
    return data


def _decode(raw):
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError, RecursionError):
        pass
    raise KiwoomError("response")


def _reject(data, fallback):
    message = data.get("return_msg")
    detail = re.search(r"\[([0-9]{4}):|CODE=([0-9]{4})(?![0-9])", message) if isinstance(message, str) else None
    provider = (detail[1] or detail[2]) if detail else str(data.get("return_code"))
    if provider in _RATES or provider == "429":
        raise KiwoomError("rate", provider)
    if provider in _PROVIDER:
        raise KiwoomError("auth", provider)
    raise KiwoomError(fallback)


def _success(data, fallback):
    code = data.get("return_code")
    if type(code) not in (int, str) or str(code) != "0":
        _reject(data, fallback if type(code) in (int, str) else "response")


def _request(path, payload, headers):
    """Only called by authenticate and bars. No redirect following, proxies or retries."""
    if (path, headers.get("api-id")) not in (("/oauth2/token", None), ("/api/dostk/chart", "ka10080")):
        raise KiwoomError("response")
    try:
        with closing(HTTPSConnection(_HOST, timeout=_TIMEOUT, context=_context())) as conn:
            conn.set_debuglevel(0)
            conn.request("POST", path, json.dumps(payload).encode("ascii"),
                         {"Content-Type": "application/json;charset=UTF-8", **headers})
            with conn.getresponse() as reply:
                if reply.status == 429:
                    raise KiwoomError("rate")
                if reply.status in (400, 401, 403):
                    try:
                        error = _decode(reply.read(_MAX_BYTES))
                    except KiwoomError:
                        error = {}
                    _reject(error, "auth" if reply.status != 400 else "response")
                if reply.status != 200:
                    raise KiwoomError("network")
                if headers and reply.getheader("api-id", "ka10080") != "ka10080":
                    raise KiwoomError("response")
                raw = reply.read(_MAX_BYTES + 1)
                collected = _now()
                if len(raw) > _MAX_BYTES:
                    raise KiwoomError("response")
                return _decode(raw), collected
    except KiwoomError:
        raise
    except ssl.SSLError:
        raise KiwoomError("tls") from None
    except TimeoutError:
        raise KiwoomError("timeout") from None
    except Exception:
        raise KiwoomError("network") from None


def _socket():
    # Optional for the offline app and REST-only collection.
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise KiwoomError("dependency") from None
    logger = logging.Logger("argos.mock.stream")
    logger.disabled = True
    return connect(_WS, proxy=None, ssl=_context(), logger=logger, compression=None,
                   max_size=_MAX_BYTES, open_timeout=_TIMEOUT, close_timeout=2)


def _valid_symbol(symbol):
    return isinstance(symbol, str) and re.fullmatch("[0-9]{6}", symbol)


def _matches(code, symbol):
    return code in (symbol, "A" + symbol)


def _number(value, *, positive=False, signed=True):
    # Kiwoom prefixes prices with the direction of change, volume with trade side.
    if type(value) not in (int, str) or not re.fullmatch("[+-]?[0-9]{1,20}", str(value).strip()):
        raise KiwoomError("response")
    n = int(value)
    if signed:
        n = abs(n)
    elif n < 0:
        raise KiwoomError("response")
    if n >= 2**53 or (positive and not n):
        raise KiwoomError("response")
    return n


def _stamp(text):
    if not isinstance(text, str) or not re.fullmatch("[0-9]{14}", text):
        raise KiwoomError("response")
    try:
        return datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=_KST)
    except ValueError:
        raise KiwoomError("response") from None


def _bars(data, symbol, collected, limit):
    _success(data, "response")
    rows = data.get("stk_min_pole_chart_qry")
    if rows == [] and data.get("stk_cd") in (None, ""):
        return []  # Both result fields are optional on an empty response.
    if not _matches(data.get("stk_cd"), symbol) or not isinstance(rows, list):
        raise KiwoomError("response")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise KiwoomError("response")
        start = _stamp(row.get("cntr_tm"))
        if start.minute % 5 or start.second:
            raise KiwoomError("response")
        end = start + timedelta(minutes=5)
        if end > collected:
            continue
        op, high, low, close = (_number(row.get(k), positive=True)
                                for k in ("open_pric", "high_pric", "low_pric", "cur_prc"))
        if not (low <= op <= high and low <= close <= high):
            raise KiwoomError("response")
        result.append(dict(kind="bar", symbol=symbol, occurred=_iso(end), collected=_iso(collected),
                           open=op, high=high, low=low, close=close,
                           volume=_number(row.get("trde_qty"), signed=False)))
    result.sort(key=lambda bar: bar["occurred"])
    available = _now()
    if available < collected:
        raise KiwoomError("response")
    return [dict(bar, available=_iso(available)) for bar in result[-limit:]]


def _ticks(data, symbols, collected):
    records = data.get("data")
    if not isinstance(records, list):
        raise KiwoomError("response")
    for row in records:
        if not isinstance(row, dict):
            raise KiwoomError("response")
        if row.get("type") != "0B":
            continue  # Ignore unsolicited non-quote notifications.
        fields = row.get("values")
        symbol = row.get("item")
        if not isinstance(fields, dict) or not isinstance(symbol, str):
            raise KiwoomError("response")
        symbol = symbol.removeprefix("A")
        if symbol not in symbols or fields.get("9081", "KRX") != "KRX":
            continue
        hhmmss = fields.get("20")
        if not isinstance(hhmmss, str):
            raise KiwoomError("response")
        occurred = _stamp(collected.strftime("%Y%m%d") + hhmmss)
        price = _number(fields.get("10"), positive=True)
        volume = _number(fields.get("15"), positive=True)
        cumulative = _number(fields.get("13"), positive=True, signed=False)
        available = _now()
        if cumulative < volume or not occurred <= collected <= available:
            raise KiwoomError("response")
        yield dict(kind="tick", symbol=symbol, occurred=_iso(occurred), collected=_iso(collected),
                   available=_iso(available), price=price, volume=volume, cumulative=cumulative)


class KiwoomMock:
    """One client per profile. All callers share the same in-memory token and REST limits."""

    def __init__(self, app_key, app_secret):
        if not all(isinstance(key, str) and re.fullmatch("[!-~]{8,1024}", key)
                   for key in (app_key, app_secret)):
            raise KiwoomError("credentials")
        self._app_key, self._app_secret = app_key, app_secret
        self._token = self._expiry = None
        self._next = {}
        self._rest = Lock()
        self._stream = Lock()

    def _pace(self, name):
        delay = self._next.get(name, 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next[name] = time.monotonic() + 1.05

    def _authorize(self):
        if self._token and _now() + _RENEW < self._expiry:
            return
        self._pace("token")
        data, _ = _request("/oauth2/token", dict(grant_type="client_credentials",
                                                appkey=self._app_key, secretkey=self._app_secret), {})
        _success(data, "auth")
        token, kind = data.get("token"), data.get("token_type")
        if not isinstance(token, str) or not re.fullmatch("[!-~]{1,993}", token):
            raise KiwoomError("token")
        if not isinstance(kind, str) or kind.lower() != "bearer":
            raise KiwoomError("token_type")
        try:
            expiry = _stamp(data.get("expires_dt"))
        except KiwoomError:
            raise KiwoomError("expiry") from None
        if expiry <= _now() + _RENEW:
            raise KiwoomError("expiry")
        self._token, self._expiry = token, expiry

    def authenticate(self):
        """Obtain or reuse a token. Only its KST expiry is returned."""
        with self._rest:
            self._authorize()
            return _iso(self._expiry)

    def bars(self, symbol, limit=78):
        """Newest closed five-minute raw-price bars from a single ka10080 response."""
        if not _valid_symbol(symbol) or type(limit) is not int or not 1 <= limit <= 900:
            raise KiwoomError("symbol")
        with self._rest:
            self._authorize()
            self._pace("chart")
            try:
                data, collected = _request("/api/dostk/chart",
                                           dict(stk_cd=symbol, tic_scope="5", upd_stkpc_tp="0"),
                                           {"api-id": "ka10080", "authorization": "Bearer " + self._token,
                                            "cont-yn": "N", "next-key": ""})
                return _bars(data, symbol, collected, limit)
            except KiwoomError as error:
                if error.code == "auth":
                    self._token = None
                raise

    def stream(self, symbols, stop):
        """One mock connection. The owner records gaps and explicitly resubscribes on errors."""
        yield from self._stream_quotes(symbols, stop)

    def _stream_quotes(self, symbols, stop, *, depth_parser=None):
        """Both quote modes share the same guarded transport, token and single socket."""
        if (not isinstance(symbols, (tuple, list)) or not 1 <= len(symbols) <= 200
                or not all(_valid_symbol(s) for s in symbols) or len(set(symbols)) != len(symbols)):
            raise KiwoomError("symbol")
        if stop.is_set():
            return
        if not self._stream.acquire(blocking=False):
            raise KiwoomError("subscription")
        token = None
        try:
            with self._rest:
                self._authorize()
                token, expiry = self._token, self._expiry
            if stop.is_set():
                return
            with _socket() as ws:
                yield from self._read(ws, tuple(symbols), stop, token, expiry, depth_parser=depth_parser)
        except KiwoomError as error:
            if error.code == "auth":
                with self._rest:
                    if self._token == token:
                        self._token = None
            raise
        except ssl.SSLError:
            raise KiwoomError("tls") from None
        except TimeoutError:
            raise KiwoomError("timeout") from None
        except Exception:
            raise KiwoomError("network") from None
        finally:
            self._stream.release()

    def _read(self, ws, symbols, stop, token, expiry, *, depth_parser=None):
        if stop.is_set():
            return
        phase = "LOGIN"
        ws.send(json.dumps(dict(trnm=phase, token=token)))
        deadline = time.monotonic() + _TIMEOUT
        while not stop.is_set():
            if _now() + _RENEW >= expiry or self._token != token:
                raise KiwoomError("renew")
            if phase != "REAL" and time.monotonic() >= deadline:
                raise KiwoomError("timeout")
            try:
                raw = ws.recv(timeout=.25)
            except TimeoutError:
                continue
            collected = _now()
            if stop.is_set():
                return
            frame = _decode(raw)
            name = frame.get("trnm")
            if name == "PING":
                ws.send(raw)
            elif name != phase:
                raise KiwoomError("subscription")
            elif name == "LOGIN":
                _success(frame, "auth")
                phase = "REG"
                kinds = ["0B"] if depth_parser is None else ["0B", "0D"]
                ws.send(json.dumps(dict(trnm=phase, grp_no="1", refresh="0",
                                        data=[dict(item=symbols, type=kinds)])))
                deadline = time.monotonic() + _TIMEOUT
            elif name == "REG":
                _success(frame, "subscription")
                phase = "REAL"
                yield dict(kind="subscribed", collected=_iso(collected))
            else:
                parse = _ticks if depth_parser is None else depth_parser
                for tick in parse(frame, symbols, collected):
                    if stop.is_set():
                        return
                    yield tick
