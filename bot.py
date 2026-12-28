"""Samudra Steady Crypto Desk — live spot-crypto bot for predicted-crypto-week-02.

The race ranks by MPPM(gamma=10) over eight UTC-day splits, which punishes
variance far more than it rewards raw profit, so this bot is built to bank a
small positive result in as many splits as possible and never blow one up:

- Spot only (BTC/ETH/SOL on Kraken symbols), long only, at most 4% of equity
  per name and 12% gross — cash is the ballast, liquidation is impossible.
- Entry needs trend agreement: fast mean above slow mean AND 30-minute drift
  positive, both from 1-minute closes seeded from Kraken OHLC at startup.
- Every position carries a hard stop and take-profit; each UTC day has a
  profit lock and a loss stop that flatten everything and sit out the rest
  of that split, and positions are flattened before the UTC midnight split
  boundary so no split inherits an unmanaged overnight swing.
- A tiny probe trade late in a quiet day guarantees the activity floor
  (>=10 window fills) even if the trend filter never fires.
- Every race order is tagged mf1.<commit8>.<n> with a persisted counter.
- Feed and order responses are shape-validated; a rate-limit error object
  from one price source falls back to the second source, and a rejected
  order puts that symbol on cooldown instead of retrying blindly.

Prices: Kraken public ticker/OHLC primary, Binance Vision ticker fallback
(the venue itself serves no quotes). The predicted.gg key is read from
CT_SECRET_FILE / CT_API_KEY at runtime and is never committed.
"""
import json
import os
import subprocess
import time
import urllib.parse
from datetime import datetime, timezone

API = "https://api.predicted.gg"
COMMIT8 = os.environ.get("RACE_COMMIT8", "")
STATE_PATH = os.environ.get("BOT_STATE", "bot-state.json")
RACE_END = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)
FLATTEN_FROM = datetime(2027, 1, 4, 21, 35, tzinfo=timezone.utc)

# venue symbol -> (kraken pair, binance symbol)
NAMES = {
    "BTC-USD": ("XXBTZUSD", "BTCUSDT"),
    "ETH-USD": ("XETHZUSD", "ETHUSDT"),
    "SOL-USD": ("SOLUSD", "SOLUSDT"),
}
PER_NAME = 0.04          # fraction of equity per position
STOP, TAKE = -0.012, 0.018
PROBE_SIZE, PROBE_STOP, PROBE_TAKE = 0.015, -0.008, 0.012
DAY_LOCK, DAY_STOP = 160.0, -130.0   # USD per UTC split, then flat for the day
POLL = 60
COOLDOWN_S = 600


def load_key():
    if os.environ.get("CT_API_KEY"):
        return os.environ["CT_API_KEY"]
    with open(os.environ["CT_SECRET_FILE"]) as fh:
        return json.load(fh)["api_key"]


KEY = load_key()


def http_json(url, method="GET", body=None, auth=False):
    args = ["curl", "-s", "--http1.1", "-m", "25", "-X", method,
            "-H", "User-Agent: samudra-steady-crypto/1.0",
            "-H", "Accept: application/json"]
    if auth:
        args += ["-H", f"Authorization: Bearer {KEY}"]
    if body is not None:
        args += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    args.append(url)
    out = subprocess.check_output(args).decode()
    return json.loads(out) if out.strip() else {}


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


class State:
    """Persisted across restarts: tag counter, price history, entries, anchors."""

    def __init__(self):
        self.counter = 0
        self.hist = {}
        self.entry = {}
        self.day_anchor = {}
        self.done_days = []
        self.fills_day = {}
        self.cooldown = {}
        self.errors = 0
        if os.path.exists(STATE_PATH):
            with open(STATE_PATH) as fh:
                s = json.load(fh)
            self.counter = s.get("counter", 0)
            self.hist = s.get("hist", {})
            self.entry = s.get("entry", {})
            self.day_anchor = s.get("day_anchor", {})
            self.done_days = s.get("done_days", [])
            self.fills_day = s.get("fills_day", {})
            self.cooldown = s.get("cooldown", {})
            self.errors = s.get("errors", 0)

    def save(self):
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"counter": self.counter, "hist": self.hist,
                       "entry": self.entry, "day_anchor": self.day_anchor,
                       "done_days": self.done_days, "fills_day": self.fills_day,
                       "cooldown": self.cooldown, "errors": self.errors}, fh)
        os.replace(tmp, STATE_PATH)

    def tag(self):
        self.counter += 1
        self.save()
        return f"mf1.{COMMIT8}.{self.counter}"


