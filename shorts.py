"""
Which falling stocks can you actually short on Trading 212?

Once a day this downloads Trading 212's own list of tradable instruments (needs a
read-only T212 API key with the "metadata" permission) and picks out the short /
inverse products on single companies, e.g. "Leverage Shares -3x Short Tesla".
They are matched to the companies being monitored, so a drop in one of those
stocks gets its own notification naming the products.
"""
import base64
import os
import re
from datetime import datetime, timezone

import requests

# Words that show a product is short / inverse
SHORT_RE = re.compile(r"\b(short|inverse)\b|(?<![\w.])-\s?\d+(\.\d+)?x\b", re.I)
# "Short" that isn't a bet against a company
NOT_A_SHORT = re.compile(r"short[- ]?(term|dated|duration|maturity)|treasur|\bbonds?\b|\bgilts?\b|"
                         r"\bcredit\b|\byield\b|government|corporate", re.I)
# Underlyings that are markets, sectors or commodities rather than companies
NOT_A_COMPANY = re.compile(r"\b(nasdaq|s ?and ?p|s&p|ftse|dax|stoxx|euro|msci|russell|dow|nikkei|"
                           r"gold|silver|oil|brent|wti|gas|copper|platinum|palladium|commodit\w*|"
                           r"bitcoin|btc|ether\w*|crypto\w*|dollar|usd|gbp|eur|yen|jpy|china|india|"
                           r"japan|emerging|semiconductors?|banks|tech|index|vix|volatility)\b", re.I)
JUNK = re.compile(r"\b(leverage shares|graniteshares|wisdomtree|boost|direxion|proshares|tradr|"
                  r"etp|etc|etn|etf|ucits|daily|leveraged|tracker|securities|acc|dist|usd|gbp|eur|"
                  r"short|inverse|bear|x)\b|[-+]?\d+(\.\d+)?x\b|\(.*?\)", re.I)
# Brand names that differ from the listed company name (None = never match)
ALIASES = {"disney": "walt disney", "google": "alphabet", "facebook": "meta platforms",
           "square": None, "jd com": None}
STOP = {"inc", "corp", "corporation", "co", "company", "plc", "ltd", "limited", "holdings", "holding",
        "group", "class", "the", "sa", "nv", "se", "ag", "a", "b", "c", "and"}


def _norm(name):
    name = re.sub(r"[^a-z0-9 ]", " ", str(name).lower().replace("&", " and "))
    return [w for w in name.split() if w not in STOP]


def underlying_of(product_name):
    """'Leverage Shares -3x Short Tesla ETP' -> 'tesla' (or None if not a single-company short)."""
    if not SHORT_RE.search(product_name) or NOT_A_SHORT.search(product_name):
        return None
    rest = JUNK.sub(" ", product_name)
    words = _norm(rest)
    if not words or NOT_A_COMPANY.search(" ".join(words)):
        return None
    return " ".join(words)


def match(products, names, unmatched=None):
    """products: [{name, ticker, short_name}], names: {yahoo_ticker: company name}
    -> {yahoo_ticker: [product, ...]}"""
    companies = {t: _norm(n) for t, n in names.items()}
    plain = {t.split(".")[0].replace("-", "").lower(): t for t in names}  # TSLA, BARC ...
    out = {}
    for p in products:
        u = underlying_of(p["name"])
        if not u:
            continue
        if unmatched is not None:
            unmatched.add(u)
        original = u
        if u in ALIASES:
            if ALIASES[u] is None:
                continue
            u = ALIASES[u]
        uw = u.split()

        rules = [
            # 1. "Meta" -> Meta Platforms: the name starts with the product's words
            lambda: [t for t, cw in companies.items() if cw and cw[:len(uw)] == uw],
            # 2. "Broadcom AVGO", "Facebook META", "TSLA": a word is the stock's ticker
            lambda: [plain[uw[-1]]] if uw[-1] in plain and len(uw[-1]) >= 2 else [],
            # 3. "Exxon" -> ExxonMobil: one distinctive word starts the name
            lambda: [t for t, cw in companies.items() if len(uw) == 1 and len(uw[0]) >= 5 and cw
                     and cw[0].startswith(uw[0])],
        ]
        hits = []
        for rule in rules:
            hits = rule()
            if hits:
                break
        # one company (or its share classes, e.g. GOOGL/GOOG); ambiguous -> skip rather than guess
        if hits and len({tuple(companies[t]) for t in hits}) == 1:
            if unmatched is not None:
                unmatched.discard(original)
            for t in hits:
                if all(q["name"] != p["name"] for q in out.get(t, [])):  # same product in GBP/USD/EUR
                    out.setdefault(t, []).append(p)
    return out


def _fetch_instruments():
    key = os.environ.get("T212_API_KEY", "").strip()
    secret = os.environ.get("T212_API_SECRET", "").strip()
    if not key:
        return None
    host = "demo" if os.environ.get("T212_ACCOUNT", "").lower() == "practice" else "live"
    url = f"https://{host}.trading212.com/api/v0/equity/metadata/instruments"
    auth_styles = []
    if secret:  # key + secret -> HTTP Basic
        auth_styles.append("Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode())
    auth_styles.append(key)  # key on its own
    for auth in auth_styles:
        r = requests.get(url, headers={"Authorization": auth}, timeout=60)
        if r.status_code == 200:
            return r.json()
        print(f"Trading 212 instruments request: HTTP {r.status_code} {r.text[:120]}")
    return None


def short_products(state, names, verbose=False):
    """{yahoo_ticker: [products]} for the monitored companies; refreshed once a day."""
    cache = state.setdefault("t212_shorts", {})
    today = datetime.now(timezone.utc).date().isoformat()
    now = datetime.now(timezone.utc).timestamp()
    if cache.get("date") != today and now - cache.get("failed_at", 0) > 3600:  # retry hourly
        try:
            raw = _fetch_instruments()
        except Exception as e:  # noqa: BLE001
            print(f"Trading 212 instrument list failed: {e}")
            raw = None
        if raw is not None:
            products = [{"name": i.get("name", ""), "ticker": i.get("ticker", ""),
                         "short_name": i.get("shortName", "")} for i in raw
                        if SHORT_RE.search(i.get("name", ""))]
            cache.update(date=today, products=products)
            print(f"Trading 212: {len(raw)} instruments, {len(products)} look short/inverse")
        else:
            cache["failed_at"] = now
            if not os.environ.get("T212_API_KEY"):
                print("No T212_API_KEY secret, so no SHORTABLE alerts (normal drop alerts still work)")
    unmatched = set() if verbose else None
    found = match(cache.get("products", []), names, unmatched)
    if cache.get("logged") != today:
        cache["logged"] = today
        print(f"Short products on Trading 212 for {len(found)} monitored companies:")
        for t, ps in sorted(found.items()):
            print(f"  {t}: " + "; ".join(p["name"] for p in ps))
        if verbose:
            print(f"Single-company shorts not matched to a monitored company ({len(unmatched)}): "
                  + ", ".join(sorted(unmatched)))
    return found


def describe(products, limit=3):
    return "; ".join(f"{p['name']} [{p['short_name'] or p['ticker']}]" for p in products[:limit])
