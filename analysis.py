"""
Deep-dive for a stock that just triggered a drop (or, in the rise monitor, a rise) alert:
  - pattern statistics over 1, 3 and 6 months (calculated here, exact and free)
  - recent headlines from Yahoo Finance
  - optional: Claude searches the news and writes a summary + its view
    (needs ANTHROPIC_API_KEY; without it you still get the stats and headlines)
"""
import math
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import config

UP = os.environ.get("DIRECTION", "down").lower() == "up"

MODEL = "claude-opus-5-5"


# ------------------------------------------------------------------ statistics
def _trend(close):
    """Annualised log-price slope and how cleanly prices follow it (R squared)."""
    y = np.log(close.values)
    x = np.arange(len(y))
    slope, intercept = np.polyfit(x, y, 1)
    fit = slope * x + intercept
    ss_res = ((y - fit) ** 2).sum()
    ss_tot = ((y - y.mean()) ** 2).sum() or 1e-12
    return (math.exp(slope * 252) - 1) * 100, 1 - ss_res / ss_tot


def _describe(ret, slope, r2):
    if abs(ret) < 3 and r2 < 0.3:
        return "flat / sideways"
    direction = "up" if slope > 0 else "down"
    if r2 >= 0.6:
        return f"steady {direction}trend"
    if r2 >= 0.3:
        return f"{direction}trend, choppy"
    return f"choppy, drifting {direction}"


def _rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return float(100 - 100 / (1 + up.iloc[-1] / (dn.iloc[-1] or 1e-12)))


def compute_stats(daily, price):
    """daily: DataFrame of ~1 year of daily bars (Close, Volume). price: latest price."""
    close = daily["Close"].dropna().copy()
    if len(close) < 130:
        return None
    close.iloc[-1] = price  # use the live price for today
    s = {"price": price}

    windows = {}
    for label, n in (("1m", 21), ("3m", 63), ("6m", 126)):
        seg = close.iloc[-n - 1:]
        ret = (seg.iloc[-1] / seg.iloc[0] - 1) * 100
        slope, r2 = _trend(seg)
        windows[label] = {"return_pct": round(ret, 1), "trend_pct_per_year": round(slope, 1),
                          "trend_fit_r2": round(r2, 2), "shape": _describe(ret, slope, r2)}
    s["windows"] = windows

    for n in (20, 50, 200):
        if len(close) >= n:
            ma = close.iloc[-n:].mean()
            s[f"vs_ma{n}_pct"] = round((price / ma - 1) * 100, 1)
    s["rsi14"] = round(_rsi(close), 0)

    six = close.iloc[-127:]
    s["six_month_high"] = round(float(six.max()), 2)
    s["six_month_low"] = round(float(six.min()), 2)
    s["below_6m_high_pct"] = round((price / six.max() - 1) * 100, 1)
    s["above_6m_low_pct"] = round((price / six.min() - 1) * 100, 1)
    s["new_6m_low"] = bool(price <= six.iloc[:-1].min())
    s["new_6m_high"] = bool(price >= six.iloc[:-1].max())

    rets = close.pct_change().dropna()
    s["volatility_1m_pct"] = round(float(rets.iloc[-21:].std() * math.sqrt(252) * 100), 0)
    s["volatility_6m_pct"] = round(float(rets.iloc[-126:].std() * math.sqrt(252) * 100), 0)

    down = 0
    for r in rets.iloc[::-1]:
        if r < 0:
            down += 1
        else:
            break
    s["down_days_in_a_row"] = down

    if "Volume" in daily and daily["Volume"].iloc[-21:-1].mean() > 0:
        s["volume_vs_20d_avg"] = round(float(daily["Volume"].iloc[-1] / daily["Volume"].iloc[-21:-1].mean()), 1)

    # How did this stock behave after its previous big one-day falls?
    big = rets.iloc[-127:-1]
    big = big[big >= 0.04] if UP else big[big <= -0.04]
    after5, after20 = [], []
    for day in big.index:
        i = close.index.get_loc(day)
        if i + 5 < len(close) - 1:
            after5.append(close.iloc[i + 5] / close.iloc[i] - 1)
        if i + 20 < len(close) - 1:
            after20.append(close.iloc[i + 20] / close.iloc[i] - 1)
    s["previous_4pct_move_days_6m"] = len(big)
    if after5:
        s["avg_return_5d_after_those"] = round(float(np.mean(after5)) * 100, 1)
        s["share_higher_5d_after"] = f"{sum(a > 0 for a in after5)}/{len(after5)}"
    if after20:
        s["avg_return_20d_after_those"] = round(float(np.mean(after20)) * 100, 1)
    return s


