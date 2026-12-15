#!/usr/bin/env python3
"""모의매매 규칙 (주문 기능 없음)
규칙: 점수 상위 10종목(주식만, 09:05 전일 대비 8% 미만)이 09:05~09:49에 전일 종가 -2%에 닿으면
      신호로 보고, 다음 1분부터 09:50 전까지 전일 종가 -2% 이하에서만 종목당 20만원 매수(먼저 체결된 순, 하루 최대 5종목) → +3% 익절 / -2% 손절 / 10:10 정리
      매수가는 -2%를 넘지 않는다: 1분봉 시가가 지정가(전일 종가 -2%, 호가 단위 내림) 이하면 시가,
      높으면 지정가에 닿을 때 지정가로 체결. 다시 닿지 않으면 매수하지 않는다.
      체결된 1분의 고가는 체결 전 가격일 수 있어 익절 판정에 쓰지 않고 종가만 쓴다(보수적).
      한 종목도 닿지 않으면 관망. 같은 1분 안에 익절가·손절가가 모두 닿으면 손절로 본다(보수적).
비교 방식 "신호 즉시 매수" = 같은 신호에서 다음 1분 시가에 가격과 상관없이 매수(simulate_now). 매도 규칙은 같다.
main.py(실시간 알림)와 사후 기록이 같은 함수(simulate)를 쓴다.
사후 기록: 저장된 results/·data/stocks/·data/minute/ 전체 날짜로 매번 다시 계산한다(KIS 호출 없음).
  data/trades.csv           방식별 매매 1건 = 1행
  data/strategy_daily.csv   날짜 × 방식 성적
  data/report/YYYYMMDD.md   노션 리포트 09번에 그대로 붙이는 본문
실행: python tracker/strategy.py            (전체 날짜 재계산)
"""
import csv
import glob
import gzip
import json
import math
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUDGET, MAX_POS = 200_000, 5
DIP, TP, SL, MAX_CHG = 2.0, 3.0, 2.0, 8.0
BUY_FROM, BUY_UNTIL, EXIT = "0905", "0950", "1010"
MAIN, ALT = "-2% 매수(주 전략)", "신호 즉시 매수(비교)"   # 두 방식을 나란히 기록해 비교한다
BASE, RANGE5 = "09:05 전부 매수(비교)", "09:05 변동폭 상위 5(비교)"
TRADE_COLS = ["date", "strategy", "code", "name", "tabs", "score", "prev_close", "entry_t", "entry", "qty", "cost", "exit_t",
              "exit", "result", "ret", "pnl", "max_up", "max_up_t", "max_down", "hit3", "ret1010"]
DAILY_COLS = ["date", "strategy", "n", "win", "tp", "plus", "minus", "sl", "hit3", "avg_ret", "cost", "pnl"]


def tick(p):
    for lim, t in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return t
    return 1000


def tp_price(e):
    p = e * (1 + TP / 100)
    t = tick(p)
    return int(math.ceil(round(p / t, 6)) * t)


def sl_price(e):
    p = e * (1 - SL / 100)
    t = tick(p)
    return int(math.floor(round(p / t, 6)) * t)


def dip_price(pc):
    p = pc * (1 - DIP / 100)
    t = tick(p)
    return int(math.floor(round(p / t, 6)) * t)


def watchable(c, bars):
    """후보 조건: 주식, 전일 종가 있음, 09:05 직전 가격이 전일 대비 8% 미만"""
    b5 = [b for b in bars if b["t"] < BUY_FROM and b["c"]]
    return bool(c.get("kind") == "주식" and c.get("prev_close") and b5
                and (b5[-1]["c"] / c["prev_close"] - 1) * 100 < MAX_CHG)


