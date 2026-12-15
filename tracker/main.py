#!/usr/bin/env python3
"""장 초반 주가 추적 (GitHub Actions) v4 — 모의매매 알림 추가(주문 기능 없음)
- 08:45 KST 시작 → 노션 아침 리포트에서 '오늘의 섹터' 종목·테마 확보
- 09:03 한국경제TV 해외고수기법·매수유망패턴 포착 종목 전체 수집(이후 추가 없음)
- 09:03~09:05 포착 전체 KIS 시세·일봉 조회 → 9개 지표 점수 → 상위 10종목 선정(scoring.py)
- 09:05~10:10 5분 간격: 섹터 + 점수 상위 10종목(주식, 전일 대비 8% 미만)만 텔레그램 발송(나머지는 발송 없이 기록)
- 09:05~09:50 3초 간격: 상위 10종목 현재가 확인 → 전일 종가 -1.5% 접근·-2% 이하 매수 가능·반등 시 매수 보류 알림(모의)
- 09:05~10:10 1분 간격: 상위 10종목이 전일 종가 -2%에 닿은 뒤 -2% 이하에서만 매수로 기록, 이후 +3% 익절·-2% 손절·10:10 정리 알림(strategy.py)
- 10:10 이후: 포착 전체 1분봉 수집 → 종목별·지표별·진입시각별 수익률 데이터화(analyze.py)
- results/YYYYMMDD.json, data/ 저장(워크플로가 커밋) → Claude가 읽어 노션 일지로 정리
필요한 Secrets: KIS_APP_KEY, KIS_APP_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, NOTION_TOKEN
"""
import datetime as dt
import json
import os
import re
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze                                   # noqa: E402
import strategy                                  # noqa: E402
from kisapi import KIS, load_master, parallel_map  # noqa: E402
from scoring import features, kind_of, score_all, theme_keywords, theme_match   # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
FAST_SEC, FAST_MAX, NEAR = 3, 12, 1.5   # 현재가 감시 간격(초), 조회 실패가 많을 때 최대 간격(초), 접근 알림 기준(전일 종가 -%)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTION_PARENT = "424111d4-4844-813c-896a-dd21ca73fd33"
WOWTV_PAGES = [
    ("해외고수기법", "https://www.wowtv.co.kr/Finance/Trading/OverseasTechnique?menuSeq=571",
     ["니콜라스 이론", "윌리암오닐신고", "증권왕 로브단타", "사께다삼천"]),
    ("매수유망패턴", "https://www.wowtv.co.kr/Finance/Trading/BuyingProspects?menuSeq=569",
     ["급등패턴", "상승초기형", "바닥탈출 후 상승패턴"]),
]
CAPTURE_AT = (9, 3)
TICK_START, TICK_END, INTERVAL_MIN = (9, 5), (10, 10), 5
MAX_SECTOR, TOP_N = 9, 10   # 섹터: 업종 3개 × 최대 3종목
HOLIDAYS = {
    "2026-12-25", "2026-12-31",
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-05-13",
    "2027-07-19", "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11",
    "2027-12-27", "2027-12-31",
}
WEEKDAY_KO = "월화수목금토일"

now = lambda: dt.datetime.now(KST)
LOG = {"errors": [], "notes": []}


def err(msg):
    print("ERROR:", msg, flush=True)
    LOG["errors"].append(f"{now():%H:%M:%S} {msg}")


def sleep_until(h, m, s=0):
    t = now().replace(hour=h, minute=m, second=s, microsecond=0)
    while (left := (t - now()).total_seconds()) > 0:
        time.sleep(min(left, 30))


# ---------------- 종목 마스터(이름→코드) ----------------
def to_code(name, master):
    name = name.strip()
    if re.fullmatch(r"\d{6}", name):
        return name
    if name in master:
        return master[name]
    key = name.replace(" ", "")
    for n, c in master.items():
        if n.replace(" ", "") == key:
            return c
    return None


# ---------------- 노션: 오늘의 섹터 종목 ----------------
def notion_get(path, token):
    r = requests.get("https://api.notion.com/v1/" + path, timeout=30,
                     headers={"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28"})
    r.raise_for_status()
    return r.json()


