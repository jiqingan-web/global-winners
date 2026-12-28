#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全球纯涨幅榜（独立项目 global-winners）
数据来源：TradingView 全市场扫描器（零抽样，覆盖全部达标普通股 / 主流加密货币）
周期：30天 / 90天 / 180天 / 1年 / 3年 / 5年
口径：混排（默认包含上市不足周期的次新/分拆股，并标注 is_new 与上市时间）
"""
import json
import math
import os
import re
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "site", "data")

MARKETS = {
    "us":     {"name": "美股",     "tv": "america",  "ccy": "USD", "ex": ["NASDAQ", "NYSE", "AMEX"], "min_cap": 1e8},
    "crypto": {"name": "加密货币", "tv": "coin",     "ccy": "USD", "ex": None,                       "min_cap": 3e8},
    "jp":     {"name": "日本股市", "tv": "japan",    "ccy": "JPY", "ex": ["TSE"],                    "min_cap": 1e8},
    "cn":     {"name": "A股",      "tv": "china",    "ccy": "CNY", "ex": ["SSE", "SZSE", "BSE"],     "min_cap": 1e8},
    "hk":     {"name": "港股",     "tv": "hongkong", "ccy": "HKD", "ex": ["HKEX"],                   "min_cap": 1e8},
    "kr":     {"name": "韩国股市", "tv": "korea",    "ccy": "KRW", "ex": ["KRX"],                    "min_cap": 1e8},
    "tw":     {"name": "台湾股市", "tv": "taiwan",   "ccy": "TWD", "ex": ["TWSE", "TPEX"],           "min_cap": 1e8},
}

HORIZONS = [
    ("30d",  "30天",  "Perf.1M", 30),
    ("90d",  "90天",  "Perf.3M", 90),
    ("180d", "180天", "Perf.6M", 180),
    ("1y",   "1年",   "Perf.Y",  365),
    ("3y",   "3年",   "Perf.3Y", 1095),
    ("5y",   "5年",   "Perf.5Y", 1825),
]

TIERS = [
    ("all",  1e8,  "≥1亿"),   # crypto 实际下限为 3e8 + 24h成交额 >= 1e7
    ("1e9",  1e9,  "≥10亿"),
    ("5e9",  5e9,  "≥50亿"),
    ("1e10", 1e10, "≥100亿"),
]

TOP_N = 100
FX_FALLBACK = {"USD": 1.0, "JPY": 155.0, "CNY": 7.2, "HKD": 7.8, "KRW": 1400.0, "TWD": 32.0}
CRYPTO_MIN_VOL = 1e7
CRYPTO_EXCLUDE = {
    "stablecoins", "asset-backed-stablecoins", "fiat-stablecoins",
    "algorithmic-stablecoins", "wrapped-tokens", "rehypothecated-crypto",
    "asset-backed-tokens",
}
CRYPTO_EXCLUDE_RE = re.compile(r"tokeni[sz]ed|xstock|wrapped|staked|bridged|\bgold\b", re.I)


def detect_macos_proxy():
    """如果环境变量没设代理，自动读取 macOS 系统代理（如 Clash Verge 127.0.0.1:7897）。"""
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or os.environ.get("ALL_PROXY"):
        return None
    try:
        out = subprocess.check_output(["scutil", "--proxy"], timeout=3).decode("utf-8", "ignore")
        kv = {}
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
            return f"http://{kv['HTTPSProxy']}:{kv['HTTPSPort']}"
    except Exception:
        pass
    return None


SYSTEM_PROXY = detect_macos_proxy()


def curl_json(url, payload=None, timeout=30):
    """使用系统 curl 绕过部分 macOS Python SSL 证书链问题，并自动使用系统代理。"""
    cmd = ["curl", "-sS", "--max-time", str(timeout)]
    if SYSTEM_PROXY:
        cmd += ["-x", SYSTEM_PROXY]
    cmd.append(url)
    if payload is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/json", "-d", json.dumps(payload)]
    for attempt in range(3):
        try:
            raw = subprocess.check_output(cmd)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def fetch_fx(ccy):
    if ccy == "USD":
        return 1.0
    try:
        d = curl_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{ccy}=X?range=5d&interval=1d", timeout=15)
        return float(d["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except Exception:
        return FX_FALLBACK.get(ccy, 1.0)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def round_opt(v, nd=1):
    return round(v, nd) if v is not None else None


def calc_stats(rows, h_key):
    vals = []
    full_cnt = 0
    new_cnt = 0
    for r in rows:
        v = r["perf"].get(h_key)
        if v is None:
            continue
        vals.append(v)
        if r["is_new"].get(h_key):
            new_cnt += 1
        else:
            full_cnt += 1
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    # 为了防止极少数异常数据（如加密货币百万倍土狗）把均值拉爆，同时给出中位数/P90/P99
    mean_v = sum(vals) / n
    return {
        "count": n,
        "full": full_cnt,
        "new": new_cnt,
        "min": round(vals[0], 1),
        "p10": round(percentile(vals, 0.10), 1),
        "p25": round(percentile(vals, 0.25), 1),
        "p50": round(percentile(vals, 0.50), 1),
        "p75": round(percentile(vals, 0.75), 1),
        "p90": round(percentile(vals, 0.90), 1),
        "p95": round(percentile(vals, 0.95), 1),
        "p99": round(percentile(vals, 0.99), 1),
        "max": round(vals[-1], 1),
        "mean": round(mean_v, 1),
        "pos_pct": round(100.0 * sum(1 for x in vals if x > 0) / n, 1),
        "gt100": sum(1 for x in vals if x >= 100),
        "gt500": sum(1 for x in vals if x >= 500),
        "gt1000": sum(1 for x in vals if x >= 1000),
    }


def fetch_market(mkey, now_ts):
    m = MARKETS[mkey]
    fx = fetch_fx(m["ccy"])
    min_cap_usd = m["min_cap"]

    if mkey == "crypto":
        cols = [
            "name", "description", "close", "exchange", "base_currency",
            "market_cap_calc", "24h_vol_cmc", "crypto_common_categories",
            "first_bar_time",
            "Perf.1M", "Perf.3M", "Perf.6M", "Perf.Y", "Perf.3Y", "Perf.5Y", "Perf.All",
        ]
        flt = [
            {"left": "market_cap_calc", "operation": "egreater", "right": min_cap_usd},
            {"left": "24h_vol_cmc", "operation": "egreater", "right": CRYPTO_MIN_VOL},
        ]
        sort_col = "market_cap_calc"
    else:
        cols = [
            "name", "description", "close", "exchange", "currency",
            "market_cap_basic", "sector.tr", "industry.tr",
            "first_bar_time", "ipo_offer_date",
            "Perf.1M", "Perf.3M", "Perf.6M", "Perf.Y", "Perf.3Y", "Perf.5Y", "Perf.All",
        ]
        flt = [
            {"left": "type", "operation": "equal", "right": "stock"},
            {"left": "typespecs", "operation": "has", "right": ["common"]},
            {"left": "is_primary", "operation": "equal", "right": True},
            {"left": "exchange", "operation": "in_range", "right": m["ex"]},
            {"left": "market_cap_basic", "operation": "egreater", "right": min_cap_usd * fx},
        ]
        sort_col = "market_cap_basic"

    body = {
        "columns": cols,
        "filter": flt,
        "range": [0, 10000],
        "sort": {"sortBy": sort_col, "sortOrder": "desc"},
        "options": {"lang": "zh"},
    }
    url = f"https://scanner.tradingview.com/{m['tv']}/scan"
    d = curl_json(url, body, timeout=45)
    total_tv = d.get("totalCount", 0)
    raw_rows = d.get("data", [])

    cleaned = []
    seen_sym = set()
    for item in raw_rows:
        sym = item["s"]
        if sym in seen_sym:
            continue
        seen_sym.add(sym)
        r = dict(zip(cols, item["d"]))
        desc = r.get("description") or r.get("name") or ""
        if "TEMP" in desc.upper().split():
            continue
        if mkey == "crypto":
            cats = set(r.get("crypto_common_categories") or [])
            if (CRYPTO_EXCLUDE & cats) or CRYPTO_EXCLUDE_RE.search(desc):
                continue
            mcap_usd = r.get("market_cap_calc")
            sector = "加密货币"
            industry = (r.get("crypto_common_categories") or [""])[0] if r.get("crypto_common_categories") else ""
            fbt = r.get("first_bar_time")
        else:
            mcap_local = r.get("market_cap_basic")
            mcap_usd = (mcap_local / fx) if (mcap_local is not None and fx > 0) else None
            sector = r.get("sector.tr") or ""
            industry = r.get("industry.tr") or ""
            fbt = r.get("first_bar_time") or r.get("ipo_offer_date")

        if mcap_usd is None or mcap_usd < min_cap_usd * 0.99:
            continue

        age_days = None
        listed = ""
        if fbt:
            try:
                age_days = max(0, int((now_ts - float(fbt)) / 86400))
                listed = datetime.fromtimestamp(float(fbt), tz=timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                pass

        perf = {}
        is_new = {}
        for h_key, _, tv_col, h_days in HORIZONS:
            val = r.get(tv_col)
            perf[h_key] = round(float(val), 1) if (val is not None and math.isfinite(val)) else None
            # 容差 15 天，避免节假日/时区导致满周期股票被误标为次新
            is_new[h_key] = bool(age_days is not None and age_days < h_days - 15)

        perf_all = r.get("Perf.All")
        cleaned.append({
            "s": sym,
            "code": r.get("name") or "",
            "name": desc,
            "ex": r.get("exchange") or "",
            "px": round(float(r["close"]), 6 if mkey == "crypto" and r["close"] < 1 else 2) if r.get("close") is not None else None,
            "cap": round(mcap_usd / 1e8, 2),  # 单位：亿美元
            "sec": sector,
            "ind": industry,
            "listed": listed,
            "age": age_days,
            "perf": perf,
            "perf_all": round(float(perf_all), 1) if (perf_all is not None and math.isfinite(perf_all)) else None,
            "is_new": is_new,
        })

    # 按市值档计算全市场分位统计和 Top 100（混排）
    stats = {}
    top = {}
    for t_key, t_cap, _ in TIERS:
        eff_cap = max(t_cap, min_cap_usd)
        sub = [x for x in cleaned if x["cap"] * 1e8 >= eff_cap * 0.99]
        stats[t_key] = {}
        top[t_key] = {}
        for h_key, _, _, _ in HORIZONS:
            stats[t_key][h_key] = calc_stats(sub, h_key)
            ranked = [x for x in sub if x["perf"].get(h_key) is not None]
            ranked.sort(key=lambda x: x["perf"][h_key], reverse=True)
            # 也保留满周期前 100（如果和混排前 100 有差别），方便前端切“仅满周期”也能看满 100 只
            full_ranked = [x for x in ranked if not x["is_new"].get(h_key)][:TOP_N]
            merged = []
            seen = set()
            for x in ranked[:TOP_N] + full_ranked:
                if x["s"] not in seen:
                    seen.add(x["s"])
                    merged.append({
                        "s": x["s"],
                        "code": x["code"],
                        "name": x["name"],
                        "ex": x["ex"],
                        "px": x["px"],
                        "cap": x["cap"],
                        "ind": x["ind"] or x["sec"],
                        "listed": x["listed"],
                        "age": x["age"],
                        "p": x["perf"],
                        "n": {k: 1 for k, v in x["is_new"].items() if v},
                        "all": x["perf_all"],
                    })
            top[t_key][h_key] = merged

    print(f"  {mkey:6s} | tv={total_tv:5d} | cleaned={len(cleaned):5d} | fx={fx:.2f}", flush=True)
    return {
        "market": mkey,
        "name": m["name"],
        "min_cap_usd": min_cap_usd,
        "total_tv": total_tv,
        "cleaned": len(cleaned),
        "fx": round(fx, 4),
        "stats": stats,
        "top": top,
    }


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    now_ts = time.time()
    updated = datetime.now().strftime("%Y-%m-%d %H:%M")
    print(f"开始抓取 7 个市场全市场涨幅数据（{updated}）...", flush=True)

    bundle = {
        "updated": updated,
        "horizons": [{"key": k, "label": lb, "days": d} for k, lb, _, d in HORIZONS],
        "tiers": [{"key": k, "cap": c, "label": lb} for k, c, lb in TIERS],
        "markets": {},
        "errors": {},
    }

    for mkey in MARKETS:
        try:
            data = fetch_market(mkey, now_ts)
            bundle["markets"][mkey] = data
            with open(os.path.join(DATA_DIR, f"{mkey}.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        except Exception as e:
            bundle["errors"][mkey] = str(e)
            print(f"  FAIL {mkey}: {e}", flush=True)

    summary = {
        "updated": updated,
        "horizons": bundle["horizons"],
        "tiers": bundle["tiers"],
        "markets": {
            k: {
                "name": v["name"],
                "min_cap_usd": v["min_cap_usd"],
                "cleaned": v["cleaned"],
                "stats": v["stats"],
            }
            for k, v in bundle["markets"].items()
        },
        "errors": bundle["errors"],
    }
    with open(os.path.join(DATA_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, separators=(",", ":"))

    # 生成可直接双击打开 HTML 的 JS 数据包（无 CORS 问题）
    with open(os.path.join(DATA_DIR, "bundle.js"), "w", encoding="utf-8") as f:
        f.write("window.WINNERS_DATA = ")
        json.dump(bundle, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")

    size_mb = os.path.getsize(os.path.join(DATA_DIR, "bundle.js")) / 1024 / 1024
    print(f"完成！已写入 {DATA_DIR}（bundle.js {size_mb:.2f} MB，成功 {len(bundle['markets'])}/7 个市场）")


if __name__ == "__main__":
    main()
