"""
US + UK sharp-drop monitor (S&P 500, S&P MidCap 400, FTSE 100, FTSE 250 by default).

Each run (every 5 min via GitHub Actions) it:
  1. downloads today's 5-minute prices for every stock in each market that is open
     (Yahoo Finance),
  2. sends a DROPPING alert when a stock is down DAY_DROP_PCT on the day or
     HOUR_DROP_PCT in the last hour,
  3. sends a LEVELLING OUT alert once a dropping stock has made no new low for
     LEVEL_OUT_MINUTES,
  4. sends a DROPPING AGAIN alert if a levelled-out stock then breaks DROP_AGAIN_PCT
     below the low it levelled at.
It remembers what it has already told you in state.json, so you aren't spammed.

With DIRECTION=up (the separate "Stock rise monitor" workflow) it does the mirror image:
SHARP RISE, TOPPING OUT (no new high for TOP_OUT_MINUTES) and RISING AGAIN alerts.
"""
import io
import re
import json
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import analysis
import config
import shorts

NY = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")

# Trading hours in each market's own time zone (handles UK and US clock changes)
MARKETS = {
    "US": {"tz": NY, "open": (9, 30), "close": (16, 0)},
    "UK": {"tz": LONDON, "open": (8, 0), "close": (16, 30)},
}