def block_children(bid, token):
    out, cur = [], None
    while True:
        j = notion_get(f"blocks/{bid}/children?page_size=100" + (f"&start_cursor={cur}" if cur else ""), token)
        out += j["results"]
        if not j.get("has_more"):
            return out
        cur = j["next_cursor"]


def block_text(b):
    data = b.get(b["type"], {})
    rt = data.get("rich_text") or data.get("text") or []
    txt = "".join(x.get("plain_text", "") for x in rt) if isinstance(rt, list) else ""
    if b["type"] == "table_row":
        txt = " | ".join("".join(x.get("plain_text", "") for x in cell) for cell in data.get("cells", []))
    return txt


def notion_post(path, token, body):
    r = requests.post("https://api.notion.com/v1/" + path, json=body, timeout=30,
                      headers={"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28"})
    r.raise_for_status()
    return r.json()


def page_title(p):
    for v in p.get("properties", {}).values():
        if v.get("type") == "title":
            return "".join(x.get("plain_text", "") for x in v["title"]).strip()
    return ""


def find_today_page(title, token):
    """1) 장전 리포트 하위 목록에서 찾기 2) 실패하면 검색 API로 찾기 3) 그래도 없으면 진단 정보 기록"""
    try:
        for b in block_children(NOTION_PARENT, token):
            if b["type"] == "child_page" and b["child_page"]["title"].strip() == title:
                return b["id"]
    except Exception as e:
        err(f"노션 상위 페이지 읽기 실패: {e}")
    try:
        res = notion_post("search", token, {"query": title, "filter": {"value": "page", "property": "object"}})
        for p in res.get("results", []):
            if page_title(p) == title:
                return p["id"]
        me = notion_get("users/me", token)
        seen = notion_post("search", token, {"page_size": 10, "filter": {"value": "page", "property": "object"}})
        LOG["notes"].append("노션 진단: 통합 워크스페이스=" + str(me.get("bot", {}).get("workspace_name"))
                            + " / 접근 가능한 페이지 예시=" + ", ".join(page_title(p) for p in seen.get("results", []))[:200])
    except Exception as e:
        err(f"노션 검색 실패: {e}")
    return None


def sector_stocks(master):
    """오늘 장전 리포트에서 (섹터 종목 목록, 테마 정보 {'names','codes','keywords'})"""
    theme = {"names": [], "codes": [], "keywords": []}
    token = os.environ.get("NOTION_TOKEN")
    if not token:
        err("NOTION_TOKEN 없음 → 섹터 종목 생략")
        return [], theme
    d = now()
    title = f"{d:%Y.%m.%d}({WEEKDAY_KO[d.weekday()]}) 장전 리포트"
    try:
        page_id = find_today_page(title, token)
        if not page_id:
            LOG["notes"].append(f"오늘 리포트 없음 또는 접근 불가({title})")
            return [], theme
        lines, stack = [], [page_id]
        while stack:  # 하위 블록까지 펼쳐 읽기(콜아웃·토글 포함)
            for b in block_children(stack.pop(0), token):
                lines.append((b["type"], block_text(b)))
                if b.get("has_children") and b["type"] not in ("child_page", "child_database"):
                    stack.append(b["id"])
    except Exception as e:
        err(f"노션 읽기 실패: {e}")
        return [], theme
    # '06 오늘의 섹터' 구간: 업종 소제목(테마)·대장 이름·종목코드 수집
    names, sec_lines, on = [], [], False
    for typ, t in lines:
        if typ.startswith("heading") and "오늘의 섹터" in t:
            on = True
            continue
        if on and typ.startswith("heading") and re.match(r"0[7-9]", t.strip()):
            break
        if on:
            sec_lines.append(t)
            m = re.match(r"\s*\d\.\s*(.+)", t)
            if typ.startswith("heading") and m:
                theme["names"].append(m.group(1).strip())
            for seg in re.findall(r"(?:평소 대장|최근 대장)\s*:\s*([^/(]+)", t):
                names += [x.strip() for x in seg.split(",") if x.strip()]
    theme["keywords"] = theme_keywords(theme["names"])
    theme["codes"] = list(dict.fromkeys(re.findall(r"\b\d{6}\b", " ".join(sec_lines))))
    # 1순위: 섹터별 '추적 대상: 005930, 000660' 줄(여러 줄이면 업종 순서대로 모두 합침)
    codes = []
    for _, t in lines:
        if "추적 대상" in t:
            codes += re.findall(r"\b\d{6}\b", t)
    if codes:
        codes = list(dict.fromkeys(codes))
        theme["codes"] = list(dict.fromkeys(theme["codes"] + codes))
        return [{"code": c, "name": None, "src": "섹터"} for c in codes][:MAX_SECTOR], theme
    # 2순위: 평소 대장·최근 대장 이름 → 코드
    out = []
    for n in dict.fromkeys(names):
        c = to_code(n, master)
        if c:
            out.append({"code": c, "name": n, "src": "섹터"})
        else:
            LOG["notes"].append(f"섹터 종목 코드 미확인: {n}")
    theme["codes"] = list(dict.fromkeys(theme["codes"] + [o["code"] for o in out]))
    return out[:MAX_SECTOR], theme


