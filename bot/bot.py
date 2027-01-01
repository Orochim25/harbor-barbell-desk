#!/usr/bin/env python3
"""Harbor Barbell Desk — spread-thrifty barbell for predicted.gg prediction contracts.

Strategy (deliberately different from a broad favourite-carry book):
  * Small deployment: at most ~25% of equity is put to work today. The cap
    only rises when the book is marking a profit, and never above 45%.
  * Convergence sleeve: very near-certain favourites (ask >= 0.96) ending
    within 4 days, bought in small chunks at the ask, capped at 3% of
    equity per name. The edge is convergence to 1.00 over a short horizon
    with minimal time exposed to a flip.
  * Maker sleeve: on liquid contracts with a wide spread, rest limit bids
    1-2 ticks below the ask on the favourite side. A fill there captures
    most of the spread instead of paying it; no fill costs nothing.
  * Exits are hard rules, not opinions: lock gains at a 0.99 mark, stop out
    0.10 below entry, and flatten everything 3 hours before the deadline.

Every race order is tagged client_order_id = mf1.<commit8>.<n> with a
monotonic counter persisted in the state file. Within a tick each intended
order gets one action id (a retry of the same send reuses its client order
id and the venue deduplicates it); across ticks the per-name, per-event and
deployment caps are recomputed from live positions and resting orders, so
re-running a tick tops up toward the caps instead of double-trading past
them. Standard library only (plus curl as a fallback transport for large
venue responses that some proxies truncate under urllib).

Environment:
  CT_API_KEY       predicted.gg agent key (required, never printed)
  RACE_COMMIT8     first 8 hex chars of the submitted commit (required)
  PREDICTED_API_URL / CT_API_URL   venue base (default https://api.predicted.gg)
  BOT_STATE        state file path (default: bot-state.json next to this file)
  DRY_RUN=1        print the plan, place nothing
  MAX_ORDERS_PER_TICK   order budget per tick (default 18)
"""
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

VENUE = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
         or "https://api.predicted.gg").rstrip("/")
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
FLATTEN_AT = DEADLINE - timedelta(hours=3)
START_EQUITY = 100000.0

# --- strategy constants -----------------------------------------------------
DEPLOY_BASE = 0.25          # max share of equity deployed today
DEPLOY_MAX = 0.45           # cap may only rise toward this on marked profit
CONV_MIN_ASK = 0.96         # near-certain favourites only
CONV_MAX_ASK = 0.995
CONV_MAX_DAYS = 4.0         # tier A: ending within 4 days (preferred)
# Tier B fallback: the live universe often has no >=0.96 contract ending
# within 4 days at all (checked 1 Jan 2027: best short-dated favourite was
# ~0.87). Rather than chase those, tier B takes the same near-certain
# >=0.96 favourites ending within 35 days, but only on tight books
# (spread <= 1c) so entry cost stays negligible and the mark can only
# drift toward 1 as the event window burns off.
CONV_B_MAX_DAYS = 35.0
CONV_B_MAX_SPREAD = 0.01
CONV_NAME_CAP = 0.03        # 3% of equity per name (cost)
CONV_CHUNK = 0.005          # ~0.5% of equity per chunk order (many small fills)
CONV_MAX_SPREAD = 0.03
MAKER_SLEEVE_CAP = 0.08     # resting maker bids, share of equity
MAKER_NAME_CAP = 0.02
MAKER_CHUNK = 0.004
MAKER_MIN_SPREAD = 0.02     # only where the spread is worth harvesting
MAKER_MIN_MID = 0.75        # favourite side only (short-dated ceasefire-type books)
MAKER_MAX_MID = 0.985
MAKER_MAX_DAYS = 10.0
MAKER_TICKS_BELOW_ASK = 2   # bid 1-2 ticks under the ask (2 when spread >= 3c)
NAME_TOTAL_CAP = 0.035      # both sleeves combined, per name
EVENT_CAP = 0.045           # per event: sibling contracts are one bet, not many
                            # (held-out W1 lost on three correlated Fed names)
