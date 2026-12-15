# ---- Your settings: change these numbers whenever you like ----

# Which companies to watch. Delete a line (keep the commas tidy) to stop watching that index.
#   "S&P 500"  - the 500 largest US companies
#   "S&P 400"  - the next ~400 US companies (mid-caps)
#   "FTSE 100" - the 100 largest companies on the London Stock Exchange
#   "FTSE 250" - the next 250 UK companies
INDEXES = [
    "S&P 500",
    "S&P 400",
    "FTSE 100",
    "FTSE 250",
]

DAY_DROP_PCT = 5.0        # alert if a stock is down this much vs yesterday's close
HOUR_DROP_PCT = 3.0       # ...or down this much within the last 60 minutes

LEVEL_OUT_MINUTES = 30    # "levelling out" = no new low for this many minutes
DROP_AGAIN_PCT = 2.0      # after levelling out, alert again if it falls this far below that low

CHECK_EVERY_MINUTES = 5   # how often each run re-checks prices

# Drops in stocks that have a short/inverse product on Trading 212 get their own,
# louder notification naming the product. Needs the T212_API_KEY secret (read-only key).
SHORT_ALERTS = True
# Also watch companies outside the indexes that have a short product on T212 (e.g. Ferrari,
# ASML, Alibaba), so their drops get a SHORTABLE alert too. Drop monitor only.
WATCH_ALL_SHORTABLE = True

MAX_LINES_PER_NOTIFICATION = 25   # stops one market-wide sell-off from sending a giant message

# ---- Deep-dive after each drop alert ----
ANALYSE_DROPS = True        # send a follow-up with 1/3/6-month patterns + news
AI_ANALYSIS = False         # True = Claude searches the news and gives its view (paid, needs ANTHROPIC_API_KEY)
AI_MAX_SEARCHES = 3         # web searches Claude may run per stock
MAX_ANALYSES_PER_RUN = 3    # biggest fallers first; caps time and cost on a market-wide sell-off
MAX_ANALYSES_PER_DAY = 12   # hard daily cap (roughly $0.10-0.25 each with AI on)

# ---- Rise monitor: the separate "Stock rise monitor" workflow (same companies) ----
DAY_RISE_PCT = 5.0        # alert if a stock is up this much vs yesterday's close
HOUR_RISE_PCT = 3.0       # ...or up this much within the last 60 minutes
TOP_OUT_MINUTES = 30      # "topping out" = no new high for this many minutes
RISE_AGAIN_PCT = 2.0      # after topping out, alert again if it climbs this far above that high
ANALYSE_RISES = True      # send the free deep dive after each rise alert too
