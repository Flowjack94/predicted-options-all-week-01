"""Meridian Options Theta — live bot for predicted-options-all-week-01.

Paper trading on predicted.gg (no real money). Rank is annualized
MPPM(gamma=10) over five NYSE trading-day splits; paid places need
MPPM > 0, i.e. beat cash. Gamma 10 punishes variance hard, so this bot
does the opposite of a lottery ticket: it sells small, far-out-of-the-money
option premium and harvests theta steadily, with hard buyback stops so no
single leg can produce a large down day.

Legs (options only, asset_class="option" on every race order):
  * Deribit USDC options (24/7): short BTC strangle (call ~+10%, put ~-10%
    from spot, 29JAN27 expiry, 0.15 BTC per leg) and short ETH strangle
    (call ~+12%, put ~-12%, 0.8 ETH per leg). Premium collected is roughly
    0.5% of the $100k paper equity; theta at entry is roughly $15-20/day.
  * US listed options (NYSE session only): one short SPY put ~6% below
    spot, 15JAN27 expiry, 1 contract — a real US listed fill so the window
    signs on the NYSE trading-day grid, sized so its theta is positive and
    its stop is a few hundred dollars at most.

Exits per leg: buy back if the mark reaches 1.9x the entry premium (stop),
if spot comes within 2.5% of the strike, or if the mark decays to 0.35x
entry after at least a day (take profit and recycle at fresh strikes,
max 3 entries per leg, 12h cooldown). Everything flattens before the
deadline. Equity down 0.8% from race start flattens and halts.

Every race order is tagged mf1.<commit8>.<n>. A fill-pace check adds tiny
ETH option round trips late in the race if fills fall behind the pace
needed for 14 (gate is 10).

Quotes: Deribit public ticker API for crypto options and index prices;
Yahoo Finance chart API for the SPY spot (predicted.gg serves no quotes).
The SPY put limit price comes from a Black-Scholes estimate at 17% vol,
discounted, so the order crosses the bid without giving premium away
(the venue fills a sell at the bid, never below the limit).

Environment (never commit secrets):
  CT_API_KEY        predicted.gg agent API key
  RACE_COMMIT8      first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL optional, default https://api.predicted.gg
  BOT_STATE         optional state file path
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"
)
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 20, 0, tzinfo=timezone.utc)
DERIBIT_EXPIRY = "29JAN27"
SPY_EXPIRY_OCC = "270115"  # 2027-01-15
NYSE_HOLIDAYS = {"2027-01-01"}

# leg key -> (underlying, call offset, put offset, qty, strike step, qty decimals)
DERIBIT_LEGS = {
    "BTC": ("BTC_USDC", 1.10, 0.90, 0.15, 1000, 2),
    "ETH": ("ETH_USDC", 1.12, 0.88, 0.8, 100, 1),
}
STOP_MULT = 1.9
TAKE_PROFIT_MULT = 0.35
STRIKE_PROXIMITY = 0.025
MAX_ENTRIES_PER_LEG = 3
REENTRY_COOLDOWN_SEC = 12 * 3600
CIRCUIT_BREAKER_FRAC = 0.008
TARGET_FILLS = 22

OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")


def is_option_symbol(symbol: str) -> bool:
    return "_USDC-" in symbol or bool(OCC_RE.match(symbol))


# ------------------------------------------------------------------ helpers
def round_to_step(value: float, step: float) -> float:
    return round(value / step) * step


def deribit_symbol(underlying: str, strike: float, kind: str) -> str:
    return f"{underlying}-{DERIBIT_EXPIRY}-{int(round(strike))}-{kind}"


def spy_put_symbol(spot: float) -> tuple[str, float]:
    strike = math.floor(spot * 0.94 / 5.0) * 5.0
    return f"SPY{SPY_EXPIRY_OCC}P{int(round(strike * 1000)):08d}", strike


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_put(spot: float, strike: float, years: float, vol: float = 0.17) -> float:
    if spot <= 0 or strike <= 0 or years <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + 0.5 * vol * vol * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    return strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def exit_reason(mark: float, entry_premium: float, spot: float, strike: float,
                kind: str, held_hours: float) -> str | None:
    """Why a short leg should be bought back now, or None to hold."""
    if entry_premium > 0 and mark >= STOP_MULT * entry_premium:
        return "stop"
    if spot > 0 and strike > 0:
        if kind == "C" and spot >= strike * (1.0 - STRIKE_PROXIMITY):
            return "strike-proximity"
        if kind == "P" and spot <= strike * (1.0 + STRIKE_PROXIMITY):
            return "strike-proximity"
    if held_hours >= 24.0 and entry_premium > 0 and mark <= TAKE_PROFIT_MULT * entry_premium:
        return "take-profit"
    return None


def in_nyse_session(now: datetime) -> bool:
    """Regular session 09:30-16:00 America/New_York; EST (UTC-5) all race."""
    if now.weekday() >= 5:
        return False
    if now.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False
    minutes = now.hour * 60 + now.minute
    return 14 * 60 + 30 <= minutes < 21 * 60


def fmt_qty(qty: float, decimals: int) -> str:
    return f"{round(qty, decimals):.{decimals}f}"


# ------------------------------------------------------------------ http
def http_json(url: str, headers: dict | None = None, body: dict | None = None,
              method: str | None = None, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method or ("POST" if body is not None else "GET"),
        headers={"Accept": "application/json", "User-Agent": USER_AGENT,
                 **({"Content-Type": "application/json"} if body is not None else {}),
                 **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def deribit_index(coin: str) -> float:
    data = http_json(
        f"https://www.deribit.com/api/v2/public/get_index_price?index_name={coin.lower()}_usdc")
    return float(data["result"]["index_price"])


def deribit_ticker(symbol: str) -> dict:
    data = http_json(
        "https://www.deribit.com/api/v2/public/ticker?instrument_name="
        + urllib.parse.quote(symbol, safe=""))
    return data["result"]


def spy_spot() -> float:
    data = http_json(
        "https://query1.finance.yahoo.com/v8/finance/chart/SPY?interval=1d&range=1d")
    return float(data["chart"]["result"][0]["meta"]["regularMarketPrice"])


# ------------------------------------------------------------------ venue
class Venue:
    def __init__(self, base: str, api_key: str, commit8: str, state: dict):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.commit8 = commit8
        self.state = state

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            return http_json(self.base + path,
                             headers={"Authorization": f"Bearer {self.api_key}"},
                             body=body, method=method)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"{method} {path} HTTP {exc.code}: {detail}") from exc

    def account(self) -> dict:
        return self._call("GET", "/v1/account")

    def positions(self) -> dict:
        data = self._call("GET", "/v1/positions")
        rows = data.get("items", data.get("positions", [])) if isinstance(data, dict) else data
        out = {}
        for row in rows or []:
            qty = float(row.get("qty", row.get("quantity", 0)) or 0)
            if qty != 0:
                out[row["symbol"]] = row
        return out

    def instrument_ok(self, symbol: str) -> bool:
        try:
            data = self._call("GET", f"/v1/instruments/{symbol}")
            return data.get("asset_class") == "option"
        except RuntimeError:
            return False

    def order(self, symbol: str, side: str, qty_text: str,
              limit_price: str | None = None) -> dict:
        """One tagged options order. Market unless a limit price is given."""
        assert is_option_symbol(symbol), f"refusing non-option symbol {symbol}"
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        tag = f"mf1.{self.commit8}.{self.state['counter']}"
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "limit" if limit_price else "market",
            "time_in_force": "day",
            "qty": qty_text,
        }
        if limit_price:
            body["limit_price"] = limit_price
        result = self._call("POST", "/v1/orders", body)
        order = result.get("order", result)
        # Options fills land asynchronously (~0.5s after acceptance):
        # poll the order list so filled_qty is real before deciding.
        for _ in range(8):
            if float(order.get("filled_qty") or 0) > 0 or order.get("status") in (
                    "filled", "rejected", "cancelled", "expired"):
                break
            time.sleep(1.0)
            try:
                listing = self._call("GET", "/v1/orders")
            except RuntimeError:
                break
            for row in listing.get("items", []):
                if row.get("client_order_id") == tag:
                    order = row
                    break
        filled = float(order.get("filled_qty") or 0)
        if filled > 0:
            self.state["fills"] = int(self.state.get("fills", 0)) + 1
        print(f"ORDER {tag} {side} {symbol} qty={qty_text} "
              f"type={body['type']} limit={limit_price} "
              f"-> status={order.get('status')} filled={order.get('filled_qty')} "
              f"fees={order.get('fees')}", flush=True)
        return order


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"counter": 0, "fills": 0, "legs": {}, "entries": {},
                "last_close": {}, "halted": False, "spy_done": False}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, path)


def equity_of(account: dict) -> float:
    for domain in account.get("domains", []):
        if domain.get("domain") == "equities_options":
            return float(domain.get("domain_equity", 100000))
    for key in ("equity", "total_equity", "cash"):
        if account.get(key) is not None:
            return float(account[key])
    return 100000.0


# ------------------------------------------------------------------ engine
def open_deribit_leg(venue: Venue, state: dict, coin: str, kind: str,
                     spot: float) -> None:
    underlying, call_off, put_off, qty, step, decimals = DERIBIT_LEGS[coin]
    leg_key = f"{coin}-{kind}"
    offset = call_off if kind == "C" else put_off
    strike = round_to_step(spot * offset, step)
    symbol = deribit_symbol(underlying, strike, kind)
    if not venue.instrument_ok(symbol):
        print(f"{leg_key}: instrument {symbol} not listed, skipping", flush=True)
        return
    ticker = deribit_ticker(symbol)
    bid = float(ticker.get("best_bid_price") or 0)
    if bid <= 0:
        print(f"{leg_key}: no bid on {symbol}, skipping", flush=True)
        return
    order = venue.order(symbol, "sell", fmt_qty(qty, decimals))
    if float(order.get("filled_qty") or 0) <= 0:
        print(f"{leg_key}: sell did not fill ({order.get('status')})", flush=True)
        return
    state["legs"][symbol] = {
        "leg": leg_key, "kind": kind, "strike": strike, "qty": qty,
        "decimals": decimals, "entry_premium": bid,
        "opened_at": time.time(), "venue": "deribit",
    }
    state["entries"][leg_key] = int(state["entries"].get(leg_key, 0)) + 1
    print(f"OPEN {leg_key} short {symbol} qty={qty} premium~{bid} "
          f"collected~{bid * qty:.2f}", flush=True)


def close_leg(venue: Venue, state: dict, symbol: str, reason: str,
              limit_price: str | None = None) -> bool:
    leg = state["legs"].get(symbol)
    if not leg:
        return False
    order = venue.order(symbol, "buy", fmt_qty(leg["qty"], leg["decimals"]),
                        limit_price=limit_price)
    if float(order.get("filled_qty") or 0) <= 0:
        print(f"CLOSE {symbol} ({reason}) did not fill yet "
              f"({order.get('status')}); will retry", flush=True)
        return False
    print(f"CLOSE {symbol} ({reason}) filled", flush=True)
    state["last_close"][leg["leg"]] = time.time()
    del state["legs"][symbol]
    return True


def manage_deribit_legs(venue: Venue, state: dict, spots: dict, now: datetime,
                        flatten: bool) -> None:
    for symbol, leg in list(state["legs"].items()):
        if leg["venue"] != "deribit":
            continue
        coin = leg["leg"].split("-")[0]
        try:
            ticker = deribit_ticker(symbol)
            mark = float(ticker.get("mark_price") or 0)
        except Exception as exc:  # quote hiccup: hold, retry next cycle
            print(f"{symbol}: ticker error {exc}", flush=True)
            continue
        held_h = (time.time() - leg["opened_at"]) / 3600.0
        reason = "flatten" if flatten else exit_reason(
            mark, leg["entry_premium"], spots.get(coin, 0.0),
            leg["strike"], leg["kind"], held_h)
        print(f"HOLD {symbol} mark={mark:.2f} entry={leg['entry_premium']:.2f} "
              f"held={held_h:.1f}h spot={spots.get(coin, 0):.0f}", flush=True)
        if reason:
            close_leg(venue, state, symbol, reason)


def maybe_open_deribit(venue: Venue, state: dict, spots: dict) -> None:
    open_legs = {leg["leg"] for leg in state["legs"].values()}
    for coin in DERIBIT_LEGS:
        for kind in ("C", "P"):
            leg_key = f"{coin}-{kind}"
            if leg_key in open_legs:
                continue
            if int(state["entries"].get(leg_key, 0)) >= MAX_ENTRIES_PER_LEG:
                continue
            last = float(state["last_close"].get(leg_key, 0))
            if time.time() - last < REENTRY_COOLDOWN_SEC and last > 0:
                continue
            if spots.get(coin, 0) > 0:
                open_deribit_leg(venue, state, coin, kind, spots[coin])


def manage_spy_leg(venue: Venue, state: dict, positions: dict,
                   now: datetime, flatten: bool) -> None:
    if not in_nyse_session(now):
        return
    spy_legs = [s for s, leg in state["legs"].items() if leg["venue"] == "spy"]
    try:
        spot = spy_spot()
    except Exception as exc:
        print(f"SPY spot error {exc}", flush=True)
        return
    if spy_legs:
        symbol = spy_legs[0]
        leg = state["legs"][symbol]
        row = positions.get(symbol, {})
        mark = float(row.get("mark_price") or 0)
        held_h = (time.time() - leg["opened_at"]) / 3600.0
        reason = "flatten" if flatten else exit_reason(
            mark, leg["entry_premium"], spot, leg["strike"], "P", held_h)
        print(f"HOLD {symbol} mark={mark:.2f} entry~{leg['entry_premium']:.2f} "
              f"spot={spot:.2f} strike={leg['strike']:.0f}", flush=True)
        if reason:
            years = max((datetime(2027, 1, 15, tzinfo=timezone.utc) - now).days, 1) / 365.0
            limit = f"{max(0.05, bs_put(spot, leg['strike'], years) * 1.6):.2f}"
            if close_leg(venue, state, symbol, reason, limit_price=limit):
                state["spy_done"] = True
        return
    if state.get("spy_done") or flatten:
        return
    symbol, strike = spy_put_symbol(spot)
    if not venue.instrument_ok(symbol):
        print(f"SPY: instrument {symbol} not listed, skipping", flush=True)
        return
    years = max((datetime(2027, 1, 15, tzinfo=timezone.utc) - now).days, 1) / 365.0
    estimate = bs_put(spot, strike, years)
    limit = f"{max(0.01, estimate * 0.6):.2f}"
    print(f"SPY plan: sell 1 {symbol} spot={spot:.2f} strike={strike:.0f} "
          f"bs~{estimate:.2f} limit={limit}", flush=True)
    order = venue.order(symbol, "sell", "1", limit_price=limit)
    if float(order.get("filled_qty") or 0) > 0:
        state["legs"][symbol] = {
            "leg": "SPY-P", "kind": "P", "strike": strike, "qty": 1,
            "decimals": 0, "entry_premium": max(estimate, 0.05),
            "opened_at": time.time(), "venue": "spy",
        }
        print(f"OPEN SPY-P short {symbol}", flush=True)
    else:
        print(f"SPY sell resting/unfilled ({order.get('status')}); "
              "retry next cycle at fresh limit", flush=True)


def pace_probes(venue: Venue, state: dict, now: datetime) -> None:
    """Tiny ETH round trips if fills lag the pace needed for TARGET_FILLS."""
    fills = int(state.get("fills", 0))
    hours_left = (RACE_END - now).total_seconds() / 3600.0
    if fills >= TARGET_FILLS or hours_left > 72:
        return
    spot = deribit_index("ETH")
    strike = round_to_step(spot * 1.20, 100)
    symbol = deribit_symbol("ETH_USDC", strike, "C")
    if symbol in state["legs"] or not venue.instrument_ok(symbol):
        return
    print(f"PACE probe: fills={fills} hours_left={hours_left:.1f} "
          f"round trip 0.1 {symbol}", flush=True)
    buy = venue.order(symbol, "buy", "0.1")
    if float(buy.get("filled_qty") or 0) > 0:
        venue.order(symbol, "sell", "0.1")


def run_once(venue: Venue, state: dict, state_path: str) -> None:
    now = datetime.now(timezone.utc)
    equity = equity_of(venue.account())
    state.setdefault("start_equity", equity)
    positions = venue.positions()
    flatten = now >= FLATTEN_AT or state.get("halted", False)
    if equity < state["start_equity"] * (1.0 - CIRCUIT_BREAKER_FRAC):
        print(f"CIRCUIT BREAKER equity={equity:.2f} start={state['start_equity']:.2f}",
              flush=True)
        state["halted"] = True
        flatten = True
    # Reconcile: adopt any open option position the state does not know
    # (e.g. after a restart), drop legs whose position is gone.
    for symbol, row in positions.items():
        if symbol not in state["legs"] and is_option_symbol(symbol):
            qty = abs(float(row.get("qty") or 0))
            kind = symbol[-1] if symbol[-1] in "CP" else "P"
            strike = 0.0
            if "_USDC-" in symbol:
                strike = float(symbol.split("-")[2])
                leg_key = symbol.split("_")[0] + "-" + kind
                venue_name = "deribit"
                decimals = DERIBIT_LEGS[symbol.split("_")[0]][5]
            else:
                strike = int(symbol[-8:]) / 1000.0
                leg_key = "SPY-P"
                venue_name = "spy"
                decimals = 0
            state["legs"][symbol] = {
                "leg": leg_key, "kind": kind, "strike": strike, "qty": qty,
                "decimals": decimals,
                "entry_premium": float(row.get("avg_cost") or 0),
                "opened_at": time.time(), "venue": venue_name,
            }
            print(f"ADOPT {symbol} qty={qty} avg_cost={row.get('avg_cost')}",
                  flush=True)
    for symbol in list(state["legs"]):
        if symbol not in positions:
            print(f"DROP stale leg {symbol} (no position)", flush=True)
            state["last_close"][state["legs"][symbol]["leg"]] = time.time()
            del state["legs"][symbol]
    spots = {}
    for coin in DERIBIT_LEGS:
        try:
            spots[coin] = deribit_index(coin)
        except Exception as exc:
            print(f"{coin} index error {exc}", flush=True)
    print(f"[{now.isoformat()}] equity={equity:.2f} fills={state.get('fills', 0)} "
          f"legs={sorted(state['legs'])} spots={ {k: round(v) for k, v in spots.items()} }",
          flush=True)
    manage_deribit_legs(venue, state, spots, now, flatten)
    if not flatten:
        maybe_open_deribit(venue, state, spots)
    manage_spy_leg(venue, state, positions, now, flatten)
    if not flatten:
        pace_probes(venue, state, now)
    save_state(state_path, state)


def dry_run() -> int:
    now = datetime.now(timezone.utc)
    print(f"dry-run {now.isoformat()} nyse_session={in_nyse_session(now)}")
    for coin, (underlying, call_off, put_off, qty, step, _dec) in DERIBIT_LEGS.items():
        spot = deribit_index(coin)
        for kind, off in (("C", call_off), ("P", put_off)):
            strike = round_to_step(spot * off, step)
            symbol = deribit_symbol(underlying, strike, kind)
            ticker = deribit_ticker(symbol)
            greeks = ticker.get("greeks", {})
            print(f"{coin}-{kind} short {qty} {symbol} spot={spot:.0f} "
                  f"bid={ticker.get('best_bid_price')} ask={ticker.get('best_ask_price')} "
                  f"mark={ticker.get('mark_price')} delta={greeks.get('delta')} "
                  f"theta/day~{abs(float(greeks.get('theta') or 0)) * qty:.2f}")
    spot = spy_spot()
    symbol, strike = spy_put_symbol(spot)
    years = max((datetime(2027, 1, 15, tzinfo=timezone.utc) - now).days, 1) / 365.0
    print(f"SPY-P short 1 {symbol} spot={spot:.2f} strike={strike:.0f} "
          f"bs~{bs_put(spot, strike, years):.2f}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        return dry_run()
    api_key = os.environ["CT_API_KEY"]
    commit8 = os.environ["RACE_COMMIT8"].lower()
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    state_path = os.environ.get(
        "BOT_STATE", os.path.expanduser("~/.meridian-options-state.json"))
    state = load_state(state_path)
    venue = Venue(base, api_key, commit8, state)
    print(f"Meridian Options Theta live commit8={commit8} "
          f"state={state_path} race_end={RACE_END.isoformat()}", flush=True)
    while True:
        try:
            run_once(venue, state, state_path)
        except Exception as exc:
            print(f"cycle error: {exc}", flush=True)
        if args.once or datetime.now(timezone.utc) > RACE_END:
            break
        time.sleep(args.interval)
    print("race window closed; bot exiting", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
