#!/usr/bin/env python3
"""09:03 포착 종목 9개 지표 계산·점수화 (v0, 검증 전 가설 가중치)
지표는 모두 '09:03:00 시점에 알 수 있는 값'이다.
  1 chg        포착 시점 등락률(%)        = 현재가 / 전일 종가 - 1
  2 vs_open    시가 대비(%)                = 현재가 / 시가 - 1
  3 range_pos  당일 고저 범위 내 위치(0~1) = (현재가-저가)/(고가-저가), 고가=저가면 0.5
  4 rel_vol    상대 거래량(%)              = 09:03 누적 거래량 / 최근 20거래일 평균 일 거래량
  5 value      거래대금(억원)              = 09:03 누적 거래대금
  6 gap        시가 갭(%)                  = 시가 / 전일 종가 - 1
  7 n_tabs     중복 포착(개)               = 동시에 잡힌 한국경제TV 탭 수
  8 theme      장전 리포트 테마 일치(0/1)
  9 kind       상품 유형                   = 주식 / ETF / 레버리지 / 인버스
점수: 지표별 0~100점 → WEIGHTS 가중평균. 거래대금 MIN_VALUE_EOK 미만은 순위에서 제외(기록은 함).
"""
import re

INDICATORS = [
    ("chg", "포착 시점 등락률(%)"), ("vs_open", "시가 대비(%)"), ("range_pos", "고저 범위 위치(0~1)"),
    ("rel_vol", "상대 거래량(%)"), ("value", "거래대금(억원)"), ("gap", "시가 갭(%)"),
    ("n_tabs", "중복 포착(개 탭)"), ("theme", "테마 일치(0/1)"), ("kind", "상품 유형"),
]
WEIGHTS = {k: 1.0 for k, _ in INDICATORS}   # v0: 동일 가중. 데이터가 쌓이면 조정
MIN_VALUE_EOK = 1.0                           # 09:03 누적 거래대금 1억원 미만은 순위 제외
KIND_SCORE = {"주식": 100, "ETF": 60, "레버리지": 20, "인버스": 20}
ETF_BRANDS = ("KODEX", "TIGER", "KBSTAR", "RISE", "ACE", "SOL", "HANARO", "ARIRANG", "KOSEF", "PLUS",
              "KIWOOM", "1Q", "TIME", "WON", "BNK", "TREX", "FOCUS", "마이다스", "히어로즈", "VITA", "UNICORN", "DAISHIN343")
THEME_STOP = {"관련", "관련주", "소재", "부품", "장비", "소부장", "대형주", "업종", "섹터", "테마", "등", "및", "중심"}


def kind_of(name, group=""):
    n = (name or "").replace(" ", "").upper()
    etf = group in ("EF", "EN", "FE") or "ETN" in n or n.startswith(ETF_BRANDS)
    if not etf:
        return "주식"
    if "인버스" in n or "INVERSE" in n:
        return "인버스"
    if "레버리지" in n or "2X" in n or "LEVERAGE" in n:
        return "레버리지"
    return "ETF"


def theme_keywords(theme_names):
    kw = set()
    for t in theme_names:
        for tok in re.split(r"[·\s/(),\-]+", t):
            tok = tok.strip()
            if len(tok) >= 2 and tok not in THEME_STOP and not tok.isdigit():
                kw.add(tok)
    return sorted(kw)


def theme_match(code, name, industry, theme):
    """theme = {'codes': [...], 'keywords': [...]} (장전 리포트 06 오늘의 섹터에서 추출)"""
    if not theme:
        return 0
    if code in set(theme.get("codes", [])):
        return 1
    hay = f"{name or ''} {industry or ''}".upper()
    return int(any(k.upper() in hay for k in theme.get("keywords", [])))


# ---------- 지표 계산 ----------
def _pct(a, b):
    return round((a / b - 1) * 100, 4) if a and b else None


