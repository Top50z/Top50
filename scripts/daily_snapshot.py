#!/usr/bin/env python3
"""Daily stock/theme snapshot builder for คัดเกรดหุ้น 50.

Downloads the configured RS and Catalyst CSVs, fetches daily OHLCV from Yahoo
Finance chart endpoint, computes SMA/price-tightness/buying-pressure metrics,
and writes data/latest_technicals.json plus historical daily/weekly snapshots.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import os
import pathlib
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DAILY = DATA / "daily"
RS_URL = "https://raw.githubusercontent.com/lssee003/relative-strength/main/output/rs_stocks.csv"
CAT_URL = "https://raw.githubusercontent.com/catalystedgepro-wq/sec-catalyst-data/main/data/convergence_alerts.csv"
MAX_TICKERS = int(os.getenv("MAX_TICKERS", "800"))
UA = "Top50SwingScreener/1.0 (GitHub Actions)"


def fetch(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def csv_rows(blob: bytes) -> list[dict[str, str]]:
    text = blob.decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(text)))


def num(row: dict, key: str, default=float("nan")) -> float:
    try:
        value = str(row.get(key, "")).strip().replace(",", "")
        return float(value) if value else default
    except (TypeError, ValueError):
        return default


def clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def yahoo_symbol(ticker: str) -> str:
    # Yahoo uses BRK-B rather than BRK.B.
    return ticker.strip().upper().replace(".", "-")


def get_history(ticker: str) -> dict | None:
    end = int(time.time())
    start = end - 400 * 86400
    symbol = urllib.parse.quote(yahoo_symbol(ticker), safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={start}&period2={end}&interval=1d&events=history"
    try:
        payload = json.loads(fetch(url, timeout=25))
        result = payload["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        timestamps = result.get("timestamp", [])
        closes = quote.get("close", [])
        highs = quote.get("high", [])
        lows = quote.get("low", [])
        volumes = quote.get("volume", [])
        bars = []
        for i, ts in enumerate(timestamps):
            vals = [closes[i] if i < len(closes) else None,
                    highs[i] if i < len(highs) else None,
                    lows[i] if i < len(lows) else None,
                    volumes[i] if i < len(volumes) else None]
            if all(v is not None and math.isfinite(float(v)) for v in vals):
                bars.append({"date": dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat(),
                             "close": float(vals[0]), "high": float(vals[1]),
                             "low": float(vals[2]), "volume": float(vals[3])})
        if len(bars) < 55:
            return None
        return {"bars": bars, "currency": result.get("meta", {}).get("currency", "USD")}
    except Exception as exc:
        print(f"WARN {ticker}: quote fetch failed: {exc}")
        return None


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else float("nan")


def technical_metrics(ticker: str, history: dict) -> dict:
    bars = history["bars"]
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    vols = [b["volume"] for b in bars]
    last = closes[-1]
    sma10, sma20, sma50 = mean(closes[-10:]), mean(closes[-20:]), mean(closes[-50:])
    range10 = (max(highs[-10:]) - min(lows[-10:])) / last * 100 if last else 0
    range50 = (max(highs[-50:]) - min(lows[-50:])) / last * 100 if last else 0
    ratio = mean(vols[-10:]) / mean(vols[-50:]) if mean(vols[-50:]) else 0

    # Buying pressure combines up-volume share and the average daily close location.
    up_vol = down_vol = 0.0
    close_locations = []
    for i, bar in enumerate(bars[-20:]):
        prev_index = len(bars) - 20 + i - 1
        if prev_index >= 0:
            if bar["close"] > closes[prev_index]:
                up_vol += bar["volume"]
            elif bar["close"] < closes[prev_index]:
                down_vol += bar["volume"]
        span = bar["high"] - bar["low"]
        if span > 0:
            close_locations.append(clamp((bar["close"] - bar["low"]) / span))
    volume_share = up_vol / (up_vol + down_vol) if up_vol + down_vol else 0.5
    location_score = mean(close_locations) if close_locations else 0.5
    buying_pressure = clamp(0.5 * volume_share + 0.5 * location_score)

    if sma10 > sma20 > sma50 and last > sma10:
        sma_score = 10.0
    elif sma10 > sma20 and last > sma50:
        sma_score = 7.0
    elif last > sma50 or sma10 > sma20:
        sma_score = 4.0
    else:
        sma_score = 0.0

    tightness_ratio = range10 / range50 if range50 > 0 else 1.0
    tightness_score = 5.0 * clamp((1.0 - tightness_ratio) / 0.7)
    high52 = max(highs[-min(252, len(highs)):])
    pct_from_high = (last / high52 - 1.0) * 100 if high52 else 0.0
    proximity_score = 5.0 * clamp(1.0 - abs(pct_from_high) / 25.0)
    price_score = sma_score + tightness_score + proximity_score
    volume_score = 5.0 * clamp((1.2 - ratio) / 0.6) + 5.0 * buying_pressure

    return {
        "asof": bars[-1]["date"], "price": round(last, 4),
        "sma10": round(sma10, 4), "sma20": round(sma20, 4), "sma50": round(sma50, 4),
        "range10_pct": round(range10, 4), "range50_pct": round(range50, 4),
        "tightness_ratio": round(tightness_ratio, 4),
        "buying_pressure": round(buying_pressure, 4),
        "avg_vol10": round(mean(vols[-10:])), "avg_vol50": round(mean(vols[-50:])),
        "volume_ratio_10_50": round(ratio, 4),
        "pct_from_52w_high": round(pct_from_high, 4),
        "sma_score": round(sma_score, 2), "tightness_score": round(tightness_score, 2),
        "proximity_score": round(proximity_score, 2),
        "price_score": round(price_score, 2), "volume_score": round(volume_score, 2),
        "currency": history.get("currency", "USD"),
    }


def catalyst_scores(rows: list[dict[str, str]]) -> dict[str, float]:
    if not rows:
        return {}
    names = {k.lower(): k for k in rows[0]}
    ticker_col = names.get("ticker")
    score_col = next((names.get(k) for k in ("convergence_score", "total_score", "score", "base_score") if names.get(k)), None)
    out = {}
    if not ticker_col or not score_col:
        print("WARN Catalyst CSV missing ticker or recognized score column")
        return out
    for row in rows:
        ticker = (row.get(ticker_col) or "").strip().upper()
        try:
            score = float(row.get(score_col, ""))
            if ticker and math.isfinite(score):
                out[ticker] = 15 * clamp(score / 100)
        except (TypeError, ValueError):
            pass
    return out


def build_rankings(rs_rows: list[dict[str, str]], tech: dict[str, dict], cats: dict[str, float]) -> tuple[list[dict], list[dict]]:
    by_theme: dict[str, list[float]] = {}
    for row in rs_rows:
        theme = row.get("Industry", "")
        p = num(row, "Percentile")
        if theme and math.isfinite(p) and p >= 0:
            by_theme.setdefault(theme, []).append(p)

    theme_scores = {}
    theme_rows = []
    for theme, values in by_theme.items():
        rows = [r for r in rs_rows if r.get("Industry") == theme]
        deltas = [num(r, "Percentile") - num(r, "1M_RS_Percentile") for r in rows]
        deltas = [x for x in deltas if math.isfinite(x)]
        avg = mean(values)
        strength = (avg / 99 * 10 + sum(x >= 80 for x in values) / len(values) * 10) * 0.7
        acceleration = 6 * clamp((mean(deltas) if deltas else 0) / 15)
        score = (strength + acceleration) * min(len(values), 3) / 3
        theme_scores[theme] = score
        theme_rows.append({"theme": theme, "count": len(values), "avg_rs": round(avg, 2),
                           "change_1m": round(mean(deltas) if deltas else 0, 2),
                           "score": round(score, 2)})

    ranked = []
    for row in rs_rows:
        ticker = (row.get("Ticker") or "").strip().upper()
        theme = row.get("Industry", "")
        p = num(row, "Percentile")
        if not ticker or theme not in theme_scores or not math.isfinite(p):
            continue
        t = tech.get(ticker)
        price = t.get("price") if t else num(row, "Price")
        avg50 = t.get("avg_vol50") if t else num(row, "AvgVol50")
        if not (isinstance(price, (int, float)) and price >= 10 and isinstance(avg50, (int, float)) and avg50 >= 400000):
            continue
        momentum = max([p] + [num(row, f"{m}_RS_Percentile") for m in ("1M", "3M", "6M") if math.isfinite(num(row, f"{m}_RS_Percentile"))])
        off = abs(num(row, "PctFrom52WkHigh"))
        price_score = t["price_score"] if t else 20 * clamp(1 - off / 25)
        volume_score = t["volume_score"] if t else 10 * clamp((1.2 - num(row, "AvgVol10") / avg50) / 0.6)
        total = (theme_scores[theme] + p / 99 * 20 + momentum / 99 * 15
                 + cats.get(ticker, 0) + price_score + volume_score)
        grade = "A" if total >= 80 else "B" if total >= 65 else "C" if total >= 50 else "D"
        ranked.append({"ticker": ticker, "theme": theme, "score": round(total, 2),
                       "grade": grade, "price": round(price, 4),
                       "price_score": round(price_score, 2), "volume_score": round(volume_score, 2)})
    ranked.sort(key=lambda x: x["score"], reverse=True)
    theme_rows.sort(key=lambda x: x["score"], reverse=True)
    return ranked, theme_rows


def write_json(path: pathlib.Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    DATA.mkdir(exist_ok=True)
    DAILY.mkdir(parents=True, exist_ok=True)
    asof_run = dt.datetime.now(dt.timezone.utc).date()
    rs_rows = csv_rows(fetch(RS_URL))
    try:
        cats = catalyst_scores(csv_rows(fetch(CAT_URL)))
    except Exception as exc:
        print(f"WARN Catalyst data unavailable: {exc}")
        cats = {}

    candidates = []
    for row in rs_rows:
        ticker = (row.get("Ticker") or "").strip().upper()
        price, vol, p = num(row, "Price"), num(row, "AvgVol50"), num(row, "Percentile")
        if ticker and price >= 10 and vol >= 400000 and math.isfinite(p):
            candidates.append((ticker, p))
    candidates.sort(key=lambda x: x[1], reverse=True)
    tickers = list(dict.fromkeys(t for t, _ in candidates))[:MAX_TICKERS]
    print(f"Fetching daily history for {len(tickers)} tickers (cap={MAX_TICKERS})")

    tech = {}
    price_bars = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(get_history, ticker): ticker for ticker in tickers}
        for future in as_completed(futures):
            ticker = futures[future]
            history = future.result()
            if history:
                tech[ticker] = technical_metrics(ticker, history)
                price_bars[ticker] = history["bars"][-60:]

    # Use latest common trading date from downloaded histories.
    dates = [v["asof"] for v in tech.values()]
    asof = max(set(dates), key=dates.count) if dates else asof_run.isoformat()
    ranked, themes = build_rankings(rs_rows, tech, cats)
    latest = {
        "asof": asof, "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source_rs": RS_URL, "source_prices": "Yahoo Finance chart endpoint",
        "source_catalyst": CAT_URL, "catalyst_license": "CC BY 4.0",
        "methodology": {
            "price_score": "SMA alignment 0-10 + 10d-vs-50d range contraction 0-5 + 52-week-high proximity 0-5",
            "volume_score": "10d/50d average-volume contraction 0-5 + buying pressure 0-5",
            "buying_pressure": "20-session up-volume share and close-location average, equally weighted",
            "fallback": "Frontend keeps legacy proxy scores when a ticker has no technical record."
        },
        "stocks": tech
    }
    write_json(DATA / "latest_technicals.json", latest)
    write_json(DAILY / f"{asof}.json", {
        "asof": asof, "ranked_top50": ranked[:50], "themes": themes,
        "technical_ticker_count": len(tech),
        "price_bars": price_bars,
        "source": "GitHub Actions daily snapshot"
    })

    # Keep a rolling theme history to compare one-day and one-week movement.
    hist_path = DATA / "theme_history.json"
    history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []
    history = [x for x in history if x.get("asof") != asof]
    history.append({"asof": asof, "themes": themes})
    history = sorted(history, key=lambda x: x["asof"])[-400:]
    write_json(hist_path, history)

    # Snapshot once per ISO week, using the latest trading date in the data.
    week = dt.date.fromisoformat(asof).isocalendar()
    week_key = f"{week.year}-W{week.week:02d}"
    weekly_path = DATA / "weekly_top10.json"
    weekly = json.loads(weekly_path.read_text(encoding="utf-8")) if weekly_path.exists() else []
    record = {"week": week_key, "asof": asof, "top10": ranked[:10]}
    weekly = [x for x in weekly if x.get("week") != week_key]
    weekly.append(record)
    weekly.sort(key=lambda x: x["week"])
    write_json(weekly_path, weekly[-104:])

    print(f"Done: {len(tech)} technical records, {len(ranked)} ranked stocks, {len(themes)} themes, asof={asof}")


if __name__ == "__main__":
    main()
