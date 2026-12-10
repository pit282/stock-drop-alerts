"""
S&P 500 sharp-drop monitor.

Each run (every 5 min via GitHub Actions) it:
  1. downloads today's 5-minute prices for every S&P 500 stock (Yahoo Finance),
  2. sends a DROPPING alert when a stock is down DAY_DROP_PCT on the day or
     HOUR_DROP_PCT in the last hour,
  3. sends a LEVELLING OUT alert once a dropping stock has made no new low for
     LEVEL_OUT_MINUTES,
  4. sends a DROPPING AGAIN alert if a levelled-out stock then breaks DROP_AGAIN_PCT
     below the low it levelled at.
It remembers what it has already told you in state.json, so you aren't spammed.
"""
import io
import json
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import analysis
import config

NY = ZoneInfo("America/New_York")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = {"User-Agent": "Mozilla/5.0 (stock-drop-alerts)"}


# ---------------------------------------------------------------- tickers
def get_sp500_tickers(state):
    sources = [
        ("csv", "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"),
        ("wiki", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
    ]
    for kind, url in sources:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            if kind == "csv":
                df = pd.read_csv(io.StringIO(r.text))
            else:
                df = pd.read_html(io.StringIO(r.text))[0]
            col = "Symbol" if "Symbol" in df.columns else df.columns[0]
            names = dict(zip(df[col], df.get("Security", df.get("Name", df[col]))))
            tickers = {str(t).strip().replace(".", "-"): str(n) for t, n in names.items()}
            if len(tickers) > 400:
                state["tickers_cache"] = tickers
                return tickers
        except Exception as e:  # noqa: BLE001
            print(f"Ticker list from {kind} failed: {e}")
    if state.get("tickers_cache"):
        print("Using cached ticker list")
        return state["tickers_cache"]
    sys.exit("Could not get the S&P 500 list")


# ---------------------------------------------------------------- prices
def download_prices(tickers):
    import yfinance as yf

    data = yf.download(
        list(tickers), period="5d", interval="5m", group_by="ticker",
        auto_adjust=False, prepost=False, threads=True, progress=False,
    )
    out = {}
    for t in tickers:
        try:
            df = data[t][["High", "Low", "Close"]].dropna()
        except KeyError:
            continue
        if df.empty:
            continue
        df.index = df.index.tz_convert(NY)
        out[t] = df
    return out


# ---------------------------------------------------------------- core logic
def evaluate(ticker, bars, today, entry):
    """
    bars: DataFrame (High, Low, Close) of 5-minute bars, NY time, may include earlier days.
    today: date being monitored. entry: this ticker's saved state (dict, mutated).
    Returns a list of (kind, text) events.
    """
    today_bars = bars[bars.index.date == today]
    prev_bars = bars[bars.index.date < today]
    if today_bars.empty or prev_bars.empty:
        return []

    prev_close = float(prev_bars["Close"].iloc[-1])
    now = today_bars.index[-1]
    price = float(today_bars["Close"].iloc[-1])

    hour_ago = today_bars[today_bars.index <= now - timedelta(minutes=60)]
    ref_hour = float(hour_ago["Close"].iloc[-1]) if not hour_ago.empty else float(today_bars["Close"].iloc[0])
    day_chg = (price / prev_close - 1) * 100
    hour_chg = (price / ref_hour - 1) * 100

    status = entry.get("status")
    events = []

    def start_watch(kind, why):
        entry.update(status="dropping", watch_start=now.isoformat())
        parts = [why] if why else []
        parts += [f"day {day_chg:+.1f}%, last hr {hour_chg:+.1f}%", f"${price:,.2f}"]
        events.append((kind, " | ".join(parts), day_chg, price))

    if status is None:
        if day_chg <= -config.DAY_DROP_PCT or hour_chg <= -config.HOUR_DROP_PCT:
            start_watch("drop", "")

    elif status == "dropping":
        since = today_bars[today_bars.index >= pd.Timestamp(entry["watch_start"])]
        low_idx = since["Low"].idxmin()
        low = float(since["Low"].min())
        mins_since_low = (now - low_idx).total_seconds() / 60
        if mins_since_low >= config.LEVEL_OUT_MINUTES:
            off_low = (price / low - 1) * 100
            entry.update(status="levelled", level_low=low)
            events.append(("level", f"no new low for {int(mins_since_low)} min | low ${low:,.2f}, "
                                    f"now ${price:,.2f} ({off_low:+.1f}% off low) | day {day_chg:+.1f}%",
                           day_chg, price))

    elif status == "levelled":
        if price <= entry["level_low"] * (1 - config.DROP_AGAIN_PCT / 100):
            start_watch("again", f"broke below ${entry['level_low']:,.2f}")

    return events


# ---------------------------------------------------------------- notify
def notify(title, lines, tags, priority, click=None):
    if not lines:
        return
    extra = len(lines) - config.MAX_LINES_PER_NOTIFICATION
    lines = lines[: config.MAX_LINES_PER_NOTIFICATION]
    if extra > 0:
        lines.append(f"...and {extra} more")
    body = "\n".join(lines)
    if len(body.encode("utf-8")) > 3900:  # ntfy's limit is 4096 bytes
        body = body.encode("utf-8")[:3880].decode("utf-8", "ignore") + "\n[...]"
    print(f"\n== {title} ==\n{body}")
    if DRY_RUN or not NTFY_TOPIC:
        return
    headers = {"Title": title, "Tags": tags, "Priority": priority}
    if click:
        headers["Click"] = click
    r = requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"), headers=headers, timeout=20)
    r.raise_for_status()


def fmt(ticker, names, text):
    name = names.get(ticker, "")
    return f"{ticker} ({name[:22]}): {text}"


def send_analysis(ticker, name, move_text, price):
    try:
        body = analysis.analyse(ticker, name, move_text, price)
    except Exception as e:  # noqa: BLE001 - a failed deep dive must not stop the alerts
        print(f"Analysis of {ticker} failed: {e}")
        return
    notify(f"{ticker}: patterns, news and outlook", [body], "mag", "default",
           click=f"https://finance.yahoo.com/quote/{ticker}")


# ---------------------------------------------------------------- main
def main():
    if os.environ.get("ANALYSE_TICKER"):
        t = os.environ["ANALYSE_TICKER"].strip().upper().replace(".", "-")
        import yfinance as yf
        price = float(yf.Ticker(t).history(period="5d")["Close"].iloc[-1])
        send_analysis(t, t, f"(on-demand check, ${price:,.2f})", price)
        return
    if os.environ.get("SEND_TEST") == "true":
        notify("Stock drop alerts: test", ["If you can read this on your phone, notifications work."],
               "white_check_mark", "default")
        return
    now_ny = datetime.now(NY)
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    if now_ny.weekday() >= 5 or not (9 * 60 + 35 <= now_ny.hour * 60 + now_ny.minute <= 16 * 60 + 10):
        print("US market closed; nothing to do")
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
        return

    today = now_ny.date()
    if state.get("date") != today.isoformat():
        state["date"] = today.isoformat()
        state["tickers"] = {}
        state["analysed"] = []
        state["analyses_today"] = 0

    names = get_sp500_tickers(state)
    prices = download_prices(names)
    print(f"Got prices for {len(prices)} of {len(names)} stocks")

    if not any((df.index.date == today).any() for df in prices.values()):
        print("No trading today (holiday?)")
    else:
        drops, levels, agains, to_analyse = [], [], [], []
        for t, bars in prices.items():
            entry = state["tickers"].setdefault(t, {})
            for kind, text, day_chg, price in evaluate(t, bars, today, entry):
                {"drop": drops, "level": levels, "again": agains}[kind].append(fmt(t, names, text))
                if kind in ("drop", "again"):
                    to_analyse.append((day_chg, t, text, price))
            if not entry:
                del state["tickers"][t]

        notify(f"Sharp drop: {len(drops)} stock(s)", drops, "chart_with_downwards_trend", "high")
        notify(f"Dropping again: {len(agains)} stock(s)", agains, "warning", "high")
        notify(f"Levelling out: {len(levels)} stock(s)", levels, "pause_button", "default")

        if config.ANALYSE_DROPS:
            done = state.get("analyses_today", 0)
            room = min(config.MAX_ANALYSES_PER_RUN, config.MAX_ANALYSES_PER_DAY - done)
            for day_chg, t, text, price in sorted(to_analyse)[:max(room, 0)]:
                # one deep dive per stock per day, unless it's dropping again
                if t in state.setdefault("analysed", []) and "broke below" not in text:
                    continue
                send_analysis(t, names.get(t, t), text, price)
                state["analysed"].append(t)
                state["analyses_today"] = state.get("analyses_today", 0) + 1

    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


if __name__ == "__main__":
    main()