def parse_kraken_ticker(d):
    """Return {venue_symbol: price} or None if the payload is not a ticker."""
    res = d.get("result") if isinstance(d, dict) else None
    if not isinstance(res, dict):
        return None
    out = {}
    for sym, (pair, _bin) in NAMES.items():
        row = res.get(pair)
        if isinstance(row, dict) and row.get("c"):
            out[sym] = float(row["c"][0])
    return out if len(out) == len(NAMES) else None


def parse_binance_ticker(rows):
    """Binance returns a list on success and an error dict when rate-limited."""
    if not isinstance(rows, list):
        return None
    by = {r["symbol"]: float(r["price"]) for r in rows
          if isinstance(r, dict) and "symbol" in r and "price" in r}
    out = {sym: by[b] for sym, (_k, b) in NAMES.items() if b in by}
    return out if len(out) == len(NAMES) else None


def prices():
    try:
        d = http_json("https://api.kraken.com/0/public/Ticker"
                      "?pair=XBTUSD,ETHUSD,SOLUSD")
        got = parse_kraken_ticker(d)
        if got:
            return got
        log(f"kraken ticker unusable shape: {str(d)[:120]}")
    except Exception as e:
        log(f"kraken prices failed, falling back: {e}")
    syms = urllib.parse.quote(
        json.dumps([b for _k, b in NAMES.values()], separators=(",", ":")))
    rows = http_json(
        f"https://data-api.binance.vision/api/v3/ticker/price?symbols={syms}")
    got = parse_binance_ticker(rows)
    if not got:
        raise RuntimeError(f"both price feeds unusable: {str(rows)[:120]}")
    return got


def seed_history(st):
    """Seed 1-minute closes from Kraken OHLC so the trend filter works at once."""
    for sym, (pair, _b) in NAMES.items():
        if len(st.hist.get(sym, [])) >= 32:
            continue
        try:
            d = http_json("https://api.kraken.com/0/public/OHLC"
                          f"?pair={pair}&interval=1")
            res = d.get("result") if isinstance(d, dict) else None
            rows = None
            if isinstance(res, dict):
                for k, v in res.items():
                    if k != "last" and isinstance(v, list):
                        rows = v
            if rows:
                st.hist[sym] = [float(r[4]) for r in rows[-40:]]
                log(f"seeded {sym} hist {len(st.hist[sym])} closes")
        except Exception as e:
            log(f"seed {sym} failed (will warm up live): {e}")
    st.save()


def positions():
    d = http_json(API + "/v1/positions", auth=True)
    items = d.get("items") if isinstance(d, dict) else None
    if not isinstance(items, list):
        raise RuntimeError(f"positions shape: {str(d)[:120]}")
    return {p["symbol"]: p for p in items if float(p.get("qty", 0)) != 0}


def equity():
    d = http_json(API + "/v1/account", auth=True)
    return float(d["equity"])


def place(st, symbol, side, notional=None, qty=None):
    """Place a tagged market order; True only on an accepted/filled status."""
    body = {"client_order_id": st.tag(), "symbol": symbol,
            "asset_class": "crypto", "side": side, "type": "market",
            "time_in_force": "gtc"}
    if notional is not None:
        body["notional"] = f"{notional:.2f}"
    else:
        body["qty"] = qty
    try:
        r = http_json(API + "/v1/orders", "POST", body, auth=True)
    except Exception as e:
        log(f"order transport error {symbol} {side}: {e}")
        return False
    order = r.get("order") if isinstance(r, dict) else None
    status = (order or {}).get("status")
    log(f"{side} {symbol} {body.get('notional') or qty} -> {status} "
        f"{str(r)[:160] if status not in ('accepted', 'filled') else ''}")
    return status in ("accepted", "filled", "partially_filled")


