# -*- coding: utf-8 -*-
"""외국인·기관 매매동향 수집 → data.json  (GitHub Actions에서 자동 실행)"""
import json, re, io, sys, time, datetime, concurrent.futures as cf
import requests, pandas as pd, os
import sr

HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
       "Accept": "application/json, text/html, */*", "Accept-Language": "ko-KR,ko;q=0.9"}
S = requests.Session(); S.headers.update(HDR)
S.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=16))
# 응답 없는 서버를 끝없이 기다리지 않게: 시간 제한이 없는 요청은 20초로 제한
_req0 = requests.Session.request
KRX = dict(bad=0, sec=0.0)                             # 거래소: 3번 연속 응답이 없거나 모두 합쳐 8분을 넘으면 오늘은 건너뜀
def krx_off(): return KRX["bad"] >= 3 or KRX["sec"] > 480
def _req(self, method, url, *a, **k):
    if k.get("timeout") is None: k["timeout"] = 20
    if "data.krx.co.kr" not in str(url): return _req0(self, method, url, *a, **k)
    if krx_off(): raise RuntimeError("거래소 응답 없음 → 건너뜀")
    t = time.time()
    try:
        x = _req0(self, method, url, *a, **k); KRX["bad"] = 0; return x
    except Exception:
        KRX["bad"] += 1; raise
    finally: KRX["sec"] += time.time() - t
requests.Session.request = _req
# 45분이 넘으면 스스로 멈춤 (다음 업데이트가 뒤에서 밀리지 않게 · 사이트엔 직전 데이터가 그대로 남음)
import threading
def _too_long():
    print("45분 초과 → 이번 업데이트는 중단", flush=True); os._exit(1)
_wd = threading.Timer(45 * 60, _too_long); _wd.daemon = True
norm = lambda s: re.sub(r"\s+", "", str(s)).lower()

def num(x):
    try: return float(str(x).replace(",", "").replace("+", "").replace("%", "").strip())
    except: return 0.0

# ───────── 종목코드 목록: 1) KRX  2) 네이버  3) 다음 검색 ─────────
def krx_codes():
    codes = {}
    for mt, label in (("stockMkt", "코스피"), ("kosdaqMkt", "코스닥")):
        r = S.get(f"https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13&marketType={mt}",
                  headers={"Referer": "https://kind.krx.co.kr/"}, timeout=30)
        r.encoding = "euc-kr"
        df = pd.read_html(io.StringIO(r.text), header=0)[0]
        for n, c in zip(df["회사명"], df["종목코드"]):
            codes[norm(n)] = (str(c).zfill(6), str(n).strip(), label)
    return codes

def naver_codes():
    codes = {}
    for sosok in (0, 1):
        for p in range(1, 80):
            r = S.get(f"https://finance.naver.com/sise/sise_market_sum.naver?sosok={sosok}&page={p}",
                      headers={"Referer": "https://finance.naver.com/"}, timeout=15)
            r.encoding = "euc-kr"
            found = re.findall(r'item/main\.naver\?code=(\d{6})"[^>]*>([^<]+)<', r.text)
            if not found: break
            for c, n in found: codes[norm(n)] = (c, n.strip(), "코스피" if sosok == 0 else "코스닥")
            time.sleep(0.2)
    return codes

CAPS = {}   # 종목코드 → [시가총액(억원), 현재가, 거래정지코드] (네이버 시가총액 목록에서 같이 받아옴, 상장폐지 기준 확인용)
def _num(x):
    try: return int(str(x).replace(",", "").strip())
    except Exception: return None

def naver_m_codes():
    codes = {}
    for m, label in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
        for p in range(1, 60):
            r = S.get(f"https://m.stock.naver.com/api/stocks/marketValue/{m}?page={p}&pageSize=100", timeout=15)
            st = (r.json() or {}).get("stocks", []) if r.status_code == 200 else []
            if not st: break
            for s in st:
                if s.get("stockEndType") == "stock":
                    codes[norm(s["stockName"])] = (s["itemCode"], s["stockName"].strip(), label)
                    try: CAPS[s["itemCode"]] = [_num(s.get("marketValue")), _num(s.get("closePrice")), str((s.get("tradeStopType") or {}).get("code") or "")]
                    except Exception: pass
            time.sleep(0.1)
    return codes

def daum_search(name):
    """다음 금융 검색 API로 종목코드 찾기 (여러 엔드포인트 시도)"""
    h = {"Referer": "https://finance.daum.net/"}
    for url in (f"https://finance.daum.net/api/search/quotes?q={name}&limit=10",
                f"https://finance.daum.net/api/quote/search?q={name}&limit=10"):
        try:
            r = S.get(url, headers=h, timeout=10)
            if r.status_code != 200: continue
            j = r.json()
            hits = []
            def walk(o):
                if isinstance(o, dict):
                    sc = o.get("symbolCode") or o.get("code")
                    nm = o.get("name") or o.get("shortName")
                    if sc and nm and re.fullmatch(r"A?\d{6}", str(sc)):
                        hits.append((str(sc)[-6:], str(nm).strip(), o.get("market", "") or o.get("exchange", "")))
                    for v in o.values(): walk(v)
                elif isinstance(o, list):
                    for v in o: walk(v)
            walk(j)
            if not hits: continue
            for c, n, m in hits:
                if norm(n) == norm(name): return c, n, m
            return hits[0]
        except Exception:
            continue
    return None

# ───────── 종목별 매매동향: 네이버 / 다음 ─────────
def _naver_frgn_page(code, page):
    r = S.get(f"https://finance.naver.com/item/frgn.naver?code={code}&page={page}", headers={"Referer": "https://finance.naver.com/"}, timeout=15)
    if r.status_code != 200: raise RuntimeError(f"HTTP {r.status_code}")
    r.encoding = "euc-kr"
    if "frgn" not in r.text and "외국인" not in r.text: raise RuntimeError("차단된 페이지")
    for t in pd.read_html(io.StringIO(r.text)):
        if t.shape[1] != 9: continue
        t = t.copy(); t.columns = range(9)
        t = t[t[0].astype(str).str.match(r"\d{4}\.\d{2}\.\d{2}")]
        if len(t) == 0: continue
        return [dict(d=str(a), close=num(b), rate=num(c), inst=num(e), frgn=num(f), hold=num(g))
                for a, b, c, e, f, g in zip(t[0], t[1], t[3], t[5], t[6], t[8])]
    raise RuntimeError("표 없음")

def _streak_open(rows):
    """가져온 날짜 전부가 같은 방향(연속 매수 또는 연속 매도)이면 True — 더 과거를 봐야 정확한 연속 일수가 나옴"""
    f = [r["frgn"] for r in rows if r.get("frgn") is not None]
    return bool(f) and (all(v > 0 for v in f) or all(v < 0 for v in f))

def trend_naver(code):
    rows = _naver_frgn_page(code, 1)
    page = 2
    while _streak_open(rows) and page <= 4:          # 연속 매수·매도가 페이지 끝까지 이어지면 다음 페이지까지 (최대 약 80일)
        try: more = _naver_frgn_page(code, page)
        except Exception: break
        if not more: break
        rows += [m for m in more if m["d"] < rows[-1]["d"]]
        page += 1
    return rows

# ───────── 외국인은 지금 몇 단계? (빚 갚는 매도가 끝나는 3단계) ─────────
#  -1 새로 팔기 시작 · 0 매도 이어지는 중 · 1 매도 줄어드는 중 · 2 매도 멈춤(팔았다 샀다) · 3 사는 쪽으로 돌아섬 · 4 계속 사는 중 · 9 외국인 거래 적음
def fx_stage_amt(amt):
    """amt: 최근→과거 순 하루 외국인 순매수 금액(억원). [단계, 최근5일 합, 이전 15일의 5일 평균, 최근5일 중 산 날, 연속일(+매수/-매도), 가장 최근 하루]"""
    amt = [a for a in amt if a is not None][:20]
    if len(amt) < 10: return None
    rec, prv = amt[:5], amt[5:20]
    ar, ap = sum(rec) / len(rec), sum(prv) / len(prv)
    buy5 = sum(1 for a in rec if a > 0)
    sg = 1 if amt[0] > 0 else -1 if amt[0] < 0 else 0
    stk = 0
    for a in amt:
        if sg and a != 0 and (a > 0) == (sg > 0): stk += 1
        else: break
    if abs(ar) * 5 < 1 and abs(ap) * 5 < 1: st = 9
    elif ap < 0:
        if ar > 0 and buy5 >= 3: st = 3
        elif ar >= 0 or (buy5 >= 2 and abs(ar) <= abs(ap) * 0.5): st = 2
        elif abs(ar) <= abs(ap) * 0.6: st = 1
        elif amt[0] >= ap * 0.4: st = 1          # 5일 평균은 아직 크지만 가장 최근 하루 매도가 그 전 평균의 40% 아래로 확 줄어듦 → 1단계 진입
        else: st = 0
    else:
        if ar >= 0: st = 4
        elif abs(ar) > max(abs(ap), 0.5): st = -1
        else: st = 2
    return [st, round(ar * 5, 1), round(ap * 5, 1), buy5, stk * sg, round(amt[0], 1)]

def fx_stage(rows):
    xs = [r for r in rows if r.get("frgn") is not None and r.get("close")][:20]
    if len(xs) < 10: return None
    base = fx_stage_amt([r["frgn"] * r["close"] / 1e8 for r in xs])
    if not base: return None
    hs = [r.get("hold") for r in xs if r.get("hold")]
    hn = hs[0] if hs else None
    hc = round(hs[0] - hs[-1], 2) if len(hs) >= 2 else None
    return base + [round(hn, 2) if hn else None, hc, len(xs)]

