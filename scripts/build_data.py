#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
打折窗口溫度計 —— 資料產生器（GitHub Action 在雲端跑這支，產出 docs/data.json）。

純讀取 FinMind，不下單、非投資建議、非買賣訊號。stdlib only（無外部相依）。

★ 同步提醒（[決策] 給未來的你）：
  這支是 ~/.claude/skills/tw-value-investing 裡 fetch_*.py / discount_window.py 的「獨立複本」，
  因為 GitHub Action 在雲端跑、碰不到你本機的 skill。
  前提：兩邊算法要一致才有意義。
  已知代價：skill 改了算法，這支「不會自動跟上」——要手動同步過來。
  ⇒ 排錯線索：若網站分數跟本機 skill 對不上，先懷疑這裡是舊版、需要同步。

市場恐慌度用「方向性/絕對值」，不用歷史位階——位階在多頭趨勢會失真（原型實測踩過的坑）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import statistics as st
import sys
import time
from pathlib import Path
from urllib import error, parse, request

API = "https://api.finmindtrade.com/api/v4/data"
TOKEN = os.environ.get("FINMIND_TOKEN", "")
ROOT = Path(__file__).resolve().parents[1]

# 進場時機權重（透明、未回測調參；故意笨而誠實，避免過度擬合）
W_VALUE, W_FUND, W_MARKET = 0.40, 0.25, 0.35

PER_DEFAULT_DAYS = 1825    # 本益比位階的預設比較區間（近 5 年）
PER_MIN_SAMPLES = 200      # 自訂區間的樣本下限（一年約 245 個交易日），不足就退回預設
PER_MIN_COVERAGE = 0.85    # 區間內「有本益比」的交易日比例；低於此改用股價淨值比
SINCE_RE = re.compile(r"@since=(\d{4})-(\d{2})(?:-(\d{2}))?")
TAGS_RE = re.compile(r"@tags=([^\s@]+)")   # @tags=電網,散熱（逗號分隔、可複選；供網站題材篩選）


