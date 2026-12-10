# ---- Your settings: change these numbers whenever you like ----

DAY_DROP_PCT = 5.0        # alert if a stock is down this much vs yesterday's close
HOUR_DROP_PCT = 3.0       # ...or down this much within the last 60 minutes

LEVEL_OUT_MINUTES = 30    # "levelling out" = no new low for this many minutes
DROP_AGAIN_PCT = 2.0      # after levelling out, alert again if it falls this far below that low

MAX_LINES_PER_NOTIFICATION = 25   # stops one market-wide sell-off from sending a giant message

# ---- Deep-dive after each drop alert ----
ANALYSE_DROPS = True        # send a follow-up with 1/3/6-month patterns + news
AI_ANALYSIS = True          # let Claude search the news and give its view (needs ANTHROPIC_API_KEY)
AI_MAX_SEARCHES = 3         # web searches Claude may run per stock
MAX_ANALYSES_PER_RUN = 3    # biggest fallers first; caps time and cost on a market-wide sell-off
MAX_ANALYSES_PER_DAY = 12   # hard daily cap (roughly $0.10-0.25 each with AI on)
