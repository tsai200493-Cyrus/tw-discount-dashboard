#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
純 Python K 線與技術指標分析模組（stdlib only，無外部相依）。

沿用 stock-assistant/src/technical.py 的核心指標（RSI 14、MACD 12/26/9、
布林通道 20/2、MA5/20/60、5 日均量倍率），並補充常見 K 線型態與近 20 日支撐／壓力。

［決策］技術面獨立輸出至 docs/kline.json，不併入主站「進場時機」分數：
  - 主站分數回答「相對歷史估值便不便宜＋市場恐慌度」，已有多份回測基準；
  - 技術面回答「短線趨勢、動能與量價結構」，兩把尺分開看，避免互相干擾。
"""
from __future__ import annotations

import math
from typing import Any


def _sma(values: list[float], window: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < window:
        return out
    running = sum(values[:window])
    out[window - 1] = running / window
    for i in range(window, len(values)):
        running += values[i] - values[i - window]
        out[i] = running / window
    return out


def _ema(values: list[float], window: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < window:
        return out
    k = 2.0 / (window + 1)
    ema_val = sum(values[:window]) / window
    out[window - 1] = ema_val
    for i in range(window, len(values)):
        ema_val = values[i] * k + ema_val * (1.0 - k)
        out[i] = ema_val
    return out


def _rsi(closes: list[float], window: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= window:
        return out
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:window]) / window
    avg_loss = sum(losses[:window]) / window

    def _calc(g: float, l: float) -> float:
        if l == 0:
            return 100.0 if g > 0 else 50.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    out[window] = _calc(avg_gain, avg_loss)
    for i in range(window, len(gains)):
        avg_gain = (avg_gain * (window - 1) + gains[i]) / window
        avg_loss = (avg_loss * (window - 1) + losses[i]) / window
        out[i + 1] = _calc(avg_gain, avg_loss)
    return out


def _bollinger(closes: list[float], window: int = 20, num_std: float = 2.0):
    upper: list[float | None] = [None] * len(closes)
    lower: list[float | None] = [None] * len(closes)
    mid = _sma(closes, window)
    for i in range(window - 1, len(closes)):
        m = mid[i]
        if m is None:
            continue
        seg = closes[i - window + 1 : i + 1]
        var = sum((x - m) ** 2 for x in seg) / window
        sd = math.sqrt(var)
        upper[i] = m + num_std * sd
        lower[i] = m - num_std * sd
    return upper, mid, lower


def _macd(closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = _ema(closes, fast)
    ema_slow = _ema(closes, slow)
    macd_line: list[float | None] = [
        (f - s) if (f is not None and s is not None) else None
        for f, s in zip(ema_fast, ema_slow)
    ]
    valid_idx = [i for i, v in enumerate(macd_line) if v is not None]
    sig_line: list[float | None] = [None] * len(closes)
    if len(valid_idx) >= signal:
        valid_vals = [float(macd_line[i]) for i in valid_idx]  # type: ignore[arg-type]
        sig_sub = _ema(valid_vals, signal)
        for idx, sv in zip(valid_idx, sig_sub):
            sig_line[idx] = sv
    return macd_line, sig_line


def _r(val: float | None, digits: int = 2) -> float | None:
    return round(val, digits) if val is not None else None


def detect_patterns(rows: list[dict[str, Any]]) -> list[str]:
    """偵測最新一根（與前一根）日 K 的常見價格型態。"""
    if len(rows) < 2:
        return []
    cur = rows[-1]
    prev = rows[-2]

    o = float(cur["open"])
    h = float(cur["high"])
    l = float(cur["low"])
    c = float(cur["close"])
    po = float(prev["open"])
    ph = float(prev["high"])
    pl = float(prev["low"])
    pc = float(prev["close"])

    rng = h - l
    body = abs(c - o)
    upper_sh = h - max(o, c)
    lower_sh = min(o, c) - l
    chg_pct = ((c - pc) / pc * 100.0) if pc > 0 else 0.0

    patterns: list[str] = []

    if rng > 0:
        body_ratio = body / rng
        if body_ratio <= 0.12:
            patterns.append("十字線（多空拉鋸）")
        elif body_ratio >= 0.65 and chg_pct >= 2.5 and c > o:
            patterns.append("長紅 K（買盤強勢）")
        elif body_ratio >= 0.65 and chg_pct <= -2.5 and c < o:
            patterns.append("長黑 K（賣壓沉重）")

        if lower_sh >= max(body * 2.0, rng * 0.45) and upper_sh <= rng * 0.25:
            patterns.append("長下影線（低檔承接）")
        elif upper_sh >= max(body * 2.0, rng * 0.45) and lower_sh <= rng * 0.25:
            patterns.append("長上影線（高檔遇壓）")

    # 吞噬型態
    if pc < po and c > o and o <= pc and c >= po and body > abs(pc - po):
        patterns.append("多頭吞噬（留意轉強）")
    elif pc > po and c < o and o >= pc and c <= po and body > abs(pc - po):
        patterns.append("空頭吞噬（留意轉弱）")

    # 跳空缺口
    if l > ph:
        gap = (l - ph) / ph * 100.0 if ph > 0 else 0.0
        if gap >= 0.5:
            patterns.append(f"向上跳空缺口（+{gap:.1f}%）")
    elif h < pl:
        gap = (pl - h) / pl * 100.0 if pl > 0 else 0.0
        if gap >= 0.5:
            patterns.append(f"向下跳空缺口（-{gap:.1f}%）")

    return patterns


def _md(d: str) -> str:
    """2026-11-20 → 11/20"""
    return f"{int(d[5:7])}/{int(d[8:10])}"


def key_levels(rows: list[dict[str, Any]], lookback: int = 60) -> dict[str, Any] | None:
    """反彈／回檔關卡：從近 lookback 根日 K 的價格結構找出畫在圖上的幾條線。

    全部由實際成交價推出來（波段高低點、還沒補的跳空缺口、近幾天的高低），
    不是預測，也不進任何分數。每一條都附「為什麼是這個價」讓人自己判斷。
    """
    w = rows[-lookback:]
    if len(w) < 20:
        return None
    hi = [r["high"] for r in w]
    lo = [r["low"] for r in w]
    dates = [r["date"] for r in w]
    close = w[-1]["close"]
    n = len(w)

    ih = max(range(n), key=lambda i: hi[i])
    il = min(range(n), key=lambda i: lo[i])
    swing_high = {"date": dates[ih], "price": round(hi[ih], 2)}
    swing_low = {"date": dates[il], "price": round(lo[il], 2)}

    # 跳空缺口：只留還沒被後面 K 棒補滿的那一段
    down_gaps: list[dict[str, Any]] = []   # 價格上方的壓力
    up_gaps: list[dict[str, Any]] = []     # 價格下方的支撐
    for i in range(1, n):
        if hi[i] < lo[i - 1]:
            top = lo[i - 1]
            bot = max([hi[i]] + hi[i + 1:])
            if bot < top:
                down_gaps.append({"lo": bot, "hi": top, "i": i})
        elif lo[i] > hi[i - 1]:
            bot = hi[i - 1]
            top = min([lo[i]] + lo[i + 1:])
            if top > bot:
                up_gaps.append({"lo": bot, "hi": top, "i": i})

    levels: list[dict[str, Any]] = []

    def add(kind: str, label: str, a: float, b: float, why: str) -> None:
        levels.append({"kind": kind, "label": label, "lo": round(min(a, b), 2), "hi": round(max(a, b), 2), "why": why})

    # ① 主要停利區（跌後反彈）／回檔支撐（漲後回檔）：61.8% 黃金比例＋最靠近它的波段轉折
    span = hi[ih] - lo[il]
    if span > 0:
        if ih < il:
            fib = lo[il] + 0.618 * span
            pivots = [i for i in range(ih + 1, il) if all(hi[i] > hi[j] for j in range(max(0, i - 2), min(n, i + 3)) if j != i)]
            if fib > close:
                if pivots:
                    p = min(pivots, key=lambda i: abs(hi[i] - fib))
                    add("target", "主要停利區", hi[p], fib,
                        f"{_md(dates[p])} 反彈高點 {hi[p]:.2f} 與 61.8% 回升位 {fib:.2f}")
                else:
                    add("target", "主要停利區", fib, fib, f"{_md(dates[ih])} 高點到 {_md(dates[il])} 低點的 61.8% 回升位")
        else:
            fib = hi[ih] - 0.618 * span
            if fib < close:
                add("pullback", "回檔支撐", fib, fib, f"{_md(dates[il])} 低點到 {_md(dates[ih])} 高點的 61.8% 回檔位")

    # ② 第一壓力：上方最近一個還沒補的向下缺口
    above = [g for g in down_gaps if g["lo"] > close]
    if above:
        g = min(above, key=lambda g: g["lo"])
        add("resist", "第一壓力", g["lo"], g["hi"],
            f"{_md(dates[g['i'] - 1])}→{_md(dates[g['i']])} 向下跳空缺口，還沒回補")

    # ③ 近期高點：近 5 日最高價（收盤還沒站上才列）
    i5 = max(range(n - 5, n), key=lambda i: hi[i])
    if hi[i5] > close:
        add("recent", "近期高點", hi[i5], hi[i5],
            f"{_md(dates[i5])} {'盤中觸及，收盤未站上' if i5 == n - 1 else '近 5 日最高'}")

    # ④ 防守區＋最後防線：下方最近一個還沒補的向上缺口，與缺口前兩根整理 K 的最低價
    below = [g for g in up_gaps if g["hi"] < close]
    if below:
        g = max(below, key=lambda g: g["hi"])
        add("defend", "防守區", g["lo"], g["hi"],
            f"{_md(dates[g['i']])} 向上跳空，{g['lo']:.2f} 為下緣")
        k0 = max(0, g["i"] - 2)
        kl = min(range(k0, g["i"]), key=lambda i: lo[i])
        if lo[kl] < g["lo"]:
            add("last", "最後防線", lo[kl], lo[kl],
                f"{_md(dates[k0])}–{_md(dates[g['i'] - 1])} 整理區的最低價")
    else:
        i10 = min(range(max(0, n - 10), n), key=lambda i: lo[i])
        if lo[i10] < close:
            add("last", "最後防線", lo[i10], lo[i10], f"近 10 日最低（{_md(dates[i10])}）")

    levels.sort(key=lambda x: -x["hi"])
    return {"from": dates[0], "swing_high": swing_high, "swing_low": swing_low, "levels": levels}


def analyze_technical(price_rows: list[dict[str, Any]], keep_days: int = 150) -> dict[str, Any] | None:
    """
    price_rows: 依日期由舊到新排序的日線資料，每筆需含
      date, open, high(或 max), low(或 min), close, volume_lots(張)
    建議先套用配股除權校正係數再傳入，避免除權日出現假跳空。

    keep_days 預設保留 150 根日 K（前端顯示 30/60/90 日時，前方仍有 60 根暖機算 MA60/MACD）。
    """
    norm: list[dict[str, Any]] = []
    for r in price_rows:
        c = r.get("close")
        if c in (None, 0):
            continue
        c_f = float(c)
        o_f = float(r.get("open") or c_f)
        h_f = float(r.get("high", r.get("max")) or c_f)
        l_f = float(r.get("low", r.get("min")) or c_f)
        # 確保高低價包住開收（防資料源偶發毛刺）
        h_f = max(h_f, o_f, c_f)
        l_f = min(l_f, o_f, c_f)
        v_lots = int(round(float(r.get("volume_lots", 0) or 0)))
        norm.append({
            "date": str(r["date"]),
            "open": o_f,
            "high": h_f,
            "low": l_f,
            "close": c_f,
            "volume_lots": v_lots,
        })

    if len(norm) < 20:
        return None

    closes = [r["close"] for r in norm]
    highs = [r["high"] for r in norm]
    lows = [r["low"] for r in norm]
    vols = [float(r["volume_lots"]) for r in norm]

    rsi_s = _rsi(closes, 14)
    macd_s, sig_s = _macd(closes, 12, 26, 9)
    bb_up_s, bb_mid_s, bb_lo_s = _bollinger(closes, 20, 2.0)
    ma5_s = _sma(closes, 5)
    ma20_s = _sma(closes, 20)
    ma60_s = _sma(closes, 60)
    vol_ma5_s = _sma(vols, 5)

    price = closes[-1]
    prev_close = closes[-2] if len(closes) >= 2 else None
    chg_pct = ((price - prev_close) / prev_close * 100.0) if (prev_close and prev_close > 0) else None

    vol = vols[-1]
    rsi = rsi_s[-1]
    macd_val = macd_s[-1]
    macd_sig = sig_s[-1]
    macd_hist = (macd_val - macd_sig) if (macd_val is not None and macd_sig is not None) else None
    prev_macd = macd_s[-2] if len(macd_s) >= 2 else None
    prev_sig = sig_s[-2] if len(sig_s) >= 2 else None
    bb_up = bb_up_s[-1]
    bb_mid = bb_mid_s[-1]
    bb_lo = bb_lo_s[-1]
    ma5, ma20, ma60 = ma5_s[-1], ma20_s[-1], ma60_s[-1]
    vol_ma5 = vol_ma5_s[-1]
    vol_ratio = (vol / vol_ma5) if (vol_ma5 and vol_ma5 > 0) else None

    bias20 = ((price - ma20) / ma20 * 100.0) if (ma20 and ma20 > 0) else None
    bias60 = ((price - ma60) / ma60 * 100.0) if (ma60 and ma60 > 0) else None
    bb_pos = ((price - bb_lo) / (bb_up - bb_lo) * 100.0) if (bb_up is not None and bb_lo is not None and bb_up > bb_lo) else None

    win20_hi = max(highs[-20:])
    win20_lo = min(lows[-20:])

    signals: list[str] = []
    flags: list[str] = []

    # 1. RSI
    if rsi is not None:
        if rsi < 30:
            signals.append(f"RSI {rsi:.1f}，進入超賣區（<30），留意反彈訊號")
            flags.append("rsi_oversold")
        elif rsi > 70:
            signals.append(f"RSI {rsi:.1f}，進入超買區（>70），注意短線拉回風險")
            flags.append("rsi_overbought")
        else:
            signals.append(f"RSI {rsi:.1f}，位於中性區間")

    # 2. MACD
    if all(v is not None for v in (macd_val, macd_sig, prev_macd, prev_sig)):
        if prev_macd <= prev_sig and macd_val > macd_sig:  # type: ignore[operator]
            signals.append("MACD 黃金交叉（DIF 向上突破 Signal）")
            flags.append("macd_gold")
        elif prev_macd >= prev_sig and macd_val < macd_sig:  # type: ignore[operator]
            signals.append("MACD 死亡交叉（DIF 向下跌破 Signal）")
            flags.append("macd_dead")
        elif macd_val > macd_sig:  # type: ignore[operator]
            signals.append("MACD 偏多（DIF 位於 Signal 之上）")
        else:
            signals.append("MACD 偏空（DIF 位於 Signal 之下）")

    # 3. 均線結構
    ma_state = "中性"
    if ma5 and ma20 and ma60:
        if price > ma5 > ma20 > ma60:
            signals.append(f"均線多頭排列（價 > MA5 {ma5:.2f} > MA20 {ma20:.2f} > MA60 {ma60:.2f}）")
            flags.append("bull_ma")
            ma_state = "多頭排列"
        elif price < ma5 < ma20 < ma60:
            signals.append(f"均線空頭排列（價 < MA5 {ma5:.2f} < MA20 {ma20:.2f} < MA60 {ma60:.2f}）")
            flags.append("bear_ma")
            ma_state = "空頭排列"
        elif price > ma20:
            signals.append(f"股價站上月線 MA20（{ma20:.2f}），短中期偏多")
            flags.append("above_ma20")
            ma_state = "站上月線"
        else:
            signals.append(f"股價跌破月線 MA20（{ma20:.2f}），短中期偏弱")
            flags.append("below_ma20")
            ma_state = "跌破月線"
    elif ma20:
        if price > ma20:
            signals.append(f"股價站上月線 MA20（{ma20:.2f}）")
            flags.append("above_ma20")
            ma_state = "站上月線"
        else:
            signals.append(f"股價跌破月線 MA20（{ma20:.2f}）")
            flags.append("below_ma20")
            ma_state = "跌破月線"

    # 4. 布林通道
    if bb_up is not None and bb_lo is not None:
        if price >= bb_up:
            signals.append(f"股價觸及布林上軌（{bb_up:.2f}），留意短線壓力")
            flags.append("bb_upper")
        elif price <= bb_lo:
            signals.append(f"股價觸及布林下軌（{bb_lo:.2f}），留意下檔支撐")
            flags.append("bb_lower")

    # 5. 量能
    if vol_ratio is not None:
        if vol_ratio >= 1.5:
            signals.append(f"成交量爆量（為 5 日均量的 {vol_ratio:.1f} 倍），需確認方向")
            flags.append("vol_surge")
        elif vol_ratio <= 0.55:
            signals.append(f"成交量明顯縮量（僅 5 日均量的 {vol_ratio:.2f} 倍）")
            flags.append("vol_dry")

    patterns = detect_patterns(norm)

    # 精簡日 K 陣列：[date, open, high, low, close, volume_lots]
    candles = [
        [
            r["date"],
            round(r["open"], 2),
            round(r["high"], 2),
            round(r["low"], 2),
            round(r["close"], 2),
            r["volume_lots"],
        ]
        for r in norm[-keep_days:]
    ]

    # 指標逐日序列（跟 candles 一一對齊），前端畫線直接用，不在瀏覽器重算
    # ——算法只留這一份，前端改了畫法也不會跟這裡的判讀對不上。
    def _tail(series: list[float | None], digits: int) -> list[float | None]:
        return [_r(v, digits) for v in series[-keep_days:]]

    series = {
        "ma5": _tail(ma5_s, 2),
        "ma20": _tail(ma20_s, 2),
        "ma60": _tail(ma60_s, 2),
        "bb_up": _tail(bb_up_s, 2),
        "bb_lo": _tail(bb_lo_s, 2),
        "rsi": _tail(rsi_s, 1),
        "macd": _tail(macd_s, 3),
        "sig": _tail(sig_s, 3),
        "vol_ma5": _tail(vol_ma5_s, 0),
    }

    return {
        "date": norm[-1]["date"],
        "price": round(price, 2),
        "prev_close": _r(prev_close, 2),
        "chg_pct": _r(chg_pct, 2),
        "volume_lots": norm[-1]["volume_lots"],
        "rsi": _r(rsi, 1),
        "macd": _r(macd_val, 3),
        "macd_signal": _r(macd_sig, 3),
        "macd_hist": _r(macd_hist, 3),
        "ma5": _r(ma5, 2),
        "ma20": _r(ma20, 2),
        "ma60": _r(ma60, 2),
        "bias20": _r(bias20, 1),
        "bias60": _r(bias60, 1),
        "bb_upper": _r(bb_up, 2),
        "bb_mid": _r(bb_mid, 2),
        "bb_lower": _r(bb_lo, 2),
        "bb_pos": _r(bb_pos, 0),
        "vol_ma5": _r(vol_ma5, 0),
        "vol_ratio": _r(vol_ratio, 2),
        "support_20": round(win20_lo, 2),
        "resistance_20": round(win20_hi, 2),
        "ma_state": ma_state,
        "patterns": patterns,
        "signals": signals,
        "flags": flags,
        "candles": candles,
        "series": series,
        "levels": key_levels(norm),
    }
