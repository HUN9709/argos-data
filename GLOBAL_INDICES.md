# 5.7.4 미국 지수와 원화 참고 환율

[구현](global_indices.py) · [합성 시험](test_global_indices.py) · [정규장 달력](sessions.py)

## 미국 지수

[Alpaca의 지수 데이터](https://docs.alpaca.markets/us/docs/historical-index-data)는 지수별 구독 권한을 확인한다. 주식 시세 권한만으로 조회를 보장할 수 없다. `AlpacaIndices`는 Paper 키만 받으며 실계좌·주문 경로가 없다.

| 코드 | 의미 | 과거 분봉 공개 시작일 |
|---|---|---|
| NDX | 나스닥 100 | 2026-11-12 |
| SPX | S&P 500 | 2026-09-21 |
| DJX | 다우존스 산업평균지수의 1/100 | 2026-09-21 |
| VIX | Cboe 변동성 지수 | 2026-09-21 |

- [최신값](https://docs.alpaca.markets/us/reference/indexlatestvalues)에서 `current(code)`는 마지막 발표 시각과 지수 포인트를 돌려준다. 장외에는 이전 세션 값일 수 있어 수신 시각으로 발표 시각을 덮어쓰지 않는다.
- [과거 분봉](https://docs.alpaca.markets/us/reference/indexbars)에서 `bars(code, day)`는 뉴욕 거래일 중 미국 주식 정규장과 겹치는 완성된 1분 구간을 UTC 시작 시각으로 정렬한다. 조기 폐장을 반영한다. OHLC는 지수 포인트이며 거래량은 `None`이다. 빈 분을 채우지 않는다.
- [실시간 지수](https://docs.alpaca.markets/us/docs/real-time-index-data)는 `stream(codes, seconds, emit)`로 구독한다. 지정한 코드의 값만 최대 60초간 받고 `emit(code, point)`로 전달한다. 여기서는 주식 정규장 안에서만 구독하므로 VIX 등 일부 지수의 장외 발표는 포함하지 않는다. 기존 Alpaca 주식 스트림과 동일한 실행 슬롯을 사용한다.
- HTTP 403 또는 WebSocket 409는 `ProviderError.code == "subscription"`으로 분류한다. 지수별 접근 권한을 확인한다. 인증 오류와 구분하고 재시도, 유료 가입, ETF 대체를 자동으로 수행하지 않는다. 나스닥종합과 NDX는 다르다.
- 지수 전용 REST는 `data.alpaca.markets`, WebSocket은 `stream.data.alpaca.markets`의 `/v1beta1/indices` 경로로 제한한다. `guard()`가 명시적으로 참을 반환해야 작업을 계속한다. 전달된 키와 응답 원문을 오류 메시지에 넣지 않는다.

## 원화 참고 환율

[European Central Bank(ECB) 유로 기준환율](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html)이 원자료다. ARGOS에서 같은 날짜의 원/유로 값을 달러/유로 값으로 나누어 **달러 1단위당 원화**를 계산한다. 소수점 아래 다섯째 자리에서 반올림해 네 자리로 기록한다. 예를 들어 유로당 1,450.01원과 1.1달러를 입력하면 달러당 1,318.1909원이다.

`daily("USDKRW", end_day, guard=...)`는 [ECB 최근 90일 XML](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml)에서 종료일을 포함한 45개 달력일의 실제 발표분만 날짜 오름차순으로 반환한다. 원본 범위 밖의 날짜를 지정하면 더 짧거나 비어 있는 결과가 나올 수 있다. 결측일을 이전 값으로 채우지 않는다. ECB 요청에는 증권사의 인증 정보를 전송하지 않는다.

ECB 발표는 통상 TARGET 휴무일을 제외한 영업일 16시 CET경이다. 날짜만으로 해당 일자 장 시작 당시 이용 가능했던 정보라고 판단하지 않는다. 이 값은 참고 환율이며 실제 체결·환전 가격에 사용하지 않는다.

[ECB 재사용 조건](https://www.ecb.europa.eu/services/using-our-site/disclaimer/html/index.en.html)에 따라 화면·보고서 등에 ECB 출처와 ARGOS의 교차환율 계산 사실을 함께 밝힌다. 유료 문서에 수록할 때는 원자료를 ECB에서 무료로 구할 수 있다는 안내를 포함한 추가 조건도 확인한다.

### Windows에서 ECB 인증서 오류가 날 때

이번 통합 시험에서는 첫 접속 시 `unable to get local issuer certificate`가 발생했다. Windows의 `Invoke-WebRequest`로 위 공식 XML 주소가 정상 인증된 뒤 ARGOS에서도 TLS 검증과 환율 30행 조회를 통과했다. Windows가 중간 인증서를 가져오거나 캐시하는 과정과 관련될 수 있으나 원인은 확정하지 않았다.

같은 오류가 생기면 Edge에서 [ECB 공식 환율 XML](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml)을 열어 주소와 인증서가 정상인지 확인하고 ARGOS에서 수동으로 다시 조회한다. 인증서 경고가 계속되면 우회하지 않고 Windows의 날짜·시각, 인증서 업데이트와 네트워크 설정을 확인한다. 앱은 인증서 검증을 유지하고 자동 재시도하지 않는다.

## 로컬 검증

```powershell
python -B -m unittest discover -s modules/argos-data -p test_global_indices.py
```

HTTP와 WebSocket을 대체 응답으로 시험한다. 구독 거절, 연결 취소, 잘못된 심볼·분봉·날짜, 중복 페이지, 비정상 XML, 인증 정보 분리와 반올림을 검증한다. 별도 실제 조회에서 Alpaca는 HTTP 403으로 접근을 거절했다. 구독 거절 처리를 확인했고 유효한 지수 값과 실시간 수신은 검증이 남았다.
