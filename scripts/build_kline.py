#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
K 線與技術指標資料產生器（產出 docs/kline.json）。

設計原則：
  1. 獨立於 scripts/build_data.py，不動主站計分邏輯；
  2. 優先讀取 docs/data.json 取得標的清單、名稱、題材標籤、進場時機分數與
     per_fix（配股除權校正係數），確保除權日不會出現假跳空長黑 K；
  3. 純 Python stdlib，支援盤中暫估（LIVE=1 時補上證交所 MIS 今日即時 K 棒）；
  4. 單檔抓取失敗不影響其他標的，並加上重試防偶發逾時。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib import error, parse, request

# 確保可匯入同目錄下的 technical.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from technical import analyze_technical  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DATA_JSON = ROOT / "docs" / "data.json"
OUT_JSON = ROOT / "docs" / "kline.json"
WATCHLIST = ROOT / "watchlist.txt"

API = "https://api.finmindtrade.com/api/v4/data"
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
TOKEN = os.environ.get("FINMIND_TOKEN", "")
TPE = dt.timezone(dt.timedelta(hours=8))

# 取近 240 個日曆日（約 160 個交易日），足夠 MA60 / MACD 暖機並輸出近 150 根日 K
FETCH_DAYS = 240
KEEP_DAYS = 150