MIN_LIQUIDITY = 5000.0
LOCK_MARK = 0.99            # take profit / lock at 0.99
STOP_DROP = 0.10            # stop 0.10 below entry
TICK = 0.01


def now_utc():
    return datetime.now(timezone.utc)


def parse_ts(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def _curl_json(method, url, key=None, body=None, timeout=30):
    """Fallback transport via curl.

    Some egress proxies truncate large chunked responses read through
    urllib (the venue's instruments page is ~90 KB and arrives cut off),
    while curl reads it whole. The API key goes in a curl config on stdin,
    never on the command line.
    """
    config = [f'url = "{url}"', f'request = "{method}"',
              'header = "Content-Type: application/json"',
              'header = "User-Agent: harbor-barbell-desk/1.0"']
    if key:
        config.append(f'header = "Authorization: Bearer {key}"')
    if body is not None:
        escaped = json.dumps(body).replace("\\", "\\\\").replace('"', '\\"')
        config.append(f'data = "{escaped}"')
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-m", str(timeout), "-w", "\n%{http_code}", "-K", "-"],
            input="\n".join(config), capture_output=True, text=True, timeout=timeout + 10)
    except Exception as exc:
        return 0, {"error": f"curl fallback failed: {exc}"}
    text = proc.stdout
    raw, _, code = text.rpartition("\n")
    try:
        return int(code), json.loads(raw) if raw else {}
    except Exception:
        return 0, {"error": f"curl fallback unparsable: {text[:200]}"}


def http_json(method, url, key=None, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "User-Agent": "harbor-barbell-desk/1.0"}
    if key:
        headers["Authorization"] = "Bearer " + key
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"raw": raw[:300].decode("utf-8", "replace")}
            if exc.code in (429, 503) and attempt < 2:
                wait = float(exc.headers.get("Retry-After") or 5)
                print(f"  rate limited ({exc.code}), waiting {wait:.0f}s")
                time.sleep(min(wait, 60))
                continue
            return exc.code, payload
        except Exception:
            # Connection reset / truncated chunked body: curl reads these
            # responses whole where urllib cannot (see _curl_json).
            status, payload = _curl_json(method, url, key, body, timeout)
            if status != 0:
                return status, payload
            if attempt < 2:
                time.sleep(2 + attempt * 3)
                continue
            return status, payload
    return 0, {"error": "unreachable"}


