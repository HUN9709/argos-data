# ARGOS · argos-data · 데이터 모듈

## Python 환경

[기준 버전](.python-version)은 Windows x64 CPython 3.13.9이며 [지원 범위](pyproject.toml)는 3.11~3.13이다. 저장소 루트에서 PowerShell 7으로 `.\setup.ps1`을 실행하면 [기본 의존성](requirements.txt)을 새 `.venv`에 설치하고 검사한다. 다른 인터프리터는 `-PythonExe D:\Python313\python.exe`로 지정한다. 기존 경로는 변경하지 않는다. 별도 경로는 `-Environment D:\venvs\argos-data`, 오프라인 휠 폴더는 `-Wheelhouse D:\wheels`로 선택한다.

스크립트를 실행할 수 없다면 `py -3.13 -m venv .venv` 후 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`를 실행한다. 아래 예시의 `python` 자리에 가상환경의 `.\.venv\Scripts\python.exe`를 사용한다.

## 모듈 개요

보유·미체결·미확인·위험 감시 종목을 우선 감시하고 남은 자리에 선정 후보와 개인 관심 종목을 차례로 배치한다. 시점별 재생에서는 그때 이용할 수 있던 KRX 뉴스, 확정 5분봉과 체결만 사용한다. 공시·뉴스·SNS도 같은 기준으로 수집하고 중복 사건을 묶는다. 단독 예제는 로컬 데이터만 사용한다. 외부 연결은 공개 피드, [국내 키움 모의](KIWOOM.md), 미국주식 모의 조회로 구분한다.

## 5.7.8 모의 체결·호가와 저장

[구독](book_feed.py)은 키움 국내 모의 시세 전용이다. [시세 코덱](depth_codec.py)은 체결, 주기적 전체 호가와 변경분, 구간별 1초·1분 집계를 Parquet으로 만든다. `python -m pip install duckdb==2.0.1`로 압축 엔진을 설치한 뒤 `python -B -m unittest test_book_feed test_depth_codec`로 외부 요청 없이 검증한다. 저장 경로와 용량·삭제 정책은 통합 앱이 결정한다.

## 5.7.4 시장 환경 수집

[국내 지수·업종](KR_INDICES.md)과 [미국 지수·ECB](GLOBAL_INDICES.md), 키움 미국 및 Alpaca IEX ETF를 분리해서 읽는다. [market_context.py](market_context.py)는 지표의 단위와 거래일, 시점, 누락 및 변동성 계산을 담당한다. 키나 계좌가 없어도 합성 자료와 [독립 시험](test_market_context.py)으로 확인할 수 있다. 원지수에 추종 ETF 시세를 대입하지 않는다.

## 5.6 미국주식 모의 계좌와 정규장 시세

국내 종목은 6자리 코드와 원화, 미국 종목은 대문자 티커와 달러로 구분한다. 미국 시세는 한 번에 1~3종목을 관찰한다. [거래일 모듈](sessions.py)은 뉴욕 날짜를 기준으로 서머타임과 휴장일, 조기 폐장을 적용한다. 정규장 1분봉은 하루 최대 390개이며 13시 조기 폐장일에는 최대 210개다. 누락된 분은 비워 둔다.

| 공급자 | 조회 범위 | 해석할 때 주의할 점 |
|---|---|---|
| [키움 미국주식 모의](kiwoom_us.py) | 달러 예수금·보유 종목, 1분봉, FE 체결과 체결 시점 호가 | 두 호가가 모두 있을 때 호가를 전달한다. 순자산은 미확인으로 둔다. |
| [Alpaca Paper](alpaca_us.py) | 달러 현금·순자산·미국주식 보유분, IEX 1분봉·체결·호가 | IEX는 단일 거래소 시세다. 신용이 포함될 수 있는 매수력은 현금 주문 가능액에서 제외한다. |

두 어댑터는 조회 전용이다. 통합 앱에서 공급자별 모의 키와 계좌번호 끝 네 자리를 각각 등록한다. 키움은 화면에 표시된 8자리 번호의 끝 네 숫자, Alpaca는 Paper 계좌번호의 끝 네 영숫자를 사용한다. 키를 명령행에 입력하거나 예제 파일에 저장할 필요가 없다. 실제 연결은 해당 서비스의 모의 계좌와 시세 접근 권한이 필요하며 단독 시험에서는 접속하지 않는다.

### 소스 설치와 오프라인 확인

Python 3.11~3.13을 사용하며 Windows에서는 3.13을 권장한다. 모듈 폴더에서 필요한 패키지를 한 번 설치한 뒤 예제와 시험을 실행한다. `tzdata`는 시간대 데이터, `websockets`는 실시간 연결에 쓰인다.

```powershell
python -m pip install -r requirements.txt
python -B -c "import sessions as s; print(s.identity('KR','005930'), s.identity('US','AAPL')); print([t.isoformat() for t in s.session('2026-11-27')])"
python -B -m unittest test_sessions test_kiwoom_us test_alpaca_us -v
```

예제는 `KRW`와 `USD`를 구분하고 2026년 11월 27일의 개장과 조기 폐장을 UTC 14시 30분과 18시로 출력한다. [공급자별 입력 규격](DEVELOPMENT.md)과 [검증 시나리오](SCENARIOS.md)에서 분봉 비교 방법과 검증 범위를 확인할 수 있다.

## 5.2.1 시세 수집과 재생

[시세 기록기](quote_tape.py)는 구독 이유, 수신 순서, 중복·정정과 단절 구간을 기록한다. 단독 시험은 키나 연결이 필요 없다. 모듈 폴더에서 아래 명령을 실행한다.

```powershell
python -B -m unittest test_quote_tape -v
python -B -c "import quote_tape as q; p=q.plan(symbols=['005930','000660']); print(q.replay(p,q.demo(p,'gap'))['stats'])"
```

단절 예제는 2종목의 5분봉 6개 중 4개를 당시 입력으로 확정하고 나머지 2개를 늦게 받은 과거 차트로 표시한다. `decisions`에서 종목별 마감 시각·마지막 수신 순번·판단용 봉·보류 사유를 확인한다. 수집을 중지하거나 사후 차트를 조회해도 판단이 추가되지 않는다. `quality`는 체결 수신·이용 가능 지연과 봉 확정 지연을 구분한다. 종목당 확정 봉 20개가 안 되는 예제는 다음 세션 권장 대기가 미측정이다.

새 수집의 시계 처리와 이전 저장본 전용 재생은 [재생 규칙](DEVELOPMENT.md)과 [검증 시나리오](SCENARIOS.md)를 참고한다. 단독 시험은 실제 키움 연결과 주문을 수행하지 않는다.

5.3과 5.4의 로컬 매수안 시험에는 `demo(plan, "normal", momentum=True)`를 쓴다. 두 번째 구간부터 각 체결량을 3주에서 4주로 늘려 첫 두 봉의 거래량을 12주와 16주로 만든다. 기본 예제는 12주와 12주를 유지한다. 단절 예제와 저장된 시세의 재생에는 이 옵션이 영향을 주지 않는다.

## 단독 실행

기본 예제는 표준 라이브러리만 사용한다. 전체 시험에는 위의 미국 시세 실행 환경을 사용한다. 모듈 폴더에서 다음 두 명령을 차례로 실행한다. 별도 입력 파일이나 키, 표준입력은 필요 없다.

```powershell
python -B run.py
python -B -m unittest discover
```

첫 명령은 UTF-8 JSON 한 줄을 출력한다. 구독 3종목, 대기 1종목, 기한 내 완료 가능한 과거 봉 요청 59건이 정상 결과다. 두 번째 명령은 [시나리오](SCENARIOS.md)의 검증을 실행한다.

## 4단계 강화학습용 가상 시세

[lab_data.py](lab_data.py)의 `generate()`는 6개 종목을 6거래일 동안 관찰할 자료를 만든다. 시간순으로 훈련 3일, 검증 1일, 최종 평가 2일을 배정한다. 매일 10시부터 11시 55분까지 한국 시간 기준 5분마다 판단한다. 실제 시장 자료나 거래소 달력을 조회하지 않으며 모델의 초기값을 바꿔도 시세는 같다.

```powershell
python -B lab_data.py
python -B -m unittest test_lab_data -v
```

첫 명령은 삼성전자 가상 시세 일부가 유실된 거래일을 보여 준다. 판단에 필요한 최근 1분봉과 5분봉이 각각 3개씩 있어야 한다. 10시 30분에 `true`였던 관찰 가능 여부가 10시 35분부터 세 번 연속 `false`로 바뀌었다가 10시 50분에 다시 `true`가 된다. 관찰 가능 여부는 주문 승인과 별개다.

다른 종목도 [관찰 입력 계약](DEVELOPMENT.md)에 맞춰 필요한 구간만 전달하면 된다. 종목을 추가할 때 데이터 모듈이 새 학습을 실행하지 않는다.

## 5분봉 재생 예제

| 판단 시각 | 그때 이용 가능한 자료 | 판단 준비 |
|---|---|---|
| 10:00 | 09:55와 10:00 확정 봉. 실시간 체결과 과거 조회에 겹친 체결 한 건은 한 번만 반영한다. | 완료 |
| 10:05 | 09:58에 발생해 10:01에 도착한 뉴스가 처음 포함된다. 체결 순번 3이 도착했지만 순번 2가 비어 있다. | 보류 |
| 10:10 | 10:06에 도착한 순번 2로 공백이 채워졌다. | 완료 |

직접 만든 이벤트에는 [입력 규격](DEVELOPMENT.md)을 적용한다. `snapshot`은 매번 원본에서 시점별 결과를 만들므로 보충 후에도 과거 판단을 그대로 재현할 수 있다.

## 공시·뉴스·SNS를 가져와 같은 사건으로 묶기

[가져오기 도구](feed_import.py)는 한 출처가 한 종목만 다루는 입력을 사용한다. 종목과 출처가 명확할 때만 해당 코드를 적는다. 아래 예제는 [가상 공시](examples/disclosure.json), [가상 뉴스](examples/news.rss), [가상 SNS](examples/sns.atom)를 임시 디렉터리에서 재현한다. [가상환경을 준비한](#python-환경) PowerShell에서 이 모듈의 루트를 기준으로 실행한다.

```powershell
$out = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
python -B feed_import.py --file examples/disclosure.json --format json --kind disclosure --source "가상 공시" --symbol 005930 --captured 2026-12-17T10:00:00+09:00 --output "$out/d.json"
python -B feed_import.py --file examples/news.rss --format rss --kind news --source "가상 뉴스" --symbol 005930 --captured 2026-12-17T10:00:00+09:00 --output "$out/n.json"
python -B feed_import.py --file examples/sns.atom --format atom --kind sns --source "가상 SNS" --symbol 005930 --captured 2026-12-17T10:05:00+09:00 --output "$out/s.json"
python -B feed_import.py --merge "$out/d.json" "$out/n.json" "$out/s.json" --captured 2026-12-17T10:05:00+09:00 --output "$out/records.json"
python -B -c "import json, sys, sources; rows = json.load(open(sys.argv[1], encoding='utf-8')); print([len(sources.collect(rows, t)['events'][0]['evidence']) for t in ('2026-12-17T10:00:00+09:00', '2026-12-17T10:05:00+09:00')])" "$out/records.json"
```

정상 출력은 `[2, 3]`이다. 10시에는 공시와 기사만 보인다. 10시 5분부터 SNS가 추가돼도 모두 한 사건이며 출처별 근거를 따로 따라갈 수 있다. [사건 수집기](sources.py)의 `collect(records, at)`는 판단 시점에 맞춰 매번 다시 계산한다. `--merge`는 원문 배열을 연결하는 단계이므로 늦게 수집된 원문을 미리 합산하지 않는다.

- 파일 대신 `--file -`로 표준입력을 읽을 수 있다. `--format jsonl`은 한 줄에 원문 객체 하나씩 받는다. `--output` 생략 시 표준출력으로 내보내며 기존 출력 파일은 덮어쓰지 않는다.
- `--file` 대신 `--url`로 공개 HTTPS 피드를 지정하면 직접 한 번 요청한다. 인증 정보, 쿼리, 리다이렉트, 압축 응답은 지원하지 않는다. `--captured`로 네트워크 수집 시각을 변경할 수 없다. 출처별 이용 권한을 확인하고 단일 종목으로 범위가 정해진 피드만 사용한다.
- 이 모듈은 모델을 호출하거나 주문을 전송하지 않는다. 가상 예제와 모의 응답으로 검증했으며 특정 외부 매체의 실시간 서비스는 시험하지 않았다.

## 앱에서 사용하는 계약

[run.py](run.py)의 `demo()`는 출력을 직접 인쇄하지 않고 `summary`와 `result`를 담은 사전을 반환한다. 같은 입력으로 매번 동일한 결과를 내고 외부 상태를 바꾸지 않는다. 통합 앱이 어떤 모드에 있더라도 이 함수의 입력과 결과는 모의 데이터다.

| 반환 필드 | 의미 |
|---|---|
| `summary` | 화면용 한국어 한 줄 |
| `result.active`, `result.deferred` | 구독 예정·대기 종목 코드 목록. 실제 구독 성공 여부와는 별개다. |
| `result.timeline` | 판단별 기준 시각, 준비 여부·보류 사유, 중복 수, 누락 순번과 이용 가능한 뉴스 ID |
| `result.quote` | 고정 종목 코드, 시장, 원 단위 모의 가격 |
| `result.quotes` | 통합 앱과 공유하는 가상 시세 2종목. 삼성전자 90,000원과 SK하이닉스 200,000원은 고정 예시다. |
| `result.requests` | 요청 건수 `total`, 배정된 건수 `scheduled`, 기한상 배정 불가능한 건수 `expired` |

세부 입력 규칙과 이후 개발 순서는 [개발 지침](DEVELOPMENT.md)에 정리했다.

## F · 공개 제목 수집

[headlines.py](headlines.py)는 합성 예제, [매일경제 증권 RSS](https://www.mk.co.kr/rss/50200011/), [DART 최근공시 RSS](https://dart.fss.or.kr/api/todayRSS.xml)를 한 번에 하나씩 취급한다. 오프라인 예제는 이 디렉터리에서 `python -B -c "import headlines; print(headlines.read('demo')['received'])"`로 실행한다. 반환값은 4다. 공개 피드는 사용자가 요청할 때만 가져온다. 기사 본문과 실제 SNS는 수집하지 않는다.