def _finmind_price(code: str, start_date: str) -> list[dict[str, Any]]:
    params = {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": start_date}
    if TOKEN:
        params["token"] = TOKEN
    url = API + "?" + parse.urlencode(params)
    last_err = None
    for attempt in range(3):
        try:
            with request.urlopen(url, timeout=45) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if payload.get("status") == 200:
                return payload.get("data") or []
            last_err = payload.get("msg", "unknown")
        except error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    print(f"::warning::[kline] {code} FinMind 抓取失敗：{last_err}")
    return []


def _parse_float(v: Any) -> float | None:
    if v in (None, "", "-"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mis_price(m: dict[str, Any]) -> float | None:
    for v in (m.get("z"), (m.get("trade") or {}).get("z")):
        f = _parse_float(v)
        if f and f > 0:
            return f
    a = _parse_float((m.get("a") or "").split("_")[0])
    b = _parse_float((m.get("b") or "").split("_")[0])
    if a and b:
        return (a + b) / 2.0
    return None


def fetch_live_ohlcv(codes: list[str]) -> tuple[dict[str, dict[str, Any]], str | None]:
    """抓證交所 MIS 今日即時 OHLCV（量單位已是張）。假日或未開盤回 ({}, None)。"""
    today_ymd = dt.datetime.now(TPE).strftime("%Y%m%d")
    today_iso = dt.datetime.now(TPE).date().isoformat()
    chans = ["tse_t00.tw"] + [f"{ex}_{c}.tw" for c in codes for ex in ("tse", "otc")]
    got: dict[str, dict[str, Any]] = {}
    stamp: str | None = None

    for i in range(0, len(chans), 40):
        url = MIS + "?" + parse.urlencode({
            "ex_ch": "|".join(chans[i : i + 40]),
            "json": 1,
            "delay": 0,
        })
        req = request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        msg = None
        for attempt in range(3):
            try:
                with request.urlopen(req, timeout=20) as resp:
                    msg = json.loads(resp.read().decode("utf-8")).get("msgArray") or []
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    print(f"::warning::[kline] MIS 即時報價抓取失敗：{exc}")
                    return {}, None
                time.sleep(2)
        for m in msg or []:
            if m.get("d") != today_ymd:
                continue
            close = _mis_price(m)
            if not close:
                continue
            code = "TAIEX" if m.get("c") == "t00" else m.get("c")
            if not code:
                continue
            if code == "TAIEX":
                stamp = (m.get("t") or m.get("%") or "")[:5]
                got[code] = {"date": today_iso, "close": close}
                continue
            o = _parse_float(m.get("o")) or close
            h = _parse_float(m.get("h")) or max(o, close)
            l = _parse_float(m.get("l")) or min(o, close)
            v = _parse_float(m.get("v")) or 0.0
            got[code] = {
                "date": today_iso,
                "open": o,
                "high": max(h, o, close),
                "low": min(l, o, close),
                "close": close,
                "volume_lots": int(round(v)),
            }

    if "TAIEX" not in got:
        return {}, None
    return got, stamp


def load_watchlist_fallback() -> list[dict[str, Any]]:
    if not WATCHLIST.exists():
        return []
    out: list[dict[str, Any]] = []
    for raw in WATCHLIST.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        code, _, comment = line.partition("#")
        code = code.strip()
        if not code:
            continue
        tags: list[str] = []
        m_tags = re.search(r"@tags=([^\s]+)", comment)
        if m_tags:
            tags = [t.strip() for t in m_tags.group(1).split(",") if t.strip()]
        # 去掉 @since=... 與 @tags=...，取前面的名稱
        name = re.split(r"@\w+=", comment)[0].strip()
        out.append({"code": code, "name": name or code, "tags": tags})
    return out


def load_base_context() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """優先讀 docs/data.json 同步清單、名稱、標籤、分數與配股校正係數。"""
    if DATA_JSON.exists():
        try:
            d = json.loads(DATA_JSON.read_text(encoding="utf-8"))
            stocks_meta = []
            for s in d.get("stocks") or []:
                stocks_meta.append({
                    "code": s["code"],
                    "name": s.get("name") or s["code"],
                    "tags": s.get("tags") or [],
                    "composite": s.get("composite"),
                    "label": s.get("label"),
                    "metric": s.get("metric"),
                    "metric_pctl": s.get("metric_pctl"),
                    "per_fix": s.get("per_fix"),
                })
            if stocks_meta:
                return stocks_meta, {
                    "market": d.get("market") or {},
                    "intraday": d.get("intraday"),
                }
        except Exception as exc:  # noqa: BLE001
            print(f"::warning::[kline] 讀取 data.json 失敗，改讀 watchlist.txt：{exc}")
    return load_watchlist_fallback(), {"market": {}, "intraday": None}


def normalize_and_adjust(
    raw_rows: list[dict[str, Any]],
    per_fix: dict[str, Any] | None,
    live_bar: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = sorted(raw_rows, key=lambda r: r["date"])
    f = float(per_fix["factor"]) if (per_fix and per_fix.get("factor")) else 1.0
    ex = per_fix.get("from") if per_fix else None

    out: list[dict[str, Any]] = []
    for r in rows:
        c = r.get("close")
        if c in (None, 0):
            continue
        d = str(r["date"])
        adj = (ex is not None and d < ex and f > 0 and f != 1.0)
        o = float(r.get("open") or c)
        h = float(r.get("max") or c)
        l = float(r.get("min") or c)
        cf = float(c)
        vol_shares = float(r.get("Trading_Volume") or 0.0)
        if adj:
            o /= f
            h /= f
            l /= f
            cf /= f
            vol_shares *= f
        out.append({
            "date": d,
            "open": o,
            "high": max(h, o, cf),
            "low": min(l, o, cf),
            "close": cf,
            "volume_lots": int(round(vol_shares / 1000.0)),
        })

    if live_bar and out:
        if out[-1]["date"] < live_bar["date"]:
            out.append(live_bar)
        elif out[-1]["date"] == live_bar["date"]:
            # 若盤中暫估，以最新即時報價更新當日 K 棒
            out[-1] = live_bar

    return out


def main() -> None:
    stocks_meta, base_ctx = load_base_context()
    if not stocks_meta:
        print("::warning::[kline] 找不到任何追蹤標的，略過")
        return

    live_mode = os.environ.get("LIVE") == "1"
    live_map: dict[str, dict[str, Any]] = {}
    live_at: str | None = None
    if live_mode:
        live_map, live_at = fetch_live_ohlcv([s["code"] for s in stocks_meta])
        if not live_at:
            print("[kline] 盤中模式但今日無報價（休市或未開盤）→ 不更新 kline.json")
            return

    start_date = (dt.date.today() - dt.timedelta(days=FETCH_DAYS)).isoformat()
    results: list[dict[str, Any]] = []

    for meta in stocks_meta:
        code = meta["code"]
        raw = _finmind_price(code, start_date)
        if not raw:
            continue
        rows = normalize_and_adjust(raw, meta.get("per_fix"), live_map.get(code))
        tech = analyze_technical(rows, keep_days=KEEP_DAYS)
        if not tech:
            continue
        item = {
            "code": code,
            "name": meta.get("name") or code,
            "tags": meta.get("tags") or [],
            "composite": meta.get("composite"),
            "label": meta.get("label"),
            "metric": meta.get("metric"),
            "metric_pctl": meta.get("metric_pctl"),
            "per_fix": meta.get("per_fix"),
            **tech,
        }
        results.append(item)

    if not results:
        print("::warning::[kline] 本次未產出任何個股 K 線資料，保留舊檔")
        return

    latest_date = max(r["date"] for r in results)
    mk = base_ctx.get("market") or {}
    payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "date": latest_date,
        "intraday": {"time": live_at} if live_at else None,
        "market": {
            "score": mk.get("score"),
            "tag": mk.get("tag"),
            "close": mk.get("close"),
            "date": mk.get("date"),
        },
        "candle_schema": ["date", "open", "high", "low", "close", "volume_lots"],
        "stocks": results,
        "disclaimer": "K 線與技術指標僅反映歷史價格與成交量狀態，非買賣訊號，亦不影響主站進場時機分數。非投資建議，決策與風險自負。",
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    kb = OUT_JSON.stat().st_size / 1024
    print(f"wrote {OUT_JSON} ({len(results)} 檔, {kb:.1f} KB, date={latest_date}, live={live_at or 'no'})")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