def trade_from(c, bars, i, entry, strategy, cutoff, midbar=False):
    """bars[i]부터 보유. cutoff(HHMM) 이전에 끝난 봉까지만 판정한다.
    midbar=True: bars[i] 도중에 체결 → 그 봉의 고가는 체결 전일 수 있어 체결가·종가 중 높은 값으로 본다."""
    e, held = entry, [b for b in bars[i:] if b["t"] < min(cutoff, EXIT)]
    qty = int(BUDGET // e)   # 20만원 한도 안에서 살 수 있는 주식 수. 0주면 매수하지 않는다(None)
    if qty < 1:
        return None
    if midbar and held:
        held[0] = dict(held[0], h=max(e, held[0]["c"]))
    t = {"strategy": strategy, "code": c["code"], "name": c["name"], "tabs": "·".join(c.get("tabs") or []),
         "score": c.get("score"), "prev_close": c["prev_close"], "entry_t": bars[i]["t"], "entry": e,
         "qty": qty, "cost": qty * e, "result": "보유", "exit_t": None, "exit": None, "ret": None, "pnl": None}
    sl, tp = sl_price(e), tp_price(e)
    for k, b in enumerate(held):
        if b["l"] <= e * (1 - SL / 100):
            # 손절가(호가 단위 내림)에 매도. 봉 시가가 이미 손절가보다 낮으면(갭 하락) 시가에 매도
            px = sl if k == 0 else min(b["o"], sl)
            t.update(result="손절", exit_t=b["t"], exit=px)
            break
        if b["h"] >= e * (1 + TP / 100):
            t.update(result="익절", exit_t=b["t"], exit=tp)
            break
    last = held[-1]["c"] if held else e
    if t["result"] == "보유" and cutoff >= EXIT:
        t.update(result="정리", exit_t=EXIT, exit=last)
    if t["exit"] is not None:
        # 수익률·손익은 실제 매도가와 실제 주식 수로 계산한다
        t["ret"] = round((t["exit"] / e - 1) * 100, 4)
        t["pnl"] = int(round(qty * (t["exit"] - e)))
    hi = max(held, key=lambda b: b["h"]) if held else None
    t["max_up"] = round((hi["h"] / e - 1) * 100, 4) if hi else 0.0
    t["max_up_t"] = hi["t"] if hi else None
    t["max_down"] = round((min(b["l"] for b in held) / e - 1) * 100, 4) if held else 0.0
    t["hit3"] = t["max_up"] >= TP
    t["ret1010"] = round((last / e - 1) * 100, 4)
    t["last"] = last
    return t


def simulate(cands, bars_by_code, cutoff="1010"):
    """주 전략 매매 목록. cutoff = 현재 진행 중인 분(HHMM). 그 이전에 끝난 봉으로만 체결을 판정한다.
    신호(-2% 도달) 다음 봉부터 전일 종가 -2% 이하에서만 매수한다(시가가 그 이하면 시가, 높으면 지정가).
    20만원 한도 안에서 1주 단위로 산다(수량 = 20만원 ÷ 매수가, 내림). 1주 가격이 20만원을 넘으면 매수하지 않는다."""
    out = []
    for c in cands:
        bars = [b for b in bars_by_code.get(c["code"], []) if b["t"] < EXIT and b["c"]]
        if not watchable(c, bars):
            continue
        limit, signal = dip_price(c["prev_close"]), False
        for i, b in enumerate(bars):
            if b["t"] < BUY_FROM or b["l"] > limit:
                continue
            if not signal:   # 처음 닿은 1분은 신호로만 쓴다
                signal = True
                continue
            if b["t"] < min(cutoff, BUY_UNTIL):
                t = trade_from(c, bars, i, min(b["o"], limit), MAIN, cutoff, midbar=b["o"] > limit)
                if t:
                    out.append(t)
            break
    out.sort(key=lambda t: (t["entry_t"], -(t["score"] or 0)))
    return out[:MAX_POS]


def simulate_now(cands, bars_by_code):
    """비교 방식: -2%에 닿으면 다음 1분 시가에 바로 매수(-2%보다 비싸도 매수). 사후 기록 전용"""
    out = []
    for c in cands:
        bars = [b for b in bars_by_code.get(c["code"], []) if b["t"] < EXIT and b["c"]]
        if not watchable(c, bars):
            continue
        line = c["prev_close"] * (1 - DIP / 100)
        for i, b in enumerate(bars):
            if b["t"] < BUY_FROM or b["l"] > line:
                continue
            if i + 1 < len(bars) and bars[i + 1]["t"] < BUY_UNTIL:
                t = trade_from(c, bars, i + 1, bars[i + 1]["o"], ALT, EXIT)
                if t:
                    out.append(t)
            break
    out.sort(key=lambda t: (t["entry_t"], -(t["score"] or 0)))
    return out[:MAX_POS]


def compare(cands, bars_by_code):
    """비교 방식: 같은 후보를 09:05에 전부 / 5분 변동폭 상위 5개만 매수(매도 규칙 동일)"""
    base, rng = [], {}
    for c in cands:
        bars = [b for b in bars_by_code.get(c["code"], []) if b["t"] < EXIT and b["c"]]
        i = next((i for i, b in enumerate(bars) if b["t"] >= BUY_FROM), None)
        if not watchable(c, bars) or i is None:
            continue
        b5 = bars[:i]
        t = trade_from(c, bars, i, b5[-1]["c"], BASE, EXIT)
        if not t:
            continue
        base.append(t)
        rng[c["code"]] = max(b["h"] for b in b5) / min(b["l"] for b in b5)
    top = sorted(base, key=lambda t: -rng[t["code"]])[:MAX_POS]
    return base + [dict(t, strategy=RANGE5) for t in top]


def stats(ts):
    n = len(ts)
    d = {"n": n, "win": sum(t["ret"] > 0 for t in ts), "tp": sum(t["result"] == "익절" for t in ts),
         "plus": sum(t["result"] == "정리" and t["ret"] > 0 for t in ts),
         "minus": sum(t["result"] == "정리" and t["ret"] <= 0 for t in ts), "sl": sum(t["result"] == "손절" for t in ts),
         "hit3": sum(bool(t["hit3"]) for t in ts), "avg_ret": round(sum(t["ret"] for t in ts) / n, 4) if n else None,
         "pnl": sum(t["pnl"] for t in ts), "cost": sum(t.get("cost") or t["qty"] * t["entry"] for t in ts)}
    return d


# ---------------- 저장된 데이터 읽기 ----------------
def load_day(date):
    """(state, 후보 목록, 1분봉). 자료가 없으면 None"""
    p = [os.path.join(ROOT, *x) for x in (("results", f"{date}.json"), ("data", "stocks", f"{date}.csv"),
                                         ("data", "minute", f"{date}.csv.gz"))]
    if not all(os.path.exists(x) for x in p):
        return None
    with open(p[0], encoding="utf-8") as f:
        state = json.load(f)
    if not state.get("candidates"):
        return None
    with open(p[1], encoding="utf-8-sig") as f:
        pc = {r["code"]: float(r["prev_close"]) for r in csv.DictReader(f) if r.get("prev_close")}
    bars = {}
    with gzip.open(p[2], "rt", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            bars.setdefault(r["code"], []).append({"t": r["t"], **{k: int(float(r[k])) for k in "ohlcv"}})
    for v in bars.values():
        v.sort(key=lambda b: b["t"])
    cands = [dict(c, prev_close=pc.get(c["code"])) for c in state["candidates"] if c.get("sent")]
    return state, cands, bars


# ---------------- 노션 본문 ----------------
def _s(x):
    return "" if x is None else f"{x:+.2f}"


def _w(x):
    return f"{x:+,.0f}" if x else "0"


def _hm(t):
    return f"{t[:2]}:{t[2:]}" if t else ""


def _md(d):
    return f"{int(d[4:6])}/{int(d[6:])}"


def _pct(a, n):
    return f"{a / n * 100:.2f}" if n else ""


def _result(t):
    return {"익절": "3% 익절", "손절": "-2% 손절"}.get(t["result"], "10:10 플러스" if (t["ret"] or 0) > 0 else "10:10 마이너스")


def _stat_row(label, ts):
    s = stats(ts)
    n = s["n"]
    return (f"| {label} | {n} | {_pct(s['win'], n)} | {_pct(s['tp'], n)} | {_pct(s['plus'], n)} | {_pct(s['minus'], n)} | "
            f"{_pct(s['sl'], n)} | {_s(s['avg_ret'])} |")


STAT_HEAD = ["| {} | 매수(건) | 승률(%) | 3% 익절(%) | 10:10 플러스(%) | 10:10 마이너스(%) | -2% 손절(%) | 건당 평균(%) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]


def report(date, trades, days, day_data):
    """trades: 모든 날짜·방식 매매(해당 날짜까지), days: 기록 날짜 목록"""
    state, cands, bars = day_data
    main = [t for t in trades if t["strategy"] == MAIN]
    today = [t for t in main if t["date"] == date]
    alt = [t for t in trades if t["strategy"] == ALT]
    alt_today = [t for t in alt if t["date"] == date]
    st, cum, ast, acum = stats(today), stats(main), stats(alt_today), stats(alt)
    head = (f"오늘 {st['n']}종목 {st['cost']:,.0f}원 매수, 익절 {st['tp']} · 10:10 정리 {st['plus'] + st['minus']} · 손절 {st['sl']} → "
            f"손익 <b>{_w(st['pnl'])}원</b>") if today else "오늘은 -2% 이하로 매수한 종목이 없어 <b>관망</b>했습니다"
    L = ["### 09 모의매매 결과 (전일 종가 -2% 매수, 종목당 20만원 한도)", "", '<callout icon="📌">',
         f"{head}<br />누적 {len(days)}거래일 {cum['n']}건, 승률 <b>{_pct(cum['win'], cum['n']) or '-'}%</b>, "
         f"건당 평균 {_s(cum['avg_ret']) or '-'}%, 누적 손익 <b>{_w(cum['pnl'])}원</b><br />비교(신호 즉시 매수): 오늘 {ast['n']}건 {_w(ast['pnl'])}원, "
         f"누적 {acum['n']}건, 승률 {_pct(acum['win'], acum['n']) or '-'}%, 건당 평균 {_s(acum['avg_ret']) or '-'}%, "
         f"누적 손익 {_w(acum['pnl'])}원", "</callout>", ""]
    if today or alt_today:
        L += ["#### 오늘 매매", "",
              "| 종목 | 방식 | 기법 | 점수 | 매수 | 매수가(원) | 전일 대비(%) | 수량(주) | 매수 금액(원) | 익절가(원) | 손절가(원) | 매도 | 매도가(원) | 결과 | 수익률(%) | 손익(원) | 최고 상승(%) | 최저 하락(%) |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for t in sorted(today + alt_today, key=lambda t: (t["code"], t["strategy"] != MAIN)):
            L.append(f"| {t['name']} | {'-2% 이하 매수' if t['strategy'] == MAIN else '즉시 매수'} | {t['tabs']} | {t['score']:.2f} | "
                     f"{_hm(t['entry_t'])} | {t['entry']:,.0f} | {_s((t['entry'] / t['prev_close'] - 1) * 100)} | "
                     f"{t['qty']:,} | {t['qty'] * t['entry']:,.0f} | {tp_price(t['entry']):,} | {sl_price(t['entry']):,} | "
                     f"{_hm(t['exit_t'])} | {t['exit']:,.0f} | {_result(t)} | {_s(t['ret'])} | {_w(t['pnl'])} | "
                     f"{_s(t['max_up'])} ({_hm(t['max_up_t'])}) | {_s(t['max_down'])} |")
        L.append("")
    L += ["#### 방식별 비교", "", STAT_HEAD[0].format("방식"), STAT_HEAD[1]]
    for s in (MAIN, ALT, BASE, RANGE5):
        L.append(_stat_row(f"오늘 · {s}", [t for t in trades if t["strategy"] == s and t["date"] == date]))
    for s in (MAIN, ALT, BASE, RANGE5):
        x = _stat_row(f"누적 · {s}", [t for t in trades if t["strategy"] == s])
        L.append(x.replace(f"누적 · {s}", f"<b>누적 · {s}</b>") if s == MAIN else x)
    L += ["", "승률 = 3% 익절 + 10:10 플러스 정리. 손절하지 않아도 10:10에 손실이면 패배로 셉니다.", "",
          "#### 날짜별 손익 (최근 10거래일)", "",
          "| 날짜 | 매수(건) | 익절(건) | 10:10 정리(건) | 손절(건) | 하루 손익(원) | 누적 손익(원) | 즉시 매수 하루(원) | 즉시 매수 누적(원) | 전부 매수 시 건당(%) |",
          "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    run, arun, rows = 0, 0, []
    for d in days:
        s = stats([t for t in main if t["date"] == d])
        b = stats([t for t in trades if t["strategy"] == BASE and t["date"] == d])
        a = stats([t for t in alt if t["date"] == d])
        run, arun = run + s["pnl"], arun + a["pnl"]
        rows.append(f"| {_md(d)} | {s['n'] or '관망'} | {s['tp']} | {s['plus'] + s['minus']} | {s['sl']} | {_w(s['pnl'])} | "
                    f"{_w(run)} | {_w(a['pnl'])} | {_w(arun)} | {_s(b['avg_ret'])} |")
    L += rows[-10:] + [""]
    bought = {t["code"] for t in today}
    L += ["#### 관망한 후보", "", "| 종목 | 기법 | 점수 | 장중 최저(전일 대비 %) | 09:05 이후 최고 상승(%) | 10:10(전일 대비 %) | 사유 |",
          "| --- | --- | --- | --- | --- | --- | --- |"]
    for c in sorted(cands, key=lambda c: -(c["score"] or 0)):
        if c["code"] in bought:
            continue
        bs = [b for b in bars.get(c["code"], []) if b["t"] < EXIT and b["c"]]
        a, b5 = [b for b in bs if b["t"] >= BUY_FROM], [b for b in bs if b["t"] < BUY_FROM]
        pc, lo, up, end = c["prev_close"], None, None, None
        if a and pc:
            lo, end = (min(b["l"] for b in a) / pc - 1) * 100, (a[-1]["c"] / pc - 1) * 100
            up = (max(b["h"] for b in a) / b5[-1]["c"] - 1) * 100 if b5 else None
        early = [b for b in a if b["t"] < BUY_UNTIL and pc and b["l"] <= pc * (1 - DIP / 100)]
        why = ("ETF류 제외" if c.get("kind") != "주식" else "시세 부족" if not (a and b5 and pc) else
               "8% 이상 급등 제외" if not watchable(c, bs) else
               "09:50 이후 도달" if lo <= -DIP and not early else "-2% 미도달" if lo > -DIP else
               "신호 후 -2% 이하 매수 기회 없음" if len(today) < MAX_POS else "최대 5종목 초과")
        L.append(f"| {c['name']} | {'·'.join(c.get('tabs') or [])} | {c['score']:.2f} | {_s(lo)} | {_s(up)} | {_s(end)} | {why} |")
    L += ["", "#### 누적 세부 (주 전략)", "", STAT_HEAD[0].format("구분"), STAT_HEAD[1]]
    for a, b in (("0905", "0915"), ("0915", "0930"), ("0930", "0950")):
        L.append(_stat_row(f"매수 {_hm(a)}\\~{_hm(b)}", [t for t in main if a <= t["entry_t"] < b]))
    for tab in sorted({x for t in main for x in t["tabs"].split("·") if x}):
        L.append(_stat_row(tab, [t for t in main if tab in t["tabs"].split("·")]))
    ticks = [k for k in state.get("ticks", []) if k.get("quotes")]
    sec = state.get("sector") or []
    if ticks and sec:
        f, z = ticks[0], ticks[-1]
        L += ["", "#### 오늘의 섹터 종목", "", f"| 종목 | {f['time']}(원) | {z['time']}(원) | 수익률(%) | 구간 최고(%) |",
              "| --- | --- | --- | --- | --- |"]
        for x in sec:
            p0, p1 = (k["quotes"].get(x["code"], {}).get("price") for k in (f, z))
            if p0 and p1:
                mx = max(k["quotes"][x["code"]]["price"] for k in ticks if x["code"] in k["quotes"])
                L.append(f"| {x['name']} | {p0:,} | {p1:,} | {_s((p1 / p0 - 1) * 100)} | {_s((mx / p0 - 1) * 100)} |")
            else:
                L.append(f"| {x['name']} |  |  | 시세 없음 |  |")
    L += ["", "<b>각주</b>", "",
          "- 규칙: 점수 상위 10종목(주식, 전일 대비 8% 미만)이 09:05\\~09:50에 전일 종가 -2%에 닿으면 신호, 다음 1분부터 -2% 이하에서만 종목당 20만원 한도로 매수(비싸면 사지 않음), "
          "하루 최대 5종목. +3% 익절, -2% 손절, 10:10 정리.",
          "- 비교(신호 즉시 매수): 같은 신호에서 다음 1분 시가에 -2%보다 비싸도 매수합니다. 매도 규칙은 같으며, 30건이 쌓일 때까지 두 방식을 함께 기록합니다.",
          "- 수량(주) = 20만원 ÷ 매수가(내림), 1주가 20만원을 넘는 종목은 사지 않습니다. 손익(원) = 수량 × (매도가 - 매수가), 수익률 = 매도가 ÷ 매수가 - 1. "
          "익절가는 매수가 +3%를 호가 단위로 올림, 손절가는 -2%를 호가 단위로 내림한 값이며 갭 하락이면 그 1분 시가에 매도합니다. "
          "같은 1분에 익절가와 손절가가 모두 닿으면 손절로 계산합니다. -2% 가격에 닿으면 전량 체결된 것으로 보며, 체결된 1분의 고가는 익절 판정에서 뺍니다.",
          f"- 누적은 {_md(days[0])}\\~{_md(date)} {len(days)}거래일입니다. 최고 상승과 최저 하락은 매도 뒤에도 10:10까지의 값입니다.",
          f"- 출처: [추적 결과](https://github.com/dhlee13147-lang/market-tracker/blob/main/results/{date}.json), "
          "[누적 데이터](https://github.com/dhlee13147-lang/market-tracker/tree/main/data) (KIS 1분봉, 한국경제TV 포착)",
          "- 실제 주문이 아닌 모의 기록이며 수수료·세금·슬리피지는 반영하지 않았습니다. 투자 권유가 아닙니다."]
    if state.get("errors") or state.get("notes"):
        L.append("- 실행 기록: " + " / ".join(map(str, (state.get("errors") or []) + (state.get("notes") or [])))[:300])
    return "\n".join(L) + "\n"


def _write(path, cols, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def rebuild(date=None):
    """저장된 모든 날짜를 다시 계산해 CSV를 쓰고, date(없으면 마지막 날) 리포트 본문을 만든다."""
    trades, daily, days, keep = [], [], [], None
    for p in sorted(glob.glob(os.path.join(ROOT, "data", "stocks", "*.csv"))):
        d = os.path.basename(p)[:8]
        x = load_day(d)
        if not x:
            continue
        days.append(d)
        ts = [dict(t, date=d) for t in simulate(x[1], x[2]) + simulate_now(x[1], x[2]) + compare(x[1], x[2])]
        trades += ts
        daily += [{"date": d, "strategy": s, **stats([t for t in ts if t["strategy"] == s])} for s in (MAIN, ALT, BASE, RANGE5)]
        if date in (None, d):
            keep = (d, x)
    _write(os.path.join(ROOT, "data", "trades.csv"), TRADE_COLS, trades)
    _write(os.path.join(ROOT, "data", "strategy_daily.csv"), DAILY_COLS, daily)
    if not keep:
        raise RuntimeError(f"{date} 저장 자료 없음")
    d, x = keep
    upto = [t for t in trades if t["date"] <= d]
    os.makedirs(os.path.join(ROOT, "data", "report"), exist_ok=True)
    with open(os.path.join(ROOT, "data", "report", f"{d}.md"), "w", encoding="utf-8") as f:
        f.write(report(d, upto, [k for k in days if k <= d], x))
    main = [t for t in upto if t["strategy"] == MAIN]
    return {"date": d, "days": len([k for k in days if k <= d]), "trades": [t for t in main if t["date"] == d],
            "today": stats([t for t in main if t["date"] == d]), "cum": stats(main),
            "today_alt": stats([t for t in upto if t["strategy"] == ALT and t["date"] == d]),
            "cum_alt": stats([t for t in upto if t["strategy"] == ALT]),
            "cum_base": stats([t for t in upto if t["strategy"] == BASE])}


if __name__ == "__main__":
    r = rebuild()
    print(json.dumps({k: r[k] for k in ("date", "days", "today", "cum", "today_alt", "cum_alt", "cum_base")}, ensure_ascii=False))