# ---------------- 한국경제TV 포착 종목 (09:03 1회) ----------------
ROWS_JS = "rs => rs.map(r => Array.from(r.cells).map(c => c.innerText.trim()))"


def read_rows_stable(pg, prev_rows, timeout_s=15):
    """탭·조건을 누른 뒤 표가 다 바뀔 때까지 기다렸다 읽는다.
    - 네트워크가 잠잠해진 뒤, 1.5초 간격으로 두 번 읽어 같으면 확정
    - 직전 탭과 똑같은 목록이면 아직 안 바뀐 것으로 보고 더 기다린다(끝까지 같으면 빈 목록 처리)"""
    try:
        pg.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    deadline, last = time.time() + timeout_s, None
    while time.time() < deadline:
        pg.wait_for_timeout(1500)
        rows = pg.eval_on_selector_all("table tbody tr", ROWS_JS)
        if rows == last and not (rows and rows == prev_rows):
            return rows, True
        last = rows
    if last and last == prev_rows:
        return [], False   # 직전 탭 목록이 그대로 → 갱신 실패로 보고 버림
    return last or [], True


def capture_wowtv(master):
    from playwright.sync_api import sync_playwright
    found, raw = [], {}
    os.makedirs(os.path.join(ROOT, "results", "debug"), exist_ok=True)
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page(viewport={"width": 1400, "height": 2000}, locale="ko-KR")
        for page_name, url, tabs in WOWTV_PAGES:
            try:
                pg.goto(url, wait_until="networkidle", timeout=45000)
            except Exception as e:
                err(f"{page_name} 열기 실패: {e}")
                continue
            prev = None
            for tab in tabs:
                try:
                    pg.get_by_text(tab, exact=True).first.click(timeout=8000)
                except Exception as e:
                    err(f"{page_name}/{tab} 탭 실패: {e}")
                    continue
                rows0, _ = read_rows_stable(pg, prev)   # 탭 화면이 다 바뀐 뒤 조건 버튼을 찾는다
                # 매수유망패턴처럼 탭 안에 세부 조건(라디오 버튼)이 있으면 조건마다 따로 읽는다
                radios = [r for r in pg.query_selector_all("input[type=radio]")  # 숨겨진 커스텀 라디오도 포함(보이는 영역 안의 것만)
                          if r.evaluate("e => !!((e.closest('label,li,div') || e.parentElement).offsetParent)")]
                conds = radios if radios else [None]
                for i, rd in enumerate(conds):
                    label = tab
                    try:
                        if rd is None:
                            rows, ok = rows0, True
                        else:
                            txt = rd.evaluate("e => (e.closest('label,li,div') || e.parentElement).innerText || ''")
                            label = f"{tab}/{(txt.strip().splitlines() or ['조건' + str(i + 1)])[0][:30]}"
                            rd.evaluate("e => { e.click(); e.dispatchEvent(new Event('change', {bubbles: true})); }")  # 화면 밖 커스텀 라디오도 클릭
                            rows, ok = read_rows_stable(pg, prev)
                        if not ok:
                            LOG["notes"].append(f"{page_name}/{label}: 목록 갱신 안 됨(직전과 동일) → 제외")
                    except Exception as e:
                        err(f"{page_name}/{label} 읽기 실패: {e}")
                        rows = []
                    raw[f"{page_name}/{label}"] = rows
                    if rows:
                        prev = rows
                    for cells in rows:
                        code = next((re.search(r"\b(\d{6})\b", c).group(1) for c in cells if re.search(r"\b\d{6}\b", c)), None)
                        name = next((c for c in cells if c and re.search(r"[가-힣A-Za-z]", c) and len(c) <= 20), None)
                        code = code or (to_code(name, master) if name else None)
                        if code:
                            found.append({"code": code, "name": name, "src": tab})
            safe = re.sub(r"\W", "_", page_name)
            pg.screenshot(path=os.path.join(ROOT, "results", "debug", f"{now():%Y%m%d}_{safe}.png"), full_page=True)
        br.close()
    LOG["wowtv_raw"] = raw
    if not found:
        LOG["notes"].append("포착 종목 0개(목록 구조 확인 필요: results/debug 스크린샷·wowtv_raw 참고)")
    return found   # 선별은 main()에서 점수로 한다


