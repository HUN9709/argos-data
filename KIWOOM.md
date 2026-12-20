# ARGOS 데이터 모듈 5.2 · 키움 모의 시세

[kiwoom.py](kiwoom.py)는 국내주식 KRX 시세 전용 어댑터다. 사용자가 모의 연결을 선택했을 때 상위 앱이 키를 전달한다. 별도 실행만으로 파일을 열거나 외부 서버에 접속하지 않는다. 주문, 정정, 취소, 잔고 조회, 실전 환경 전환 기능은 없다.

## 독립 검증

이 폴더에서 `python -B -m unittest test_kiwoom -v`를 실행한다. [시험](test_kiwoom.py)은 HTTP와 WebSocket 송수신을 메모리 응답으로 대체한다. 키 파일이나 실제 네트워크를 사용하지 않는다. 실시간 수신에 필요한 `websockets==15.0.1`은 구독 시에만 불러온다. 상위 Windows 배포본에는 해당 버전을 포함한다.

## 호출 순서

| 호출 | 동작과 확인 항목 |
|---|---|
| `KiwoomMock(app_key, app_secret)` | 활성 프로필마다 한 객체를 사용한다. 생성 시 키 형식만 확인한다. 앱 키와 시크릿은 모의투자용이어야 한다. |
| `authenticate()` | [접근 토큰 발급](https://openapi.kiwoom.com/guide/apiGuideContents/a1/au10001) 응답의 만료 시각만 한국 시각 문자열로 반환한다. 토큰은 메모리에서 재사용한다. 잔여 시간이 60초 이하면 다음 인증에서 새로 발급한다. |
| `bars(symbol, limit=78)` | [주식분봉차트조회요청](https://openapi.kiwoom.com/m/guide/apiguide/07/ka10080)의 첫 페이지에서 확정된 원주가 5분봉을 최대 `limit`개까지 시간순으로 반환한다. 허용 범위는 1~900개다. 과거 거래일이 포함될 수 있다. |
| `stream(symbols, stop)` | [WebSocket 접속](https://openapi.kiwoom.com/m/guide/index?guideNum=06) 후 로그인과 구독 응답을 차례로 확인한다. `subscribed`를 한 번 내보내고 [0B 주식체결](https://openapi.kiwoom.com/guide/apiGuideContents/14/0B)만 `tick`으로 전달한다. `stop`은 `threading.Event`다. 소비를 중간에 끝낼 때는 생성기의 `close()`를 호출한다. |

모의 서버는 `mockapi.kiwoom.com`으로 고정했다. REST는 기본 HTTPS 포트, 실시간은 TLS WebSocket 10000번 포트를 쓴다. 인증서·호스트 이름을 검사한다. HTTP 리디렉션을 따르지 않고 [websockets 15.0.1 동기 클라이언트](https://websockets.readthedocs.io/en/15.0.1/reference/sync/client.html)의 프록시와 프레임 로그를 끈다. [키움의 모의투자 한도](https://openapi.kiwoom.com/intro)에 따라 같은 객체의 같은 REST 요청 종류는 최소 1.05초 간격으로 시작한다. 한 번에 한 스트림과 최대 200개 종목을 허용한다. 같은 키를 여러 프로세스에서 쓰면 호출 간격과 세션을 서로 조율할 수 없다.

## 시간과 가격

- 5분봉 시작 시각 `cntr_tm`에 5분을 더한 값을 봉 마감 시각으로 쓴다. 수신 시각보다 뒤에 닫히는 봉은 제외한다. 지난 시세의 응답 시각은 실제 과거 전달 지연으로 계산하지 않는다.
- 0B의 시각 필드는 초 단위이므로 당일 한국 시간의 수신 날짜에 붙인다. 수신보다 미래인 값은 거부한다. 따라서 수신 지연 수치에는 시각 표시 단위와 PC 시계 오차도 들어간다.
- 6자리 코드로 KRX를 요청한다. NXT·통합 코드 접미사와 KRX 이외의 거래소 필드가 있는 항목은 배제한다. 응답에서 A 접두사 하나를 허용한다. 가격과 체결량의 부호를 제거하고 누적 거래량은 음수를 거부한다.
- [재생 모듈](quote_tape.py)은 정규화된 시세·구독 행만 저장 대상으로 삼는다. 과거 조회 행으로 실시간 구독 전에 내렸던 판단을 채우지 않는다.

## 오류와 재접속

### 8030 또는 8031이 표시될 때

국내주식 모의투자 참가와 모의 전용 키 발급은 서로 다른 절차다. 8030은 앱 키, 8031은 토큰의 발급 환경이 연결 대상과 다르다는 의미다.

1. [키움 REST API 이용안내](https://openapi.kiwoom.com/intro/serviceInfo)에 따라 로그인하고 **모의투자 App Key 관리** 탭을 선택한다. **계좌 App Key 관리**는 실전용이다.
2. 현재 공인 IP와 모의 계좌 등록 상태를 확인한다. 모의투자 탭에서 같은 모의 계좌의 App Key와 App Secret 옆에 있는 복사 버튼을 확인한다. 파일 이름만으로는 모의용 여부를 판별할 수 없다.
3. ARGOS의 **시세 수집 → 키 붙여넣기**에서 두 값을 각각 복사해 넣고 저장한다. **키움 5분봉 조회**로 인증을 확인한다. 원본을 채팅에 올리거나 Git에 추가하지 않는다. 일반 계좌용 키로 실전 서버에 재시도하지 않는다.

### 오류 분류

`KiwoomError.code`는 원인 분류다. `provider_code`는 [공식 오류 분류](https://github.com/Kiwoom-Securities/Kiwoom-REST-API/blob/main/kiwoom/core/errors.py) 중 허용한 4자리 문자열 또는 `None`이다. 서버의 원문 오류와 인증 자료를 화면이나 이력에 남기지 않는다.

- `credentials`, `auth`, `token_type`, `token`, `expiry`는 모의 키 조합, 허용 IP, 인증 응답 또는 시계 확인이 필요하다. 8030·8031은 발급 환경을 확인한다. 실전으로 자동 전환할 수 없다.
- `renew`는 기존 스트림을 종료하고 토큰을 갱신할 시점이다. 소유자가 단절 시각을 기록하고 새 구독 응답을 확인한 뒤 복구 시각을 기록한다.
- `rate`, `network`, `timeout`, `tls`, `subscription`은 호출 제한, 접속 실패, 응답 지연, 인증서 오류, 구독 오류다. `symbol`, `response`, `dependency`는 종목 선택, 응답 계약, 배포 의존성을 각각 확인한다. 오류 발생 시 어댑터가 임의로 재전송하지 않는다.
