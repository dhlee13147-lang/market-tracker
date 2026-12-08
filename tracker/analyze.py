#!/usr/bin/env python3
"""장 초반 추적 사후 분석 — 1분봉으로 09:03 포착 종목 전체의 지표·수익률을 일별 데이터로 만든다.
실행: python tracker/analyze.py --date 20261130   (main.py가 10:10 이후 자동 호출, 과거 날짜 재처리도 가능)
입력: results/YYYYMMDD.json (wowtv_raw 또는 candidates, sector, theme)
출력:
  data/stocks/YYYYMMDD.csv     종목별 9개 지표·점수·진입 시각별 수익률·최대 상승/하락
  data/indicator_returns.csv   날짜 × 지표 × 구간별 평균 수익률·승률 (일별 누적, 같은 날짜는 덮어씀)
  data/entry_timing.csv        날짜 × 그룹 × 진입 시각별 수익률 (09:03/05/08/10, 09:08 확인 진입)
  data/minute/YYYYMMDD.csv.gz  원천 1분봉
  results/YYYYMMDD.json 의 "analysis" 요약
수익률 기준: 매수 = 진입 시각 hh:mm:00 가격(직전 1분봉 종가), 매도 = 10:10:00 가격. 수수료·세금 미반영.
"""
import argparse
import csv
import datetime as dt
import gzip
import json
import os
import re
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kisapi import KIS, load_master, parallel_map   # noqa: E402
from scoring import (INDICATORS, features, kind_of, price_at, score_all,   # noqa: E402
                     snapshot_from_bars, theme_match)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
ENTRIES = ["0903", "0905", "0908", "0910"]
EXIT = "1010"
TOP_N = 10

# 지표별 고정 구간(일별 비교가 가능하도록 날마다 같은 경계 사용)
BUCKETS = {
    "chg": [(None, 0, "<0"), (0, 2, "0~2"), (2, 4, "2~4"), (4, 7, "4~7"), (7, None, "7+")],
    "vs_open": [(None, -1, "<-1"), (-1, 0, "-1~0"), (0, 1, "0~1"), (1, 3, "1~3"), (3, None, "3+")],
    "range_pos": [(None, 0.25, "0~0.25"), (0.25, 0.5, "0.25~0.5"), (0.5, 0.75, "0.5~0.75"), (0.75, None, "0.75~1")],
    "rel_vol": [(None, 1, "<1"), (1, 3, "1~3"), (3, 10, "3~10"), (10, None, "10+")],
    "value": [(None, 1, "<1억"), (1, 5, "1~5억"), (5, 20, "5~20억"), (20, None, "20억+")],
    "gap": [(None, -1, "<-1"), (-1, 1, "-1~1"), (1, 3, "1~3"), (3, 6, "3~6"), (6, None, "6+")],
    "n_tabs": [(None, 2, "1"), (2, 3, "2"), (3, None, "3+")],
    "theme": [(None, 1, "0"), (1, None, "1")],
}
STOCK_COLS = (["date", "group", "code", "name", "tabs", "industry", "prev_close", "avg_vol20"]
              + [k for k, _ in INDICATORS]
              + ["score", "rank", "eligible", "top10", "live_score", "live_rank", "sent"]
              + [f"p{t}" for t in ENTRIES] + [f"p{EXIT}"]
              + [f"ret{t}" for t in ENTRIES]
              + ["max_up", "max_up_time", "max_down", "max_down_time", "bars", "note"])


def _ret(a, b):
    return round((b / a - 1) * 100, 4) if a and b else None


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(st.mean(xs), 4) if xs else None


def _median(xs):
    xs = [x for x in xs if x is not None]
    return round(st.median(xs), 4) if xs else None


def _win(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(1 for x in xs if x > 0) / len(xs) * 100, 2) if xs else None


def _bucket(key, v):
    if v is None:
        return None
    for lo, hi, label in BUCKETS[key]:
        if (lo is None or v >= lo) and (hi is None or v < hi):
            return label
    return None


# ---------- 후보 목록 ----------
def candidates_from_state(state):
    """live 실행이면 state['candidates'], 과거 결과면 wowtv_raw에서 재구성 → {code: {name, tabs, live}}"""
    out = {}
    if state.get("candidates"):
        for c in state["candidates"]:
            out[c["code"]] = {"name": c.get("name"), "tabs": list(c.get("tabs", [])),
                              "live": {"score": c.get("score"), "rank": c.get("rank"), "sent": c.get("sent", False)}}
        return out
    sent = {c["code"] for c in state.get("captured", [])}
    for key, rows in (state.get("wowtv_raw") or {}).items():
        parts = key.split("/")
        tab = parts[1] if len(parts) > 1 else key
        for cells in rows:
            code = next((re.search(r"\b(\d{6})\b", c).group(1) for c in cells if re.search(r"\b\d{6}\b", c)), None)
            if not code:
                continue
            d = out.setdefault(code, {"name": cells[0] if cells else None, "tabs": [],
                                      "live": {"score": None, "rank": None, "sent": code in sent}})
            if tab not in d["tabs"]:
                d["tabs"].append(tab)
    return out


