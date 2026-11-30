[README.md](https://github.com/user-attachments/files/35593535/README.md)
# 장 초반 주가 추적 (GitHub Actions → 텔레그램)

평일 09:03에 한국경제TV 해외고수기법·매수유망패턴 포착 종목을 1회 수집하고, 아침 장전 리포트(노션)의 '오늘의 섹터' 종목과 함께 09:05~10:10 5분 간격으로 KIS 시세를 텔레그램에 보냅니다. 결과는 `results/YYYYMMDD.json`으로 커밋되고, Claude가 이를 읽어 노션 리포트에 일지로 정리합니다. 매매 기능은 없습니다.

## 설정 순서
1. 이 폴더 내용을 새 **공개** 저장소에 올립니다(예: `premarket-tracker`).
2. 저장소 Settings → Secrets and variables → Actions → New repository secret 에 아래 5개를 넣습니다.

| 이름 | 값 |
|---|---|
| `KIS_APP_KEY` / `KIS_APP_SECRET` | 한국투자증권 KIS Developers에서 발급한 실전 앱키·시크릿 |
| `TELEGRAM_BOT_TOKEN` | 텔레그램 @BotFather 로 만든 봇 토큰 |
| `TELEGRAM_CHAT_ID` | 봇에게 메시지를 한 번 보낸 뒤 `https://api.telegram.org/bot<토큰>/getUpdates` 에서 확인한 chat.id |
| `DART_API_KEY` (선택) | opendart.fss.or.kr에서 발급한 인증키. 없으면 공시 조회만 건너뜀 |
| `NOTION_TOKEN` | notion.so/my-integrations 에서 만든 내부 통합 토큰. **'장전 리포트' 페이지 ⋯ → 연결(Connections)에 이 통합을 추가**해야 읽을 수 있습니다 |

3. Actions 탭에서 워크플로를 활성화하고, **Run workflow**로 한 번 수동 실행해 봅니다(장중이 아니면 시세 회차는 지난 시각이라 건너뛰고, 포착 수집·노션 읽기·텔레그램 연결만 확인됩니다).
4. 첫 실행 뒤 `results/debug/*.png` 스크린샷과 `results/YYYYMMDD.json`의 `wowtv_raw`를 확인합니다. 한국경제TV 목록 구조가 예상과 다르면 `capture_wowtv()`의 선택자를 조정해야 합니다.

## 장전 데이터 수집 (v3, 평일 06:00 무렵, `mode=premarket`)
- `tracker/premarket.py` → `data/premarket/YYYYMMDD.json`. 06:40 장전 리포트(Claude 예약 작업)가 이 파일을 읽어 PlayMCP 없이 작성합니다.
- 한국경제TV 테마 등락(상승 8·하락 4개 테마)의 '세부보기' 구성종목 → KIS 일봉으로 전일 등락률·전일 거래대금·20거래일 평균 거래대금 계산
  - 평소 대장 = 20거래일 평균 거래대금 상위 3(보통주, 동률 시 시가총액) → 장전 리포트 `추적 대상:` 줄 → 08:45 추적
  - 전일 주도주 = 상승 종목 중 전일 거래대금 상위 2 + 전일 상승률 1위(전일 거래대금 10억원 이상)
  - 테마 등락률을 구성종목 평균(KIS)으로 재계산해 부호를 검증(불일치는 notes에 기록)
- 코스피·코스닥 지수(60거래일 고점 포함), 핀테크 피어 5종, 매크로 무료 시험 조회(KIS 해외 기간별 시세, 응답 있는 항목만), 더즌 DART 공시(`DART_API_KEY` Secret이 있을 때만)
- 유료 시세(해외선물 CME 등)는 쓰지 않습니다.
- 실행: `apps_script/dispatch.gs`의 `setupTriggers()` 1회 실행(스크립트 속성 `GH_TOKEN` 필요). 수동 실행은 Actions → Run workflow → mode=`premarket`.
- 첫 실행 뒤 `results/debug/YYYYMMDD_theme_*.png`와 JSON의 `raw_members`·`macro_probe`로 화면 구조·시험 조회 결과를 확인하세요.

## 동작
- 시작: 평일 08:30 KST(깃헙 예약 지연 대비). 휴장일(목록 내장)·주말은 바로 종료.
- 섹터 종목: 오늘 리포트 페이지에서 `추적 대상: 005930, ...` 줄을 먼저 찾고, 없으면 '06 오늘의 섹터' 구간의 '평소 대장·최근 대장' 이름을 종목 마스터로 코드 변환(최대 8개).
- 포착 종목: 09:03 1회, 7개 탭 전체 수집. 이후 새 포착은 추가하지 않음.
- 선별(v2): 포착 전체를 KIS 현재가·일봉으로 9개 지표 계산 → 점수 상위 10종목만 텔레그램 발송, 나머지는 기록만(`tracker/scoring.py`, 가중치는 `WEIGHTS`).
- 발송: 09:05~10:10 5분 간격 14회, 전일 대비 등락률. 늦게 시작해 지난 회차는 건너뜀.
- 사후 분석(10:10 이후): 포착 전체 1분봉으로 09:03·09:05·09:08·09:10 진입 → 10:10 수익률, 지표별 구간 수익률을 `data/`에 일별 누적(`tracker/analyze.py`).
  - `data/stocks/YYYYMMDD.csv` 종목별 / `data/indicator_returns.csv` 지표별 / `data/entry_timing.csv` 진입 시각별 / `data/minute/` 원천 1분봉
- 과거 날짜 재분석: Actions → Run workflow → `backfill_date`에 `20261130` 입력(1분봉은 약 1년치 조회 가능).
- 간격·종목 수는 `tracker/main.py` 상단 상수로 조정합니다.