# ---------------- 텔레그램 ----------------
def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        err("텔레그램 Secrets 없음")
        return False
    for _ in range(2):
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=15,
                              data={"chat_id": chat, "text": text})
            if r.ok:
                return True
        except Exception as e:
            err(f"텔레그램 실패: {e}")
        time.sleep(2)
    return False


def fmt(x):
    return f"{x:+.2f}"


def save(state):
    path = os.path.join(ROOT, "results", f"{now():%Y%m%d}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    state.update({"errors": LOG["errors"], "notes": LOG["notes"], "wowtv_raw": LOG.get("wowtv_raw", {})})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def score_candidates(found, sec_codes, theme, kis, meta, date):
    """포착 전체 → 탭 합치기 → KIS 현재가·일봉 → 9개 지표·점수 → 순위. 섹터 종목은 점수 대상에서 뺀다."""
    by_code = {}
    for f in found:
        d = by_code.setdefault(f["code"], {"code": f["code"], "name": f.get("name"), "tabs": []})
        if f["src"] not in d["tabs"]:
            d["tabs"].append(f["src"])
    def one(d):   # 종목 1개: 현재가·일봉 → 9개 지표 (6개 스레드가 동시에 실행, 호출 간격 제한은 kisapi가 공통 관리)
        code = d["code"]
        mname, group = meta.get(code, (None, ""))
        d["name"] = mname or d["name"] or code
        d["kind"] = kind_of(d["name"], group)
        try:
            q = kis.quote(code)
            daily = kis.daily(code, date)
            vols = [v for _, _, v in daily[-20:]]
            avg20 = sum(vols) / len(vols) if vols else None
            prev = daily[-1][1] if daily else q["prev_close"]
            d["f"] = features(q["price"], q["open"], q["high"], q["low"], q["vol"], q["value"], prev, avg20,
                              len(d["tabs"]), theme_match(code, d["name"], q["industry"], theme), d["kind"])
            d["prev_close"] = prev
            d["quote_0903"] = {k: q[k] for k in ("price", "chg", "open", "high", "low", "vol", "value")}
        except Exception as e:
            err(f"09:03 시세 실패 {d['name']}: {e}")
            d["f"] = {"chg": None, "vs_open": None, "range_pos": None, "rel_vol": None, "value": None, "gap": None,
                      "n_tabs": len(d["tabs"]), "theme": 0, "kind": d["kind"]}
        return d

    rows = parallel_map(one, [d for code, d in by_code.items() if code not in sec_codes])
    score_all(rows)
    return sorted(rows, key=lambda r: (r["rank"] is None, r["rank"] or 0))


def main():
    d = now()
    if d.weekday() >= 5 or d.strftime("%Y-%m-%d") in HOLIDAYS:
        print("휴장일 → 종료")
        return
    date = d.strftime("%Y%m%d")
    state = {"date": d.strftime("%Y-%m-%d"), "interval_min": INTERVAL_MIN, "version": 3, "sector": [], "theme": {},
             "captured": [], "candidates": [], "timing": {}, "ticks": [], "telegram_ok": 0, "telegram_fail": 0}
    meta = load_master(err)                         # {코드: (이름, 그룹)}
    name2code = {v[0]: k for k, v in meta.items()}
    state["sector"], state["theme"] = sector_stocks(name2code)
    kis = KIS()

    sleep_until(*CAPTURE_AT)
    state["timing"]["capture_start"] = f"{now():%H:%M:%S}"
    try:
        found = capture_wowtv(name2code)
    except Exception as e:
        err(f"포착 수집 실패: {e}")
        found = []
    state["timing"]["capture_end"] = f"{now():%H:%M:%S}"
    sec_codes = {s["code"] for s in state["sector"]}
    for f in found:   # 섹터 종목이 포착되면 출처에 탭명 덧붙임
        for s in state["sector"]:
            if s["code"] == f["code"] and f["src"] not in s["src"]:
                s["src"] += f"·{f['src']}"
    for s in state["sector"]:
        s["name"] = s.get("name") or meta.get(s["code"], (s["code"],))[0]

    cands = score_candidates(found, sec_codes, state["theme"], kis, meta, date)
    state["timing"]["scored_at"] = f"{now():%H:%M:%S}"
    # 발송(매수 후보) = 순위가 있는 종목 중 주식이면서 전일 대비 8% 미만, 점수순 10개. 제외 종목도 candidates에는 모두 기록
    top = [c for c in cands if c["rank"] and c["kind"] == "주식" and c["f"]["chg"] < strategy.MAX_CHG][:TOP_N]
    for c in cands:
        c["sent"] = c in top
    state["candidates"] = [{k: c.get(k) for k in ("code", "name", "kind", "tabs", "f", "sub", "score", "eligible",
                                                  "rank", "sent", "quote_0903", "prev_close")} for c in cands]
    state["captured"] = [{"code": c["code"], "name": c["name"], "src": "·".join(c["tabs"]), "score": c["score"],
                          "rank": c["rank"], "tabs": c["tabs"], "kind": c["kind"],
                          "prev_close": c.get("prev_close")} for c in top]
    allx = state["sector"] + state["captured"]
    for s in allx:  # 이름이 같은 종목(예: 비슷한 ETF)은 코드로 구분
        if sum(1 for x in allx if x["name"] == s["name"]) > 1:
            s["name"] = f"{s['name']}({s['code']})"
    save(state)

    live = {"trades": {}}   # 모의매매 진행 상태 {코드: 매매}
    fast = {"near": set(), "hold": set(), "hit": set(), "low": {}, "failed": set(), "gap": FAST_SEC}   # 3초 감시 상태

    def send(text):
        ok = telegram(text)
        state["telegram_ok" if ok else "telegram_fail"] += 1

    def watch_step():
        """1분마다: 후보 1분봉 조회 → strategy.simulate → 새 매수·매도만 알림. 오류가 나도 추적은 계속한다."""
        cur = f"{now():%H%M}"
        if not state["captured"] or cur <= strategy.BUY_FROM or live.get("done"):
            return
        # 매수 마감 뒤에는 보유 종목만 조회
        codes = [x for x in state["captured"] if cur <= strategy.BUY_UNTIL
                 or (x["code"] in live["trades"] and live["trades"][x["code"]]["result"] == "보유")]
        if not codes:
            return

        def bars1(x):
            try:
                return x["code"], kis.minute(x["code"], date, f"{cur}00")
            except Exception as e:
                err(f"{cur} {x['name']} 1분봉 실패: {e}")
                return x["code"], None
        live.setdefault("bars", {}).update({c: b for c, b in parallel_map(bars1, codes) if b})
        for t in strategy.simulate(state["captured"], live["bars"], cur):
            old = live["trades"].get(t["code"])
            if old is None and (len(live["trades"]) >= strategy.MAX_POS):
                continue
            if old is not None and old["result"] != "보유":
                continue
            live["trades"][t["code"]] = t
            if old is None:
                fast["hit"].add(t["code"])   # 이미 매수로 기록한 종목은 3초 감시에서 제외
                e, qty = t["entry"], t["qty"]
                buy = f"20만원 한도 {qty}주({qty * e:,}원)" if qty * e <= strategy.BUDGET else f"1주 {e:,}원(20만원 초과, 1주만 매수)"
                send(f"📝 [모의 매수 {len(live['trades'])}/{strategy.MAX_POS}] {t['name']}\n"
                     f"전일 종가 -2% 이하 매수 · 점수 {t['score']:.0f} · {t['tabs']}\n"
                     f"매수가 {e:,}원 ({t['entry_t'][:2]}:{t['entry_t'][2:]}) → {buy}\n"
                     f"익절 {strategy.tp_price(e):,}원(+3%) / 손절 {strategy.sl_price(e):,}원(-2%)\n"
                     f"둘 다 안 닿으면 10:10 정리 (모의)")
            if t["result"] != "보유":
                icon = {"익절": "🟢", "손절": "🔴"}.get(t["result"], "⚪")
                send(f"{icon} [{t['result']}] {t['name']} {fmt(t['ret'])}%\n"
                     f"{t['entry']:,}원 → {t['exit']:,}원 × {t['qty']:,}주 = {t['pnl']:+,}원 (모의)")
        if cur >= strategy.EXIT:
            live["done"] = True

    def safe_step():
        try:
            watch_step()
        except Exception as e:
            err(f"모의매매 감시 실패: {e}")

    def fast_step():
        """매수 시간(09:05~09:50)에 후보 현재가를 확인해 -1.5% 접근, -2% 이하 매수 가능을 바로 알린다.
        -2%에 닿았지만 현재가가 이미 더 비싸면 매수 보류로 알리고, 다시 -2% 이하로 오면 매수 가능을 알린다.
        확인 사이에 잠깐 닿고 반등한 경우도 당일 저가가 새로 낮아진 것으로 잡는다(09:05 이전 저가는 제외)."""
        cur = f"{now():%H%M}"
        if not (strategy.BUY_FROM <= cur < strategy.BUY_UNTIL) or len(live["trades"]) >= strategy.MAX_POS:
            return
        codes = [x for x in state["captured"] if x.get("prev_close") and x["code"] not in fast["hit"]]
        if not codes:
            return

        def q1(x):
            try:
                return x, kis.quote(x["code"], tries=1)
            except Exception as e:
                if x["code"] not in fast["failed"]:   # 같은 종목 오류는 한 번만 기록
                    fast["failed"].add(x["code"])
                    err(f"{now():%H:%M:%S} {x['name']} 현재가 감시 실패: {e}")
                return x, None
        got = parallel_map(q1, codes)
        ok = [(x, q) for x, q in got if q and q["price"]]
        # 절반 넘게 실패하면 호출 제한으로 보고 간격을 늘리고, 정상이면 원래대로 되돌린다
        fast["gap"] = min(fast["gap"] * 2, FAST_MAX) if len(ok) * 2 < len(got) else FAST_SEC
        for x, q in sorted(ok, key=lambda p: -(p[0]["score"] or 0)):
            code, pc, limit = x["code"], x["prev_close"], strategy.dip_price(x["prev_close"])
            before = fast["low"].get(code)
            fast["low"][code] = q["low"] or q["price"]
            chg = (q["price"] / pc - 1) * 100
            wick = before is not None and 0 < q["low"] < before and q["low"] <= limit
            if q["price"] <= limit:
                fast["hit"].add(code)
                send(f"🔵 [매수 가능] {x['name']} {fmt(chg)}%\n"
                     f"현재가 {q['price']:,}원 ≤ 상한가 {limit:,}원(전일 -2%) · {now():%H:%M:%S}\n"
                     f"점수 {x['score']:.0f} · {x['src']}\n"
                     f"{limit:,}원보다 비싸지면 사지 않음 (모의)")
            elif wick:
                if code not in fast["hold"]:
                    fast["hold"].add(code)
                    send(f"⚪ [매수 보류] {x['name']} {fmt(chg)}%\n"
                         f"-2%에 닿았지만 현재가 {q['price']:,}원 > 상한가 {limit:,}원 · {now():%H:%M:%S}\n"
                         f"다시 {limit:,}원 이하로 오면 알림 (모의)")
            elif chg <= -NEAR and code not in fast["near"] | fast["hold"]:
                fast["near"].add(code)
                send(f"🟡 [접근] {x['name']} {fmt(chg)}%\n현재가 {q['price']:,}원 → 상한가 {limit:,}원(전일 -2%) (모의)")

    def safe_fast():
        try:
            fast_step()
        except Exception as e:
            if "step" not in fast["failed"]:
                fast["failed"].add("step")
                err(f"현재가 감시 실패: {e}")

    def watch_until(t):
        """t까지 기다리면서 3초마다 현재가를, 매분 4초 이후 한 번 1분봉(체결·익절·손절)을 확인한다."""
        while now() < t:
            n = now()
            if n.second >= 4 and live.get("minute") != f"{n:%H%M}":
                live["minute"] = f"{n:%H%M}"
                safe_step()
            safe_fast()
            rest = n + dt.timedelta(seconds=fast["gap"])
            time.sleep(max(0.2, (min(rest, t) - now()).total_seconds()))

    def do_tick(label, first):
        """label 시각 회차: 섹터+상위10 시세 조회(동시) → 텔레그램 발송"""
        tick = {"time": f"{label:%H:%M}", "quotes": {}}
        group_all = state["sector"] + state["captured"]

        def q1(x):
            try:
                q = kis.quote(x["code"])
                return x["code"], {"price": q["price"], "chg": q["chg"], "open": q["open"]}
            except Exception as e:
                err(f"{label:%H:%M} {x['name']} 시세 실패: {e}")
                return x["code"], None
        for code, q in parallel_map(q1, group_all):
            if q:
                tick["quotes"][code] = q
        state["ticks"].append(tick)
        lines = [f"[추적 {label:%H:%M}] 전일 대비 %"]
        pos = live["trades"]
        if pos:
            lines.append("■ 모의매매 (매수가 대비 %)")
            for t in pos.values():
                q = tick["quotes"].get(t["code"])
                r = t["ret"] if t["ret"] is not None else ((q["price"] / t["entry"] - 1) * 100 if q else None)
                lines.append(f"{t['name']} {fmt(r) if r is not None else '—'} {t['result']}")
        if state["captured"]:
            lines.append(f"■ 매수 후보 (-{strategy.DIP:.0f}% 도달 시)")
            for x in state["captured"]:
                if x["code"] in pos:
                    continue
                q = tick["quotes"].get(x["code"])
                tag = f" [{x['score']:.0f}점·{x['src']}]" if first else ""
                buy = f" → {strategy.dip_price(x['prev_close']):,}원" if first and x.get("prev_close") else ""
                lines.append(f"{x['name']} {fmt(q['chg']) if q else '—'}{buy}{tag}")
        if state["sector"]:
            lines.append("■ 섹터")
            for x in state["sector"]:
                q = tick["quotes"].get(x["code"])
                lines.append(f"{x['name']} {fmt(q['chg']) if q else '—'}")
        if first:
            lines.append(f"※ 포착 {len(cands)}종목 중 후보 {len(state['captured'])}종목. → 는 매수 상한가(전일 종가 -2%), 이보다 비싸면 사지 않음")
            lines.append("※ 09:50까지 닿으면 종목당 20만원·최대 5종목, 없으면 관망(모의)")
            if LOG["notes"]:
                lines.append("※ " + " / ".join(LOG["notes"])[:300])
        ok = telegram("\n".join(lines))
        state["telegram_ok" if ok else "telegram_fail"] += 1
        save(state)

    t = now().replace(hour=TICK_START[0], minute=TICK_START[1], second=0, microsecond=0)
    end = now().replace(hour=TICK_END[0], minute=TICK_END[1], second=0, microsecond=0)
    first = True
    while t <= end:
        if (now() - t).total_seconds() > 120:
            if first:   # 첫 회차는 건너뛰지 않고 지금 바로 발송(점수 계산 지연 대비)
                label = now().replace(second=0, microsecond=0)
                LOG["notes"].append(f"첫 회차 {t:%H:%M} 지연 → {label:%H:%M} 즉시 발송")
                do_tick(label, True)
                first = False
                while t <= label:   # 즉시 발송한 시각 이전 회차는 중복 발송하지 않음
                    t += dt.timedelta(minutes=INTERVAL_MIN)
                continue
            LOG["notes"].append(f"{t:%H:%M} 회차 건너뜀(실행 지연)")   # 그 밖에 이미 지난 회차는 건너뜀
            t += dt.timedelta(minutes=INTERVAL_MIN)
            continue
        watch_until(t)
        do_tick(t, first)
        first = False
        t += dt.timedelta(minutes=INTERVAL_MIN)
    save(state)

    # 10:10 정리 알림
    if now() < end + dt.timedelta(minutes=30):
        sleep_until(TICK_END[0], TICK_END[1], 4)
        safe_step()
        for c, t in live["trades"].items():   # 마지막 1분봉 조회가 실패해 남은 종목
            if t["result"] == "보유":
                send(f"⚪ [정리] {t['name']} 시세 미확인 — 10:10 정리 대상 (모의)")
    save(state)

    # 10:10 이후: 1분봉 사후 분석(포착 전체·지표별·진입 시각별 수익률)
    sleep_until(TICK_END[0], TICK_END[1], 40)   # 10:10 분봉이 닫힐 시간을 둔다
    try:
        a = analyze.run(date, kis, meta, log=print)
        r = strategy.rebuild(date)                # 모의매매 기록·노션 본문(저장된 전체 날짜 재계산)
        td, cu = r["today"], r["cum"]
        msg = [f"[모의매매 {now():%H:%M}] {d:%m/%d} 결과"]
        msg += [f"{t['name']} {fmt(t['ret'])}% {t['result']} (최고 {fmt(t['max_up'])}%)" for t in r["trades"]] or ["-2% 이하 매수 없음 → 관망"]
        if td["n"]:
            msg.append(f"오늘 {td['n']}건 · 손익 {td['pnl']:+,}원")
        if cu["n"]:
            msg.append(f"누적 {r['days']}일 {cu['n']}건 · 승률 {cu['win'] / cu['n'] * 100:.0f}% (익절 {cu['tp']}·플러스 {cu['plus']}"
                       f"·마이너스 {cu['minus']}·손절 {cu['sl']}) · {cu['pnl']:+,}원")
        ta, ca = r["today_alt"], r["cum_alt"]
        if ca["n"]:
            msg.append(f"[비교] 신호 즉시 매수: 오늘 {ta['n']}건 {ta['pnl']:+,}원 · 누적 {ca['n']}건 "
                       f"승률 {ca['win'] / ca['n'] * 100:.0f}% {ca['pnl']:+,}원")
        if r["cum_base"]["n"]:
            msg.append(f"비교: 09:05 전부 매수 누적 건당 {fmt(r['cum_base']['avg_ret'])}%"
                       + (f" / 주 전략 {fmt(cu['avg_ret'])}%" if cu["n"] else ""))
        msg.append(f"포착 전체 {a['n_candidates']}종목 평균 {a['avg_ret_all']}% (09:03→10:10)")
        telegram("\n".join(msg))
    except Exception as e:
        err(f"사후 분석 실패: {e}")
        with open(os.path.join(ROOT, "results", f"{date}.json"), encoding="utf-8") as f:
            st_ = json.load(f)
        st_["errors"] = LOG["errors"]
        with open(os.path.join(ROOT, "results", f"{date}.json"), "w", encoding="utf-8") as f:
            json.dump(st_, f, ensure_ascii=False, indent=1)
    print("완료", json.dumps({k: state[k] for k in ("telegram_ok", "telegram_fail")}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        err(f"중단: {e}")
        telegram(f"[추적] 오류로 중단: {e}")
        sys.exit(1)
