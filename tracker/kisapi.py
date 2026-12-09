#!/usr/bin/env python3
"""KIS(한국투자증권) 시세 API 묶음 — main.py(실시간)·analyze.py(사후 분석) 공용
- quote : 주식현재가 시세 (FHKST01010100)
- daily : 국내주식기간별시세 일봉 (FHKST03010100) — 전일 종가·20일 평균 거래량
- minute: 주식일별분봉조회 (FHKST03010230) — 과거 일자 포함 1분봉, 1회 최대 120건
  · 분봉 시각(stck_cntg_hour)은 그 1분의 시작 시각(0905 = 09:05:00~09:05:59)
호출 간격은 MIN_INTERVAL로 제한하고(여러 스레드가 함께 써도 전체 기준), 초당 호출 제한(EGW00201)이면 1초 쉬고 재시도한다.
v3.1: 스레드별 requests.Session으로 연결 재사용(호출마다 새 TLS 연결 → 지연의 주원인), parallel_map 추가.
"""
import datetime as dt
import io
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import requests

KIS_BASE = "https://openapi.koreainvestment.com:9443"
MIN_INTERVAL = 0.07   # 전체 초당 약 14건(실전 계좌 제한보다 여유 있게)
WORKERS = 6           # 동시 조회 스레드 수(호출 간격 제한은 전체 공통)


def parallel_map(fn, items, workers=WORKERS):
    """items 순서를 유지하며 fn을 동시에 실행. 개별 예외는 fn 안에서 처리할 것"""
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


def _i(x, default=0):
    try:
        return int(float(str(x).replace(",", "")))
    except Exception:
        return default


def _f(x, default=0.0):
    try:
        return float(str(x).replace(",", ""))
    except Exception:
        return default