# ───────── 공매도 몰린 종목 (거래소 · 로그인 필요: 비밀값 KRX_ID / KRX_PW) — 하루 한 번만 새로 받음 (short.json 캐시) ─────────
def short_scan(ok, kst):
    try: SH = json.load(open("short.json", encoding="utf-8"))
    except Exception: SH = {}
    today = kst.strftime("%Y-%m-%d")
    old = True
    try: old = (kst.date() - datetime.date.fromisoformat(SH.get("run", "2000-01-01"))).days >= 4
    except Exception: pass
    due = (not SH) or old or (SH.get("run") != today and kst.weekday() < 5 and (kst.hour, kst.minute) >= (17, 30))
    if due and os.getenv("KRX_ID") and os.getenv("KRX_PW"):
        try:
            from pykrx import stock as kx
            def back(fn, n=10):
                for i in range(n):
                    d = (kst - datetime.timedelta(days=i)).strftime("%Y%m%d")
                    try:
                        df = fn(d)
                        if df is not None and len(df) > 0 and float(df.select_dtypes("number").abs().sum().sum()) > 0: return d, df
                    except Exception as e: print("short back err", d, e)
                return None, None
            new = dict(run=today, per={}, bal={}, top={}, amt={}, mk={})
            for M, lab in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
                d, t50 = back(lambda d: kx.get_shorting_volume_top50(d, M))
                if not d: print("short: 거래 데이터 없음", M); continue
                new["d"] = f"{d[:4]}.{d[4:6]}.{d[6:]}"
                new["top"][lab] = [[str(c).zfill(6), round(float(x["공매도거래대금"]) / 1e8, 1), round(float(x["공매도비중"]), 2),
                                    round(float(x["직전40일공매도평균비중"]), 2), round(float(x["주가수익률"]), 2)] for c, x in t50.head(20).iterrows()]
                try:
                    v = kx.get_shorting_value_by_ticker(d, M)
                    for c, x in v.iterrows():
                        a = float(x["공매도"]) / 1e8
                        if a > 0: new["per"][str(c).zfill(6)] = [round(a, 1), round(float(x["비중"]), 2)]
                    s = v.sort_values("공매도", ascending=False).head(20)
                    new["amt"][lab] = [[str(c).zfill(6), round(float(x["공매도"]) / 1e8, 1), round(float(x["비중"]), 2)] for c, x in s.iterrows()]
                    new["mk"][lab] = [round(float(v["공매도"].sum()) / 1e8)]
                except Exception as e: print("short value err", M, e)
                try:
                    iv = kx.get_shorting_investor_value_by_date(d, d, M)
                    if len(iv):
                        x = iv.iloc[-1]; tot = float(x.get("합계", 0)) or float(x.sum())
                        if tot: new["mk"].setdefault(lab, [None]).append(round(float(x.get("외국인", 0)) / tot * 100))
                except Exception as e: print("short investor err", M, e)
                # 잔고 (거래소는 2영업일 뒤 공개) · 일주일 전과 비교해 쌓이는 중인지 줄어드는(되사는) 중인지
                bd, b = back(lambda d: kx.get_shorting_balance_by_ticker(d, M), 12)
                if bd:
                    new["bd"] = f"{bd[:4]}.{bd[4:6]}.{bd[6:]}"
                    bd0 = datetime.datetime.strptime(bd, "%Y%m%d")
                    pb = None
                    for i in range(7, 12):
                        try:
                            x0 = kx.get_shorting_balance_by_ticker((bd0 - datetime.timedelta(days=i)).strftime("%Y%m%d"), M)
                            if x0 is not None and len(x0) and float(x0["비중"].abs().sum()) > 0: pb = x0; break
                        except Exception: pass
                    for c, x in b.iterrows():
                        r0 = float(x["비중"])
                        if r0 <= 0: continue
                        ch = None
                        if pb is not None and c in pb.index: ch = round(r0 - float(pb.loc[c, "비중"]), 2)
                        new["bal"][str(c).zfill(6)] = [round(r0, 2), round(float(x["공매도금액"]) / 1e8), ch]
            if krx_off(): print("short: 거래소가 응답하지 않아 직전 데이터를 그대로 씀")
            elif new["per"] or new["bal"]:
                SH = new; json.dump(SH, open("short.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
                print("short 갱신", SH.get("d"), "잔고", SH.get("bd"), len(SH["per"]), len(SH["bal"]))
        except Exception as e: print("short_scan 실패:", e)
    elif due: print("short: KRX_ID/KRX_PW 비밀값이 없어 공매도 데이터를 건너뜀")
    if not SH: return None
    nm = {r["code"]: r["name"] for r in ok}
    for r in ok:
        p, b = SH.get("per", {}).get(r["code"]), SH.get("bal", {}).get(r["code"])
        if p or b: r["sh"] = [p[0] if p else None, p[1] if p else None, b[0] if b else None, b[2] if b else None, b[1] if b else None]
    def nmz(L): return [[nm.get(x[0], x[0])] + x[1:] for x in L if x[0] in nm]
    # 잔고 비중 높은 종목 (되사야 할 물량이 많이 쌓인 곳)
    bal = sorted(((c, v) for c, v in SH.get("bal", {}).items() if c in nm), key=lambda kv: -kv[1][0])[:20]
    return dict(d=SH.get("d"), bd=SH.get("bd"), mk=SH.get("mk", {}),
                top={k: nmz(v) for k, v in SH.get("top", {}).items()},
                amt={k: nmz(v) for k, v in SH.get("amt", {}).items()},
                bal=[[nm[c]] + v for c, v in bal])

# ───────── 외국인 추정 평단 (거래소 실제 매수금액 기준 · 비밀값 KRX_ID / KRX_PW) — 하루 한 번 (fxcost.json 캐시) ─────────
# 1) 거래소 '외국인 보유수량' 주간 기록(최근 1년)으로 종목마다 외국인 보유가 가장 적었던 주(=이번 매수의 출발점)를 찾고
# 2) 그 다음 날부터 오늘까지 거래소가 집계한 외국인 '매수거래대금 ÷ 매수거래량' = 외국인이 이번에 모은 물량의 실제 평균 매수가
#    (평균단가 방식: 판 물량은 평단을 바꾸지 않음 → 이번에 산 물량의 평단 = 그 기간 매수 평균가)
# 3) 참고용으로 최근 3개월·1년 외국인 매수 평균가도 같이 계산
def fx_cost(ok, kst):
    try: FC = json.load(open("fxcost.json", encoding="utf-8"))
    except Exception: FC = {}
    today = kst.strftime("%Y-%m-%d")
    old = True
    try: old = (kst.date() - datetime.date.fromisoformat(FC.get("run", "2000-01-01"))).days >= 4
    except Exception: pass
    due = (not FC.get("res")) or old or (FC.get("run") != today and kst.weekday() < 5 and (kst.hour, kst.minute) >= (17, 40))
    if due and os.getenv("KRX_ID") and os.getenv("KRX_PW"):
        try:
            from pykrx import stock as kx
            MK = ("KOSPI", "KOSDAQ")
            def hold_on(d):                                     # d(YYYYMMDD) 하루의 전 종목 외국인 지분율
                out = {}
                for M in MK:
                    try:
                        df = kx.get_exhaustion_rates_of_foreign_investment(d, M)
                        if df is None or not len(df): continue
                        col = "지분율" if "지분율" in df.columns else df.columns[2]
                        for c, x in df.iterrows():
                            v = float(x[col])
                            if v == v: out[str(c).zfill(6)] = round(v * 100)
                    except Exception as e: print("fxcost hold err", d, M, e)
                return out
            def last_day(base):                                 # base 이전 가장 가까운 거래일의 보유 기록
                for i in range(6):
                    d = (base - datetime.timedelta(days=i)).strftime("%Y%m%d")
                    h = hold_on(d)
                    if len(h) > 500: return d, h
                return None, None
            # (1) 주간 보유 기록 · 처음엔 1년 치를 채우고, 그다음부턴 새 주만 더함
            codes = FC.get("codes", []); W = FC.get("w", [])          # W = [[YYYYMMDD, [지분율*100 ... codes 순서]], ...]
            have = {w[0]: dict(zip(codes, w[1])) for w in W}
            d0, h0 = last_day(kst)
            if not d0: raise RuntimeError("거래소 보유 기록 없음")
            have[d0] = h0
            t0 = datetime.datetime.strptime(d0, "%Y%m%d")
            for k in range(1, 53):
                tgt = t0 - datetime.timedelta(days=7 * k)
                if any(abs((datetime.datetime.strptime(d, "%Y%m%d") - tgt).days) <= 3 for d in have): continue
                d, h = last_day(tgt)
                if d: have[d] = h
            if krx_off(): raise RuntimeError("거래소 응답 없음")
            cut = (t0 - datetime.timedelta(days=372)).strftime("%Y%m%d")
            wk = {}                                                    # 한 주에 하나(그 주 마지막 거래일)만 남김
            for d in have:
                if d >= cut:
                    k = datetime.datetime.strptime(d, "%Y%m%d").isocalendar()[:2]
                    if d > wk.get(k, ""): wk[k] = d
            ds = sorted(wk.values())
            codes = sorted(set().union(*[set(have[d]) for d in ds]))
            W = [[d, [have[d].get(c) for c in codes]] for d in ds]
            # (2) 종목마다 이번 매수의 출발점(보유가 가장 적었던 주) 찾기
            start = {}; info = {}
            for i, c in enumerate(codes):
                ser = [(w[0], w[1][i]) for w in W if w[1][i] is not None]
                if len(ser) < 8: continue
                dmin, vmin = min(ser, key=lambda x: x[1])
                now = ser[-1][1]; rise = (now - vmin) / 100
                recent = dmin >= ser[max(0, len(ser) - 3)][0]          # 최근 2주 안이 1년 최저 → 이번 매수 물량 없음
                info[c] = [now / 100, round(rise, 2), dmin, recent]
                if not recent and rise >= 0.3:
                    s = (datetime.datetime.strptime(dmin, "%Y%m%d") + datetime.timedelta(days=1)).strftime("%Y%m%d")
                    start.setdefault(s, []).append(c)
            # (3) 기간별 외국인 매수 평균가 (거래소 매수거래대금 ÷ 매수거래량)
            def buy_avg(fr, to):
                out = {}
                for M in MK:
                    try:
                        df = kx.get_market_net_purchases_of_equities(fr, to, M, "외국인")
                        if df is None or not len(df): continue
                        for c, x in df.iterrows():
                            bq, ba = float(x["매수거래량"]), float(x["매수거래대금"])
                            sq, sa = float(x["매도거래량"]), float(x["매도거래대금"])
                            out[str(c).zfill(6)] = [ba / bq if bq else None, ba / 1e8, sa / sq if sq else None]
                    except Exception as e: print("fxcost buy err", fr, to, M, e)
                return out
            p3 = buy_avg((t0 - datetime.timedelta(days=91)).strftime("%Y%m%d"), d0)
            p12 = buy_avg((t0 - datetime.timedelta(days=365)).strftime("%Y%m%d"), d0)
            res = {}
            for s, cs in start.items():
                b = buy_avg(s, d0)
                for c in cs:
                    x = b.get(c)
                    if x and x[0] and x[1] >= 10:                # 외국인 매수가 10억 원 이상일 때만 (거래 적은 종목은 의미 없음)
                        res[c] = [round(x[0]), f"{s[:4]}.{s[4:6]}.{s[6:]}", round(x[2]) if x[2] else None]
            out = {}
            for c, (now, rise, dmin, recent) in info.items():
                a3, a12 = p3.get(c), p12.get(c)
                w = res.get(c)
                out[c] = [w[0] if w else None, w[1] if w else None, rise, round(now, 2), 1 if recent else 0,
                          round(a3[0]) if a3 and a3[0] and a3[1] >= 10 else None, round(a12[0]) if a12 and a12[0] and a12[1] >= 10 else None,
                          f"{dmin[:4]}.{dmin[4:6]}.{dmin[6:]}", w[2] if w else None]
            if krx_off(): raise RuntimeError("거래소 응답 없음")
            FC = dict(run=today, d=f"{d0[:4]}.{d0[4:6]}.{d0[6:]}", codes=codes, w=W, res=out)
            json.dump(FC, open("fxcost.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
            print("fxcost 갱신", FC["d"], "주간기록", len(W), "종목", len(out), "이번 매수 평단", sum(1 for v in out.values() if v[0]))
        except Exception as e: print("fx_cost 실패:", e)
    elif due: print("fxcost: KRX_ID/KRX_PW 비밀값이 없어 외국인 평단을 건너뜀")
    R = FC.get("res") or {}
    n = 0
    for r in ok:
        v = R.get(r["code"])
        if v: r["fc"] = v; n += 1
    print("fxcost 붙인 종목", n)
    return FC.get("d")

def trend_naver_m(code):
    """네이버 모바일 API 매매동향 (PC 페이지가 막힐 때 대신 씀)"""
    r = S.get(f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=60", timeout=15)
    if r.status_code != 200: raise RuntimeError(f"naver_m HTTP {r.status_code}")
    data = r.json()
    if not isinstance(data, list) or not data: raise RuntimeError("naver_m 빈 응답")
    out = []
    for it in data:
        bd = str(it.get("bizdate", ""))
        if len(bd) != 8: continue
        close = num(it.get("closePrice"))
        diff = num(it.get("compareToPreviousClosePrice"))
        cd = str((it.get("compareToPreviousPrice") or {}).get("code", ""))
        if cd in ("4", "5"): diff = -abs(diff)
        elif cd in ("1", "2"): diff = abs(diff)
        prev = close - diff
        out.append(dict(d=f"{bd[:4]}.{bd[4:6]}.{bd[6:]}", close=close, rate=(diff / prev * 100) if prev else 0.0,
                        inst=num(it.get("organPureBuyQuant")), frgn=num(it.get("foreignerPureBuyQuant")), hold=num(it.get("foreignerHoldRatio"))))
    if not out: raise RuntimeError("naver_m 표 없음")
    for i in range(len(out) - 1):                       # 등락률은 전날 종가로 다시 계산 (더 정확)
        if out[i + 1]["close"]: out[i]["rate"] = (out[i]["close"] / out[i + 1]["close"] - 1) * 100
    return out

DAUM_DEBUG = [False]
def trend_daum(code):
    h = {"Referer": f"https://finance.daum.net/quotes/A{code}"}
    r = S.get(f"https://finance.daum.net/api/investor/days?symbolCode=A{code}&perPage=60&page=1&pagination=true", headers=h, timeout=15)
    if r.status_code != 200: raise RuntimeError(f"daum HTTP {r.status_code}")
    data = r.json().get("data", [])
    if not data: raise RuntimeError("daum 빈 응답")
    if not DAUM_DEBUG[0]:
        DAUM_DEBUG[0] = True
        print("DAUM SAMPLE KEYS:", json.dumps(data[0], ensure_ascii=False)[:1500])
    out = []
    for it in data:
        keys = {k.lower(): k for k in it}
        def pick(*parts, exclude=()):
            for kl, k in keys.items():
                if all(p in kl for p in parts) and not any(x in kl for x in exclude):
                    return num(it[k])
            return 0.0
        rate = pick("changerate")
        if abs(rate) < 1: rate *= 100          # 0.0123 형태면 %로
        out.append(dict(
            d=str(it.get("date", ""))[:10].replace("-", "."),
            close=pick("tradeprice"),
            rate=rate,
            inst=pick("institution", "straight", "volume") or pick("institution", "volume", exclude=("ratio",)),
            frgn=pick("foreign", "straight", "volume") or pick("foreign", "volume", exclude=("own", "ratio")),
            hold=pick("foreign", "own", "rate") or pick("foreign", "ratio")))
    # 보유율이 0.46 처럼 비율로 오면 %로, 등락률이 비어 있으면 종가로 직접 계산
    for i, r in enumerate(out):
        if 0 < abs(r["hold"]) < 1: r["hold"] *= 100
        if r["rate"] == 0 and i + 1 < len(out) and out[i + 1]["close"]:
            r["rate"] = (r["close"] / out[i + 1]["close"] - 1) * 100
    return out


# ───────── 일봉 + MACD ─────────
def _pick(it, *cands):
    for k in cands:
        if k in it: return num(it[k])
    kl = {k.lower(): k for k in it}
    for k in cands:
        for lk, ok in kl.items():
            if k.lower() in lk: return num(it[ok])
    return 0.0

def candles_naver(code, n=130):
    """네이버 일봉 (과거→최신) — 다음과 같은 형식"""
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    fr = (now - datetime.timedelta(days=int(n * 1.6) + 20)).strftime("%Y%m%d")
    r = S.get(f"https://api.stock.naver.com/chart/domestic/item/{code}/day?startDateTime={fr}0000&endDateTime={now:%Y%m%d}2359", timeout=10)
    if r.status_code != 200: raise RuntimeError(f"naver chart HTTP {r.status_code}")
    rows = []
    for x in r.json():
        d = str(x.get("localDate") or ""); c = num(x.get("closePrice"))
        if len(d) != 8 or not c: continue
        rows.append(dict(d=f"{d[:4]}-{d[4:6]}-{d[6:]}", c=c, o=num(x.get("openPrice")) or c, h=num(x.get("highPrice")) or c,
                         l=num(x.get("lowPrice")) or c, v=num(x.get("accumulatedTradingVolume")), pc=c))
    rows.sort(key=lambda x: x["d"])
    for i in range(1, len(rows)): rows[i]["pc"] = rows[i - 1]["c"]
    full = len(rows)
    rows = rows[-n:]
    if rows and full < n and full < 245:                # 최근 상장: 첫날의 '전날 가격'(=공모가)을 따로 가져옴
        try:
            q = S.get(f"https://m.stock.naver.com/api/stock/{code}/price?pageSize=60&page={(full - 1) // 60 + 1}", timeout=10).json()
            f = next((x for x in q if str(x.get("localTradedAt"))[:10] == rows[0]["d"]), None)
            if f:
                df = abs(num(f.get("compareToPreviousClosePrice"))); cd = str((f.get("compareToPreviousPrice") or {}).get("code", ""))
                rows[0]["pc"] = rows[0]["c"] + (df if cd in ("4", "5") else -df)
        except Exception: pass
    while rows and rows[-1]["v"] <= 0: rows.pop()
    return rows

DAUM_BAD = [0]
def candles(code, n=130):
    """일봉: 네이버 먼저, 안 되면 다음. 다음이 20번 연속 안 되면 더 기다리지 않고 건너뜀"""
    if len(code) == 6:
        for t in range(2):
            try:
                rows = candles_naver(code, n)
                if rows: return rows
                break
            except Exception: time.sleep(0.5 + t)
    if DAUM_BAD[0] >= 20: return None
    rows = candles_daum(code, n)
    DAUM_BAD[0] = 0 if rows else DAUM_BAD[0] + 1
    return rows

def candles_daum(code, n=130):
    """일봉 과거→최신: dict(d, o, h, l, c, v)"""
    sym = "A" + code if len(code) == 6 else code
    h = {"Referer": f"https://finance.daum.net/quotes/{sym}"}
    best = []
    for url in (f"https://finance.daum.net/api/charts/{sym}/days?limit={n}&adjusted=true",
                f"https://finance.daum.net/api/quote/{sym}/days?symbolCode={sym}&page=1&perPage={n}&pagination=true"):
        try:
            r = S.get(url, headers=h, timeout=6)
            if r.status_code != 200: continue
            j = r.json()
            data = j.get("data") if isinstance(j, dict) else j
            if not isinstance(data, list) or not data: continue
            rows = []
            for it in data:
                if not isinstance(it, dict): continue
                d = str(it.get("date") or it.get("candleTime") or it.get("tradeDate") or "")[:10]
                c = _pick(it, "tradePrice", "closePrice", "close")
                if not d or not c: continue
                chg = _pick(it, "changePrice") or 0
                sgn = str(it.get("change") or "").upper()
                pc = c - chg if sgn.startswith("RISE") or sgn.startswith("UPPER") else c + chg if sgn.startswith("FALL") or sgn.startswith("LOWER") else c
                rows.append(dict(d=d, c=c, o=_pick(it, "openingPrice", "openPrice", "open") or c,
                                 h=_pick(it, "highPrice", "high") or c, l=_pick(it, "lowPrice", "low") or c,
                                 v=_pick(it, "candleAccTradeVolume", "accTradeVolume", "tradeVolume", "volume"), pc=pc))
            rows.sort(key=lambda x: x["d"])
            if len(rows) < 40:          # 신규상장 등 짧은 이력 — 다른 주소도 보고 더 긴 쪽을 씀
                if len(rows) > len(best): best = rows
                continue
            # 장 시작 전엔 오늘 봉이 거래량 0으로 미리 생김 → 버림 (장중엔 거래량이 있으니 그대로 씀)
            while rows and rows[-1]["v"] <= 0: rows.pop()
            if not CANDLE_DEBUG[0]:
                CANDLE_DEBUG[0] = True
                print("CANDLE SAMPLE KEYS:", json.dumps(data[0], ensure_ascii=False)[:600])
                print("CANDLE PARSED:", rows[-1])
            return rows
        except Exception:
            continue
    if best:
        while best and best[-1]["v"] <= 0: best.pop()
        return best or None
    return None
CANDLE_DEBUG = [False]

# 차트용 일봉 파일 — 하루 한 번(장 마감 뒤) 또는 수동 실행 때만 만들어 charts 브랜치로 올림
_kst0 = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
CHARTS = os.environ.get("CHARTS") == "1" or (_kst0.weekday() < 5 and (15, 40) <= (_kst0.hour, _kst0.minute) < (17, 0))
def write_chart(code, cd):
    os.makedirs("charts_out/c", exist_ok=True)
    seg = cd[-130:]
    rows = [[int(x["d"].replace("-", "")), x["o"], x["h"], x["l"], x["c"], int(x.get("v") or 0)] for x in seg]
    json.dump(rows, open(f"charts_out/c/{code}.json", "w"), separators=(",", ":"))

def ind_info(cd, idx=None):
    """세부 지표: [ma5,ma20,ma60,ma120(현재가 대비 %), 배열(1정/-1역/0), 6개월고점, 고점대비%, 6개월저점, 저점대비%,
    거래량배수(오늘/20일평균), 평소흔들림%(20일 평균 일간 변동폭), 20일수익률%, 시장20일수익률%, 20일최저, 20일최고]"""
    try:
        cl = [x["c"] for x in cd]; vs = [x.get("v") or 0 for x in cd]; px = cl[-1]
        def ma(n): return sum(cl[-n:]) / n if len(cl) >= n else None
        mas = [ma(5), ma(20), ma(60), ma(120)]
        pos = [None if m is None else round((px / m - 1) * 100, 1) for m in mas]
        arr = 0
        if all(m is not None for m in mas):
            arr = 1 if mas[0] > mas[1] > mas[2] > mas[3] else -1 if mas[0] < mas[1] < mas[2] < mas[3] else 0
        hi = max(x["h"] for x in cd); lo = min(x["l"] for x in cd)
        v20 = [v for v in vs[-21:-1] if v]
        volx = round(vs[-1] / (sum(v20) / len(v20)), 1) if v20 and vs[-1] else None
        ch = [abs(cl[i] / cl[i - 1] - 1) * 100 for i in range(max(1, len(cl) - 20), len(cl)) if cl[i - 1]]
        swing = round(sum(ch) / len(ch), 1) if ch else None
        ret20 = round((px / cl[-21] - 1) * 100, 1) if len(cl) > 21 and cl[-21] else None
        mret = None
        if idx:
            ks = sorted(k for k in idx if k != "_last")
            d20 = cd[-21]["d"].replace("-", ".") if len(cd) > 21 else None
            if d20 and d20 in idx and ks:
                mret = round((idx[ks[-1]] / idx[d20] - 1) * 100, 1)
        l20 = min(x["l"] for x in cd[-20:]); h20 = max(x["h"] for x in cd[-20:])
        return [pos[0], pos[1], pos[2], pos[3], arr, round(hi), round((px / hi - 1) * 100, 1), round(lo), round((px / lo - 1) * 100, 1),
                volx, swing, ret20, mret, round(l20), round(h20), len(cd)]   # 마지막 = 받아온 일봉 개수(130 미만이면 상장한 지 얼마 안 된 종목)
    except Exception as e:
        print("ind err", e); return None

def tech_info(cd):
    """매매 진단용 지표 (가격은 원):
    [0 20일선, 1 60일선, 2 120일선, 3 RSI, 4 볼린저 %b(0=하단,1=상단), 5 볼린저 폭%, 6 ATR%(하루 평균 움직임),
     7 오른날/내린날 거래량비(10일), 8 최근5일/20일 거래량비, 9 20일 저점, 10 60일 저점, 11 20일 고점, 12 60일 고점,
     13 위쪽 매물대 가격, 14 아래쪽 매물대 가격, 15 20일선 기울기%(5일), 16 20일선 회복 며칠 전(-1 없음),
     17 상승 다이버전스(1/0), 18 눌림목(1/0), 19 돌파(1/0), 20 연속 상승(+)/하락(-) 일수, 21 5일 수익률%, 22 현재가]"""
    try:
        n = len(cd)
        if n < 30: return None
        cl = [x["c"] for x in cd]; hi = [x["h"] for x in cd]; lo = [x["l"] for x in cd]; vs = [x.get("v") or 0 for x in cd]
        px = cl[-1]
        def ma(k, end=n): 
            if end < k: return None
            return sum(cl[end - k:end]) / k
        m20, m60, m120 = ma(20), ma(60), ma(120)
        rsi = rsi14(cl)
        # 볼린저 20,2
        seg = cl[-20:]; mu = sum(seg) / 20; sd = (sum((x - mu) ** 2 for x in seg) / 20) ** 0.5
        pb = (px - (mu - 2 * sd)) / (4 * sd) if sd else 0.5
        bw = 4 * sd / mu * 100 if mu else 0
        # ATR14
        trs = [max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(max(1, n - 14), n)]
        atr = sum(trs) / len(trs) / px * 100 if trs and px else None
        # 거래량
        upv = [vs[i] for i in range(n - 10, n) if cl[i] > cl[i - 1]]; dnv = [vs[i] for i in range(n - 10, n) if cl[i] < cl[i - 1]]
        udr = (sum(upv) / len(upv)) / (sum(dnv) / len(dnv)) if upv and dnv and sum(dnv) else None
        v20 = sum(vs[-20:]) / 20; v5 = sum(vs[-5:]) / 5
        v520 = v5 / v20 if v20 else None
        l20, l60 = min(lo[-20:]), min(lo[-60:]); h20, h60 = max(hi[-20:]), max(hi[-60:])
        # 매물대: 최근 120일 거래량을 가격대(24칸)에 쌓아서, 지금가 위·아래로 가장 두꺼운 칸
        w = cd[-120:]; pmin = min(x["l"] for x in w); pmax = max(x["h"] for x in w)
        up_r = dn_r = None
        if pmax > pmin:
            B = 24; step = (pmax - pmin) / B; bins = [0.0] * B
            for x in w:
                tp = (x["h"] + x["l"] + x["c"]) / 3; k = min(B - 1, int((tp - pmin) / step)); bins[k] += x.get("v") or 0
            mid = lambda k: pmin + step * (k + 0.5)
            above = [(bins[k], mid(k)) for k in range(B) if mid(k) > px * 1.02]
            below = [(bins[k], mid(k)) for k in range(B) if mid(k) < px * 0.98]
            if above: up_r = max(above)[1]
            if below: dn_r = max(below)[1]
        slope = (m20 / ma(20, n - 5) - 1) * 100 if m20 and ma(20, n - 5) else None
        rec = -1
        for back in range(0, 6):
            i = n - 1 - back
            a, b = ma(20, i + 1), ma(20, i)
            if a and b and cl[i] > a and cl[i - 1] <= b: rec = back; break
        if rec >= 0 and px < m20: rec = -1
        # 상승 다이버전스: 최근 10일 최저가가 그 전 10~30일 최저가보다 낮은데 RSI는 더 높음
        div = 0
        if n >= 45:
            r_now = rsi14(cl[:n]); i_now = min(range(n - 10, n), key=lambda i: lo[i]); i_pre = min(range(n - 30, n - 10), key=lambda i: lo[i])
            if lo[i_now] < lo[i_pre]:
                ra, rb = rsi14(cl[:i_now + 1]), rsi14(cl[:i_pre + 1])
                if ra and rb and ra > rb + 3 and rb < 40: div = 1
        pull = 1 if (m20 and m60 and m20 > m60 and slope and slope > 0 and 0 <= (px / m20 - 1) * 100 <= 4 and v520 and v520 < 0.85) else 0
        brk = 1 if (n > 21 and px > max(hi[-21:-1]) and vs[-1] >= 1.5 * (sum(vs[-21:-1]) / 20)) else 0
        streak = 0
        for i in range(n - 1, 0, -1):
            d = cl[i] - cl[i - 1]
            if d == 0: break
            if streak == 0: streak = 1 if d > 0 else -1
            elif (d > 0) == (streak > 0): streak += 1 if d > 0 else -1
            else: break
        r5 = (px / cl[-6] - 1) * 100 if n > 6 and cl[-6] else None
        R = lambda x: None if x is None else round(x)
        F1 = lambda x: None if x is None else round(x, 1)
        return [R(m20), R(m60), R(m120), F1(rsi), round(pb, 2), F1(bw), F1(atr), None if udr is None else round(udr, 2), None if v520 is None else round(v520, 2),
                R(l20), R(l60), R(h20), R(h60), R(up_r), R(dn_r), None if slope is None else round(slope, 2), rec, div, pull, brk, streak, F1(r5), R(px)]
    except Exception as e:
        print("tech err", e); return None

def macd_calc(closes, fast=12, slow=26, sig=9):
    def ema(xs, n):
        k = 2 / (n + 1); e = xs[0]; out = [e]
        for x in xs[1:]: e = x * k + e * (1 - k); out.append(e)
        return out
    ef, es = ema(closes, fast), ema(closes, slow)
    m = [a - b for a, b in zip(ef, es)]
    s = ema(m[slow - 1:], sig)
    s = [None] * (slow - 1) + s
    return m, s

def macd_info(rows):
    closes = [r["c"] for r in rows]
    if len(closes) < 40: return None
    m, s = macd_calc(closes)
    last = len(m) - 1
    def cross_up(a, b):      # a가 b를 아래→위로 돌파한 날이 며칠 전인지 (0=오늘), 10일 내 없으면 -1
        for back in range(0, 10):
            i = last - back
            if i < 1 or a[i] is None or a[i-1] is None or b[i] is None or b[i-1] is None: continue
            if a[i-1] <= b[i-1] and a[i] > b[i]: return back
        return -1
    zero = [0.0] * len(m)
    zc = cross_up(m, zero)
    sc = cross_up(m, s)
    scale = closes[-1] or 1
    return [round(m[last] / scale * 100, 2), round((s[last] or 0) / scale * 100, 2), zc, sc, 1 if m[last] > 0 else 0, rows[-1]["d"]]


def rsi14(closes, n=14):
    if len(closes) < n + 2: return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i-1]
        if d > 0: g += d
        else: l -= d
    ag, al = g / n, l / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i-1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0: return 100.0
    return 100 - 100 / (1 + ag / al)

def bottom_info(cd, inv):
    """바닥 점수 0~4: 이격도≤90 / RSI≤30 / 투매거래량+아래꼬리 / 외국인 매도 소진·전환"""
    closes = [r["c"] for r in cd]
    if len(closes) < 25: return None
    last = cd[-1]
    ma20 = sum(closes[-20:]) / 20
    gap = closes[-1] / ma20 * 100 if ma20 else 100
    rsi = rsi14(closes) or 50
    vols = [r["v"] for r in cd[-21:-1]]
    avgv = sum(vols) / len(vols) if vols and sum(vols) > 0 else 0
    rng = last["h"] - last["l"]
    lower_wick = (min(last["o"], last["c"]) - last["l"]) / rng if rng > 0 else 0
    climax = 1 if (avgv and last["v"] >= 2 * avgv and lower_wick >= 0.4) else 0
    newlow = 1 if cd[-1]["l"] <= min(r["l"] for r in cd[-21:-1]) else 0
    f = [r["frgn"] for r in inv if r.get("frgn") is not None][:4]
    exhaust = 0
    if len(f) >= 3:
        if f[0] > 0 and f[1] < 0: exhaust = 1                                   # 매도 → 매수 전환
        elif f[0] < 0 and f[1] < 0 and f[2] < 0 and abs(f[0]) < abs(f[1]) < abs(f[2]): exhaust = 1   # 매도 규모 3일 연속 감소
    score = (1 if gap <= 90 else 0) + (1 if rsi <= 30 else 0) + climax + exhaust
    # 가치 하락(회사 사건) 걸러내기: 이격도 75 밑 / 60일 고점 대비 −40% / 하루 거래대금
    hi60 = max(r["h"] for r in cd[-60:])
    drop60 = round((1 - last["c"] / hi60) * 100, 1) if hi60 else 0
    tv = sum(r["c"] * r["v"] for r in cd[-20:]) / 20 / 1e8          # 20일 평균 거래대금(억)
    bad = 0
    if gap < 60: bad = 1            # 평균보다 40% 넘게 빠짐 = 감자·거래정지급 사건
    elif drop60 >= 45: bad = 2      # 두 달 새 45% 넘게 빠짐 = 회사 사건
    elif tv < 1: bad = 3            # 거래가 거의 없음
    # 주도주였나: 6개월 전 가격 대비 최근 두 달 고점 상승률, 120일선 위에 있나
    c120 = closes[-120] if len(closes) >= 120 else closes[0]
    rise = round((hi60 / c120 - 1) * 100, 1) if c120 else 0
    ma120 = sum(closes[-120:]) / min(120, len(closes))
    above120 = 1 if last["c"] >= ma120 else 0
    # 종합 점수 100점: 이격도 30 · RSI 25 · 거래량/꼬리 20 · 외국인 10 · 주도주 15
    def lin(x, x0, x1, p):          # x0→0점, x1→p점 (사이는 비례, 밖은 잘라냄)
        r = (x - x0) / (x1 - x0)
        return p * max(0.0, min(1.0, r))
    volx = last["v"] / avgv if avgv else 0
    total = (lin(gap, 100, 80, 30) + lin(rsi, 50, 20, 25) + lin(volx, 1, 3, 15) + (5 if lower_wick >= 0.4 else 0)
             + (10 if exhaust else (5 if len(f) >= 2 and f[0] < 0 and f[1] < 0 and abs(f[0]) < abs(f[1]) else 0))
             + lin(rise, 0, 100, 15))
    return [score, round(rsi, 1), round(gap, 1), climax, exhaust, newlow, bad, drop60, round(tv, 1), rise, above120, round(total)]


def kospi_history(cd):
    """코스피 일봉으로 날짜별 4지표 — 과거 사례 검증용 (history.json)"""
    out = []
    closes = [r["c"] for r in cd]
    for i in range(25, len(cd)):
        sub = cd[:i + 1]; cl = closes[:i + 1]; last = sub[-1]
        ma20 = sum(cl[-20:]) / 20
        vols = [r["v"] for r in sub[-21:-1]]; avgv = sum(vols) / len(vols) if vols and sum(vols) > 0 else 0
        rng = last["h"] - last["l"]
        wick = round((min(last["o"], last["c"]) - last["l"]) / rng, 2) if rng > 0 else 0
        out.append(dict(d=last["d"], close=last["c"], gap=round(last["c"] / ma20 * 100, 1), rsi=round(rsi14(cl) or 50, 1),
                        vol_x=round(last["v"] / avgv, 2) if avgv else None, wick=wick, low=last["l"]))
    return out


def state_info(cd, inv, bot, idx=None):
    """상태 판정 + 내 종목 진단
    반환 [0 state(1 들고/2 하루더/3 줄임/0 해당없음), 1 바닥일, 2 바닥대비%, 3 바닥점수, 4 바닥일(동일),
          5 사유, 6 반등기대점수(job에서 채움), 7 바닥일 이격도, 8 바닥일 RSI, 9 바닥일 투매꼬리(0/1),
          10 바닥 종가, 11 현재가, 12 외국인 상태(1 매수·2 매도 급감·0 매도 중·-1 집계없음), 13 최근 외국인 수량, 14 직전 외국인 수량,
          15 외국인 연속 매수일]"""
    closes = [r["c"] for r in cd]
    n = len(closes)
    if n < 40 or not bot: return None
    last = closes[-1]
    fl = [r for r in inv if r.get("frgn") is not None]
    f0 = fl[0]["frgn"] if fl else None
    f1 = fl[1]["frgn"] if len(fl) > 1 else None
    fst = 0
    for r in fl:
        if r["frgn"] > 0: fst += 1
        else: break
    if f0 is None: fstate = -1
    elif f0 > 0: fstate = 1
    elif f1 is not None and f1 < 0 and abs(f0) < abs(f1) * 0.5: fstate = 2
    else: fstate = 0
    tail = [round(last), fstate, f0, f1, fst]
    if bot[6] == 3: return [0, "", 0, 0, "", "하루 거래가 거의 없는 종목 — 이 진단을 쓰기 어렵습니다", 0, 0, 0, 0, 0] + tail
    if bot[6]: return [3, "", 0, 0, "", f"두 달 새 {bot[7]:.0f}% 빠진 종목 — 시장 때문이 아니라 회사 문제일 가능성이 큽니다", 0, 0, 0, 0, 0] + tail
    flows = {r["d"]: r for r in fl}
    best = None   # 바닥 신호가 있던 날 중 종가가 제일 낮은 날
    for back in range(1 if n > 30 else 0, 10):   # 오늘은 빼고 지난 열흘에서 바닥을 찾음 (오늘 빠진 걸 새 바닥으로 덮어쓰지 않게)
        i = n - 1 - back
        if i < 25: break
        cl = closes[:i + 1]; ma20 = sum(cl[-20:]) / 20
        gap = cl[-1] / ma20 * 100 if ma20 else 100
        rsi = rsi14(cl) or 50
        d = cd[i]["d"].replace("-", ".")
        rng = cd[i]["h"] - cd[i]["l"]
        vols = [r["v"] for r in cd[max(0, i - 20):i]]; avgv = sum(vols) / len(vols) if vols and sum(vols) > 0 else 0
        wick = (min(cd[i]["o"], cd[i]["c"]) - cd[i]["l"]) / rng if rng > 0 else 0
        climax = 1 if (avgv and cd[i]["v"] >= 2 * avgv and wick >= 0.4) else 0
        f = flows.get(d)
        pts = (1 if gap <= 90 else 0) + (1 if rsi <= 30 else 0) + climax + (1 if f and f["frgn"] > 0 else 0)
        if pts >= 2 or gap <= 92 or rsi <= 35:
            if best is None or cd[i]["c"] < best["c"]:
                best = dict(d=d, c=cd[i]["c"], gap=round(gap, 1), rsi=round(rsi, 1), climax=climax, pts=pts)
    if best is None:
        rise5 = last / closes[-6] - 1 if n > 6 else 0
        if rise5 >= 0.15:
            return [3, "", round(rise5 * 100, 1), 0, "", f"바닥 신호 없이 5일 만에 {rise5*100:.0f}% 급등 — 급등 뒤엔 조정이 옵니다", 0, 0, 0, 0, 0] + tail
        return [0, "", 0, 0, "", "최근 열흘 동안 크게 눌린 적이 없는 종목 — 평소대로 대응", 0, 0, 0, 0, 0] + tail
    rebound = (last / best["c"] - 1) * 100
    ma5 = sum(closes[-5:]) / 5
    head = [best["d"], round(rebound, 1), best["pts"], best["d"]]
    mid = [0, best["gap"], best["rsi"], best["climax"], round(best["c"])]
    # 바닥선: 이 종목이 평소 하루에 움직이는 폭의 2.5배 (최소 7% · 최대 15%)
    rets = [closes[i] / closes[i - 1] - 1 for i in range(max(1, n - 20), n) if closes[i - 1]]
    vol = (sum(r * r for r in rets) / len(rets)) ** 0.5 if rets else 0.03
    k = min(0.15, max(0.07, 2.5 * vol))
    line = best["c"] * (1 - k)
    # 같은 기간 시장(코스피/코스닥) 변화 — 시장 따라 빠진 건 회사 문제가 아님
    mk = None
    if idx and best["d"] in idx and idx.get("_last"):
        mk = (idx["_last"] / idx[best["d"]] - 1) * 100
    tail2 = [round(line)]
    if last < line:
        if mk is not None and rebound - mk > -5:
            return [2] + head + [f"시장 전체가 같이 빠졌습니다 (시장 {mk:+.1f}% · 이 종목 {rebound:+.1f}%) — 회사 문제가 아니라 시장 흔들림"] + mid + tail + tail2
        return [3] + head + [f"{best['d'][5:]} 바닥선을 시장보다 더 크게 깼습니다" + (f" (시장 {mk:+.1f}% · 이 종목 {rebound:+.1f}%)" if mk is not None else "")] + mid + tail + tail2
    rebounded = rebound >= 3 or (last > ma5 and rebound > 0)
    if rebounded and fstate in (1, 2):
        return [1] + head + ["바닥 확인 · 반등 확인 · 외국인 매도 멈춤"] + mid + tail + tail2
    if rebounded:
        return [2] + head + ["바닥 확인 · 반등 확인 · 외국인은 아직 파는 중"] + mid + tail + tail2
    if last < best["c"]:
        return [2] + head + ["바닥 근처에서 다시 흔들리는 중 — 바닥선 위면 하루 더 봅니다"] + mid + tail + tail2
    return [2] + head + ["바닥 신호는 나왔지만 아직 반등 전"] + mid + tail + tail2

def judge(rows):
    rows = [r for r in rows if r.get("frgn") is not None]
    if not rows: return dict(mark="○", txt="수급 집계 전", st=0, ss=0, s3=0, s5=0)
    f = [r["frgn"] for r in rows]
    st = 0
    for v in f:
        if v > 0: st += 1
        else: break
    ss = 0
    for v in f:
        if v < 0: ss += 1
        else: break
    t = rows[0]
    if st >= 3: mark, txt = "●", f"외국인 {st}일 연속 순매수"
    elif st: mark, txt = "◐", f"외국인 {st}일째 순매수"
    elif ss >= 3: mark, txt = "○", f"외국인 {ss}일 연속 순매도"
    else: mark, txt = "○", "외국인 오늘 순매도"
    if st == 0 and (t["inst"] or 0) > 0: txt += " · 기관은 매수"
    return dict(mark=mark, txt=txt, st=st, ss=ss, s3=sum(f[:3]), s5=sum(f[:5]))

# ───────── KRX 당일 투자자별 순매수 (장 마감 후 잠정치, 전 종목 한 번에) ─────────
def krx_investor_today(ymd):
    """{종목코드: {'frgn': 외국인 순매수 수량, 'inst': 기관 순매수 수량}} — 실패하면 {}"""
    url = "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd"
    h = {"Referer": "https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId=MDC0201020303",
         "X-Requested-With": "XMLHttpRequest", "Origin": "https://data.krx.co.kr"}
    out = {}
    try: S.get("https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId=MDC0201020303", timeout=15)
    except Exception: pass
    for mkt in ("STK", "KSQ"):
        for key, inv in (("frgn", "9000"), ("inst", "7050")):
            try:
                r = S.post(url, headers=h, timeout=30, data=dict(
                    bld="dbms/MDC/STAT/standard/MDCSTAT02401", locale="ko_KR", mktId=mkt, invstTpCd=inv,
                    strtDd=ymd, endDd=ymd, share="1", money="1", csvxls_isNo="false"))
                rows = (r.json() or {}).get("output", []) if r.status_code == 200 else []
                for it in rows:
                    c = str(it.get("ISU_SRT_CD", "")).zfill(6)
                    v = num(it.get("NETBID_TRDVOL", 0))
                    out.setdefault(c, {})[key] = v
                print(f"KRX {mkt} {key}: {len(rows)}건 (HTTP {r.status_code})")
            except Exception as e:
                print(f"KRX {mkt} {key} 실패: {e}")
    return out

ELEC_SLUGS = {"house": "which-party-will-win-the-house-in-2026", "senate": "which-party-will-win-the-senate-in-2026"}
def elec_odds():
    """미국 중간선거 하원·상원 민주당 승리 확률(폴리마켓). 실패하면 None."""
    out = {}
    try:
        for k, slug in ELEC_SLUGS.items():
            ev = requests.get("https://gamma-api.polymarket.com/events", params={"slug": slug}, timeout=15).json()[0]
            for m in ev["markets"]:
                if (m.get("groupItemTitle") or "").startswith("Democratic") and m.get("outcomePrices"):
                    out[k] = round(float(json.loads(m["outcomePrices"])[0]) * 100, 1)
        if len(out) == 2:
            out["at"] = datetime.datetime.utcnow().replace(tzinfo=datetime.timezone.utc).astimezone(datetime.timezone(datetime.timedelta(hours=9))).strftime("%m/%d %H:%M")
            print("ELEC", out); return out
    except Exception as e:
        print("ELEC FAIL", e)
    return None


MACRO_SYMS = {"us10y": "^TNX", "wti": "CL=F", "brent": "BZ=F"}
def idx_snap():
    """첫 화면용: 코스피·코스닥 최근 40일 시세 + 최근 5일 외국인·기관·개인 순매수(억 원) — 네이버 모바일 API"""
    out = {}
    for lb, code in (("코스피", "KOSPI"), ("코스닥", "KOSDAQ")):
        try:
            rows = S.get(f"https://m.stock.naver.com/api/index/{code}/price?pageSize=40&page=1", timeout=15).json()
            px = []
            for x in rows:
                d = str(x.get("localTradedAt", ""))[:10]
                if not d: continue
                px.append([d, num(x.get("openPrice")), num(x.get("highPrice")), num(x.get("lowPrice")), num(x.get("closePrice"))])
            px.sort()
            b = S.get(f"https://m.stock.naver.com/api/index/{code}/basic", timeout=15).json()
            fl = []
            for d in [r[0] for r in px[-5:]]:
                try:
                    t = S.get(f"https://m.stock.naver.com/api/index/{code}/trend?bizdate={d.replace('-', '')}", timeout=15).json()
                    fl.append([d, num(t.get("foreignValue")), num(t.get("institutionalValue")), num(t.get("personalValue"))])
                except Exception as e: print("idx trend err", code, d, e)
            out[lb] = dict(px=px, now=num(b.get("closePrice")), rate=num(b.get("fluctuationsRatio")), st=b.get("marketStatus", ""), fl=fl)
        except Exception as e:
            print("IDX SNAP FAIL", code, e)
    if out:
        out["at"] = datetime.datetime.utcnow().replace(tzinfo=datetime.timezone.utc).astimezone(datetime.timezone(datetime.timedelta(hours=9))).strftime("%m/%d %H:%M")
        print("IDX SNAP", {k: (v["now"], v["rate"], v["fl"][-1] if v.get("fl") else None) for k, v in out.items() if k != "at"})
        return out
    return None

def macro_snap():
    """미국 10년물 금리·WTI·브렌트 (야후, 실패하면 None) — 사이트에서 실시간 위젯이 안 뜰 때 대신 보여줌"""
    out = {}
    for k, sym in MACRO_SYMS.items():
        try:
            j = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", params={"range": "5d", "interval": "1d"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=15).json()["chart"]["result"][0]
            m = j["meta"]; px = m.get("regularMarketPrice"); prev = m.get("chartPreviousClose") or m.get("previousClose")
            closes = [c for c in j["indicators"]["quote"][0]["close"] if c]
            if len(closes) >= 2: prev = closes[-2]
            out[k] = [round(px, 3 if k == "us10y" else 2), round((px / prev - 1) * 100, 2) if prev else None]
        except Exception as e:
            print("MACRO FAIL", k, e)
    if out:
        out["at"] = datetime.datetime.utcnow().replace(tzinfo=datetime.timezone.utc).astimezone(datetime.timezone(datetime.timedelta(hours=9))).strftime("%m/%d %H:%M")
        print("MACRO", out); return out
    return None

# ───────── 분기 실적(잠정실적 공시) — 네이버 종목 공시 → 발표되는 대로 earnings.json에 쌓임 ─────────
EARN_HDR = {"Referer": "https://m.stock.naver.com/"}
def quarter_end(kst):
    """지금 발표 시즌의 분기 마지막 날 (10월 → 9/30, 1~2월 → 전년 12/31 …)"""
    y, m = kst.year, kst.month
    qm = ((m - 1) // 3) * 3          # 이번 분기 직전 분기의 마지막 달
    if qm == 0: return datetime.date(y - 1, 12, 31)
    nxt = datetime.date(y, qm + 1, 1)
    return nxt - datetime.timedelta(days=1)

def _cells(tr):
    import html as _h
    return [_h.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))).strip() for c in re.findall(r"<td.*?</td>", tr, re.S)]

def _n(s):
    s = str(s).strip().replace(",", "")
    neg = s.startswith("(") or s.startswith("△") or s.startswith("-") and len(s) > 1
    s = s.strip("()△-+ ")
    try: v = float(s)
    except Exception: return None
    return -v if neg else v

def parse_earn(html):
    """잠정실적 공시 본문 → dict(end, unit, rows={매출액:[당기,전기,전기대비%,전환,전년,전년대비%,전환], ...}) (억원)"""
    trs = re.findall(r"<tr.*?</tr>", html, re.S)
    end = None; unit = 1e-2   # 기본 백만원 → 억원
    m = re.search(r"단위\s*[:：]\s*([^,<\s]+)", html)
    if m:
        u = m.group(1)
        unit = 1e4 if "조" in u else 1 if "억" in u else 1e-2 if "백만" in u else 1e-5 if "천원" in u else 1e-8 if u.startswith("원") else 1e-2
    want = {"매출액": "s", "영업이익": "o", "당기순이익": "n", "지배기업 소유주지분 순이익": "cn", "지배기업소유주지분순이익": "cn"}
    out = {}
    for tr in trs:
        c = _cells(tr)
        if not c: continue
        if c[0] == "당기실적" and len(c) >= 4 and end is None:
            end = c[3].replace(".", "-")[:10]
        key = want.get(c[0].replace("  ", " "))
        if key and key not in out:
            v = c[1:]
            if v and v[0] in ("당해실적", "당기실적"): v = v[1:]
            if len(v) < 6: continue
            cur, prev, qoq, qt, yo, yoy = _n(v[0]), _n(v[1]), _n(v[2]), v[3], _n(v[4]), _n(v[5])
            yt = v[6] if len(v) > 6 else "-"
            sc = lambda x: None if x is None else round(x * unit, 1)
            out[key] = [sc(cur), sc(prev), qoq, qt if qt not in ("-", "") else "", sc(yo), yoy, yt if yt not in ("-", "") else ""]
    if not any(out.get(k) and out[k][0] is not None for k in ("s", "o")): return None
    if "n" not in out and "cn" in out: out["n"] = out["cn"]
    out.pop("cn", None)
    return dict(end=end, rows=out)

def earn_consensus(code, ym):
    """네이버 분기 컨센서스(억원) — 그 분기가 아직 '예상치'로 남아 있을 때만"""
    try:
        j = S.get(f"https://m.stock.naver.com/api/stock/{code}/finance/quarter", headers=EARN_HDR, timeout=15).json()["financeInfo"]
        t = next((x for x in j["trTitleList"] if x["key"] == ym), None)
        if not t or t.get("isConsensus") != "Y": return None
        g = {}
        for r in j["rowList"]:
            k = {"매출액": "s", "영업이익": "o", "당기순이익": "n"}.get(r["title"])
            if k:
                v = _n((r["columns"].get(ym) or {}).get("value", ""))
                if v is not None: g[k] = v
        return g or None
    except Exception:
        return None

def earnings_scan(rows, kst):
    """전 종목 공시 목록을 훑어 이번 분기 잠정실적 → earnings.json(누적 캐시) 갱신, 사이트용 요약 반환"""
    qe = quarter_end(kst); ym = qe.strftime("%Y%m"); since = qe.strftime("%Y-%m-%d")
    qname = f"{qe.year}년 {(qe.month - 1) // 3 + 1}분기"
    try: cache = json.load(open("earnings.json", encoding="utf-8"))
    except Exception: cache = {}
    if cache.get("q") != ym: cache = {"q": ym, "items": {}}
    items = cache["items"]
    def one(r):
        code = r["code"]
        try:
            lst = S.get(f"https://m.stock.naver.com/api/stock/{code}/disclosure", params={"page": 1, "pageSize": 30}, headers=EARN_HDR, timeout=15).json()
        except Exception:
            return 0
        n = 0
        for d in lst or []:
            t = d.get("title", ""); dt = (d.get("datetime") or "")[:16]
            if "영업(잠정)실적" not in t or "자회사" in t or dt[:10] <= since: continue
            did = str(d["disclosureId"])
            if did in items: continue
            try:
                det = S.get(f"https://m.stock.naver.com/api/stock/{code}/disclosure/{did}", headers=EARN_HDR, timeout=15).json()["disclosure"]
                p = parse_earn(det.get("contents") or "")
            except Exception as e:
                print("EARN detail err", code, did, e); continue
            if not p or (p["end"] and p["end"] != since): items[did] = None; continue   # 다른 기간 공시는 표시만 하고 건너뜀
            items[did] = dict(code=code, name=r["name"], t=dt.replace("T", " "), con="연결" in t, fix="정정" in t, rows=p["rows"],
                              cons=earn_consensus(code, ym))
            n += 1
        return n
    try:
        with cf.ThreadPoolExecutor(8) as ex: new = sum(ex.map(one, rows))
    except Exception as e:
        print("EARN scan err", e); new = 0
    json.dump(cache, open("earnings.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    # 종목별 하나로: 연결 우선, 그다음 최신(정정 반영)
    best = {}
    for did, it in items.items():
        if not it: continue
        b = best.get(it["code"])
        if b is None or (it["con"], it["t"]) > (b["con"], b["t"]): best[it["code"]] = dict(it, id=did)
    out = []
    for it in best.values():
        R = it["rows"]; g = lambda k: R.get(k) or [None] * 7
        cs = it.get("cons") or {}
        out.append([it["code"], it["name"], it["t"], g("s"), g("o"), g("n"), [cs.get("s"), cs.get("o"), cs.get("n")], int(it["id"]), 1 if it["con"] else 0])
    out.sort(key=lambda x: x[2], reverse=True)
    print(f"EARN {qname}: 새로 {new}건 · 누적 {len(out)}종목")
    return dict(q=qname, end=since, items=out)

def rec_info(cdl, idx):
    """최근 1년 지수 폭락일(하루 -3% 이하, 5거래일 안 겹침)마다 이 종목이 폭락 전날 가격을 40거래일 안에 되찾았나
    반환 [폭락 횟수, 회복 횟수, 회복까지 걸린 거래일(중간값), 40거래일 안 최대 상승률%]"""
    try:
        if not idx or len(cdl) < 60: return None
        ks = sorted(k for k in idx if k != "_last")
        crash = []; last = -99
        for i in range(1, len(ks)):
            if idx[ks[i - 1]] and idx[ks[i]] / idx[ks[i - 1]] - 1 <= -0.03 and i - last > 5:
                crash.append((ks[i], ks[i - 1])); last = i
        pos = {x["d"].replace("-", "."): j for j, x in enumerate(cdl)}
        cl = [x["c"] for x in cdl]; n = k = 0; days = []
        for d, p in crash:
            j = pos.get(d); jp = pos.get(p)
            if j is None or jp is None: continue
            pre = cl[jp]; fut = cl[j:j + 41]
            hit = next((t for t, c in enumerate(fut) if t > 0 and c >= pre), None)
            if hit is None and len(fut) < 41: continue      # 아직 진행 중인 폭락은 빼고
            n += 1
            if hit is not None: k += 1; days.append(hit)
        med = sorted(days)[len(days) // 2] if days else None
        ral = 0.0
        for t in range(len(cl) - 1):
            if cl[t]: ral = max(ral, max(cl[t + 1:t + 41]) / cl[t] - 1)
        lw = [x.get("l") or x["c"] for x in cdl[-20:]]; lo20 = min(lw); age = len(lw) - 1 - max(i for i, v in enumerate(lw) if v == lo20)
        return [n, k, med, round(ral * 100), age, round(lo20)]   # 4 최근 20일 저점이 며칠 전인지, 5 그 저점
    except Exception:
        return None

def main():
    stocks = json.load(open("stocks.json", encoding="utf-8"))          # [[이름, 분류], ...]
    try: SEC = json.load(open("sectors.json", encoding="utf-8"))        # {이름: 섹터}
    except Exception: SEC = {}
    SECN = {norm(k): v for k, v in SEC.items()}
    ALIAS = {"에코프로머티": "에코프로머티리얼즈"}
    _kst = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    KRX_TODAY = {}
    if _kst.weekday() < 5 and (_kst.hour, _kst.minute) >= (15, 40):
        KRX_TODAY = krx_investor_today(_kst.strftime("%Y%m%d"))
    KRX_DATE = _kst.strftime("%Y.%m.%d")
    OPEN_NOW = _kst.weekday() < 5 and (9, 0) <= (_kst.hour, _kst.minute) < (15, 40)

    # 코드 캐시 (이전 실행 결과 재사용)
    try: cache = json.load(open("codes.json", encoding="utf-8"))
    except Exception: cache = {}
    codes = {}
    for name, fn in (("krx", krx_codes), ("naver_m", naver_m_codes), ("naver", naver_codes)):
        try:
            c = fn(); print(f"{name} codes: {len(c)}")
            if len(c) >= 1000: codes = c; break
        except Exception as e: print(f"{name} codes 실패: {e}")
    # 오늘 상장한 종목이 KRX 목록에 아직 없을 수 있어 네이버 목록으로 한 번 더 채움
    try:
        if codes:
            extra = naver_m_codes(); have = {v[0] for v in codes.values()}; added = 0
            for k, v in extra.items():
                if v[0] not in have: codes[k] = v; added += 1
            print("신규·누락 종목 추가:", added)
    except Exception as e: print("네이버 보충 실패:", e)
    if not codes: print("전체 목록 실패 → 캐시/다음 검색으로 개별 조회")

    # 데이터 소스 결정
    source = None
    for name, fn in (("naver", trend_naver), ("naver_m", trend_naver_m), ("daum", trend_daum)):
        try:
            rows = fn("005930"); source = fn; print("source:", name, "| 삼성전자 샘플:", rows[0]); break
        except Exception as e: print(name, "불가:", e)
    if source is None: sys.exit("데이터 소스 전부 실패")

    IDX = {}
    for label, sym in (("코스피", "069500"), ("코스닥", "229200")):      # KODEX200 · KODEX 코스닥150 로 시장 대신
        try:
            ic = candles(sym, 260)
            if ic:
                if OPEN_NOW and ic and ic[-1]["d"].replace("-", "") == _kst.strftime("%Y%m%d"): ic = ic[:-1]   # 장중엔 전날 마감 기준
                m = {r["d"].replace("-", "."): r["c"] for r in ic}; m["_last"] = ic[-1]["c"]; IDX[label] = m
                print("index proxy", label, sym, len(ic))
        except Exception as e: print("index err", label, e)

    # 가장 최근 지수 폭락일(하루 -2.5% 이하 & 20일선 대비 97 미만) — 하락장 판정은 이 날 기준으로 고정
    CRASH = {}
    for label, m in IDX.items():
        ks = sorted(k for k in m if k != "_last")
        for i in range(len(ks) - 1, max(20, len(ks) - 30), -1):
            c0, c1 = m[ks[i - 1]], m[ks[i]]
            ma20 = sum(m[k] for k in ks[i - 19:i + 1]) / 20
            if c0 and c1 / c0 - 1 <= -0.025 and c1 / ma20 * 100 < 97:
                CRASH[label] = [ks[i], round((c1 / c0 - 1) * 100, 2)]; break
    print("CRASH", CRASH)

    # ───────── 회사 체력: 연간 영업이익(네이버) — 일주일에 한 번만 새로 받음 (fin.json 캐시) ─────────
    try: FIN = json.load(open("fin.json", encoding="utf-8"))
    except Exception: FIN = {}
    FIN_TODAY = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    def _fnum(v):
        try: return float(str(v).replace(",", ""))
        except Exception: return None
    def fund(code):
        """[등급, 작년 영업이익(억), 올해 예상 영업이익(억)] · 등급 2=흑자+이익 증가(전망), 1=흑자, 0=적자"""
        c = FIN.get(code)
        if not c or (datetime.datetime.strptime(FIN_TODAY, "%Y-%m-%d") - datetime.datetime.strptime(c.get("t", "2000-01-01"), "%Y-%m-%d")).days >= 7:
            try:
                j = S.get(f"https://m.stock.naver.com/api/stock/{code}/finance/annual", timeout=15).json()["financeInfo"]
                T = j["trTitleList"]; R = {r["title"]: r["columns"] for r in j["rowList"]}; op = R.get("영업이익", {})
                g = lambda k: _fnum((op.get(k) or {}).get("value"))
                act = [g(t["key"]) for t in T if t.get("isConsensus") == "N"]
                est = [g(t["key"]) for t in T if t.get("isConsensus") == "Y"]
                c = dict(t=FIN_TODAY, op=act[-2:], ope=est[0] if est else None); FIN[code] = c
            except Exception:
                if not c: return None
        A = c["op"][-1] if c.get("op") else None
        P = c["op"][0] if len(c.get("op") or []) > 1 else None
        E = c.get("ope")
        if A is None: return None
        if A < 0 and (E is None or E < 0): q = 0
        elif A > 0 and ((E is not None and E >= A) or (E is None and P is not None and P > 0 and A >= P)): q = 2
        else: q = 1
        return [q, A, E]

    def resolve(name):
        k = norm(ALIAS.get(name, name))
        if k in codes: return codes[k]
        if name in cache: return tuple(cache[name])
        hit = daum_search(ALIAS.get(name, name))
        if hit: return hit
        return None

    cat_of = {norm(n): c for n, c in stocks}
    # 전 종목: KRX 목록 전체 + (목록에 없으면) 분류기 종목
    universe = []
    if codes:
        seen = set()
        for k, (code, disp, mkt) in codes.items():
            universe.append((disp, cat_of.get(k, 0), (code, disp, mkt))); seen.add(k)
        for n, c in stocks:
            if norm(ALIAS.get(n, n)) not in seen: universe.append((n, c, None))
    else:
        universe = [(n, c, None) for n, c in stocks]
    print("universe", len(universe))

    def job(item):
        name, cat, hit = item
        hit = hit or resolve(name)
        if not hit: return dict(name=name, cat=cat, err="코드 없음")
        code, disp, mkt = hit[0], hit[1] or name, hit[2] if len(hit) > 2 else ""
        err = ""
        for i in range(3):
            try:
                try: rows = source(code)
                except Exception as e0: rows = []; src_err = e0
                if not rows:
                    # 신규상장 첫날 등 수급표가 아직 없으면 일봉으로 표를 채움 (수급 칸은 '집계 전')
                    c0 = candles(code, 250) or []
                    if not c0: raise RuntimeError(f"수급·일봉 없음 {locals().get('src_err','')}")
                    rows = [dict(d=x["d"].replace("-", "."), close=x["c"], rate=(x["c"] / x["pc"] - 1) * 100 if x.get("pc") else 0.0,
                                 inst=None, frgn=None, hold=0.0) for x in reversed(c0[-20:])]
                mi = bi = si = ii = ti = lv = ipo = tday = rec = bot0 = botc = fu = None
                cdc = []
                try:
                    rec = None
                    cdl = candles(code, 250) or []
                    # 지지·저항 (신규상장은 공모가·상장 첫날 기준)
                    try:
                        if cdl:
                            if len(cdl) < 245: ipo = [cdl[0]["pc"], cdl[0]["d"]]
                            cdc = cdl[:-1] if (OPEN_NOW and len(cdl) > 60 and cdl[-1]["d"].replace("-", "") == _kst.strftime("%Y%m%d")) else cdl; _lv = sr.find_levels(cdc, ipo=ipo[0] if ipo else None); sr.track(cdc, _lv); lv = sr.encode(_lv)
                            x = cdl[-1]; tday = [x["d"], x["o"], x["h"], x["l"], x["c"], x["v"]]
                            if CHARTS: write_chart(code, cdl)
                    except Exception as e:
                        print("level err", code, e)
                    cd = cdl[-130:] if len(cdl) >= 40 else None
                    rec = rec_info(cdc if cdl else cdl, IDX.get(mkt)) if cdl else None
                    bot0 = bottom_info(cdc[-130:], [x for x in rows if x["d"] != KRX_DATE]) if (cdl and cdc is not cdl and len(cdc) >= 40) else None
                    botc = None
                    try:
                        cr = CRASH.get(mkt)
                        if cr and cdl:
                            ci = next((i for i in range(len(cdl) - 1, -1, -1) if cdl[i]["d"].replace("-", ".") == cr[0]), None)
                            if ci is not None and ci >= 40:
                                botc = bottom_info(cdl[:ci + 1][-130:], [x for x in rows if x["d"] <= cr[0]])
                    except Exception as e: print("botc err", code, e)
                    fu = None
                    try:
                        f0 = fund(code)
                        rel = None
                        cr = CRASH.get(mkt); im = IDX.get(mkt) or {}
                        if cr and cdl:
                            ci = next((i for i in range(len(cdl) - 1, -1, -1) if cdl[i]["d"].replace("-", ".") == cr[0]), None)
                            if ci is not None and ci >= 200:
                                i0 = max(0, ci - 249)
                                k0, k1 = cdl[i0]["d"].replace("-", "."), cdl[ci]["d"].replace("-", ".")
                                if im.get(k0) and im.get(k1) and cdl[i0]["c"]:
                                    rel = round((cdl[ci]["c"] / cdl[i0]["c"]) / (im[k1] / im[k0]) - 1, 3)
                        if f0: fu = [f0[0], rel, f0[1], f0[2]]
                    except Exception as e: print("fund err", code, e)
                    if cd:
                        # 투자자별 집계가 아직 안 올라온 날은 종가만 먼저 표에 넣고 수급 칸은 '집계 전'
                        cdd = cd[-1]["d"].replace("-", ".")
                        if rows and cdd > rows[0]["d"]:
                            prev = rows[0]["close"] or cd[-2]["c"]
                            k = KRX_TODAY.get(code, {}) if cdd == KRX_DATE else {}
                            rows.insert(0, dict(d=cdd, close=cd[-1]["c"], rate=(cd[-1]["c"] / prev - 1) * 100 if prev else 0,
                                                inst=k.get("inst"), frgn=k.get("frgn"), hold=rows[0]["hold"]))
                        mi = macd_info(cd); bi = bottom_info(cd, rows); ii = ind_info(cd, IDX.get(mkt)); ti = tech_info(cd)
                        si = state_info(cd, rows, bi, IDX.get(mkt))
                        if si is not None and bi:
                            # 반등 기대 점수 100: 고점 대비 낙폭 40 · 올해 주도주 25 · 바닥 상태 15 · 지금 눌림 20
                            def _lin(x, x0, x1, p):
                                r = (x - x0) / (x1 - x0); return p * max(0.0, min(1.0, r))
                            pot = _lin(bi[7], 10, 50, 40) + _lin(bi[9], 0, 100, 25) + (15 if si[0] == 1 else 8 if si[0] == 2 else 0) + _lin(100 - bi[2], 0, 25, 20)
                            si[6] = round(pot)
                except Exception as e:
                    print("candle err", code, e)
                j = judge(rows)
                sec = SECN.get(norm(name)) or SECN.get(norm(disp)) or ""
                fx = fz = None
                try:
                    fx = fx_stage(rows)
                    fz = {x["d"]: x["frgn"] * x["close"] / 1e8 for x in rows[:20] if x.get("frgn") is not None and x.get("close")}
                except Exception as e: print("fx err", code, e)
                return dict(name=disp, cat=cat, code=code, mkt=mkt, days=rows[:7], macd=mi, bottom=bi, sec=sec, state=si, ind=ii, tech=ti, lv=lv, ipo=ipo, tday=tday, rec=rec, bot0=bot0, botc=botc, fu=fu, fx=fx, fz=fz, **j)
            except Exception as e:
                err = str(e); time.sleep(1 + i)
        return dict(name=name, cat=cat, code=code, err=err)

    with cf.ThreadPoolExecutor(8) as ex: rows = list(ex.map(job, universe))
    ok = [r for r in rows if "err" not in r]; bad = [r for r in rows if "err" in r]
    # 같은 종목코드가 두 이름으로 들어온 경우 하나로 (분류기 이름 우선, 그다음 짧은 이름)
    byc = {}
    for r in ok:
        k = r["code"]
        if k not in byc or (r["cat"] and not byc[k]["cat"]) or (bool(r["cat"]) == bool(byc[k]["cat"]) and len(r["name"]) < len(byc[k]["name"])):
            byc[k] = r
    ok = list(byc.values())
    print("ok", len(ok), "bad", len(bad), [(b["name"], b["err"]) for b in bad][:15])

    # 차트가 절반 넘게 비면 저장하지 않음 → '판단 보류'만 뜨는 데이터로 덮어쓰지 않고 직전 데이터를 유지
    nb = sum(1 for r in ok if r.get("bottom"))
    print("차트 있는 종목", nb, "/", len(ok))
    if nb < len(ok) * 0.5: sys.exit("차트 데이터가 절반도 안 옴 → 저장하지 않고 중단")

    if not CAPS:
        try: naver_m_codes()
        except Exception as e: print("시총 목록 실패:", e)
    for r in ok: r["cap"] = CAPS.get(r["code"])
    print("시총 채움", sum(1 for r in ok if r.get("cap")), "/", len(ok))
    # 시장 전체 외국인 단계: 전 종목 외국인 순매수 금액을 날짜별로 더함 (집계가 덜 된 날은 제외)
    FXM = {}
    try:
        for lab in ("코스피", "코스닥"):
            rs = [r for r in ok if r.get("mkt") == lab and r.get("fz")]
            if not rs: continue
            agg, cnt = {}, {}
            for r in rs:
                for d, a in r["fz"].items(): agg[d] = agg.get(d, 0) + a; cnt[d] = cnt.get(d, 0) + 1
            ds = sorted((d for d in agg if cnt[d] >= len(rs) * 0.6), reverse=True)[:20]
            st = fx_stage_amt([agg[d] for d in ds])
            if st: FXM[lab] = st + [[[d, round(agg[d])] for d in ds[:10]]]
        print("FXM", {k: v[:5] for k, v in FXM.items()})
    except Exception as e: print("FXM err", e)
    SHORT = None
    try: SHORT = short_scan(ok, datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9))
    except Exception as e: print("short err", e)
    FCD = None
    try: FCD = fx_cost(ok, datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9))
    except Exception as e: print("fxcost err", e)
    for r in ok: cache[r["name"]] = [r["code"], r["name"], r["mkt"]]
    json.dump(cache, open("codes.json", "w", encoding="utf-8"), ensure_ascii=False)

    ok.sort(key=lambda r: (-r["st"], r["ss"], -(r["days"][0]["frgn"] or 0)))
    kst = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    compact = [[r["name"], r["cat"], r["code"], r["mkt"], r["mark"], r["txt"], r["st"], r["ss"], round(r["s3"]), round(r["s5"]),
                [[d["d"], d["close"], round(d["rate"], 2), None if d["inst"] is None else round(d["inst"]), None if d["frgn"] is None else round(d["frgn"]), round(d["hold"], 2)] for d in r["days"]], r.get("macd"), r.get("bottom"), r.get("sec", ""), r.get("state"), r.get("ind"), r.get("tech"), r.get("lv"), r.get("tday"), r.get("ipo"), r.get("rec"), r.get("bot0"), r.get("botc"), r.get("fu"), r.get("cap"), r.get("fx"), r.get("sh"), r.get("fc")] for r in ok]
    import collections as _c
    print("STATE", _c.Counter((r.get("state") or [None])[0] for r in ok))
    print("macd ok", sum(1 for r in ok if r.get("macd")), "/", len(ok))
    # 시장 패닉 게이지
    withb = [r for r in ok if r.get("bottom")]
    gauge = None
    if withb:
        n = len(withb)
        kospi_gap = None
        try:
            kc = None
            for sym in ("KOSPI", "069500"):      # 코스피 지수 → 안 되면 KODEX200으로 대신
                kc = candles(sym, 260)
                if kc: print("kospi proxy:", sym); break
            if kc:
                cl = [r["c"] for r in kc]; kospi_gap = round(cl[-1] / (sum(cl[-20:]) / 20) * 100, 1)
                hist = kospi_history(kc)
                json.dump(hist, open("history.json", "w", encoding="utf-8"), ensure_ascii=False)
                for h in hist:
                    if h["d"][5:] in ("06-12", "06.12", "07-08", "07.08", "07-21", "07.21", "07-28", "07.28", "10-13", "10.13", "10-14", "10.14", "10-15", "10.15"):
                        print("KOSPI", h)
        except Exception as e: print("kospi hist err", e)
        gaps = sorted(r["bottom"][2] for r in withb)
        gauge = dict(n=n, rsi30=round(100 * sum(1 for r in withb if r["bottom"][1] <= 30) / n, 1),
                     low20=round(100 * sum(1 for r in withb if r["bottom"][5]) / n, 1),
                     gap90=round(100 * sum(1 for r in withb if r["bottom"][2] <= 90) / n, 1),
                     median_gap=gaps[n // 2], kospi_gap=kospi_gap,
                     score3=sum(1 for r in withb if r["bottom"][0] >= 3 and not r["bottom"][6]))
        print("GAUGE", gauge)
    inv_base = next((d["d"] for d in ok[0]["days"] if d["frgn"] is not None), "") if ok else ""
    px_base = ok[0]["days"][0]["d"] if ok else ""
    mktchg = {}; mkth = {}
    for lb, m in IDX.items():
        ks = sorted(k for k in m if k != "_last")
        if len(ks) >= 2 and m[ks[-2]]:
            mktchg[lb] = [ks[-1], round((m[ks[-1]] / m[ks[-2]] - 1) * 100, 2)]
            mkth[lb] = [[ks[i], round((m[ks[i]] / m[ks[i-1]] - 1) * 100, 2)] for i in range(max(1, len(ks) - 8), len(ks))]   # 최근 지수 일별 등락 (반등장 성적표용)
    try: json.dump(FIN, open("fin.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    except Exception as e: print("fin save err", e)
    data = dict(mkt=mktchg, mkth=mkth, crash=CRASH, updated=kst.strftime("%Y-%m-%d %H:%M"), base=px_base + ("" if inv_base == px_base else f" 종가 · 수급은 {inv_base[5:]}까지") + (" (당일 수급은 거래소 잠정치)" if KRX_TODAY and inv_base == px_base else ""), count=len(ok),
                gauge=gauge, earn=earnings_scan(ok, kst), elec=elec_odds(), macro=macro_snap(), idx=idx_snap(), rows=compact, missing=[b["name"] for b in bad if b["cat"]],
                fxm=FXM, short=SHORT, fcd=FCD)
    json.dump(data, open("data.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    if len(ok) < len(universe) * 0.5: sys.exit("절반 이상 실패 — 차단 의심")

if __name__ == "__main__":
    _wd.start(); main(); _wd.cancel()