def lean_from_stats(s):
    """Simple rule-based lean, used when Claude isn't available."""
    score = 0
    score += 1 if s["windows"]["6m"]["return_pct"] > 0 else -1
    score += 1 if s["windows"]["3m"]["return_pct"] > 0 else -1
    score += 1 if s.get("vs_ma200_pct", 0) > 0 else -1
    score += 1 if s.get("vs_ma50_pct", 0) > 0 else -1
    if UP:
        if score >= 2:
            return "Trend is UP on most measures; this rise extends an advance"
        if score <= -2:
            return "Longer-term trend still DOWN; this looks like a bounce within a downtrend"
    else:
        if score >= 2:
            return "Longer-term trend still UP; this looks like a drop within an uptrend"
        if score <= -2:
            return "Trend is DOWN on most measures; this drop extends a decline"
    return "MIXED: no clear trend either way"


def stats_text(s):
    w = s["windows"]
    lines = [f"1m {w['1m']['return_pct']:+.1f}% ({w['1m']['shape']}), "
             f"3m {w['3m']['return_pct']:+.1f}% ({w['3m']['shape']}), "
             f"6m {w['6m']['return_pct']:+.1f}% ({w['6m']['shape']})"]
    ma = ", ".join(f"{s[k]:+.1f}% vs {k[5:-4]}-day avg" for k in ("vs_ma50_pct", "vs_ma200_pct") if k in s)
    lines.append(f"{ma}; RSI {s['rsi14']:.0f}" + (" (oversold)" if s["rsi14"] < 30 else " (overbought)" if s["rsi14"] > 70 else ""))
    lines.append(f"{s['below_6m_high_pct']:+.1f}% from 6m high, {s['above_6m_low_pct']:+.1f}% above 6m low"
                 + (" - NEW 6-MONTH LOW" if s["new_6m_low"] else "")
                 + (" - NEW 6-MONTH HIGH" if s.get("new_6m_high") else ""))
    if s.get("avg_return_5d_after_those") is not None:
        lines.append(f"After its {s['previous_4pct_move_days_6m']} other 4%+ {'rise' if UP else 'drop'} day(s) in 6m: "
                     f"avg {s['avg_return_5d_after_those']:+.1f}% 5 days later "
                     f"(higher {s['share_higher_5d_after']} times)")
    return "\n".join(lines)


# ------------------------------------------------------------------ news
def get_headlines(ticker, limit=8):
    import yfinance as yf

    out = []
    try:
        items = yf.Ticker(ticker).news or []
    except Exception as e:  # noqa: BLE001
        print(f"News for {ticker} failed: {e}")
        return out
    for it in items[:limit]:
        c = it.get("content", it)  # newer and older yfinance layouts
        title = c.get("title")
        if not title:
            continue
        src = (c.get("provider") or {}).get("displayName") or c.get("publisher", "")
        when = c.get("pubDate") or c.get("providerPublishTime")
        if isinstance(when, (int, float)):
            when = datetime.fromtimestamp(when, tz=timezone.utc).isoformat()
        out.append({"title": title, "source": src, "published": str(when or "")[:16]})
    return out