# ---------- 하루 분석 ----------
def build_day(date, state, kis, meta, log=print):
    cands = candidates_from_state(state)
    sector = {s["code"]: s for s in state.get("sector", [])}
    theme = state.get("theme") or {}
    codes = list(dict.fromkeys(list(sector) + list(cands)))

    def one(code):   # 종목 1개: 일봉·1분봉(·업종) 조회 → 지표·수익률 (6개 스레드 동시 실행)
        is_sec = code in sector
        c = cands.get(code, {"name": None, "tabs": [], "live": {}})
        mname, group = meta.get(code, (None, ""))
        name = mname or c.get("name") or (sector.get(code) or {}).get("name") or code
        r = {"date": date, "group": "섹터" if is_sec else "포착", "code": code, "name": name,
             "kind": kind_of(mname or name, group), "tabs": "·".join(c["tabs"]), "industry": "", "note": ""}
        if is_sec and c["tabs"]:
            r["group"] = "섹터·포착"
        try:
            daily = kis.daily(code, date)
            r["prev_close"] = daily[-1][1] if daily else None
            vols = [v for _, _, v in daily[-20:]]
            r["avg_vol20"] = round(st.mean(vols), 1) if vols else None
        except Exception as e:
            r["prev_close"], r["avg_vol20"], r["note"] = None, None, f"일봉 실패: {e}"[:80]
        try:
            bars = kis.minute(code, date, EXIT + "00")
        except Exception as e:
            bars, r["note"] = [], (r["note"] + f" 분봉 실패: {e}")[:120]
        r["bars"] = len(bars)
        mrows = [[code, b["t"], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bars]
        if theme.get("keywords"):
            try:
                r["industry"] = kis.quote(code).get("industry", "")
            except Exception:
                pass
        snap = snapshot_from_bars(bars, "0903")
        if snap and r["prev_close"]:
            r["f"] = features(snap["price"], snap["open"], snap["high"], snap["low"], snap["vol"], snap["value"],
                              r["prev_close"], r["avg_vol20"], len(c["tabs"]),
                              theme_match(code, name, r["industry"], theme), r["kind"])
        else:
            r["f"] = {k: None for k, _ in INDICATORS}
            r["f"].update({"n_tabs": len(c["tabs"]), "kind": r["kind"], "theme": 0})
            r["note"] = (r["note"] + " 09:03 이전 분봉 없음").strip()
        p = {t: price_at(bars, t) for t in ENTRIES + [EXIT]}
        for t in ENTRIES + [EXIT]:
            r[f"p{t}"] = p[t]
        for t in ENTRIES:
            r[f"ret{t}"] = _ret(p[t], p[EXIT])
        win = [b for b in bars if "0903" <= b["t"] < EXIT]
        if win and p["0903"]:
            hi = max(win, key=lambda b: b["h"] or b["c"])
            lo = min(win, key=lambda b: b["l"] or b["c"])
            r["max_up"], r["max_up_time"] = _ret(p["0903"], hi["h"] or hi["c"]), hi["t"]
            r["max_down"], r["max_down_time"] = _ret(p["0903"], lo["l"] or lo["c"]), lo["t"]
        r["live_score"], r["live_rank"], r["sent"] = c["live"].get("score"), c["live"].get("rank"), c["live"].get("sent")
        return r, mrows

    out = parallel_map(one, codes)
    rows = [r for r, _ in out]
    minute_rows = [m for _, ms in out for m in ms]
    # 점수(포착 종목만, 분봉 기준 재계산 → 날짜 간 일관된 비교용)
    cap = [r for r in rows if r["group"] != "섹터"]
    score_all(cap)
    for r in rows:
        r.setdefault("score", None)
        r.setdefault("rank", None)
        r.setdefault("eligible", None)
        # 상위10 = 09:05에 실제로 발송한 종목(재채점 순위가 아님). 발송 기록이 없는 과거 날짜만 재계산 순위 사용
        r["top10"] = bool(r.get("sent")) if state.get("candidates") else bool(r["rank"] and r["rank"] <= TOP_N)
        for k, _ in INDICATORS:
            r[k] = r["f"].get(k)
    log(f"분석 {date}: 종목 {len(rows)}개(포착 {len(cap)}), 분봉 {len(minute_rows)}건")
    return rows, minute_rows


# ---------- 집계 ----------
def indicator_table(date, rows):
    cap = [r for r in rows if r["group"] != "섹터" and r.get("ret0903") is not None]
    out = []

    def add(ind, bucket, grp):
        rets = [r["ret0903"] for r in grp]
        out.append({"date": date, "indicator": ind, "bucket": bucket, "n": len(grp),
                    "avg_ret": _mean(rets), "median_ret": _median(rets), "win_rate": _win(rets),
                    "avg_max_up": _mean([r.get("max_up") for r in grp]),
                    "avg_max_down": _mean([r.get("max_down") for r in grp])})

    add("전체", "포착 전체", cap)
    for key, _ in INDICATORS:
        if key == "kind":
            labels = ["주식", "ETF", "레버리지", "인버스"]
            groups = {lb: [r for r in cap if r["kind"] == lb] for lb in labels}
        else:
            labels = [b[2] for b in BUCKETS[key]]
            groups = {lb: [r for r in cap if _bucket(key, r.get(key)) == lb] for lb in labels}
        for lb in labels:
            if groups[lb]:
                add(key, lb, groups[lb])
    ranked = [r for r in cap if r.get("rank")]
    for lb, cond in (("상위10", lambda k: k <= 10), ("11~30위", lambda k: 10 < k <= 30), ("31위 이하", lambda k: k > 30)):
        g = [r for r in ranked if cond(r["rank"])]
        if g:
            add("score", lb, g)
    return out


def entry_table(date, rows):
    groups = {"포착 전체": [r for r in rows if r["group"] != "섹터"],
              "점수 상위10": [r for r in rows if r.get("top10")],
              "섹터": [r for r in rows if r["group"].startswith("섹터")]}
    out = []
    for g, rs in groups.items():
        for t in ENTRIES:
            rets = [r.get(f"ret{t}") for r in rs if r.get(f"ret{t}") is not None]
            out.append({"date": date, "group": g, "entry": t[:2] + ":" + t[2:], "n": len(rets),
                        "avg_ret": _mean(rets), "median_ret": _median(rets), "win_rate": _win(rets)})
        # 09:03~09:08 5분 지켜본 뒤 09:03보다 올라 있을 때만 09:08 진입
        conf = [r["ret0908"] for r in rs if r.get("ret0908") is not None and r.get("p0908") and r.get("p0903")
                and r["p0908"] > r["p0903"]]
        out.append({"date": date, "group": g, "entry": "09:08 확인진입", "n": len(conf),
                    "avg_ret": _mean(conf), "median_ret": _median(conf), "win_rate": _win(conf)})
    return out


def upsert_csv(path, rows, cols, date):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = []
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            old = [r for r in csv.DictReader(f) if r.get("date") != date]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in old + rows:
            w.writerow({k: r.get(k) for k in cols})


def write_outputs(date, rows, minute_rows):
    os.makedirs(os.path.join(DATA, "stocks"), exist_ok=True)
    with open(os.path.join(DATA, "stocks", f"{date}.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=STOCK_COLS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: (r["group"] == "포착", r["rank"] or 9999)):
            w.writerow({k: r.get(k) for k in STOCK_COLS})
    os.makedirs(os.path.join(DATA, "minute"), exist_ok=True)
    with gzip.open(os.path.join(DATA, "minute", f"{date}.csv.gz"), "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "t", "o", "h", "l", "c", "v"])
        w.writerows(minute_rows)
    ind = indicator_table(date, rows)
    ent = entry_table(date, rows)
    upsert_csv(os.path.join(DATA, "indicator_returns.csv"), ind,
               ["date", "indicator", "bucket", "n", "avg_ret", "median_ret", "win_rate", "avg_max_up", "avg_max_down"], date)
    upsert_csv(os.path.join(DATA, "entry_timing.csv"), ent,
               ["date", "group", "entry", "n", "avg_ret", "median_ret", "win_rate"], date)
    top = [r for r in rows if r.get("top10")]
    allc = [r for r in rows if r["group"] != "섹터"]
    return {
        "basis": "매수 hh:mm:00 가격(직전 1분봉 종가) → 10:10:00 가격, 수수료·세금 미반영",
        "n_candidates": len(allc), "n_with_bars": sum(1 for r in allc if r.get("ret0903") is not None),
        "avg_ret_all": _mean([r.get("ret0903") for r in allc]), "win_rate_all": _win([r.get("ret0903") for r in allc]),
        "avg_ret_top10": _mean([r.get("ret0903") for r in top]), "win_rate_top10": _win([r.get("ret0903") for r in top]),
        "top10": [{"code": r["code"], "name": r["name"], "score": r["score"], "ret0903": r.get("ret0903")}
                  for r in sorted(top, key=lambda r: r.get("live_rank") or r["rank"] or 999)],
        "entry_timing": ent, "indicator_returns": ind,
    }


def run(date, kis=None, meta=None, log=print):
    path = os.path.join(ROOT, "results", f"{date}.json")
    with open(path, encoding="utf-8") as f:
        state = json.load(f)
    kis = kis or KIS()
    meta = meta if meta is not None else load_master(log)
    rows, minute_rows = build_day(date, state, kis, meta, log)
    summary = write_outputs(date, rows, minute_rows)
    summary["generated_at"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    with open(path, encoding="utf-8") as f:   # main.py가 그사이 저장했을 수 있으니 다시 읽고 analysis만 갱신
        state = json.load(f)
    state["analysis"] = summary
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d"))
    a = ap.parse_args()
    for d in re.split(r"[,\s]+", a.date.strip()):
        if d:
            s = run(d)
            print(json.dumps({k: s[k] for k in ("n_candidates", "n_with_bars", "avg_ret_all", "avg_ret_top10")},
                             ensure_ascii=False))