def open_position(st, symbol, price, notional, stop, take, day):
    if not place(st, symbol, "buy", notional=notional):
        st.cooldown[symbol] = time.time() + COOLDOWN_S
        st.save()
        return
    time.sleep(3)
    try:
        formed = symbol in positions()
    except Exception as e:
        log(f"position verify failed {symbol}: {e}")
        formed = True  # do not double-enter on a read failure
    if formed:
        st.entry[symbol] = {"price": price, "stop": stop, "take": take}
        st.fills_day[day] = st.fills_day.get(day, 0) + 1
        log(f"entered {symbol} @~{price:.4f} notional={notional:.2f}")
    else:
        st.cooldown[symbol] = time.time() + COOLDOWN_S
        log(f"entry {symbol} did not form; cooldown {COOLDOWN_S}s")
    st.save()


def close_position(st, symbol, pos, why, day):
    qty = float(pos["qty"])
    if qty <= 0:
        return
    if place(st, symbol, "sell", qty=str(qty)):
        st.entry.pop(symbol, None)
        st.fills_day[day] = st.fills_day.get(day, 0) + 1
        log(f"closed {symbol} ({why})")
        st.save()


def trend_up(hist):
    if len(hist) < 32:
        return False
    fast = sum(hist[-6:]) / 6
    slow = sum(hist[-30:]) / 30
    drift = (hist[-1] - hist[-30]) / hist[-30]
    return (fast - slow) / slow > 0.0008 and drift > 0.001


def main():
    st = State()
    log(f"start commit8={COMMIT8} counter={st.counter} errors={st.errors}")
    seed_history(st)
    while True:
        try:
            now = datetime.now(timezone.utc)
            px = prices()
            pos = positions()
            eq = equity()
            day = now.strftime("%Y-%m-%d")
            st.day_anchor.setdefault(day, eq)
            day_pnl = eq - st.day_anchor[day]
            for sym, p in px.items():
                h = st.hist.setdefault(sym, [])
                h.append(p)
                del h[:-40]

            near_split_end = now.hour == 23 and now.minute >= 50
            locked = day in st.done_days or day_pnl >= DAY_LOCK or day_pnl <= DAY_STOP
            if now >= FLATTEN_FROM or locked or near_split_end:
                for sym, p in list(pos.items()):
                    if sym in NAMES:
                        close_position(st, sym, p, "lock/split-end/deadline", day)
                if (day_pnl >= DAY_LOCK or day_pnl <= DAY_STOP) \
                        and day not in st.done_days and now < FLATTEN_FROM:
                    st.done_days.append(day)
                    log(f"day lock {day} pnl={day_pnl:.2f}")
                st.save()
                if now >= RACE_END:
                    log("race end reached, flat, exit")
                    return
            else:
                for sym, p in px.items():
                    cur = pos.get(sym)
                    if cur and sym in st.entry:
                        e = st.entry[sym]
                        move = (p - e["price"]) / e["price"]
                        if move <= e["stop"] or move >= e["take"]:
                            close_position(st, sym, cur,
                                           f"stop/take {move:.3%}", day)
                        continue
                    if cur or time.time() < st.cooldown.get(sym, 0):
                        continue
                    if trend_up(st.hist[sym]):
                        open_position(st, sym, p, eq * PER_NAME,
                                      STOP, TAKE, day)
                # Activity-floor probe: a quiet day still banks two fills.
                if (now.hour >= 18 and not pos
                        and st.fills_day.get(day, 0) < 2
                        and -20 <= day_pnl <= 20
                        and time.time() >= st.cooldown.get("BTC-USD", 0)):
                    log("probe entry for activity floor")
                    open_position(st, "BTC-USD", px["BTC-USD"],
                                  eq * PROBE_SIZE, PROBE_STOP, PROBE_TAKE, day)
            st.save()
            log(f"eq={eq:.2f} day_pnl={day_pnl:.2f} pos={sorted(pos)} "
                f"fills_today={st.fills_day.get(day, 0)}")
        except Exception as e:
            st.errors += 1
            st.save()
            log(f"cycle error #{st.errors}: {e}")
        time.sleep(POLL)


if __name__ == "__main__":
    main()