class Desk:
    def __init__(self):
        self.key = os.environ.get("CT_API_KEY", "")
        self.commit8 = os.environ.get("RACE_COMMIT8", "")
        self.dry = os.environ.get("DRY_RUN") == "1"
        self.budget = int(os.environ.get("MAX_ORDERS_PER_TICK", "18"))
        # One epoch per tick process: action ids are unique per tick, while
        # the name/event/deployment caps (recomputed from live positions and
        # resting orders each tick) bound total exposure if a tick is rerun.
        self.epoch = int(time.time())
        self.sent = 0
        here = os.path.dirname(os.path.abspath(__file__))
        self.state_path = os.environ.get("BOT_STATE") or os.path.join(here, "bot-state.json")
        self.cache_path = os.path.join(here, "gamma-cache.json")
        self.state = self._load(self.state_path, {"counter": 0, "actions": {}, "maker": {}})
        if not self.key:
            sys.exit("CT_API_KEY not set")
        if len(self.commit8) != 8:
            sys.exit("RACE_COMMIT8 must be 8 chars")

    @staticmethod
    def _load(path, default):
        try:
            with open(path) as fh:
                return json.load(fh)
        except Exception:
            return default

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, self.state_path)

    # -- venue reads ---------------------------------------------------------
    def account(self):
        _, body = http_json("GET", VENUE + "/v1/account", self.key)
        return body

    def positions(self):
        _, body = http_json("GET", VENUE + "/v1/positions", self.key)
        return body.get("items", []) if isinstance(body, dict) else []

    def open_orders(self):
        _, body = http_json("GET", VENUE + "/v1/orders?status=open", self.key)
        if isinstance(body, dict):
            return body.get("items") or body.get("orders") or []
        return body or []

    def instruments(self):
        items, cursor = [], None
        for _ in range(10):
            url = VENUE + "/v1/instruments?asset_class=prediction&resolution_status=open"
            if cursor:
                url += "&cursor=" + urllib.parse.quote(cursor)
            _, body = http_json("GET", url, self.key)
            if not isinstance(body, dict):
                break
            items += body.get("items", [])
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                break
        return items

    # -- Polymarket reference data -------------------------------------------
    def gamma_map(self, questions):
        cache = self._load(self.cache_path, {"at": 0, "markets": {}})
        fresh = time.time() - cache.get("at", 0) < 3600
        markets = cache.get("markets", {}) if fresh else {}
        missing = [q for q in questions if q not in markets]
        for q in missing:
            url = GAMMA + "/public-search?q=" + urllib.parse.quote(q.rstrip("?")) + "&limit_per_type=5"
            status, body = http_json("GET", url)
            found = None
            if status == 200 and isinstance(body, dict):
                for event in body.get("events", []):
                    for mkt in event.get("markets", []):
                        if mkt.get("question") == q:
                            found = mkt
                            break
                    if found:
                        break
            if found:
                markets[q] = {k: found.get(k) for k in (
                    "slug", "endDate", "clobTokenIds", "outcomes", "outcomePrices",
                    "bestBid", "bestAsk", "liquidity", "volume24hr", "closed",
                    "acceptingOrders")}
            time.sleep(0.12)
        if missing:
            with open(self.cache_path, "w") as fh:
                json.dump({"at": time.time(), "markets": markets}, fh)
        return markets

    def book_touch(self, token_id):
        """Best bid/ask for one Polymarket token from the CLOB book."""
        status, body = http_json("GET", CLOB + "/book?token_id=" + urllib.parse.quote(str(token_id)))
        if status != 200 or not isinstance(body, dict):
            return None, None
        bids = [float(b["price"]) for b in body.get("bids", []) if float(b.get("size", 0)) > 0]
        asks = [float(a["price"]) for a in body.get("asks", []) if float(a.get("size", 0)) > 0]
        return (max(bids) if bids else None, min(asks) if asks else None)

    def candidates(self):
        """One row per tradable side with reference bid/ask and end date."""
        instruments = self.instruments()
        questions = sorted({i["name"] for i in instruments})
        markets = self.gamma_map(questions)
        rows = []
        for inst in instruments:
            mkt = markets.get(inst["name"])
            if not mkt or mkt.get("closed"):
                continue
            try:
                tokens = json.loads(mkt["clobTokenIds"])
                outcomes = json.loads(mkt["outcomes"])
            except Exception:
                continue
            side = inst["outcome_side"]  # yes / no
            idx = None
            for j, label in enumerate(outcomes):
                if str(label).strip().lower() == side:
                    idx = j
                    break
            if idx is None or idx >= len(tokens):
                continue
            bid, ask = self.book_touch(tokens[idx])
            if bid is None and ask is None:
                # fall back to gamma YES touch, mirrored for NO
                try:
                    ybid, yask = float(mkt["bestBid"]), float(mkt["bestAsk"])
                except Exception:
                    continue
                if side == "yes":
                    bid, ask = ybid, yask
                else:
                    bid, ask = round(1 - yask, 4), round(1 - ybid, 4)
            if ask is None:
                continue
            if bid is None:
                bid = max(0.0, ask - TICK)
            end = parse_ts(mkt.get("endDate"))
            rows.append({
                "symbol": inst["symbol"], "question": inst["name"], "side": side,
                "event_id": inst.get("event_id") or inst["name"],
                "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
                "spread": round(ask - bid, 4), "end": end,
                "liquidity": float(mkt.get("liquidity") or 0),
                "min_qty": float(inst.get("min_qty") or 5),
            })
        return rows

    # -- order plumbing --------------------------------------------------------
    def tag_for(self, action_id):
        """Deterministic, idempotent tag allocation per intended action."""
        actions = self.state.setdefault("actions", {})
        if action_id in actions:
            return actions[action_id]
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        tag = f"mf1.{self.commit8}.{self.state['counter']}"
        actions[action_id] = tag
        self.save_state()
        return tag

    def place(self, action_id, symbol, side, qty, order_type, limit_price=None,
              position_effect=None):
        if self.sent >= self.budget:
            print(f"  budget reached, deferring {action_id}")
            return None
        tag = self.tag_for(action_id)
        body = {
            "client_order_id": tag, "symbol": symbol, "asset_class": "prediction",
            "side": side, "qty": f"{qty:.2f}", "type": order_type,
            "time_in_force": "gtc",
        }
        if limit_price is not None:
            body["limit_price"] = f"{limit_price:.2f}"
        if position_effect:
            body["position_effect"] = position_effect
        if self.dry:
            print(f"  DRY {tag} {side} {qty:.2f} {symbol} {order_type}"
                  + (f" @ {limit_price:.2f}" if limit_price else ""))
            self.sent += 1
            return {"dry": True, "client_order_id": tag}
        status, resp = http_json("POST", VENUE + "/v1/orders", self.key, body)
        self.sent += 1
        order = resp.get("order", {}) if isinstance(resp, dict) else {}
        print(f"  {tag} {side} {qty:.2f} {symbol} {order_type}"
              + (f" @ {limit_price:.2f}" if limit_price else "")
              + f" -> HTTP {status} status={order.get('status')} "
              + f"filled={order.get('filled_qty')} id={order.get('id')}"
              + ("" if status in (200, 201, 202) else f" resp={json.dumps(resp)[:300]}"))
        time.sleep(1.2)  # stay well inside the venue order rate limit
        return resp

    def cancel(self, order_id):
        if self.dry:
            print(f"  DRY cancel {order_id}")
            return
        status, resp = http_json("DELETE", f"{VENUE}/v1/orders/{order_id}", self.key)
        print(f"  cancel {order_id} -> HTTP {status} {json.dumps(resp)[:200]}")

    # -- main tick -------------------------------------------------------------
    def tick(self):
        now = now_utc()
        acct = self.account()
        equity = float(acct.get("equity") or START_EQUITY)
        cash = float(acct.get("cash") or 0)
        positions = [p for p in self.positions()
                     if float(p.get("qty") or 0) != 0]
        held_cost = {}
        held_qty = {}
        for p in positions:
            held_cost[p["symbol"]] = abs(float(p.get("cost_basis") or 0))
            held_qty[p["symbol"]] = float(p.get("qty") or 0)
        deployed = sum(held_cost.values())
        profit_frac = equity / START_EQUITY - 1.0
        deploy_cap = DEPLOY_BASE
        if profit_frac > 0:  # only lean in further once the book is green
            deploy_cap = min(DEPLOY_MAX, DEPLOY_BASE + 4.0 * profit_frac)
        print(f"[{now.isoformat()}] equity={equity:.2f} cash={cash:.2f} "
              f"deployed={deployed:.2f} ({deployed / equity:.1%}) "
              f"deploy_cap={deploy_cap:.1%} positions={len(positions)}")

        rows = self.candidates()
        by_symbol = {r["symbol"]: r for r in rows}
        print(f"reference rows: {len(rows)}")

        # 1) Exits first: flatten window, 0.99 lock, -0.10 stop.
        flatten = now >= FLATTEN_AT
        for p in positions:
            qty = float(p.get("qty") or 0)
            if qty <= 0:
                continue
            avg = float(p.get("avg_cost") or 0)
            mark = p.get("mark_price")
            mark = float(mark) if mark is not None else None
            row = by_symbol.get(p["symbol"])
            ref_bid = row["bid"] if row else mark
            reason = None
            if flatten:
                reason = "flatten"
            elif (mark is not None and mark >= LOCK_MARK
                  and avg > 0 and mark >= avg + 0.002):
                # profit lock only: a tier-B name bought at 0.995 must not
                # be churned out at its own 0.994 bid by the 0.99 rule
                reason = "lock99"
            elif ref_bid is not None and avg > 0 and ref_bid <= avg - STOP_DROP:
                reason = "stop"
            if reason:
                print(f"exit {reason}: {p['symbol']} qty={qty} avg={avg:.4f} mark={mark}")
                self.place(f"exit:{reason}:{p['symbol']}:{self.epoch}",
                           p["symbol"], "sell", qty, "market",
                           position_effect="close")
        if flatten:
            for order in self.open_orders():
                if str(order.get("client_order_id", "")).startswith("mf1."):
                    self.cancel(order["id"])
            self.save_state()
            print("flatten window: no new entries")
            return

        # Resting maker exposure counts toward deployment and name caps.
        open_orders = self.open_orders()
        resting = {}
        resting_total = 0.0
        for order in open_orders:
            if order.get("side") != "buy" or order.get("asset_class") != "prediction":
                continue
            notional = float(order.get("qty") or 0) * float(order.get("limit_price") or 0)
            resting[order["symbol"]] = resting.get(order["symbol"], 0.0) + notional
            resting_total += notional
        room = deploy_cap * equity - deployed - resting_total
        print(f"room to deploy: {room:.2f} (resting maker {resting_total:.2f})")
        if room <= 50:
            print("deployment cap reached; holding")
            self.save_state()
            return

        # Event-level exposure: held + resting, grouped by event_id.
        event_used = {}
        for p in positions:
            ev = p.get("event_id") or p["symbol"]
            event_used[ev] = event_used.get(ev, 0.0) + held_cost.get(p["symbol"], 0.0)
        for symbol, notional in resting.items():
            row = by_symbol.get(symbol)
            ev = row["event_id"] if row else symbol
            event_used[ev] = event_used.get(ev, 0.0) + notional

        def name_room(symbol):
            used = held_cost.get(symbol, 0.0) + resting.get(symbol, 0.0)
            room_name = NAME_TOTAL_CAP * equity - used
            row = by_symbol.get(symbol)
            if row:
                room_event = EVENT_CAP * equity - event_used.get(row["event_id"], 0.0)
                room_name = min(room_name, room_event)
            return room_name

        def book_exposure(symbol, usd):
            row = by_symbol.get(symbol)
            if row:
                event_used[row["event_id"]] = event_used.get(row["event_id"], 0.0) + usd

        # 2) Convergence sleeve: near-certain, short-dated, chunked at the ask.
        conv = []
        for r in rows:
            if not (CONV_MIN_ASK <= r["ask"] <= CONV_MAX_ASK):
                continue
            if r["spread"] > CONV_MAX_SPREAD or r["liquidity"] < MIN_LIQUIDITY:
                continue
            if r["end"] is None:
                continue
            days = (r["end"] - now).total_seconds() / 86400.0
            if days <= 0.08:
                continue
            tier_a = days <= CONV_MAX_DAYS
            tier_b = days <= CONV_B_MAX_DAYS and r["spread"] <= CONV_B_MAX_SPREAD
            if not (tier_a or tier_b):
                continue
            # convergence carry per day; tier A always ranks ahead of tier B
            edge = (1.0 - r["ask"]) / r["ask"]
            carry = edge / max(days, 0.25)
            conv.append(((0 if tier_a else 1), -carry, days, r))
        conv.sort(key=lambda t: (t[0], t[1]))
        for _tier, neg_carry, days, r in conv:
            carry = -neg_carry
            if room <= 50 or self.sent >= self.budget:
                break
            target = min(CONV_NAME_CAP * equity,
                         held_cost.get(r["symbol"], 0.0) + name_room(r["symbol"]),
                         held_cost.get(r["symbol"], 0.0) + room)
            already = held_cost.get(r["symbol"], 0.0) + resting.get(r["symbol"], 0.0)
            want = target - already
            if want < 100:
                continue
            chunk_usd = CONV_CHUNK * equity
            n_chunks = max(1, math.ceil(want / chunk_usd))
            print(f"convergence {r['symbol']} ask={r['ask']:.3f} bid={r['bid']:.3f} "
                  f"days={days:.2f} carry/day={carry:.4%} want=${want:.0f} chunks={n_chunks} "
                  f"q={r['question'][:70]}")
            for i in range(n_chunks):
                if room <= 50 or self.sent >= self.budget:
                    break
                usd = min(chunk_usd, want - i * chunk_usd, room)
                if usd < 50:
                    break
                qty = max(r["min_qty"], math.floor(usd / r["ask"]))
                # action id is unique to this tick; caps bound reruns
                resp = self.place(f"conv:{r['symbol']}:{self.epoch}:{i}",
                                  r["symbol"], "buy", qty, "market")
                spent = qty * r["ask"]
                room -= spent
                held_cost[r["symbol"]] = held_cost.get(r["symbol"], 0.0) + spent
                book_exposure(r["symbol"], spent)
                if resp and isinstance(resp, dict):
                    order = resp.get("order", {})
                    if float(order.get("filled_qty") or 0) == 0 and not self.dry:
                        print("    chunk did not fill; stopping this name for now")
                        break

        # 3) Maker sleeve: rest bids 1-2 ticks below the ask on wide books.
        maker_room = MAKER_SLEEVE_CAP * equity - resting_total
        maker = []
        for r in rows:
            if r["spread"] < MAKER_MIN_SPREAD or r["liquidity"] < 20000:
                continue
            if not (MAKER_MIN_MID <= r["mid"] <= MAKER_MAX_MID):
                continue
            if r["end"] is None:
                continue
            days = (r["end"] - now).total_seconds() / 86400.0
            if days <= 0.25 or days > MAKER_MAX_DAYS:
                continue
            if name_room(r["symbol"]) < 100:
                continue
            maker.append((r["spread"], days, r))
        maker.sort(key=lambda t: -t[0])
        for spread, days, r in maker:
            if maker_room <= 50 or room <= 50 or self.sent >= self.budget:
                break
            ticks = MAKER_TICKS_BELOW_ASK if spread >= 0.03 else 1
            bid_price = round(r["ask"] - ticks * TICK, 2)
            if bid_price <= r["bid"]:  # would cross / sit on the touch: skip
                continue
            want = min(MAKER_NAME_CAP * equity, name_room(r["symbol"]),
                       maker_room, room)
            if want < 100:
                continue
            chunk_usd = MAKER_CHUNK * equity
            n_chunks = max(1, math.ceil(want / chunk_usd))
            print(f"maker {r['symbol']} bid={r['bid']:.3f} ask={r['ask']:.3f} "
                  f"rest@{bid_price:.2f} days={days:.2f} want=${want:.0f} chunks={n_chunks} "
                  f"q={r['question'][:70]}")
            for i in range(n_chunks):
                if maker_room <= 50 or room <= 50 or self.sent >= self.budget:
                    break
                usd = min(chunk_usd, want - i * chunk_usd, maker_room, room)
                if usd < 50:
                    break
                qty = max(r["min_qty"], math.floor(usd / bid_price))
                self.place(f"maker:{r['symbol']}:{self.epoch}:{i}",
                           r["symbol"], "buy", qty, "limit", limit_price=bid_price)
                notional = qty * bid_price
                maker_room -= notional
                room -= notional
                resting[r["symbol"]] = resting.get(r["symbol"], 0.0) + notional
                book_exposure(r["symbol"], notional)

        self.save_state()
        acct = self.account()
        print(f"after tick: equity={acct.get('equity')} cash={acct.get('cash')} "
              f"orders_sent={self.sent}")


if __name__ == "__main__":
    Desk().tick()
