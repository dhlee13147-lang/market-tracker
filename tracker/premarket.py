#!/usr/bin/env python3
"""장전 데이터 수집 (GitHub Actions, 평일 06:00 KST 무렵 Apps Script가 mode=premarket으로 실행)
06:40 장전 리포트(Claude 예약 작업)가 PlayMCP 없이 읽을 수 있도록 국내 데이터를 미리 모아 커밋한다.
  1) 한국경제TV 테마 등락: 테마 목록(등락률·상승/하락 종목 수) + 선택 테마의 '세부보기' 구성종목(Playwright)
  2) 테마 구성종목 KIS 일봉 → 전일 등락률·전일 거래대금·20거래일 평균 거래대금, 시가총액(상위 후보만)
       평소 대장   = 20거래일 평균 거래대금 상위 3 (동률이면 시가총액, 평균 10억원 미만 제외)  ← 추적 대상
                     조건을 넘는 종목이 2개 미만이면 usual_leaders를 비워 섹터 3 후보에서 빠지게 한다
       전일 주도주 = 상승 종목 중 전일 거래대금 상위 2 + 전일 상승률 1위(전일 거래대금 10억원 이상)
     테마 등락률은 구성종목 단순평균으로 KIS 기준 재계산해 부호·값을 검증한다.
     메인테마(온도계, v3.1) = 상승 테마 중 '전일 테마 거래대금(구성종목 합계) × 상승 종목 비율' 1위
  3) 코스피·코스닥 지수(종가·등락률·60거래일 종가 고점), 핀테크 피어 5종 전일 시세
  4) 매크로 무료 시험 조회(KIS 해외 기간별 시세, 코드 미검증 — 응답 있는 항목만 사용)
  5) 더즌 DART 공시(OpenDART, DART_API_KEY Secret이 있을 때만)
출력: data/premarket/YYYYMMDD.json  (results/debug/YYYYMMDD_theme*.png 스크린샷)
유료 시세(해외선물 CME 등)는 쓰지 않는다.
"""
import datetime as dt
import json
import os
import re
import io
import statistics as st
import sys
import time
import zipfile

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kisapi import KIS, daily_full, index_daily, load_master, overseas_daily, parallel_map   # noqa: E402
from scoring import kind_of                                                    # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
THEME_URL = "https://www.wowtv.co.kr/Finance/DomesticStock/ThemaPart?menuSeq=471"
N_UP, N_DOWN = 12, 4                # 구성종목까지 펼칠 상승·하락 테마 수(v3.1: 메인테마 후보 확대 8→12)
N_USUAL, MIN_PREV_VALUE_EOK = 3, 10.0
MIN_USUAL_VALUE_EOK, MIN_USUAL_COUNT = 10.0, 2   # 평소 대장 최소 20일 평균 거래대금(억원)·최소 종목 수
EXCLUDE = re.compile(r"레버리지|인버스|우선주|ETF|ETN|스팩|그룹주")
PEERS = [("462860", "더즌"), ("234340", "헥토파이낸셜"), ("294570", "쿠콘"), ("060250", "NHN KCP"), ("064260", "다날")]
DOZEN_CORP_CODE = "01563667"
# 매크로 시험 조회 후보(KIS 해외 기간별 시세). 코드는 문서·예제 기준 추정 → 첫 실행 로그(macro_probe)로 확정 후 정리
# 2026-11-30 시험 실행에서 응답이 확인된 코드만 유지(달러인덱스·금은 응답 없음 → 장전 리포트가 웹 고정 출처로 채움)
# v3.2(2026-12-14): 금·WTI 추가. 근거 = KIS 해외지수 마스터(frgn_code.mst) C(상품선물) 분류 심볼
#   NYGOLD(금), WTIF(CRUDE OIL, LIGHT SWEET NYMEX / WTI 근월) — 공개 프로젝트 2곳이 N 시장코드로 사용.
#   같은 항목을 여러 번 적으면 앞 후보가 응답한 경우 뒤 후보는 건너뛴다(N 실패 시 S 금선물 재시도).
#   달러인덱스는 해외지수 마스터에 없어(외부 조사 2026-11-07) 아래 FUTURE_PROBES(ICE 달러인덱스 선물 DX)로 받는다.
MACRO_PROBES = [
    ("미 10년물(%)", "I", "Y0202"),
    ("VIX", "N", "VIX"),
    ("원/달러", "X", "FX@KRW"),   # 서울외국환중개 고시 매매기준율 계열(참고용, NDF·15:30 종가 아님)
    ("금", "N", "NYGOLD"),
    ("금", "S", "NYGOLD"),
    ("WTI", "N", "WTIF"),
    ("WTI", "S", "WTIF"),
]
LOG = {"errors": [], "notes": []}
now = lambda: dt.datetime.now(KST)