# ------------------------------------------------------------------ Claude
SYSTEM = """You write short stock-alert briefings that are read as a phone notification by a \
private investor in the UK who trades US and UK shares on Trading 212. UK share prices \
(tickers ending .L) are in pence.

You are given a stock that has just moved sharply (see "Today's move"), exact price statistics, \
and recent headlines. \
Use the web_search tool to find out why it is moving today (earnings, guidance, analyst upgrades or \
downgrades, takeover bids, legal or regulatory news, sector or market-wide moves). Prefer reports from the last \
48 hours, and say so plainly if you cannot find a clear reason.

Reply with only the briefing, in plain text with no markdown, under 1,100 characters, in exactly \
these four parts:
WHY: one or two sentences on the likely cause, naming the source.
PATTERN: what the 1, 3 and 6 month figures show, in one or two sentences.
LEAN: Up, Down or Unclear for the next few weeks, with Low/Medium/High confidence and one reason.
WATCH: one or two concrete things that would change the picture (a price level, an event, a date).

Base the pattern only on the statistics given; do not invent numbers. Be balanced: name the main \
risk to your lean. This is an opinion, not financial advice, and short-term moves are hard to \
predict, so do not overstate confidence."""


def ai_briefing(ticker, name, move_text, stats, headlines):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    import json

    import anthropic

    client = anthropic.Anthropic()
    user = (f"Stock: {ticker} ({name})\nToday's move: {move_text}\n"
            f"Date (UTC): {datetime.now(timezone.utc):%Y-%m-%d %H:%M}\n\n"
            f"Price statistics:\n{json.dumps(stats, indent=1, default=str)}\n\n"
            f"Recent Yahoo Finance headlines:\n{json.dumps(headlines, indent=1)}")
    messages = [{"role": "user", "content": user}]
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": config.AI_MAX_SEARCHES}]
    kwargs = dict(
        model=MODEL, max_tokens=16000, system=SYSTEM, tools=tools,
        output_config={"effort": "medium"},
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",
    )
    try:
        container = None
        for _ in range(5):
            extra = {"container": container} if container else {}
            resp = client.beta.messages.create(messages=messages, **kwargs, **extra)
            if getattr(resp, "container", None):
                container = resp.container.id
            if resp.stop_reason != "pause_turn":
                break
            messages.append({"role": "assistant", "content": resp.content})
    except anthropic.AuthenticationError:
        print("ANTHROPIC_API_KEY is not valid; skipping AI briefing")
        return None
    except anthropic.APIStatusError as e:
        print(f"Claude API error {e.status_code}: {e.message}")
        return None
    except anthropic.APIConnectionError as e:
        print(f"Could not reach Claude API: {e}")
        return None

    if resp.stop_reason == "refusal":
        print(f"Claude declined the {ticker} briefing")
        return None
    # Keep only the text written after the last search (drops "Let me search..." preambles)
    text = []
    for block in resp.content:
        if block.type in ("server_tool_use", "web_search_tool_result"):
            text = []
        elif block.type == "text":
            text.append(block.text)
    out = "".join(text).strip()
    u = resp.usage
    print(f"{ticker} briefing: {u.input_tokens} in / {u.output_tokens} out tokens")
    return out or None


# ------------------------------------------------------------------ public entry
def analyse(ticker, name, move_text, price):
    """Returns the body of the follow-up notification."""
    import yfinance as yf

    daily = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=False)
    stats = compute_stats(daily, price) if not daily.empty else None
    headlines = get_headlines(ticker)

    parts = [f"{ticker} ({name}) {move_text}", ""]
    brief = ai_briefing(ticker, name, move_text, stats, headlines) if config.AI_ANALYSIS else None
    if brief:
        parts.append(brief)
        parts.append("")
    if stats:
        if not brief:
            parts.append("LEAN (rules, no AI): " + lean_from_stats(stats))
        parts.append(stats_text(stats))
    if not brief and headlines:
        parts.append("")
        parts.append("Headlines:")
        parts += [f"- {h['title']} ({h['source']})" for h in headlines[:3]]
    parts.append("")
    parts.append("Opinion, not financial advice. Check before trading.")
    return "\n".join(parts)