# Index -> (market, minimum plausible size, source pages)
EXTRA = "T212 shortable"  # companies outside the indexes that have a short product on Trading 212
INDEXES = {
    "S&P 500": ("US", 450, [
        "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv",
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"]),
    "S&P 400": ("US", 350, ["https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"]),
    "FTSE 100": ("UK", 90, ["https://en.wikipedia.org/wiki/FTSE_100_Index"]),
    "FTSE 250": ("UK", 200, ["https://en.wikipedia.org/wiki/FTSE_250_Index"]),
}
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
UP = os.environ.get("DIRECTION", "down").lower() == "up"
SIGN = 1 if UP else -1  # +1 watches for rises, -1 for drops
if UP:
    DAY_PCT, HOUR_PCT = config.DAY_RISE_PCT, config.HOUR_RISE_PCT
    PAUSE_MINUTES, AGAIN_PCT, ANALYSE = config.TOP_OUT_MINUTES, config.RISE_AGAIN_PCT, config.ANALYSE_RISES
else:
    DAY_PCT, HOUR_PCT = config.DAY_DROP_PCT, config.HOUR_DROP_PCT
    PAUSE_MINUTES, AGAIN_PCT, ANALYSE = config.LEVEL_OUT_MINUTES, config.DROP_AGAIN_PCT, config.ANALYSE_DROPS
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = {"User-Agent": "Mozilla/5.0 (stock-drop-alerts)"}


# ---------------------------------------------------------------- tickers
def _yahoo_symbol(raw, market):
    t = str(raw).strip().upper().rstrip(".")
    t = re.sub(r"\s+", "", t)
    if market == "UK":
        t = t.removesuffix(".L").replace(".", "-") + ".L"   # BT.A -> BT-A.L
    else:
        t = t.replace(".", "-")                             # BRK.B -> BRK-B
    return t


def _parse_tables(text, is_csv, minimum=1):
    """Find the constituents table: the first one on the page with a ticker column and
    at least `minimum` ticker-like values, skipping "index changes" tables."""
    tables = [pd.read_csv(io.StringIO(text))] if is_csv else pd.read_html(io.StringIO(text))
    best, seen = None, []
    for df in tables:
        cols = []
        for c in df.columns:  # flatten two-row headers: ("Symbol", "Symbol") -> "Symbol"
            parts = c if isinstance(c, tuple) else (c,)
            cols.append(" ".join(dict.fromkeys(str(x) for x in parts if not str(x).startswith("Unnamed"))))
        df.columns = cols
        df = df.loc[:, ~df.columns.duplicated()]  # a repeated header would break the column lookup
        seen.append(f"{len(df)} rows: {list(df.columns)[:6]}")
        # e.g. "Added Ticker" / "Removed Ticker" / "Reason" (but not a "Date added" column)
        if any(re.search(r"^(added|removed|additions?|deletions?)\b|\bremoved\b|^reason", c, re.I) for c in df.columns):
            continue  # history of joiners/leavers, not today's members
        tcol = next((c for c in df.columns if re.search(r"symbol|ticker|epic", c, re.I)), None)
        if not tcol:
            continue
        ncol = next((c for c in df.columns if c != tcol and re.search(r"company|security|name|constituent", c, re.I)), tcol)
        good = df[tcol].astype(str).str.fullmatch(r"\s*[A-Za-z0-9][A-Za-z0-9.\-]{0,9}\s*").sum()
        if good >= minimum:
            return df, tcol, ncol  # the members table comes first on these pages
        if best is None or good > best[3]:
            best = (df, tcol, ncol, good)
    if best is None:
        print("  tables seen: " + " | ".join(seen[:8]))
        return None
    return best[:3]


def get_index(index, state):
    market, minimum, urls = INDEXES[index]
    maximum = minimum * 1.6  # a list far bigger than the index means we read the wrong table
    cache = state.setdefault("index_cache", {})
    for url in urls:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            found = _parse_tables(r.text, url.endswith(".csv"), minimum)
            if not found:
                raise ValueError("no ticker table found")
            df, tcol, ncol = found
            tickers = {_yahoo_symbol(t, market): str(n) for t, n in zip(df[tcol], df[ncol])
                       if isinstance(t, str) and t.strip()}
            if len(tickers) > maximum:
                raise ValueError(f"{len(tickers)} tickers is too many for {index}")
            if len(tickers) < minimum:
                raise ValueError(f"only {len(tickers)} tickers in column {tcol!r} "
                                 f"(table columns: {list(df.columns)[:6]}, first values: {list(df[tcol])[:3]})")
            cache[index] = tickers
            return tickers
        except Exception as e:  # noqa: BLE001
            print(f"{index} list from {url} failed: {e}")
    if index in cache:
        print(f"Using saved {index} list")
        return cache[index]
    print(f"WARNING: skipping {index}, could not get its list")
    return {}


# ---------------------------------------------------------------- prices
def download_prices(tickers, tz, chunk=250):
    import yfinance as yf

    tickers = list(tickers)
    out = {}
    for i in range(0, len(tickers), chunk):  # smaller batches are kinder to Yahoo
        part = tickers[i:i + chunk]
        try:
            data = yf.download(
                part, period="5d", interval="5m", group_by="ticker",
                auto_adjust=False, prepost=False, threads=True, progress=False,
            )
        except Exception as e:  # noqa: BLE001
            print(f"Price download failed for batch {i // chunk + 1}: {e}")
            continue
        for t in part:
            try:
                df = data[t][["High", "Low", "Close"]].dropna()
            except KeyError:
                continue
            if df.empty:
                continue
            df.index = df.index.tz_convert(tz)
            out[t] = df
    return out


def money(ticker, v):
    """UK shares are quoted in pence on Yahoo, US in dollars."""
    return f"{v:,.1f}p" if ticker.endswith(".L") else f"${v:,.2f}"


# ---------------------------------------------------------------- core logic
def evaluate(ticker, bars, today, entry):
    """
    bars: DataFrame (High, Low, Close) of 5-minute bars in market time, may include earlier days.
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
        entry.update(status="moving", watch_start=now.isoformat())
        parts = [why] if why else []
        parts += [f"day {day_chg:+.1f}%, last hr {hour_chg:+.1f}%", money(ticker, price)]
        events.append((kind, " | ".join(parts), day_chg, price))

    word = "high" if UP else "low"
    if status is None:
        if SIGN * day_chg >= DAY_PCT or SIGN * hour_chg >= HOUR_PCT:
            start_watch("move", "")

    elif status in ("moving", "dropping"):  # "dropping" = state saved by older versions
        since = today_bars[today_bars.index >= pd.Timestamp(entry["watch_start"])]
        col = since["High"] if UP else since["Low"]
        ext_idx = col.idxmax() if UP else col.idxmin()
        ext = float(col.max() if UP else col.min())
        mins_since = (now - ext_idx).total_seconds() / 60
        if mins_since >= PAUSE_MINUTES:
            off = (price / ext - 1) * 100
            entry.update(status="levelled", level=ext)
            events.append(("pause", f"no new {word} for {int(mins_since)} min | {word} {money(ticker, ext)}, "
                                    f"now {money(ticker, price)} ({off:+.1f}% off {word}) | day {day_chg:+.1f}%",
                           day_chg, price))

    elif status == "levelled":
        level = entry.get("level", entry.get("level_low"))
        if SIGN * (price / level - 1) * 100 >= AGAIN_PCT:
            start_watch("again", f"broke {'above' if UP else 'below'} {money(ticker, level)}")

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
        raw = os.environ["ANALYSE_TICKER"].strip().upper()
        # "BARC.L" or "BARC.UK" -> UK share; anything else -> US share
        t = _yahoo_symbol(raw.removesuffix(".UK"), "UK") if raw.endswith((".L", ".UK")) else _yahoo_symbol(raw, "US")
        import yfinance as yf
        price = float(yf.Ticker(t).history(period="5d")["Close"].iloc[-1])
        send_analysis(t, t, f"(on-demand check, {money(t, price)})", price)
        return
    if os.environ.get("SEND_TEST") == "true":
        notify(f"Stock {'rise' if UP else 'drop'} alerts: test", ["If you can read this on your phone, notifications work."],
               "white_check_mark", "default")
        return
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    # GitHub only starts scheduled runs every hour or so, so each run keeps checking
    # every CHECK_EVERY_MINUTES itself until both markets close (or LOOP_MINUTES is up).
    loop_minutes = float(os.environ.get("LOOP_MINUTES", "0"))
    started = time.monotonic()
    while True:
        status = check_once(state)
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
        elapsed = (time.monotonic() - started) / 60
        if status == "closed" or elapsed + config.CHECK_EVERY_MINUTES > loop_minutes:
            break
        wait = config.CHECK_EVERY_MINUTES * 60 - (time.monotonic() - started) % (config.CHECK_EVERY_MINUTES * 60)
        print(f"\n--- next check in {wait / 60:.1f} min ---", flush=True)
        time.sleep(wait)


def check_once(state):
    """One pass over every open market.
    Returns "open", "later" (nothing open yet, but a market opens later today) or "closed"."""
    print(f"\n===== Check at {datetime.now(LONDON):%H:%M} UK time =====", flush=True)
    day = datetime.now(NY).date().isoformat()  # one alert "day" for both markets
    if state.get("date") != day:
        state.update(date=day, tickers={}, analysed=[], analyses_today=0)

    # Which markets are open right now? (5 min after the open to 10 min after the close)
    open_markets, opens_later = {}, False
    for m, info in MARKETS.items():
        now = datetime.now(info["tz"])
        mins = now.hour * 60 + now.minute
        o, c = info["open"][0] * 60 + info["open"][1], info["close"][0] * 60 + info["close"][1]
        if now.weekday() < 5 and o + 5 <= mins <= c + 10:
            open_markets[m] = now.date()
        elif now.weekday() < 5 and mins < o + 5:
            opens_later = True
    if not open_markets:
        print("Waiting for a market to open" if opens_later else "US and UK markets closed for the day")
        if os.environ.get("MANUAL_RUN") == "1":  # a manual scan outside hours checks the company lists
            print("Checking the company lists instead:")
            everyone = {}
            for index in config.INDEXES:
                got = get_index(index, state) if index in INDEXES else {}
                everyone.update(got)
                print(f"  {index}: {len(got)} companies, e.g. {', '.join(list(got)[:5])}")
            if not UP and config.SHORT_ALERTS:
                state.setdefault("t212_shorts", {}).pop("logged", None)
                state["t212_shorts"].pop("date", None)  # refresh the list on a manual check
                found = shorts.short_products(state, everyone, verbose=True)
                if config.WATCH_ALL_SHORTABLE:
                    extra = {t: n for t, n in shorts.extra_companies(state).items() if t not in everyone}
                    print(f"  {EXTRA}: {len(extra)} more companies watched: "
                          + ", ".join(f"{t} ({n})" for t, n in sorted(extra.items())))
                    everyone.update(extra)
                    state["t212_shorts"].pop("logged", None)
                    found = shorts.short_products(state, everyone)
        return "later" if opens_later else "closed"
    names, prices, today_of, market_of = {}, {}, {}, {}
    if not UP and config.SHORT_ALERTS and config.WATCH_ALL_SHORTABLE:
        shorts.refresh(state)
        extras = shorts.extra_companies(state)
        for t, n in extras.items():  # added after the indexes, so index names win
            market = "UK" if t.endswith(".L") else "US"
            if market in open_markets:
                today_of.setdefault(t, open_markets[market])
                market_of.setdefault(t, market)
        extra_names = {t: n for t, n in extras.items() if t in market_of}
    else:
        extra_names = {}
    for index in config.INDEXES:
        if index not in INDEXES:
            print(f"Unknown index in config.INDEXES: {index!r}")
            continue
        market = INDEXES[index][0]
        if market in open_markets:
            got = get_index(index, state)
            print(f"{index}: {len(got)} companies")
            for t, n in got.items():
                names.setdefault(t, n)
                today_of[t] = open_markets[market]
                market_of[t] = market
    new = {t: n for t, n in extra_names.items() if t not in names}
    if new:
        print(f"{EXTRA}: {len(new)} more companies, e.g. {', '.join(list(new)[:6])}")
        names.update(new)
    for m, info in MARKETS.items():
        mt = [t for t in names if market_of[t] == m]
        if mt:
            got = download_prices(mt, info["tz"])
            print(f"{m}: got prices for {len(got)} of {len(mt)} stocks")
            prices.update(got)
    run_alerts(state, names, prices, today_of)
    return "open"


def run_alerts(state, names, prices, today_of):
    if not any((df.index.date == today_of[t]).any() for t, df in prices.items()):
        print("No trading today (holiday?)")
        return
    moves, pauses, agains, to_analyse, shortable = [], [], [], [], []
    can_short = shorts.short_products(state, names) if (not UP and config.SHORT_ALERTS) else {}
    for t, bars in prices.items():
        entry = state["tickers"].setdefault(t, {})
        for kind, text, day_chg, price in evaluate(t, bars, today_of[t], entry):
            if kind in ("move", "again") and t in can_short:
                # its own notification: a falling stock you can short on Trading 212
                label = "falling again" if kind == "again" else "falling"
                shortable.append(f"{fmt(t, names, text)} ({label})\n  Short on T212: {shorts.describe(can_short[t])}")
            else:
                {"move": moves, "pause": pauses, "again": agains}[kind].append(fmt(t, names, text))
            if kind in ("move", "again"):
                to_analyse.append((-SIGN * day_chg, t, text, price, kind))
        if not entry:
            del state["tickers"][t]

    if UP:
        notify(f"Sharp rise: {len(moves)} stock(s)", moves, "chart_with_upwards_trend", "high")
        notify(f"Rising again: {len(agains)} stock(s)", agains, "rocket", "high")
        notify(f"Topping out: {len(pauses)} stock(s)", pauses, "pause_button", "default")
    else:
        notify(f"SHORTABLE drop: {len(shortable)} stock(s)", shortable, "bear,rotating_light", "urgent")
        notify(f"Sharp drop: {len(moves)} stock(s)", moves, "chart_with_downwards_trend", "high")
        notify(f"Dropping again: {len(agains)} stock(s)", agains, "warning", "high")
        notify(f"Levelling out: {len(pauses)} stock(s)", pauses, "pause_button", "default")

    if ANALYSE:
        sent = 0
        for _, t, text, price, kind in sorted(to_analyse):  # biggest movers first
            if sent >= config.MAX_ANALYSES_PER_RUN or state.get("analyses_today", 0) >= config.MAX_ANALYSES_PER_DAY:
                break
            # one deep dive per stock per day, unless it's moving again
            if t in state.setdefault("analysed", []) and kind != "again":
                continue
            sent += 1
            send_analysis(t, names.get(t, t), text, price)
            state["analysed"].append(t)
            state["analyses_today"] = state.get("analyses_today", 0) + 1


if __name__ == "__main__":
    main()