def err(msg):
    print("ERROR:", msg, flush=True)
    LOG["errors"].append(f"{now():%H:%M:%S} {msg}"[:300])


def _f(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").replace("+", "").strip())
    except Exception:
        return None


def _pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else None


# ---------------- 1) 한국경제TV 테마 ----------------
ROW_JS = """rs => rs.map(r => {
  const cs = Array.from(r.cells);
  const c1 = cs[1];
  return {cells: cs.map(c => c.innerText.trim()),
          chg_html: c1 ? c1.innerHTML : '', chg_color: c1 ? getComputedStyle(c1).color : '',
          has_view: !!Array.from(r.querySelectorAll('a,button,span,img')).find(e => /보기/.test(e.innerText || e.alt || e.title || ''))};
})"""


def _sign(row):
    """등락률 부호: 텍스트·HTML의 ▲▼/-/up·down 표시 → 글자색(빨강 +, 파랑 -) → 상승·하락 종목 수 순으로 판정"""
    txt, html = row["cells"][1] if len(row["cells"]) > 1 else "", row.get("chg_html", "").lower()
    if "-" in txt or "▼" in txt or re.search(r"down|minus|blue|dn", html):
        return -1, "표시"
    if "▲" in txt or "+" in txt or re.search(r"\bup\b|plus|red", html):
        return 1, "표시"
    m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", row.get("chg_color", ""))
    if m:
        r, _, b = map(int, m.groups())
        if r > b + 40:
            return 1, "글자색"
        if b > r + 40:
            return -1, "글자색"
    up, dn = _f(row["cells"][3]) if len(row["cells"]) > 3 else None, _f(row["cells"][4]) if len(row["cells"]) > 4 else None
    if up and not dn:
        return 1, "종목수"
    if dn and not up:
        return -1, "종목수"
    return 0, "미확정"


def parse_theme_rows(raw):
    out = []
    for i, r in enumerate(raw):
        c = r["cells"]
        if len(c) < 2 or not c[0] or _f(c[1]) is None:
            continue
        nums = [_f(x) for x in c[2:] if _f(x) is not None and "%" not in x]
        up, dn = (int(nums[0]), int(nums[1])) if len(nums) >= 2 else (None, None)
        sign, basis = _sign(r)
        out.append({"idx": i, "name": c[0], "chg_abs": abs(_f(c[1])), "sign": sign, "sign_basis": basis,
                    "chg": round(abs(_f(c[1])) * sign, 2) if sign else None, "up": up, "down": dn,
                    "has_view": r.get("has_view")})
    return out


def capture_themes(name2code):
    """테마 목록 + 선택 테마 구성종목 이름 → 코드. 반환 (테마 목록, {테마명: [종목코드]}, 원문 기록)"""
    from playwright.sync_api import sync_playwright
    os.makedirs(os.path.join(ROOT, "results", "debug"), exist_ok=True)
    tag = f"{now():%Y%m%d}"
    members, raw_members = {}, {}
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page(viewport={"width": 1400, "height": 2200}, locale="ko-KR")
        pg.goto(THEME_URL, wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(2000)
        themes = parse_theme_rows(pg.eval_on_selector_all("table tbody tr", ROW_JS))
        pg.screenshot(path=os.path.join(ROOT, "results", "debug", f"{tag}_theme_list.png"), full_page=False)
        if not themes:
            err("테마 목록 0건(표 구조 확인 필요: results/debug/*_theme_list.png)")
            br.close()
            return [], {}, {}
        pick = select_themes(themes, None)
        for k, t in enumerate(pick):
            try:
                pg.goto(THEME_URL, wait_until="networkidle", timeout=60000)   # 매 테마 새로 열어 이전 펼침 영향 제거
                pg.wait_for_timeout(1200)
                before = set(map(tuple, (r["cells"] for r in pg.eval_on_selector_all("table tbody tr", ROW_JS))))
                rows = pg.query_selector_all("table tbody tr")
                row = next((r for r in rows if (r.query_selector("td") and r.query_selector("td").inner_text().strip() == t["name"])), None)
                if row is None:
                    err(f"테마 행 못 찾음: {t['name']}")
                    continue
                btn = next((e for e in row.query_selector_all("a,button,span,img")
                            if re.search("보기", (e.inner_text() or "") + (e.get_attribute("alt") or "") + (e.get_attribute("title") or ""))), None)
                (btn or row).click(timeout=8000)
                got = []
                for _ in range(8):          # 펼쳐진 구성종목 표가 다 그려질 때까지(최대 약 8초)
                    pg.wait_for_timeout(1000)
                    now_rows = [r["cells"] for r in pg.eval_on_selector_all("table tbody tr", ROW_JS)]
                    new = [c for c in now_rows if tuple(c) not in before]
                    got = [c for c in new if c and (re.search(r"\b\d{6}\b", " ".join(c)) or c[0].replace(" ", "") in name2code)]
                    if got and len(got) == len([c for c in new if c]):
                        break
                if k < 2:
                    pg.screenshot(path=os.path.join(ROOT, "results", "debug", f"{tag}_theme_{k + 1}.png"), full_page=True)
                raw_members[t["name"]] = got
                codes = []
                for c in got:
                    m = re.search(r"\b(\d{6})\b", " ".join(c))
                    code = m.group(1) if m else name2code.get(c[0].replace(" ", ""))
                    if code and code not in codes:
                        codes.append(code)
                members[t["name"]] = codes
                if not codes:
                    LOG["notes"].append(f"구성종목 0건: {t['name']}")
            except Exception as e:
                err(f"구성종목 실패 {t['name']}: {e}")
        br.close()
    return themes, members, raw_members


def select_themes(themes, _):
    ok = [t for t in themes if not EXCLUDE.search(t["name"]) and (t["up"] or 0) + (t["down"] or 0) >= 3]
    ups = sorted([t for t in ok if t["sign"] > 0], key=lambda t: -t["chg_abs"])[:N_UP]
    dns = sorted([t for t in ok if t["sign"] < 0], key=lambda t: -t["chg_abs"])[:N_DOWN]
    return ups + dns


# ---------------- 2) 구성종목 KIS 지표·대장 ----------------
def stock_info(code, kis, meta, base_date, today):
    """종목 1개 일봉 → 전일 등락률·전일 거래대금·20거래일 평균 거래대금"""
    mname, group = meta.get(code, (code, ""))
    s = {"code": code, "name": mname, "kind": kind_of(mname, group)}
    try:
        d = daily_full(kis, code, today)
        last = d[-1] if d else None
        if last and last["date"] == base_date and len(d) >= 2:
            s.update({"prev_close": last["close"], "chg": _pct(last["close"], d[-2]["close"]),
                      "value_prev_eok": round(last["value"] / 1e8, 2),
                      "avg_value20_eok": round(st.mean(r["value"] for r in d[-20:]) / 1e8, 2)})
        else:
            s["note"] = f"전일({base_date}) 일봉 없음(거래정지 등)"
    except Exception as e:
        s["note"] = f"일봉 실패: {e}"[:100]
    return s


def prefetch(codes, kis, meta, cache, base_date, today):
    """선택 테마 구성종목 전체를 동시에 미리 조회해 cache에 채움"""
    todo = [c for c in dict.fromkeys(codes) if c not in cache]
    for s in parallel_map(lambda c: stock_info(c, kis, meta, base_date, today), todo):
        cache[s["code"]] = s


def enrich_theme(name, codes, kis, meta, cache, base_date, today):
    stocks = []
    for code in codes:
        if code not in cache:
            cache[code] = stock_info(code, kis, meta, base_date, today)
        stocks.append(dict(cache[code]))
    valid = [s for s in stocks if s.get("chg") is not None]
    plain = [s for s in valid if s["kind"] == "주식" and not re.search(r"우$|우B$|스팩", s["name"] or "")]
    # 평소 대장 후보 상위 6개만 시가총액 조회(동률 정렬용)
    cand = sorted(plain, key=lambda s: -s["avg_value20_eok"])[:6]
    for s in cand:
        if "mktcap_eok" not in cache[s["code"]]:
            try:
                o = kis._get("/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                             {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": s["code"]})["output"]
                cache[s["code"]]["mktcap_eok"] = _f(o.get("hts_avls"))
            except Exception:
                cache[s["code"]]["mktcap_eok"] = None
        s["mktcap_eok"] = cache[s["code"]]["mktcap_eok"]
    ranked = sorted(cand, key=lambda s: (-s["avg_value20_eok"], -(s.get("mktcap_eok") or 0)))
    usual = [s for s in ranked if s["avg_value20_eok"] >= MIN_USUAL_VALUE_EOK][:N_USUAL]
    usual_note = None
    if len(usual) < MIN_USUAL_COUNT:   # 거래대금 조건을 넘는 대장이 부족 → 섹터 3 후보에서 제외되도록 비움
        usual_note = (f"평소 대장 부족: 20일 평균 거래대금 {MIN_USUAL_VALUE_EOK:.0f}억원 이상 {len(usual)}종목"
                      f"(필요 {MIN_USUAL_COUNT}) → 섹터 3 후보 제외")
        usual = []
    risers = [s for s in plain if s["chg"] > 0]
    prev = sorted(risers, key=lambda s: -s["value_prev_eok"])[:2]
    top_chg = sorted([s for s in risers if s["value_prev_eok"] >= MIN_PREV_VALUE_EOK], key=lambda s: -s["chg"])[:1]
    for s in top_chg:
        if s["code"] not in {x["code"] for x in prev}:
            prev.append(s)
    avg = round(st.mean(s["chg"] for s in valid), 2) if valid else None
    theme_value = round(sum(s.get("value_prev_eok") or 0 for s in valid), 2)
    pick = lambda s, keys: {k: s.get(k) for k in keys}
    return {
        "n_members": len(codes), "n_valid": len(valid),
        "n_up_kis": sum(1 for s in valid if s["chg"] > 0), "n_down_kis": sum(1 for s in valid if s["chg"] < 0),
        "chg_kis_avg": avg, "theme_value_eok": theme_value,
        "usual_leaders": [pick(s, ("code", "name", "avg_value20_eok", "mktcap_eok", "chg")) for s in usual],
        "usual_note": usual_note,
        "prev_leaders": [dict(pick(s, ("code", "name", "chg", "value_prev_eok")),
                              basis="상승률 1위" if s in top_chg and s not in prev[:2] else "거래대금 상위") for s in prev],
        "members": sorted([pick(s, ("code", "name", "kind", "prev_close", "chg", "value_prev_eok", "avg_value20_eok", "note"))
                           for s in stocks], key=lambda s: -(s.get("value_prev_eok") or 0)),
    }


def main_theme(selected, notes):
    """메인테마 온도계(v3.1): 상승 테마 중 score = 전일 테마 거래대금(억원) × 상승 종목 비율(KIS) 1위.
    부호 불일치 테마·유효 종목 0개 테마는 제외. 동점이면 한국경제TV 등락률이 큰 쪽."""
    bad = {n.split(":")[1].split(" 한국경제TV")[0].strip() for n in notes if n.startswith("부호 불일치")}
    rows = []
    for t in selected:
        if t["direction"] != "up" or t["name"] in bad or not t.get("n_valid"):
            continue
        ratio = t["n_up_kis"] / t["n_valid"]
        rows.append({"name": t["name"], "chg": t["chg"], "chg_kis_avg": t["chg_kis_avg"],
                     "n_members": t["n_members"], "n_up": t["n_up_kis"], "n_valid": t["n_valid"],
                     "theme_value_eok": t["theme_value_eok"], "up_ratio": round(ratio, 4),
                     "score": round(t["theme_value_eok"] * ratio, 2),
                     "top_stocks": [{k: m.get(k) for k in ("code", "name", "chg", "value_prev_eok")}
                                    for m in t["members"][:3]]})   # members는 전일 거래대금 내림차순
    rows.sort(key=lambda r: (-r["score"], -(r["chg"] or 0)))
    return {"basis": "한국경제TV 상승 테마(등락률 상위 %d, 제외 규칙 적용) 중 전일 테마 거래대금(구성종목 합계, KIS) × 상승 종목 비율 1위" % N_UP,
            "pick": rows[0] if rows else None, "ranking": rows[:5]}


# ---------------- 3) 지수·피어 ----------------
def indices(kis, today):
    out = {}
    for key, up in (("kospi", "0001"), ("kosdaq", "1001")):
        try:
            d = index_daily(kis, up, today, 60)
            hi = max(d, key=lambda r: r["close"])
            out[key] = {"date": d[-1]["date"], "close": d[-1]["close"], "chg": _pct(d[-1]["close"], d[-2]["close"]),
                        "high60": {"date": hi["date"], "close": hi["close"], "n": len(d)},
                        "vs_high60": _pct(d[-1]["close"], hi["close"])}
        except Exception as e:
            err(f"지수 {key} 실패: {e}")
    return out


def peers(kis, today, meta):
    out = []
    for code, name in PEERS:
        try:
            d = daily_full(kis, code, today)
            out.append({"code": code, "name": name, "date": d[-1]["date"], "close": d[-1]["close"],
                        "chg": _pct(d[-1]["close"], d[-2]["close"]), "volume": d[-1]["vol"],
                        "value_eok": round(d[-1]["value"] / 1e8, 2)})
        except Exception as e:
            err(f"피어 {name} 실패: {e}")
            out.append({"code": code, "name": name, "note": "조회 실패"})
    return out


# ---------------- 4) 매크로 시험 조회 ----------------
def macro_probe(kis, today):
    out = {}
    for label, mkt, sym in MACRO_PROBES:
        if label in out and out[label].get("close") is not None:
            continue
        try:
            d = overseas_daily(kis, mkt, sym, today)
            if len(d) >= 2:
                out[label] = {"source": f"KIS 해외 기간별시세 {mkt}/{sym}", "date": d[-1]["date"], "close": d[-1]["close"],
                              "prev_date": d[-2]["date"], "prev_close": d[-2]["close"], "chg_pct": _pct(d[-1]["close"], d[-2]["close"])}
            else:
                out.setdefault(label, {"tried": []})["tried"] = out.get(label, {}).get("tried", []) + [f"{mkt}/{sym}: 응답 {len(d)}건"]
        except Exception as e:
            out.setdefault(label, {"tried": []})["tried"] = out.get(label, {}).get("tried", []) + [f"{mkt}/{sym}: {str(e)[:80]}"]
    for label, prod, rng in FUTURE_PROBES:
        if label in out and out[label].get("close") is not None:
            continue
        r = future_probe(kis, label, prod, rng)
        if r.get("close") is not None:
            out[label] = r
        else:
            out.setdefault(label, {"tried": []})["tried"] = out.get(label, {}).get("tried", []) + r.get("tried", [])
    return out


# ---------------- 4-1) 해외선물 시세(무료 거래소만) ----------------
# KIS 문서: "CME, SGX 거래소 API시세는 유료시세" → 그 외 거래소(ICE 등)만 쓴다. 유료 거래소 종목은 조회하지 않는다.
# 달러인덱스 = ICE US 달러인덱스 선물(DX) 최다월물 정산가. ICE 현물 DXY와는 기준이 다르다(선물-현물 차이).
FFCODE_URL = "https://new.real.download.dws.co.kr/common/master/ffcode.mst.zip"
PAID_EXCH = ("CME", "SGX", "CBOT", "NYMEX", "COMEX")
FUTURE_PROBES = [
    ("달러인덱스", "DX", (70.0, 150.0)),
]
_FF_CACHE = {}


def ffcode_rows():
    """해외선물 종목마스터(ffcode.mst) — 공식 overseas_future_code.py와 같은 자르기 규칙(행 끝 줄바꿈 포함 기준)"""
    if "rows" in _FF_CACHE:
        return _FF_CACHE["rows"]
    r = requests.get(FFCODE_URL, timeout=60)
    r.raise_for_status()
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    text = zf.read([n for n in zf.namelist() if n.lower().endswith(".mst")][0]).decode("cp949", errors="replace")
    rows = []
    for line in text.splitlines():
        row = line.rstrip("\r\n") + "\n"
        if len(row) < 120:
            continue
        rows.append({"srs": row[:32].strip(), "name": row[82:107].strip(), "exch": row[-92:-82].strip(),
                     "prod": row[-82:-72].strip(), "calc": row[-64:-59].strip(),
                     "most_active": row[-7:-6].strip() == "1", "nearest": row[-6:-5].strip() == "1",
                     "spread": row[-5:-4].strip()})
    _FF_CACHE["rows"] = rows
    return rows


def _scale(raw, calc, rng):
    """원값이 범위 안이면 그대로, 아니면 마스터 계산 소수점(예: -1 → ×0.1)을 적용"""
    if raw is None:
        return None
    lo, hi = rng
    if lo <= raw <= hi:
        return raw
    try:
        v = raw * (10 ** int(calc))
        return v if lo <= v <= hi else None
    except Exception:
        return None


def _prev_settle(label, contract, sttl_date):
    """이전 장전 데이터 파일에서 같은 계약의 직전 정산가(정산일이 더 이른 것)를 찾는다"""
    d = os.path.join(ROOT, "data", "premarket")
    try:
        files = sorted(f for f in os.listdir(d) if re.fullmatch(r"\d{8}\.json", f))[::-1]
    except Exception:
        return None
    for f in files[:10]:
        try:
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                m = (json.load(fh).get("macro_probe") or {}).get(label) or {}
        except Exception:
            continue
        if m.get("contract") == contract and m.get("date") and m["date"] < sttl_date and m.get("close"):
            return m["date"], m["close"]
    return None


def future_probe(kis, label, prod, rng):
    """해외선물 상품기본정보(HHDFC55200000)의 정산가·정산일. 변화율은 이전 파일의 같은 계약 정산가 대비."""
    tried = []
    try:
        cands = [x for x in ffcode_rows() if x["prod"] == prod and x["spread"] != "Y"]
    except Exception as e:
        return {"tried": [f"ffcode.mst 실패: {str(e)[:80]}"]}
    cands = [x for x in cands if not any(p in x["exch"].upper() for p in PAID_EXCH)]
    cands.sort(key=lambda x: (not x["most_active"], not x["nearest"]))
    if not cands:
        return {"tried": [f"{prod}: 무료 거래소 종목 없음(마스터)"]}
    for c in cands[:3]:
        try:
            j = kis._get("/uapi/overseas-futureoption/v1/quotations/search-contract-detail", "HHDFC55200000",
                         {"QRY_CNT": "1", "SRS_CD_01": c["srs"]}, tries=2)
            o = (j.get("output2") or [{}])[0]
            sttl = _scale(_f(o.get("sttl_price")), c["calc"], rng)
            sdate = (o.get("sttl_date") or "").strip()
            if sttl is None or not sdate:
                tried.append(f"{c['srs']}({c['exch']}): 정산가 없음/범위 밖 raw={(o.get('sttl_price') or '').strip()}")
                continue
            prev = _prev_settle(label, c["srs"], sdate)
            return {"source": f"KIS 해외선물 상품기본정보 {c['srs']} {c['exch']} 정산가 ({c['name'] or prod} 선물, 현물지수 아님)",
                    "date": sdate, "close": round(sttl, 4),
                    "prev_date": prev[0] if prev else None, "prev_close": prev[1] if prev else None,
                    "chg_pct": _pct(sttl, prev[1]) if prev else None,
                    "contract": c["srs"], "exch": c["exch"], "basis": "정산가",
                    "note": None if prev else "전일 정산가 없음(이전 파일에 같은 계약 기록 없음) → 변화율 공란",
                    "raw": {k: (o.get(k) or "").strip() for k in ("sttl_price", "sttl_date", "exch_cd", "expr_date", "sub_exch_nm")}}
        except Exception as e:
            tried.append(f"{c['srs']}({c['exch']}): {str(e)[:80]}")
    return {"tried": tried}


# ---------------- 5) DART ----------------
def dart_recent(today):
    key = os.environ.get("DART_API_KEY")
    if not key:
        return {"status": "skip", "reason": "DART_API_KEY Secret 없음"}
    try:
        bgn = (dt.datetime.strptime(today, "%Y%m%d") - dt.timedelta(days=4)).strftime("%Y%m%d")
        r = requests.get("https://opendart.fss.or.kr/api/list.json", timeout=20,
                         params={"crtfc_key": key, "corp_code": DOZEN_CORP_CODE, "bgn_de": bgn, "end_de": today,
                                 "page_count": 20})
        j = r.json()
        if j.get("status") not in ("000", "013"):   # 013 = 조회 결과 없음
            return {"status": "error", "reason": f"{j.get('status')} {j.get('message')}"}
        items = [{"date": x.get("rcept_dt"), "title": x.get("report_nm"), "rcept_no": x.get("rcept_no"),
                  "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={x.get('rcept_no')}"} for x in j.get("list") or []]
        return {"status": "ok", "from": bgn, "to": today, "corp_code": DOZEN_CORP_CODE, "items": items}
    except Exception as e:
        return {"status": "error", "reason": str(e)[:150]}


def main():
    today = now().strftime("%Y%m%d")
    if now().weekday() >= 5:
        print("주말 → 종료")
        return
    meta = load_master(err)
    name2code = {v[0].replace(" ", ""): k for k, v in meta.items()}
    kis = KIS()
    base = daily_full(kis, "005930", today)
    base_date = base[-1]["date"] if base else None
    out = {"date": today, "generated_at": now().strftime("%Y-%m-%d %H:%M:%S"), "base_date": base_date,
           "basis": {"usual_leaders": (f"구성종목 중 20거래일 평균 거래대금 상위 {N_USUAL}(동률 시 시가총액), 보통주만, "
                                f"평균 {MIN_USUAL_VALUE_EOK:.0f}억원 미만 제외, {MIN_USUAL_COUNT}종목 미만이면 비움(섹터 3 후보 제외)"),
                     "prev_leaders": f"상승 종목 중 전일 거래대금 상위 2 + 전일 상승률 1위(전일 거래대금 {MIN_PREV_VALUE_EOK:.0f}억원 이상)",
                     "theme_chg_kis": "구성종목 전일 등락률 단순평균(KIS 일봉)"}}
    out["indices"] = indices(kis, today)
    out["peers"] = peers(kis, today, meta)
    try:
        themes, members, raw = capture_themes(name2code)
    except Exception as e:
        err(f"테마 수집 실패: {e}")
        themes, members, raw = [], {}, {}
    cache, selected = {}, []
    prefetch([c for t in select_themes(themes, None) for c in members.get(t["name"], [])], kis, meta, cache, base_date, today)
    for t in select_themes(themes, None):
        info = enrich_theme(t["name"], members.get(t["name"], []), kis, meta, cache, base_date, today)
        if t["sign"] and info["chg_kis_avg"] is not None and (info["chg_kis_avg"] > 0) != (t["sign"] > 0):
            LOG["notes"].append(f"부호 불일치: {t['name']} 한국경제TV {t['sign']:+d} vs KIS 평균 {info['chg_kis_avg']}")
        selected.append(dict({k: t[k] for k in ("name", "chg", "up", "down", "sign_basis")},
                             direction="up" if t["sign"] > 0 else "down", **info))
    out["themes"] = {"source": THEME_URL, "count": len(themes),
                     "list": [{k: t[k] for k in ("name", "chg", "up", "down", "sign_basis")} for t in themes],
                     "selected": selected, "main_theme": main_theme(selected, LOG["notes"]), "raw_members": raw}
    out["macro_probe"] = macro_probe(kis, today)
    out["dart_dozen"] = dart_recent(today)
    out.update(LOG)
    path = os.path.join(ROOT, "data", "premarket", f"{today}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"저장 {path}: 테마 {len(themes)}개, 선택 {len(selected)}개, 오류 {len(LOG['errors'])}건")


if __name__ == "__main__":
    main()