def features(price, open_, high, low, vol, value_won, prev_close, avg_vol20, n_tabs, theme, kind):
    rng = (high - low) if (high and low) else 0
    return {
        "chg": _pct(price, prev_close),
        "vs_open": _pct(price, open_),
        "range_pos": round((price - low) / rng, 4) if rng > 0 else (0.5 if price else None),
        "rel_vol": round(vol / avg_vol20 * 100, 4) if avg_vol20 else None,
        "value": round(value_won / 1e8, 4) if value_won is not None else None,
        "gap": _pct(open_, prev_close),
        "n_tabs": n_tabs, "theme": theme, "kind": kind,
    }


def price_at(bars, hhmm):
    """hhmm:00 시점 가격 = 그 직전 1분봉 종가(bar.t < hhmm 중 마지막). 09:00 이전이면 None"""
    prev = [b for b in bars if b["t"] < hhmm and b["c"]]
    return prev[-1]["c"] if prev else None


def snapshot_from_bars(bars, hhmm="0903"):
    """hhmm:00 시점까지의 1분봉으로 현재가·시가·고가·저가·누적거래량·거래대금(근사) 계산"""
    upto = [b for b in bars if b["t"] < hhmm and b["c"]]
    if not upto:
        return None
    return {"price": upto[-1]["c"], "open": upto[0]["o"] or upto[0]["c"],
            "high": max(b["h"] or b["c"] for b in upto), "low": min(b["l"] or b["c"] for b in upto),
            "vol": sum(b["v"] for b in upto), "value": sum(b["v"] * b["c"] for b in upto)}   # 거래대금 = Σ(분 거래량×분 종가) 근사


# ---------- 점수 ----------
def _tri(x, lo0, lo1, hi1, hi0):
    """lo0 이하 0 → lo1까지 상승 → hi1까지 100 → hi0에서 0"""
    if x is None:
        return 0.0
    if x <= lo0 or x >= hi0:
        return 0.0
    if x < lo1:
        return (x - lo0) / (lo1 - lo0) * 100
    if x <= hi1:
        return 100.0
    return (hi0 - x) / (hi0 - hi1) * 100


def _rank_pct(rows, key):
    vals = sorted(r["f"][key] for r in rows if r["f"].get(key) is not None)
    out = {}
    for r in rows:
        v = r["f"].get(key)
        if v is None or len(vals) < 2:
            out[id(r)] = 0.0 if v is None else 50.0
        else:
            below = sum(1 for x in vals if x < v)
            equal = sum(1 for x in vals if x == v)
            out[id(r)] = (below + (equal - 1) / 2) / (len(vals) - 1) * 100
    return out


def score_all(rows):
    """rows: [{'code','f':features,...}] → 각 행에 'sub'(지표별 점수), 'score', 'eligible', 'rank' 추가(제자리)"""
    rk_open, rk_vol, rk_val = _rank_pct(rows, "vs_open"), _rank_pct(rows, "rel_vol"), _rank_pct(rows, "value")
    for r in rows:
        f = r["f"]
        sub = {
            "chg": _tri(f["chg"], -3, 0, 3, 8),                 # 0~3% 만점, 8% 이상·-3% 이하 0점
            "vs_open": rk_open[id(r)],                           # 높을수록(백분위)
            "range_pos": (f["range_pos"] or 0) * 100,            # 고가 근처일수록
            "rel_vol": rk_vol[id(r)],                            # 높을수록(백분위)
            "value": rk_val[id(r)],                              # 높을수록(백분위)
            "gap": _tri(f["gap"], -4, -1, 2, 6),                 # -1~2% 만점, 6% 이상 0점
            "n_tabs": {0: 0, 1: 0, 2: 70}.get(f["n_tabs"] or 0, 100),
            "theme": 100.0 if f["theme"] else 0.0,
            "kind": KIND_SCORE.get(f["kind"], 60),
        }
        wsum = sum(WEIGHTS.values())
        r["sub"] = {k: round(v, 1) for k, v in sub.items()}
        r["score"] = round(sum(sub[k] * WEIGHTS[k] for k in sub) / wsum, 2)
        r["eligible"] = bool(f["chg"] is not None and (f["value"] or 0) >= MIN_VALUE_EOK)
    order = sorted([r for r in rows if r["eligible"]], key=lambda r: -r["score"])
    for i, r in enumerate(order, 1):
        r["rank"] = i
    for r in rows:
        r.setdefault("rank", None)
    return rows