class KIS:
    def __init__(self):
        self.key, self.secret = os.environ["KIS_APP_KEY"], os.environ["KIS_APP_SECRET"]
        self._tls = threading.local()
        self._lock = threading.Lock()
        self._next = 0.0
        r = self._session().post(KIS_BASE + "/oauth2/tokenP", timeout=30,
                                 json={"grant_type": "client_credentials", "appkey": self.key, "appsecret": self.secret})
        r.raise_for_status()
        self.token = r.json()["access_token"]

    def _session(self):
        """스레드마다 연결을 재사용하는 세션 1개"""
        s = getattr(self._tls, "s", None)
        if s is None:
            s = self._tls.s = requests.Session()
        return s

    def _throttle(self):
        """모든 스레드 합계 기준으로 호출 간격 MIN_INTERVAL 보장"""
        with self._lock:
            now = time.time()
            slot = max(now, self._next)
            self._next = slot + MIN_INTERVAL
        if slot > now:
            time.sleep(slot - now)

    def _get(self, path, tr_id, params, tries=3):
        j = {}
        for _ in range(tries):
            self._throttle()
            try:
                r = self._session().get(KIS_BASE + path, timeout=15, params=params,
                                 headers={"authorization": f"Bearer {self.token}", "appkey": self.key,
                                          "appsecret": self.secret, "tr_id": tr_id, "custtype": "P"})
                j = r.json()
            except Exception as e:
                j = {"msg1": str(e)}
            if j.get("rt_cd") == "0":
                return j
            time.sleep(1)   # EGW00201(초당 제한) 등 → 쉬고 재시도
        raise RuntimeError(f"{tr_id} {params.get('FID_INPUT_ISCD')}: {j.get('msg_cd', '')} {j.get('msg1', 'KIS 오류')}")

    def quote(self, code, tries=3):
        o = self._get("/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                      {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}, tries)["output"]
        return {"price": _i(o.get("stck_prpr")), "chg": _f(o.get("prdy_ctrt")), "open": _i(o.get("stck_oprc")),
                "high": _i(o.get("stck_hgpr")), "low": _i(o.get("stck_lwpr")), "vol": _i(o.get("acml_vol")),
                "value": _i(o.get("acml_tr_pbmn")), "prev_close": _i(o.get("stck_sdpr")),
                "industry": (o.get("bstp_kor_isnm") or "").strip()}

    def daily(self, code, end_date, days=45):
        """end_date(YYYYMMDD) 이전 거래일(당일 제외) 일봉, 오래된 순 [(date, close, vol)]"""
        end = dt.datetime.strptime(end_date, "%Y%m%d").date() - dt.timedelta(days=1)
        start = end - dt.timedelta(days=days)
        j = self._get("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100",
                      {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                       "FID_INPUT_DATE_1": start.strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
                       "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"})
        rows = [(x.get("stck_bsop_date"), _i(x.get("stck_clpr")), _i(x.get("acml_vol")))
                for x in j.get("output2") or [] if x.get("stck_bsop_date")]
        return sorted(r for r in rows if r[0] < end_date and r[1] > 0)

    def minute(self, code, date, until="101000"):
        """date(YYYYMMDD)의 09:00~until 1분봉, 오래된 순 [{t:'HHMM', o,h,l,c,v}]"""
        bars, hour = {}, until
        for _ in range(3):   # 1회 최대 120건 → 70분 구간은 보통 1회
            j = self._get("/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230",
                          {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": hour,
                           "FID_INPUT_DATE_1": date, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
            got = [x for x in j.get("output2") or [] if x.get("stck_bsop_date") == date and x.get("stck_cntg_hour")]
            for x in got:
                h = x["stck_cntg_hour"][:4]
                if "0900" <= h <= until[:4]:
                    bars[h] = {"t": h, "o": _i(x.get("stck_oprc")), "h": _i(x.get("stck_hgpr")),
                               "l": _i(x.get("stck_lwpr")), "c": _i(x.get("stck_prpr")), "v": _i(x.get("cntg_vol"))}
            earliest = min((x["stck_cntg_hour"] for x in got), default="000000")
            if not got or earliest <= "090000" or len(got) < 100:
                break
            t = dt.datetime.strptime(earliest, "%H%M%S") - dt.timedelta(minutes=1)
            hour = t.strftime("%H%M%S")
        return [bars[k] for k in sorted(bars)]


# ---------------- 종목 마스터 ----------------
def load_master(on_error=print):
    """KIS 종목 마스터 파일(코스피·코스닥) → {코드: (종목명, 증권그룹코드)}  그룹코드: ST 주식, EF ETF, EN ETN 등"""
    m = {}
    for url, tail in (("https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip", 228),
                      ("https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip", 222)):
        try:
            z = zipfile.ZipFile(io.BytesIO(requests.get(url, timeout=30).content))
            raw = z.read(z.namelist()[0]).decode("cp949", errors="ignore")
            for line in raw.splitlines():
                head, rest = line[:len(line) - tail], line[len(line) - tail:]
                code, name = head[0:9].strip(), head[21:].strip()
                if len(code) == 6 and code.isdigit() and name:
                    m.setdefault(code, (name, rest[:2].strip()))
        except Exception as e:
            on_error(f"종목 마스터 실패 {url}: {e}")
    return m


# ---------------- 장전 데이터 수집(premarket.py)용 확장 ----------------
def _daily_rows(j):
    out = []
    for x in j.get("output2") or []:
        d = x.get("stck_bsop_date")
        if d:
            out.append({"date": d, "close": _i(x.get("stck_clpr")), "open": _i(x.get("stck_oprc")),
                        "high": _i(x.get("stck_hgpr")), "low": _i(x.get("stck_lwpr")),
                        "vol": _i(x.get("acml_vol")), "value": _i(x.get("acml_tr_pbmn"))})
    return out


def daily_full(kis, code, end_date, days=45):
    """end_date(YYYYMMDD) 이전 거래일 일봉(당일 제외), 오래된 순 dict 목록 — 거래대금(value, 원) 포함"""
    end = dt.datetime.strptime(end_date, "%Y%m%d").date() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    j = kis._get("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100",
                 {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                  "FID_INPUT_DATE_1": start.strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
                  "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"})
    return sorted((r for r in _daily_rows(j) if r["date"] < end_date and r["close"] > 0), key=lambda r: r["date"])


def index_daily(kis, upcode, end_date, n=60):
    """국내 업종지수 일봉(FHKUP03500100, 1회 최대 50건) — upcode 0001 코스피, 1001 코스닥. end_date 이전, 오래된 순"""
    rows, end = {}, dt.datetime.strptime(end_date, "%Y%m%d").date() - dt.timedelta(days=1)
    for _ in range(3):
        start = end - dt.timedelta(days=75)
        j = kis._get("/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice", "FHKUP03500100",
                     {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": upcode,
                      "FID_INPUT_DATE_1": start.strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
                      "FID_PERIOD_DIV_CODE": "D"})
        got = [(x.get("stck_bsop_date"), _f(x.get("bstp_nmix_prpr"))) for x in j.get("output2") or []
               if x.get("stck_bsop_date") and _f(x.get("bstp_nmix_prpr")) > 0]
        for d, v in got:
            if d < end_date:
                rows[d] = v
        if len(rows) >= n or not got:
            break
        end = dt.datetime.strptime(min(d for d, _ in got), "%Y%m%d").date() - dt.timedelta(days=1)
    return [{"date": d, "close": rows[d]} for d in sorted(rows)][-n:]


def overseas_daily(kis, market, symbol, end_date, days=10):
    """해외지수·환율·국채 등 기간별 시세(FHKST03030100) 시험 조회 — market: N 해외지수, X 환율, I 국채, S 금선물(문서 기준, 미검증)"""
    end = dt.datetime.strptime(end_date, "%Y%m%d").date()
    start = end - dt.timedelta(days=days)
    j = kis._get("/uapi/overseas-price/v1/quotations/inquire-daily-chartprice", "FHKST03030100",
                 {"FID_COND_MRKT_DIV_CODE": market, "FID_INPUT_ISCD": symbol,
                  "FID_INPUT_DATE_1": start.strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
                  "FID_PERIOD_DIV_CODE": "D"}, tries=1)
    out = []
    for x in j.get("output2") or []:
        d = x.get("stck_bsop_date") or x.get("xymd")
        v = x.get("ovrs_nmix_prpr") or x.get("clos") or x.get("stck_clpr")
        if d and _f(v) > 0:
            out.append({"date": d, "close": _f(v)})
    return sorted(out, key=lambda r: r["date"])