def _get(dataset, data_id, start_date):
    params = {"dataset": dataset, "start_date": start_date}
    if data_id:
        params["data_id"] = data_id
    if TOKEN:
        params["token"] = TOKEN
    url = API + "?" + parse.urlencode(params)
    try:
        with request.urlopen(url, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        return {"_error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"_error": str(exc)}
    if payload.get("status") != 200:
        return {"_error": payload.get("msg", "unknown")}
    rows = payload.get("data", [])
    if LIVE and data_id in LIVE and dataset in ("TaiwanStockPrice", "TaiwanStockPER"):
        rows = _append_live(dataset, data_id, rows)
    return rows


# ── 盤中暫估 ─────────────────────────────────────────────────────────
# FinMind 的日資料收盤後才有；盤中模式用證交所 MIS 即時報價（約 5 秒延遲）
# 補一筆「今天」：股價直接用現價，PER／PBR 用「昨天的值 × 現價／昨收」推出來
# （盤中 EPS、淨值不會變，所以比例換算等於 FinMind 收盤後會給的值）。
# 18:00 的正式排程不帶 LIVE，會用 FinMind 的正式資料整份蓋過去。
LIVE: dict = {}          # code → (現價, 昨收)；"TAIEX" 是加權指數
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
TPE = dt.timezone(dt.timedelta(hours=8))


def _mis_price(m):
    """成交價；這一刻剛好沒成交（z 是 "-"）就退回最近一筆成交，再不行用最佳買賣價中間。"""
    for v in (m.get("z"), (m.get("trade") or {}).get("z")):
        if v and v != "-":
            return float(v)
    a = (m.get("a") or "").split("_")[0]
    b = (m.get("b") or "").split("_")[0]
    if a and b and a != "-" and b != "-":
        return (float(a) + float(b)) / 2
    return None


def fetch_live(codes):
    """抓即時報價填進 LIVE。回傳報價時間 "HH:MM"；今天沒開盤（假日）或抓不到回 None。

    不知道每檔是上市還是上櫃，所以 tse_／otc_ 兩個頻道都問，MIS 只會回存在的那個。
    """
    today = dt.datetime.now(TPE).strftime("%Y%m%d")
    chans = ["tse_t00.tw"] + [f"{ex}_{c}.tw" for c in codes for ex in ("tse", "otc")]
    got, stamp = {}, None
    for i in range(0, len(chans), 40):            # 一次問太多頻道 MIS 會回空
        url = MIS + "?" + parse.urlencode({"ex_ch": "|".join(chans[i:i + 40]),
                                           "json": 1, "delay": 0})
        req = request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        for attempt in range(3):      # GitHub 機器連 MIS 偶爾逾時（2026-11-06 實測 4 次有 1 次）
            try:
                with request.urlopen(req, timeout=20) as resp:
                    msg = json.loads(resp.read().decode("utf-8")).get("msgArray") or []
                break
            except Exception as exc:  # noqa: BLE001
                print(f"::warning::MIS 即時報價抓取失敗（第 {attempt + 1} 次）：{exc}")
                if attempt == 2:
                    return None
                time.sleep(5 * (attempt + 1))
        for m in msg:
            if m.get("d") != today:                # 假日 MIS 回的是上一個交易日
                continue
            p, y = _mis_price(m), m.get("y")
            if not p or not y or y == "-":
                continue
            key = "TAIEX" if m.get("c") == "t00" else m.get("c")
            got[key] = (p, float(y))
            if key == "TAIEX":
                stamp = (m.get("t") or m.get("%") or "")[:5]
    if "TAIEX" not in got:
        print("::notice::今天沒有盤中報價（休市或還沒開盤）")
        return None
    missing = [c for c in codes if c not in got]
    if missing:
        print(f"::warning::這幾檔沒有盤中報價、沿用昨收：{', '.join(missing)}")
    LIVE.update(got)
    return stamp


def _append_live(dataset, code, rows):
    if isinstance(rows, dict) or not rows:
        return rows
    today = dt.datetime.now(TPE).date().isoformat()
    rows = sorted(rows, key=lambda r: r["date"])
    if rows[-1]["date"] >= today:                 # FinMind 已經有今天的正式值，不用估
        return rows
    p, y = LIVE[code]
    r = dict(rows[-1])
    r["date"] = today
    if dataset == "TaiwanStockPrice":
        r["close"] = p
    else:
        k = p / y
        for key in ("PER", "PBR"):
            if r.get(key):
                r[key] = r[key] * k
    return rows + [r]


def clamp(x, lo=0.0, hi=100.0):
    return max(lo, min(hi, x))


def load_watchlist():
    """每行一檔：`CODE  # 名稱 [@since=YYYY-MM 理由]`；# 開頭整行為註解。

    @since 把「估值位階」的比較起點釘死在某一天，算成 data.json 的 alt，
    只有網站「客製」模式用；標準那套永遠照近 5 年滾動算。
    起算日＝「這家公司現在這個樣子」的全部歷史，正當理由只有兩種：
      ① 業態變過（季營益率有站得住的新台階）→ 從台階那一季起算，區間變短
      ② 循環股（營益率大起大落、會掉回來）→ 拉長到涵蓋完整循環，區間變長

    ［決策 2026-09-11｜需求人］@since 必須附理由，沒寫理由就不生效。
      前提：比較區間是「能把任何股票調到看起來便宜」的參數。實測 2026-09-11：
        全域從 5 年改 3 年，追蹤清單 8 檔「全部」變便宜、沒有一檔變貴
        （富喬 51→67 直接跨進「打折中」），而且跟是不是 AI 股無關——
        縮區間的實際效果是刪掉 2021–22 的低估值年代，不是校正業態。
      已知代價：想臨時試不同區間會很麻煩，得先寫個理由進 watchlist。這是刻意的摩擦。
      ⇒ 排錯線索：某檔位階看起來不合理時，先看卡片上標的區間是不是被改過。
    ［更新 2026-09-15｜需求人］十檔全部設了 @since（需求人要求，日期交給主對話決定）。
      前提仍成立（縮短區間實測仍一律變便宜：台達電若設 2025-01，便宜度 +30），所以新設的
        8 檔起算日「全部早於」近 5 年的起點，沒有一檔是縮短；8 檔合計便宜度 −16（變貴、較保守）。
        判準（營益率台階站不站得住、循環股拉長）寫在 watchlist.txt 檔頭。
      已知代價：拉長到 2010 的 5 檔，Action 與瀏覽器歷史圖每次都要多抓約 3 倍的 PER 資料。

    用固定起始日而非「近 N 年」：業態改變是事件，不是滾動窗。寫「近 3 年」的話
    明年會自動變成從隔年起算，基準會無聲漂移。

    回傳 [{code, name, since, why}, ...]
    """
    out = []
    path = ROOT / "watchlist.txt"
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        code, _, comment = line.partition("#")
        code = code.strip()
        if not code:
            continue
        tags = []
        mt = TAGS_RE.search(comment)
        if mt:
            tags = [t.strip() for t in mt.group(1).split(",") if t.strip()]
            comment = comment[:mt.start()] + comment[mt.end():]   # 先摘掉，名稱／理由才不會吃到
        since = why = None
        m = SINCE_RE.search(comment)
        if m:
            name = comment[:m.start()].strip()
            why = comment[m.end():].strip()
            try:
                since = dt.date(int(m.group(1)), int(m.group(2)),
                                int(m.group(3) or 1)).isoformat()
            except ValueError:
                print(f"::warning::{code} 的 {m.group(0)} 不是有效日期，忽略")
                since = None
            if since and not why:
                print(f"::warning::{code} 設了 {m.group(0)} 但沒寫理由 → 不生效（理由必填）")
                since = None
        else:
            name = comment.strip()
        out.append({"code": code, "name": name, "since": since, "why": why, "tags": tags})
    return out


def market_fear():
    start = (dt.date.today() - dt.timedelta(days=420)).isoformat()
    rows = _get("TaiwanStockPrice", "TAIEX", start)
    if isinstance(rows, dict) or len(rows) < 130:
        return {"error": "TAIEX 資料不足", "score": 50}
    rows = sorted(rows, key=lambda x: x["date"])
    closes = [r["close"] for r in rows]
    c = closes[-1]
    ma120 = sum(closes[-120:]) / 120
    bias = (c - ma120) / ma120 * 100
    hi = max(closes[-250:]) if len(closes) >= 250 else max(closes)
    dd = (c - hi) / hi * 100
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    vol = st.pstdev(rets[-20:]) * (252 ** 0.5) * 100
    f_bias = clamp(50 - bias * 3.3)
    f_dd = clamp(-dd * 2.5)
    f_vol = clamp((vol - 12) / 26 * 100)
    score = round(0.4 * f_bias + 0.3 * f_dd + 0.3 * f_vol)

    margin_note = margin_context()

    # ［決策 2026-10-16｜需求人］恐慌端切成兩格（≥80 另立），貪婪端維持一格。
    #   前提：2026-10-16 用 TAIEX 2000-2026、6118 個進場日、持有一年回測：
    #     恐慌 65–79 一年後中位 +9.8%／勝率 80%，≥80 是 +20.0%／勝率 90%——
    #     混在同一格等於把「普通機會」和「三年一次的機會」貼同一張標籤。
    #     貪婪端相反：<20 是 +7.9%、20–39 是 +9.6%，勝率都是 68%，連期間最深
    #     虧損都是 <20 這組較淺（-6.8% vs -8.7%）。切下去會宣告一個資料
    #     不支持的差別，等於加一個會騙人的標籤。
    #   已知代價：看起來不對稱、像少寫了一格，每個接手的人都會想「補上」。
    #     ≥80 的門檻本身也只有 9 次事件撐著，信賴區間很寬。
    #   ⇒ 排錯線索：想補「極度貪婪」之前先重跑回測；貪婪端兩組只要還是
    #     同勝率同風險，這個不對稱就是對的，不是漏寫。
    tag = ("極度恐慌(罕見)" if score >= 80 else "恐慌(機會)" if score >= 65
           else "中性" if score >= 40 else "貪婪(該收手)")
    return {"score": score, "tag": tag, "close": round(c), "bias": round(bias, 1),
            "dd": round(dd, 1), "vol": round(vol, 1), "date": rows[-1]["date"],
            "margin_note": margin_note}


def margin_context():
    """融資餘額：近一年位階 ＋ 近一月變化。純顯示、不進任何分數。

    ［決策 2026-09-09｜需求人］不用「距某個基準日 +N%」的講法。
      前提：基準日若跟著產出日往前滑，百分比會混進「基準自己在動」的雜訊。
        實例：2026-09-03→09-09，融資餘額只從 5857 億變 5863 億（+0.1%），
        但舊寫法顯示的數字從 +161% 掉到 +158%，看起來像降溫、方向還是反的。
      已知代價：位階需要一整年的樣本，上市未滿一年或 FinMind 缺資料時就顯示不出來。
      ⇒ 排錯線索：這裡刻意「自己抓自己的區間」，不要再共用 market_fear() 的 start
        （舊版就是沿用那個 420 天視窗，才讓基準日變成沒有意義的『420 天前』）。
    """
    start = (dt.date.today() - dt.timedelta(days=400)).isoformat()
    rows = _get("TaiwanStockTotalMarginPurchaseShortSale", None, start)
    if isinstance(rows, dict):
        return ""
    rows = sorted([r for r in rows if r.get("name") == "MarginPurchaseMoney"],
                  key=lambda x: x["date"])
    rows = [r for r in rows if r.get("TodayBalance")]
    if len(rows) < 60:
        return ""
    last = rows[-1]
    cut = (dt.date.fromisoformat(last["date"]) - dt.timedelta(days=365)).isoformat()
    win = [r["TodayBalance"] / 1e8 for r in rows if r["date"] >= cut]
    if len(win) < 200:          # 一年約 240 個交易日；樣本不足就別謊稱「近一年位階」
        return ""
    now = last["TodayBalance"] / 1e8
    pctl = round(sum(1 for v in win if v <= now) / len(win) * 100)
    # 用 " · " 分段，前端會拆成獨立區塊各自換行（不然「位階」和「91%」會被拆兩行）
    note = f"融資餘額 {now:.0f} 億 · 近一年位階 {pctl}%（{min(win):.0f}–{max(win):.0f}）"

    m1 = (dt.date.fromisoformat(last["date"]) - dt.timedelta(days=30)).isoformat()
    prior = [r for r in rows if r["date"] <= m1]
    if prior and prior[-1]["TodayBalance"]:
        chg = (last["TodayBalance"] / prior[-1]["TodayBalance"] - 1) * 100
        note += f" · 近一月 {chg:+.0f}%"
    return note


def _band(rows, start, code, eff_since):
    """估值位階：把某個起算日的視窗算成位階。eff_since=None 代表標準（近 5 年）那一套。

    預設用本益比（PER）；PER 覆蓋率太低時自動改用股價淨值比（PBR）。

    ［決策 2026-09-11｜需求人］換不換尺看「資料覆蓋率」，不看「數值極不極端」。
      前提：公司虧損時 FinMind 的 PER 是空值，而缺的那段正是景氣循環的谷底。
        於是「五年位階」實際上只跟「有賺錢的那半個循環」比，會把循環頂部誤讀成便宜。
        實測 2026-09-11 覆蓋率：德宏 30%、南亞科 49%、群創 54%、富喬 63%，其餘六檔 100%。
        淨值不會趨近 0，這四檔的 PBR 覆蓋率都是 100%，所以 PBR 是還能用的那把尺。
        （不用「PER 最大值／中位數」之類的極端度判準：那會把「股價真的漲很多」
        誤判成「儀器壞了」——南亞科 PBR 0.48→8.11 是真實漲幅，不是資料問題。）
      已知代價：PBR 位階在多頭趨勢裡會單向偏高（淨值增長慢、股價漲得快），
        換成 PBR 的股票會普遍顯得貴。這跟 market_fear() 當初決定「不用位階」
        是同一個毛病；這裡沒有更好的替代品，但總比拿半個循環當基準好。
      ⇒ 排錯線索：某檔便宜度突然大變，先看卡片標的是 PER 還是 PBR，
        以及覆蓋率是不是剛好跨過 85% 門檻。

    TaiwanStockPER 這支 API 同時回 PER 與 PBR，換尺不用多打一次；呼叫端抓一次
    資料、用兩個起算日各算一次視窗（標準／客製），不會多打 API。
    """
    win = [r for r in rows if r["date"] >= start]
    if len(win) < PER_MIN_SAMPLES:
        return None

    n_per = sum(1 for r in win if r.get("PER"))
    cov = n_per / len(win)
    metric, why = "per", None
    if cov < PER_MIN_COVERAGE:
        metric = "pbr"
        why = (f"區間內只有 {cov * 100:.0f}% 的交易日有本益比"
               f"（虧損時沒有），改用股價淨值比")
        print(f"::notice::{code} 本益比覆蓋率 {cov * 100:.0f}% → 改用 PBR 算位階")

    key = "PER" if metric == "per" else "PBR"
    vals = [r[key] for r in win if r.get(key)]
    if len(vals) < PER_MIN_SAMPLES:
        return None
    now = vals[-1]
    below = sum(1 for v in vals if v <= now)
    nd = 2 if metric == "pbr" else 1          # PBR 小數點後兩位才看得出差別
    return {"metric": metric, "why": why, "now": round(now, 2),
            "pctl": round(below / len(vals) * 100),
            "min": round(min(vals), nd), "median": round(sorted(vals)[len(vals) // 2], nd),
            "max": round(max(vals), nd),
            "since": eff_since, "n": len(vals), "coverage": round(cov * 100)}


def revenue_data(code):
    """回傳：最新單月營收 YoY（計分/顯示用）＋ 近 36 個月的月營收明細（供圖表）。

    ［決策 2026-09｜需求人］基本面分數用「單月 YoY」（不用近3月平均）。
      前提：需求人偏好簡單透明的分數，成長動能改用「歷年營收圖」自己判讀。
      已知代價：單月 YoY 有雜訊——但點開圖表可補足趨勢判斷。
    """
    start = (dt.date.today() - dt.timedelta(days=1500)).isoformat()  # ~49 個月，讓最近36月都有 YoY
    rows = _get("TaiwanStockMonthRevenue", code, start)
    if isinstance(rows, dict) or len(rows) < 13:
        return None
    rows = sorted(rows, key=lambda x: (x["revenue_year"], x["revenue_month"]))
    hist = []
    for i, r in enumerate(rows):
        yoy = None
        if i >= 12 and rows[i - 12]["revenue"]:
            yoy = round((r["revenue"] - rows[i - 12]["revenue"]) / rows[i - 12]["revenue"] * 100, 1)
        hist.append({"ym": f"{r['revenue_year']}-{r['revenue_month']:02d}",
                     "rev": round(r["revenue"] / 1e8, 1), "yoy": yoy})
    return {"latest_yoy": hist[-1]["yoy"], "history": hist[-36:]}


def price_series(code, fix=None):
    """近 ~130 天日收盤：最新收盤 + 近 65 筆（現價火花線用）。

    fix 有值時把除權日之前的收盤換算到「今天的股數」，否則火花線會有一道
    斷崖（緯穎 7800→2610），卡片上的區間漲跌會顯示成假崩盤 -70%。
    """
    start = (dt.date.today() - dt.timedelta(days=130)).isoformat()
    rows = _get("TaiwanStockPrice", code, start)
    if isinstance(rows, dict) or not rows:
        return None
    rows = sorted(rows, key=lambda x: x["date"])
    f, ex = (fix["factor"], fix["from"]) if fix else (1.0, None)
    closes = [round(r["close"] / f, 2) if (ex and r["date"] < ex) else round(r["close"], 2)
              for r in rows]
    return {"last": closes[-1], "spark": closes[-65:]}


# ── 配股（盈餘轉增資）造成的「分母沒跟上」校正 ──────────────────────
STEP_TOL = 0.12      # 跳階比值離 1 多遠才算「真的跳了」（低於此＝公司自身雜訊）
MATCH_TOL = 0.10     # 跳階幅度要跟配股公告對到 10% 以內才採用


def _share_bias(fs_rows, bs_rows):
    """逐季算「股本推得的股數 ÷ EPS 推得的股數」。

    這個比值不會等於 1，而且每家公司各有各的固定落差：IncomeAfterTaxes 含少數股權、
    EPS 用的是加權平均股數，再加上庫藏股與員工認股。實測台達電長年 0.87、
    群創 0.98。所以判準是「它有沒有跳階」，不是「它等不等於 1」——
    2026-10-15 第一版用後者，一口氣誤擋了 14 檔裡的 5 檔。
    """
    cap = {r["date"]: r["value"] for r in bs_rows
           if r.get("type") == "CapitalStock" and r.get("value")}
    eps = {r["date"]: r["value"] for r in fs_rows
           if r.get("type") == "EPS" and r.get("value")}
    ni = {r["date"]: r["value"] for r in fs_rows
          if r.get("type") == "IncomeAfterTaxes" and r.get("value")}
    out = {}
    for d in cap:
        if d in eps and d in ni and eps[d] and ni[d] / eps[d] > 0:
            out[d] = (cap[d] / 10) / (ni[d] / eps[d])
    return out


def share_base_fix(code):
    """偵測「FinMind 的每股數字還停在配股前的股數」，回傳校正係數。

    回傳 {"factor": f, "from": 除權日}  → 把該日起的 PER／PBR 乘上 f
         None                          → 一致，什麼都不用做
         ("refuse", 原因)              → 兩個來源對不起來，本次不計分

    ［決策 2026-10-15｜需求人］係數每次 build 現算，不寫死，也不設到期日。
      前提：FinMind 的 TaiwanStockPER 分子用除權後股價、分母用各季「原始公布」的 EPS。
        配股當天股數變多、股價等比例下修，但已公布的舊 EPS 不會追溯重編，於是
        除權日之後的 PER／PBR 整段被壓低（緯穎 6669：9/1 的 25.01 → 9/2 的 8.37）。
        PBR 同步被壓低，所以「覆蓋率不足改用 PBR」那條備援救不了這個洞。
      為什麼堅持要兩個獨立來源才動手：
        ① 除權公告（TaiwanStockDividend 的股票股利）說「該乘多少」——精確值，拿來當係數。
        ② 股數跳階（_share_bias 最新一季 ÷ 歷季中位數）說「現在到底還歪不歪」——拿來當開關。
        沒跳階就什麼都不做。FinMind 哪天把 EPS 補正，EPS 推得的股數跟著變大、
        ②自動回到 1，這段程式自己退休，不需要有人記得回來拆，也不會變成雙重校正。
        ①②對不上（例如 FinMind 只補正了其中一季）＝我們看不懂現況 → 不猜，停手並警告。
      已知代價：
        ⒜ 只修「最近一次」配股。更早的配股在它當年的失真期間仍留在位階基準裡，
           那些點偏便宜。影響小，不處理。
        ⒝ 配股小於約 1.5 元（係數 1.15）會被當成雜訊放過——台達電這類公司光是
           少數股權就讓比值飄到 1.07。小配股造成的失真本來也小，不值得冒誤判的險。
        ⒞ 除權後、含新股數的資產負債表出來前，兩邊都還是舊股數＝測不到跳階，
           這段期間不會校正。方向是安全的（寧可不動），但不是沒有空窗。
        ⒟ 若 FinMind 改成提供還原股價（把除權前股價往下調），②量的是 EPS 那一側、
           量不到價格那一側，會變成「除權後修對、除權前反而被壓低」。機率低
           （這條序列是照抄 TWSE 每日公布值，TWSE 不回頭改），但不是零。
      ⇒ 排錯線索：某檔便宜度突然大變，先看 Action log 有沒有本函式的 notice／warning，
        再看 data.json 的 per_fix 欄位。
    """
    start = f"{dt.date.today().year - 3}-01-01"
    fs = _get("TaiwanStockFinancialStatements", code, start)
    bs = _get("TaiwanStockBalanceSheet", code, start)
    if isinstance(fs, dict) or isinstance(bs, dict) or not fs or not bs:
        return None                       # 查不到財報就當沒事，不冒然停掉計分
    bias = _share_bias(fs, bs)
    if len(bias) < 4:
        return None
    step = bias[max(bias)] / st.median(bias.values())
    if abs(step - 1) <= STEP_TOL:
        return None                       # 沒跳階（FinMind 補正後也走這條）

    dv = _get("TaiwanStockDividend", code, start)
    events = sorted(
        (r["StockExDividendTradingDate"],
         1 + ((r.get("StockEarningsDistribution") or 0)
              + (r.get("StockStatutorySurplus") or 0)) / 10)
        for r in (dv if isinstance(dv, list) else [])
        if r.get("StockExDividendTradingDate")
        and (r.get("StockEarningsDistribution") or 0) + (r.get("StockStatutorySurplus") or 0) > 0
    )
    if events:
        ex, factor = events[-1]
        if abs(step - factor) / factor <= MATCH_TOL:
            print(f"::notice::{code} 每股數字仍停在 {ex} 配股前的股數"
                  f"（股數跳階 {step:.3f}、配股公告 {factor:.3f}）"
                  f" → {ex} 起的 PER/PBR ×{factor:.4f}")
            return {"factor": round(factor, 6), "from": ex}

    why = (f"股本與 EPS 推得的股數差了 {step:.2f} 倍，但找不到對得上的配股紀錄")
    print(f"::warning::{code} {why} → 本次不校正、不計分")
    return ("refuse", why)


def apply_share_fix(rows, fix):
    """把除權日（含）之後的 PER／PBR 乘回配股前的尺度，讓整段歷史同一把尺。"""
    if not fix:
        return rows
    f, ex = fix["factor"], fix["from"]
    out = []
    for r in rows:
        if r["date"] >= ex:
            r = dict(r)
            for k in ("PER", "PBR"):
                if r.get(k):
                    r[k] = r[k] * f
        out.append(r)
    return out


def load_thesis():
    """thesis.json：{code: {thesis, brk}}，由需求人自行編輯；沒有就回空。"""
    p = ROOT / "thesis.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
    return {}


def load_prev(mk_date):
    """讀「上一份」docs/data.json，取出各檔 composite 與市場分數，供網站顯示 ▲▼ 變化量。

    同一交易日重跑（例如改了 watchlist 觸發 Action）時，沿用舊檔自己的 prev，
    不要拿「今天早上的自己」當基準——否則變化量會被洗成 0，等於失去昨天的比較點。
    抓不到就回空的，前端會自動不顯示變化量。
    """
    p = ROOT / "docs" / "data.json"
    if not p.exists():
        return {}
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 舊檔壞掉不該擋住這次產出
        return {}
    old_date = (old.get("market") or {}).get("date")
    # >= 而不是 ==：盤中暫估的日期是「今天」，萬一 18:00 時 FinMind 還沒出今天的資料，
    # 新算的 mk_date 會是昨天、比舊檔還舊——這時也要沿用舊檔的 prev，不能拿較新的盤中當昨天。
    if old_date and mk_date and old_date >= mk_date:
        return old.get("prev") or {}
    return {
        "date": old_date,
        "market": (old.get("market") or {}).get("score"),
        "stocks": {s["code"]: s["composite"] for s in old.get("stocks", [])
                   if s.get("code") and s.get("composite") is not None},
        # 客製版另存一份：切到客製模式時 ▲▼ 要拿客製的昨天比，不能拿標準的
        "stocks_alt": {s["code"]: (s.get("alt") or {}).get("composite")
                       for s in old.get("stocks", [])
                       if s.get("code") and (s.get("alt") or {}).get("composite") is not None},
    }


def window_label(score):
    """［決策 2026-10-16｜需求人］<30 從「時機差」裡另立一格。

      前提：2026-10-16 回測（清單 14 檔、2010-2025、9095 個進場點、持有一年）
        發現原本的「時機差 <45」裡混了兩種東西——
          20-29：一年後中位 +5.0%、勝率 55%、跌逾 20% 的機率 24%
          30-39：+11.7%、63%、20%
          40-49：+13.5%、63%、16%
        30 以下勝率只剩 55%（接近丟銅板）、四次有一次跌逾兩成；30-44 其實
        跟「普通」差不多。混在同一張標籤下，等於把「略遜」和「別碰」講成同一句話。
      為什麼叫「貴又追高」：composite <30 在 fund 取中性值時，反推約當
        估值位階 >77% 且市場處於貪婪區——貴和追高同時成立才掉得到這一格。
      已知代價：分級變四格但顏色仍只有三階（<45 共用同一個紅），畫面上
        只靠標籤文字區分，掃過去時不如顏色明顯。不新增色票是為了不動調色盤。
      ⇒ 排錯線索：想把 <30 合併回「時機差」之前先重跑回測；只要 20-29 的
        勝率還是明顯低於 30-44，這一格就該留著。
    """
    if score >= 65:
        return "時機佳（便宜＋恐慌）"
    if score >= 45:
        return "普通（中性）"
    if score >= 30:
        return "時機差（貴＋貪婪）"
    return "時機最差（貴又追高）"


# ── 財務指紋（品質）：損益表單季→年度加總；資產負債表取年底母公司權益 ──
def _q_income_by_year(fs_rows):
    keep = {"Revenue", "GrossProfit", "OperatingIncome", "IncomeAfterTaxes"}
    by_year, qcount = {}, {}
    for r in fs_rows:
        t = r.get("type")
        if t not in keep:
            continue
        y = int(r["date"][:4])
        by_year.setdefault(y, {})
        by_year[y][t] = by_year[y].get(t, 0.0) + (r.get("value") or 0.0)
        qcount.setdefault(y, set()).add(r["date"][5:7])
    return by_year, {y: len(q) for y, q in qcount.items()}


def _q_equity_by_year(bs_rows):
    last = {}
    for r in bs_rows:
        y = int(r["date"][:4])
        if r["date"] > last.get(y, ""):
            last[y] = r["date"]
    out = {}
    for r in bs_rows:
        y = int(r["date"][:4])
        if r["date"] == last[y] and r.get("type") == "EquityAttributableToOwnersOfParent":
            out[y] = r.get("value") or 0.0
    return out


def fetch_fs(code):
    """近 6 年的季損益表。財務指紋與獲利率變化共用這一份，免得同一檔打兩次 API。"""
    return _get("TaiwanStockFinancialStatements", code, f"{dt.date.today().year - 6}-01-01")


MARGIN_DROP = -15   # 營益率比去年同季「相對」下滑超過 15% 就亮標籤（2026-11-13 試算抓的，未回測）


def margin_trend(fs):
    """最新一季營益率 vs 去年同季。只做標籤、不進綜合分數。

    ［決策 2026-11-13｜需求人］獲利率下滑只亮標籤，不併入進場時機分數。
      前提：試算 23 檔（2026-11-13）——把獲利率混進基本面，會誤扣「營收分已滿分、
        獲利率只是持平」的股票（緯穎持平也被扣 5 分）；只按變化加減則影響太小
        （廣達 77→74，因為基本面只占 25%、營收分本來就滿）。要讓分數真的反映它就得改權重，
        之前所有回測都會失去可比性。所以跟「好公司打折線」一樣，只加標籤。
      已知代價：分數還是看不到獲利率；標籤亮了也不會讓股票掉出打折區，要靠人看。
        年比年一季才更新一次；門檻 15% 沒有回測過。
      ⇒ 排錯線索：覺得「分數高但明明在走下坡」時，先看這個標籤，不是分數算錯。
    比「相對」變化而不是百分點：廣達 3.7%→2.9% 只少 0.8 個百分點，對 2.9% 的生意卻是少賺五分之一。
    去年同季營益率太接近 0（|x|<0.5%）時相對變化沒有意義，只回傳數字、不判斷。
    """
    if isinstance(fs, dict) or not fs:
        return None
    q = {}
    for r in fs:
        if r.get("type") in ("Revenue", "GrossProfit", "OperatingIncome"):
            q.setdefault(r["date"], {})[r["type"]] = r.get("value") or 0.0
    q = {k: v for k, v in q.items() if v.get("Revenue")}
    if not q:
        return None
    last = max(q)
    ly = f"{int(last[:4]) - 1}{last[4:]}"
    if ly not in q:
        return None
    pct = lambda k, key: q[k].get(key, 0.0) / q[k]["Revenue"] * 100
    om1, om0 = pct(last, "OperatingIncome"), pct(ly, "OperatingIncome")
    rel = (om1 - om0) / abs(om0) * 100 if abs(om0) >= 0.5 else None
    quarter = f"{last[:4]}Q{(int(last[5:7]) + 2) // 3}"
    return {"q": quarter, "om": round(om1, 1), "om_ly": round(om0, 1),
            "gm": round(pct(last, "GrossProfit"), 1), "gm_ly": round(pct(ly, "GrossProfit"), 1),
            "rel": None if rel is None else round(rel),
            "drop": rel is not None and rel <= MARGIN_DROP}


def quality_fingerprint(code, fs=None):
    """近幾完整年的 ROE 水準 ＋ 毛利率穩定度 ＋ 營益率，衡量「是不是好生意」。
    與『基本面(短期營收動能)』互補；刻意不併入進場時機。抓不到回 None。"""
    start = f"{dt.date.today().year - 6}-01-01"
    if fs is None:
        fs = fetch_fs(code)
    if isinstance(fs, dict) or not fs:
        return None
    bs = _get("TaiwanStockBalanceSheet", code, start)
    inc, qc = _q_income_by_year(fs)
    eq = _q_equity_by_year(bs) if isinstance(bs, list) else {}
    yrs = [y for y in sorted(inc) if qc.get(y, 0) >= 4][-5:]  # 只用四季齊全的完整年
    if len(yrs) < 2:
        return None
    roe, gm, om, loss = [], [], [], False
    for y in yrs:
        rev = inc[y].get("Revenue", 0.0)
        ni = inc[y].get("IncomeAfterTaxes", 0.0)
        if rev:
            gm.append(inc[y].get("GrossProfit", 0.0) / rev * 100)
            om.append(inc[y].get("OperatingIncome", 0.0) / rev * 100)
        e = eq.get(y)
        if e:
            roe.append(ni / e * 100)
        if ni < 0:
            loss = True
    if not roe or not gm:
        return None
    roe_avg, gm_avg, om_avg = sum(roe) / len(roe), sum(gm) / len(gm), sum(om) / len(om)
    gm_std = st.pstdev(gm) if len(gm) > 1 else 0.0
    s_roe = clamp((roe_avg - 5) / 20 * 100)     # ROE 5%→0、25%+→100（護城河主要指紋）
    s_stab = clamp(100 - gm_std * 8)            # 毛利率越穩越高（定價權）
    s_op = clamp(om_avg / 20 * 100)             # 營益率水準
    score = round(0.5 * s_roe + 0.25 * s_stab + 0.25 * s_op)
    if loss:                                    # 近年有虧損 → 品質封頂
        score = min(score, 50)
    word = ("頂級" if score >= 80 else "優" if score >= 65 else
            "中上" if score >= 50 else "普通" if score >= 35 else "偏弱")
    return {"score": score, "word": word, "roe": round(roe_avg, 1),
            "gm": round(gm_avg, 1), "om": round(om_avg, 1), "years": len(yrs)}


def build_stock(code, name, mkf, since=None, why=None):
    # ETF（台股代號 00 開頭）沒有本益比、營收、財報：只抓價格，不評分。
    # 不擋掉的話會被當成「本夢比」，還白打三支財報 API。這段只在網站版，skill 沒有。
    if code.startswith("00"):
        ps = price_series(code)
        return {"code": code, "name": name, "price": ps["last"] if ps else None,
                "spark": ps["spark"] if ps else None, "metric": None, "metric_val": None,
                "metric_pctl": None, "val_cheap": None, "yoy": None, "revenue_history": None,
                "quality": None, "margin": None, "per_fix": None, "fund": None,
                "composite": None, "etf": True, "label": "ETF(不評分)"}
    default_start = (dt.date.today() - dt.timedelta(days=PER_DEFAULT_DAYS)).isoformat()
    rows = _get("TaiwanStockPER", code, min(since, default_start) if since else default_start)
    rows = sorted(rows, key=lambda x: x["date"]) if isinstance(rows, list) else []
    fix = share_base_fix(code)
    refuse = fix[1] if isinstance(fix, tuple) else None   # 看不懂現況 → 寧可沒分數
    if refuse:
        fix = None
    rows = apply_share_fix(rows, fix)
    vb = None if refuse else (_band(rows, default_start, code, None) if rows else None)
    alt = _band(rows, since, code, since) if (rows and since and not refuse) else None
    if since and alt is None and not refuse:
        print(f"::warning::{code} 自 {since} 起樣本不足 {PER_MIN_SAMPLES}，客製版跳過")
    rd = revenue_data(code)
    ps = price_series(code, fix)
    price = ps["last"] if ps else None
    spark = ps["spark"] if ps else None              # 近65日收盤（火花線）
    fs = fetch_fs(code)
    quality = quality_fingerprint(code, fs)          # 財務指紋（品質），與進場時機分開
    margin = margin_trend(fs)                        # 獲利率年變化（只做標籤）
    yoy = rd["latest_yoy"] if rd else None          # 單月 YoY（計分＋顯示）
    history = rd["history"] if rd else None          # 近36月明細（圖表用）
    if vb is None:  # 估值算不出來（本夢比），或估值資料本身可疑 → 一律排除評分
        return {"code": code, "name": name, "price": price, "metric": None,
                "metric_val": None, "metric_pctl": None, "val_cheap": None, "yoy": yoy,
                "revenue_history": history, "spark": spark, "quality": quality,
                "margin": margin, "per_fix": fix, "data_warn": refuse, "fund": None, "composite": None,
                "label": "資料異常(暫不評分)" if refuse else "資料不足(本夢比)"}
    val_cheap = 100 - vb["pctl"]
    fund = None if yoy is None else round(clamp(45 + yoy * 1.2))
    composite = round(W_VALUE * val_cheap + W_FUND * (fund if fund is not None else 45)
                      + W_MARKET * mkf)
    alt_out = None
    if alt:
        a_cheap = 100 - alt["pctl"]
        a_comp = round(W_VALUE * a_cheap + W_FUND * (fund if fund is not None else 45)
                       + W_MARKET * mkf)
        alt_out = {"metric": alt["metric"], "metric_val": alt["now"], "metric_pctl": alt["pctl"],
                   "metric_min": alt["min"], "metric_median": alt["median"],
                   "metric_max": alt["max"], "metric_why": alt["why"],
                   "metric_cov": alt["coverage"], "metric_n": alt["n"],
                   "metric_since": alt["since"], "since_why": why,
                   "val_cheap": a_cheap, "composite": a_comp, "label": window_label(a_comp)}
    return {"code": code, "name": name, "price": price,
            "metric": vb["metric"], "metric_val": vb["now"], "metric_pctl": vb["pctl"],
            "metric_min": vb["min"], "metric_median": vb["median"], "metric_max": vb["max"],
            "metric_why": vb["why"], "metric_cov": vb["coverage"], "metric_n": vb["n"],
            "metric_since": vb["since"],
            "val_cheap": val_cheap, "yoy": yoy, "revenue_history": history,
            "spark": spark, "quality": quality, "margin": margin, "per_fix": fix,
            "fund": fund, "composite": composite,
            "label": window_label(composite), "alt": alt_out}


def main():
    live_at = None
    if os.environ.get("LIVE") == "1":
        live_at = fetch_live([w["code"] for w in load_watchlist()])
        if not live_at:
            print("盤中模式但沒有今天的報價 → 不更新 data.json")
            return
    mk = market_fear()
    mkf = mk.get("score", 50)
    prev = load_prev(mk.get("date"))   # 先讀，等一下才會覆寫 data.json
    stocks = []
    thesis = load_thesis()
    for item in load_watchlist():
        code, name = item["code"], item["name"]
        try:
            st_ = build_stock(code, name, mkf, item["since"], item["why"])
        except Exception as exc:  # noqa: BLE001 — 單檔失敗不拖垮整批
            st_ = {"code": code, "name": name, "label": f"抓取失敗: {exc}"}
        t = thesis.get(code) or {}
        st_["thesis"] = t.get("thesis", "")
        st_["brk"] = t.get("brk", "")
        st_["tags"] = item.get("tags", [])
        stocks.append(st_)
    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "market": mk,
        "prev": prev,
        "stocks": stocks,
        "weights": {"value": W_VALUE, "fund": W_FUND, "market": W_MARKET},
        # 有這個欄位＝盤中暫估（網站會標出來）；18:00 正式版沒有這個欄位
        "intraday": {"time": live_at} if live_at else None,
        "disclaimer": "溫度計不是買賣訊號。沒有模型能可靠擇時；它只給情境傾向。非投資建議，決策與風險自負。",
    }
    out = ROOT / "docs" / "data.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    base = prev.get("date") or "無（第一次產出）"
    print(f"wrote {out}  (市場恐慌 {mkf}, {len(stocks)} 檔, 變化量基準 {base}, "
          f"token={'yes' if TOKEN else 'no'})")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
