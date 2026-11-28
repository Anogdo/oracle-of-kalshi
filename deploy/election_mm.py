#!/usr/bin/env python3
"""Live runner for the frozen 2026 election policy (research/election_2026/frozen_policy.json).

Event-driven on Kalshi's WebSocket: it keeps the order books of the 40 frozen markets (orderbook_delta, with
sequence checks and snapshot resync), and whenever a market's book changes it looks up the frozen action table at
(time, mid, position) and keeps at most one resting bid and one resting ask in line with it: post-only,
good-till-cancelled, whole cents. A sweep every 2 s covers the policy's own time dependence (poll-close bumps).
Our own resting size is excluded from the book before the mid is taken, so our quotes never move our fair value.

Paper mode (the default) sends no orders; it fills virtual quotes with the replay's 'base' rule against the public
trade channel. Live mode trades, takes its fills from the private fill channel the moment they happen, reconciles
orders and positions over REST every 15 s, and ALSO logs the 'base' rule's fills for its own quotes so the two can
be compared.

Safety, independent of the policy:
  * position cap per market (the policy's cap in lots x --lot contracts) and a total collateral cap (--max-collateral);
  * live, only as many markets as the cap covers in the worst case (--max-markets), so funds never squeeze a market
    onto one side; inventory-adding quotes go up in pairs or not at all, and the reducing side is never held back;
  * kill switch: create the file --kill-file and every resting order is cancelled and the runner exits;
  * a market with no valid book (disconnect, sequence gap awaiting its snapshot) has its quotes withdrawn at once;
  * a resting quote is replaced at once when the wanted price moves 2c or more, but a 1c move must persist
    --persist-s (5 s) first, so flicker of the touch does not cost queue position; withdrawals are never delayed;
  * SIGTERM / SIGINT and the end of the frozen window: cancel everything we own, then exit;
  * at startup, resting orders on these markets whose client_order_id carries our prefix are cancelled.
Positions are left to settle; nothing is flattened automatically.

Host: Python 3.9 + cryptography + websockets (venv). Credentials come from the environment (KALSHI_API_KEY_ID,
KALSHI_PRIVATE_KEY_PATH), as for the collector; the WebSocket needs them in paper mode too.

    python election_mm.py --tables election_tables --log-dir logs/election_mm               # paper
    python election_mm.py --tables election_tables --log-dir logs/election_mm --live --lot 1 --max-collateral 150
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import bisect
import json
import math
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

API_PATH = "/trade-api/v2"
BASE = "https://api.elections.kalshi.com" + API_PATH
WS_PATH = "/trade-api/ws/v2"
WS_URL = "wss://external-api-ws.kalshi.com" + WS_PATH           # what the Go collector uses on this host
PREFIX = "elmm-"
EPS = 1e-9


# ----------------------------------------------------------------------------------------------- policy lookup
class Table:
    """One solved action table; quote() reproduces election_policy.Policy.__call__ exactly (checked on export)."""

    def __init__(self, meta: dict, raw: bytes):
        self.t0, self.nt, self.dt_min = meta["t0"], meta["nt"], meta["dt_min"]
        self.cap, self.lot, self.np = meta["cap"], meta["lot"], meta["np"]
        self.p, self.db, self.da = meta["p"], meta["db"], meta["da"]
        self.nq = 2 * self.cap + 1
        if len(raw) != self.nt * self.np * self.nq * 2:
            raise ValueError("table size does not match its manifest")
        self.raw = raw

    def quote(self, T: float, mid: float, pos: float):
        i = min(max(int((T - self.t0) / 60 / self.dt_min), 0), self.nt - 1)
        C = self.cap
        pi = int(round(min(max(mid, 0), 1) * (self.np - 1)))
        qi = int(min(max(round(pos / self.lot), -C), C)) + C
        o = ((i * self.np + pi) * self.nq + qi) * 2
        dbv, dav = self.db[pi][self.raw[o]], self.da[pi][self.raw[o + 1]]
        bid = None if (qi == 2 * C or abs(dbv - self.p[pi]) < 1e-9) else math.floor((mid - dbv) * 100 + 1e-9)
        ask = None if (qi == 0 or abs(dav - (1 - self.p[pi])) < 1e-9) else math.ceil((mid + dav) * 100 - 1e-9)
        return bid, ask


def load_tables(d: Path):
    """Tables are memory-mapped, so a paper and a live runner on the same host share one copy in the page cache."""
    import hashlib
    import mmap
    man = json.loads((d / "manifest.json").read_text())
    tabs = {}
    for key, meta in man["tables"].items():
        with open(d / meta["file"], "rb") as f:
            raw = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise SystemExit(f"{meta['file']}: SHA-256 does not match the manifest")
        tabs[key] = Table(meta, raw)
    return man, {tk: tabs[key] for tk, key in man["markets"].items()}


# ----------------------------------------------------------------------------------------------- REST
class ApiError(Exception):
    pass


class Client:
    def __init__(self, signed: bool = True, min_gap_s: float = 0.06):
        self.key = self.key_id = None
        if signed:
            from cryptography.hazmat.primitives import serialization
            self.key = serialization.load_pem_private_key(open(os.environ["KALSHI_PRIVATE_KEY_PATH"], "rb").read(), None)
            self.key_id = os.environ["KALSHI_API_KEY_ID"]
        self.gap, self.last = min_gap_s, 0.0
        self.calls = 0

    def sign(self, method: str, full_path: str) -> dict:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        ts = str(int(time.time() * 1000))
        sig = self.key.sign((ts + method + full_path).encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
                            hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None, auth: bool = True):
        """Returns (http status, parsed body). Raises ApiError on network failure or a 5xx/429 after retries."""
        q = "?" + urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None}) if params else ""
        tries = 1 if method == "POST" else 3                 # an order submission is never resent blindly
        for attempt in range(tries):
            wait = self.last + self.gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic(); self.calls += 1
            h = {"Content-Type": "application/json"}
            if auth and self.key:
                h.update(self.sign(method, API_PATH + path))
            req = urllib.request.Request(BASE + path + q, method=method, headers=h,
                                         data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    raw = r.read().decode()
                    return r.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")
                if e.code == 429 or e.code >= 500:
                    time.sleep(0.5 * 2 ** attempt); continue
                try:
                    return e.code, json.loads(raw)
                except ValueError:
                    return e.code, {"raw": raw[:300]}
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                time.sleep(0.5 * 2 ** attempt)
        raise ApiError(f"{method} {path}: gave up")


def parse_ts(s: str) -> float:
    s = s.replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        frac, tz = (rest.split("+", 1) + [""])[:2]
        s = f"{head}.{(frac + '000000')[:6]}+{tz or '00:00'}"
    return datetime.fromisoformat(s).timestamp()


# ----------------------------------------------------------------------------------------------- WebSocket feed
class Feed:
    """Order books, public trades and (live) our fills from the WebSocket, on a background thread.

    handle() is the whole protocol and is synchronous, so tests drive it with recorded messages. A book is None
    while it is not trustworthy: before its snapshot, after a sequence gap until the fresh snapshot, and after a
    disconnect. The runner withdraws quotes from any market whose book is None."""

    def __init__(self, tickers, sign=None, private=False, url=WS_URL):
        self.tickers, self.sign, self.private, self.url = list(tickers), sign, private, url
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.books = {tk: None for tk in self.tickers}
        self.dirty, self.trades, self.fills, self.events = set(), [], [], []
        self.subs = {}                      # sid -> {"channel", "seq"}
        self.book_sid = None
        self.resync_since = None            # set when snapshots were requested after a gap
        self.connected = False
        self.stop = False
        self.n_msgs = self.n_gaps = self.n_connects = self.n_resnaps = 0
        # Books maintained from deltas can keep a level the exchange no longer has (seen live on 2026-11-03: a
        # phantom no bid left SENATEMI crossed for hours with no sequence gap). Self-healing: a crossed or locked
        # book, or one that disagrees with REST, gets a fresh snapshot at once; every book is re-snapshotted every
        # RESNAP_S; a market still crossed SNAP_TIMEOUT_S after its request forces a reconnect.
        self.want_snap = {}                 # ticker -> reason
        self.snap_sent = {}                 # ticker -> time of the last request
        self.crossed_since = {}             # ticker -> when its book first looked crossed or locked
        self.last_full_snap = time.time()
        self._id = 0

    # ---- protocol (thread-safe; called from the feed thread or from tests)
    def handle(self, env: dict) -> None:
        t, sid, seq, msg = env.get("type"), env.get("sid"), env.get("seq"), env.get("msg") or {}
        with self.lock:
            self.n_msgs += 1
            if t == "subscribed":
                s = self.subs.setdefault(msg.get("sid", sid), {"channel": None, "seq": None})
                s["channel"] = msg.get("channel")
                if s["channel"] == "orderbook_delta":
                    self.book_sid = msg.get("sid", sid)
                return
            if t == "error":
                self.events.append(("ws_error", {"msg": msg}))
                return
            if sid is not None and seq is not None:
                s = self.subs.setdefault(sid, {"channel": None, "seq": None})
                if s["channel"] is None and t in ("orderbook_snapshot", "orderbook_delta"):
                    s["channel"], self.book_sid = "orderbook_delta", sid
                if s["seq"] is not None and seq != s["seq"] + 1:
                    self.n_gaps += 1
                    self.events.append(("seq_gap", {"sid": sid, "channel": s["channel"], "expected": s["seq"] + 1, "got": seq}))
                    if s["channel"] == "orderbook_delta":
                        for tk in self.tickers:
                            self.books[tk] = None
                        self.dirty.update(self.tickers)
                        self.resync_since = time.time()
                s["seq"] = seq
            if t == "orderbook_snapshot":
                tk = msg.get("market_ticker")
                if tk in self.books:
                    self.books[tk] = {
                        "yes": {round(float(p), 4): float(q) for p, q in msg.get("yes_dollars_fp") or [] if float(q) > EPS},
                        "no": {round(float(p), 4): float(q) for p, q in msg.get("no_dollars_fp") or [] if float(q) > EPS}}
                    self.dirty.add(tk)
                    self._check_crossed(tk)
                    if self.resync_since and all(b is not None for b in self.books.values()):
                        self.resync_since = None
            elif t == "orderbook_delta":
                tk = msg.get("market_ticker")
                b = self.books.get(tk)
                if b is not None:
                    side = b[msg["side"]]
                    p = round(float(msg["price_dollars"]), 4)
                    q = side.get(p, 0.0) + float(msg["delta_fp"])
                    if q > EPS:
                        side[p] = q
                    else:
                        side.pop(p, None)
                    self.dirty.add(tk)
                    self._check_crossed(tk)
            elif t == "trade":
                if msg.get("market_ticker") in self.books:
                    self.trades.append(msg)
            elif t == "fill":
                self.fills.append(msg)
            else:
                return
        self.wake.set()

    RESNAP_S = 300.0
    SNAP_RETRY_S = 5.0
    SNAP_TIMEOUT_S = 30.0

    def _check_crossed(self, tk):
        """Called with the lock held, after a book changes."""
        b = self.books.get(tk)
        if b is None or not b["yes"] or not b["no"]:
            self.crossed_since.pop(tk, None)
            return
        if max(b["yes"]) >= round(1 - max(b["no"]), 4) - EPS:
            if tk not in self.crossed_since:
                self.crossed_since[tk] = time.time()
                self.want_snap[tk] = "crossed"
        else:
            self.crossed_since.pop(tk, None)

    def request_snapshot(self, tickers, reason):
        with self.lock:
            for tk in tickers:
                if tk in self.books:
                    self.want_snap.setdefault(tk, reason)

    def due_snapshots(self, now):
        """Tickers to re-snapshot now (rate-limited per ticker), and whether a reconnect is needed because a
        market stayed crossed after its request."""
        with self.lock:
            if now - self.last_full_snap >= self.RESNAP_S:
                self.last_full_snap = now
                for tk in self.tickers:
                    self.want_snap.setdefault(tk, "periodic")
            out, reasons = [], {}
            for tk, why in list(self.want_snap.items()):
                if now - self.snap_sent.get(tk, 0) >= self.SNAP_RETRY_S:
                    out.append(tk); reasons[tk] = why
                    self.snap_sent[tk] = now
                    del self.want_snap[tk]
            stuck = [tk for tk, t in self.crossed_since.items() if now - t > self.SNAP_TIMEOUT_S]
            if out:
                self.n_resnaps += len(out)
                odd = {tk: w for tk, w in reasons.items() if w != "periodic"}
                if odd:
                    self.events.append(("resnapshot", {"markets": odd}))
            if stuck:
                self.events.append(("book_stuck", {"markets": stuck}))
                for tk in stuck:
                    self.crossed_since.pop(tk, None)
        return out, bool(stuck)

    async def _snapper(self, ws):
        while not self.stop:
            await asyncio.sleep(1.0)
            tks, stuck = self.due_snapshots(time.time())
            if stuck:
                await ws.close()
                return
            if tks and self.book_sid is not None:
                await self._send(ws, "update_subscription", {"sids": [self.book_sid], "market_tickers": tks,
                                                             "action": "get_snapshot"})

    def top(self, tk, own_bid=None, own_ask=None):
        """(best yes bid, best yes ask) in dollars with our own resting size removed, or None if the book is not
        valid or a side is empty. own_bid / own_ask = (price in cents, contracts)."""
        with self.lock:
            b = self.books.get(tk)
            if b is None:
                return None
            ob = {round(own_bid[0] / 100, 4): own_bid[1]} if own_bid else {}
            oa = {round(1 - own_ask[0] / 100, 4): own_ask[1]} if own_ask else {}     # our yes ask rests as a no bid
            bid = max((p for p, q in b["yes"].items() if q - ob.get(p, 0) > EPS), default=None)
            no = max((p for p, q in b["no"].items() if q - oa.get(p, 0) > EPS), default=None)
        if bid is None or no is None:
            return None
        return bid, round(1 - no, 4)

    def drain(self):
        with self.lock:
            out = (self.dirty, self.trades, self.fills, self.events)
            self.dirty, self.trades, self.fills, self.events = set(), [], [], []
        return out

    def _down(self, why):
        with self.lock:
            self.connected = False
            for tk in self.tickers:
                self.books[tk] = None
            self.dirty.update(self.tickers)
            self.subs, self.book_sid, self.resync_since = {}, None, None
            self.events.append(("ws_down", {"why": why}))
        self.wake.set()

    # ---- network
    def start(self):
        threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True, name="feed").start()

    async def _send(self, ws, cmd, params):
        self._id += 1
        await ws.send(json.dumps({"id": self._id, "cmd": cmd, "params": params}))

    async def _main(self):
        from websockets.asyncio.client import connect
        backoff = 1.0
        while not self.stop:
            try:
                async with connect(self.url, additional_headers=self.sign("GET", WS_PATH), max_size=64 << 20,
                                   ping_interval=10, ping_timeout=10, open_timeout=10, close_timeout=2) as ws:
                    with self.lock:
                        self.connected = True; self.n_connects += 1
                        self.events.append(("ws_up", {"n": self.n_connects}))
                    await self._send(ws, "subscribe", {"channels": ["orderbook_delta"], "market_tickers": self.tickers})
                    await self._send(ws, "subscribe", {"channels": ["trade"], "market_tickers": self.tickers})
                    if self.private:
                        await self._send(ws, "subscribe", {"channels": ["fill"]})
                    backoff = 1.0
                    resync_sent = None
                    with self.lock:
                        self.crossed_since, self.want_snap = {}, {}
                        self.last_full_snap = time.time()
                    snapper = asyncio.ensure_future(self._snapper(ws))
                    async for raw in ws:
                        self.handle(json.loads(raw))
                        if self.stop:
                            break
                        rs = self.resync_since
                        if rs and resync_sent != rs and self.book_sid is not None:
                            stale = [tk for tk, b in self.books.items() if b is None]
                            await self._send(ws, "update_subscription", {"sids": [self.book_sid], "market_tickers": stale,
                                                                         "action": "get_snapshot"})
                            resync_sent = rs
                        elif rs and time.time() - rs > 10:
                            raise ConnectionError("no snapshot 10 s after a sequence gap")
                    snapper.cancel()
            except Exception as e:  # noqa: BLE001  -- any failure: mark down, back off, reconnect
                self._down(f"{type(e).__name__}: {e}"[:300])
            else:
                self._down("closed")
            if not self.stop:
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)


# ----------------------------------------------------------------------------------------------- runner
class Runner:
    """Execution state, live:
      * Position = Kalshi's position at the startup snapshot + every fill since, from a ledger keyed by (trade id,
        order id) and fed by both the private fill channel and a REST poll of /portfolio/fills. A REST position that
        disagrees for two consecutive quiet syncs is adopted (and logged).
      * An order's remaining size = its size - its ledger fills (capped by REST's remaining when that is lower).
      * Uncertainty is reserved, never ignored: fills a cancel response implies but the ledger has not seen, an order
        that vanished, and a placement whose response was lost all count against the position cap and collateral
        until a later REST sync resolves them; a lost placement also blocks that side.
      * Collateral, live, is |position| + reservations at $1 a contract (the market budget's own worst case) plus
        resting orders.
      * Quotes are withdrawn while reconciliation is stale (> SYNC_STALE_S) or pending after a reconnect."""

    SYNC_EVERY_S = 15.0
    SYNC_RETRY_S = 2.0
    SYNC_STALE_S = 40.0

    def __init__(self, a, man, tables, api=None, feed=None):
        self.a, self.man = a, man
        self.live = a.live
        self.api = api or Client(signed=True)
        self.tables = tables
        tick = set(a.tickers.split(",")) if a.tickers else None
        self.M = {}
        for tk, tab in tables.items():
            if tick and tk not in tick:
                continue
            self.M[tk] = self._mkt(tab)
        self.selected = self.select_markets()
        # inventory is owned regardless of what we quote: every frozen market where we hold a position is loaded
        # (reduce-only if it was not selected), and positions elsewhere count against collateral
        self.other_expo = 0.0
        if self.live:
            for tk, (q, _) in self._rest_positions().items():
                if abs(q) <= EPS:
                    continue
                if tk in tables and tk not in self.M:
                    self.M[tk] = self._mkt(tables[tk])
                    self.M[tk]["reduce_only"] = True
                elif tk not in tables:
                    self.other_expo += abs(q)
        self.feed = feed or Feed(list(self.M), sign=self.api.sign, private=self.live)
        until = time.time() + float(a.until[1:]) if a.until.startswith("+") else float(a.until)
        self.t_end = min(man["window_unix"][1], until or 1e18)
        self.stop_reason = None
        self.last_status = self.last_markets = self.last_sync = self.last_sweep = self.last_queue = 0.0
        self.order_index = {}               # order id -> (ticker, side) for every order this run placed
        self.placed = {}                    # order id -> (ticker, exchange index): ours, not yet confirmed dead
        self.touched = set()                # markets whose position or orders changed outside the book feed
        self.rule_left = {}                 # order id -> size the 'base' rule has not yet filled
        self.paper_cash = 0.0
        # live execution state
        self.t_boot = time.time()
        self.ledger = {}                    # (trade id, order id) -> (ticker, signed qty)
        self.by_order = {}                  # order id -> contracts filled (ledger)
        self.base_pos = {}                  # ticker -> Kalshi position at the startup snapshot
        self.base_keys = set()              # fills already inside base_pos
        # fills that may exist but the ledger has not booked: key -> dict(tk, side, oid, cid, n, expect, since).
        # expect = the order's final fill count when known (cancel reduced_by, or the exchange's order record),
        # None = unknown (worst case n). Released only when the ledger has booked `expect` for that order -- or,
        # for a lost placement, when the exchange's order records show no such order.
        self.reserve = {}
        self.unrec_since = {}               # ticker -> when its position first disagreed with REST
        self.fast_sync = False
        self.last_fill_t = {}               # ticker -> last fill booked in the ledger
        self.synced_ok_at = 0.0
        self.need_sync = bool(self.live)
        Path(a.log_dir).mkdir(parents=True, exist_ok=True)

    UNREC_LOG_EVERY_S = 300.0
    # Kalshi's REST order listings trail the order API (a just-placed order may not be listed yet; the live
    # self-test measures it). A tracked order missing from the resting listing counts as gone only after
    # GONE_GRACE_S; cleanup declares the exchange clean only after the listing has stayed empty for LISTING_LAG_S.
    GONE_GRACE_S = 15.0
    LISTING_LAG_S = 10.0
    CLEANUP_TIMEOUT_S = 60.0                # hard deadline for starting API calls in cleanup()

    @staticmethod
    def _mkt(tab):
        return dict(tab=tab, top=None, status=None, xi=0, pos=0.0, exposure=0.0, orders={"bid": None, "ask": None},
                    hist=[], want_since={"bid": None, "ask": None}, blocked_until=0.0, warned=0.0, reduce_only=False,
                    rest_pos=None, unrec=False, unrec_logged=0.0, disagree=0)

    def select_markets(self):
        """Quote only as many markets as the collateral cap covers in the worst case (both quotes resting plus a full
        position cap in every one), the most traded first, so that no market is ever squeezed onto one side. Markets
        where we already hold a position are always kept, so their inventory stays managed."""
        k = getattr(self.a, "max_markets", -1)
        cap = next(iter(self.M.values()))["tab"].cap if self.M else 0
        if k < 0:
            k = int(self.a.max_collateral // (self.a.lot * (1 + cap))) if self.live else 0
        if not 0 < k < len(self.M):
            return None
        vol = {}
        tks = list(self.M)
        try:
            for i in range(0, len(tks), 100):
                st, d = self.api.call("GET", "/markets", {"tickers": ",".join(tks[i:i + 100]), "limit": 1000}, auth=False)
                for m in d.get("markets", []) if st == 200 else []:
                    vol[m["ticker"]] = float(m.get("volume_24h_fp") or 0)
        except ApiError:
            pass
        keep = set(sorted(tks, key=lambda tk: (-vol.get(tk, 0.0), tks.index(tk)))[:k])
        self.M = {tk: self.M[tk] for tk in tks if tk in keep}
        return {tk: vol.get(tk, 0.0) for tk in tks if tk in keep}

    # ---- logging: never raises (a full disk must not stop cleanup)
    def log(self, ev: str, **kw):
        try:
            kw = dict(t=round(time.time(), 3), ev=ev, mode="live" if self.live else "paper", **kw)
            line = json.dumps(kw, default=str)
        except Exception:  # noqa: BLE001
            return
        try:
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with open(Path(self.a.log_dir) / f"{day}.jsonl", "a") as f:
                f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass
        if ev in ("start", "stop", "error", "order_reject", "fill", "kill", "warn", "status", "ws_down", "ws_up",
                  "seq_gap", "ws_error", "position_mismatch", "position_rebase", "resnapshot", "book_stuck",
                  "book_mismatch", "order_unknown", "shutdown_incomplete", "unmanaged_position"):
            try:
                print(line, flush=True)
            except Exception:  # noqa: BLE001
                pass

    # ---- REST: market status and exchange index (once a minute), cross-checked against the WebSocket book
    def refresh_markets(self):
        tks = list(self.M)
        for i in range(0, len(tks), 100):
            st, d = self.api.call("GET", "/markets", {"tickers": ",".join(tks[i:i + 100]), "limit": 1000}, auth=False)
            if st != 200:
                raise ApiError(f"markets HTTP {st}: {str(d)[:200]}")
            bad = []
            for m in d.get("markets", []):
                r = self.M.get(m["ticker"])
                if r is not None:
                    if m.get("status") != r["status"]:
                        self.touched.add(m["ticker"])      # e.g. closed: act on it now, not at the next sweep
                    r["status"], r["xi"] = m.get("status"), int(m.get("exchange_index") or 0)
                    try:
                        rb, ra = float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)
                    except (TypeError, ValueError):
                        continue
                    ws_top = self.feed.top(m["ticker"])
                    if 0 < rb < ra < 1 and ws_top is not None and (abs(ws_top[0] - rb) > 0.0101 or abs(ws_top[1] - ra) > 0.0101):
                        bad.append(m["ticker"])
                        self.log("book_mismatch", tk=m["ticker"], ws=ws_top, rest=(rb, ra))
            if bad:
                self.feed.request_snapshot(bad, "rest_mismatch")

    # ---- public trades: log, and the replay's 'base' rule against our quotes
    def on_trade(self, t):
        tk = t["market_ticker"]; r = self.M[tk]
        T = t["ts_ms"] / 1000 if t.get("ts_ms") else float(t.get("ts") or time.time())
        P = float(t["yes_price_dollars"]) * 100; size = float(t["count_fp"]); side = t["taker_side"]
        self.log("trade", tk=tk, ts=T, p=P, n=size, taker=side)
        h = r["hist"]
        j = bisect.bisect_left([x[0] for x in h], T) - 1          # our quote state strictly before the trade
        if j < 0:
            return
        _, bid, bsz, ask, asz, tb, ta, bid_id, ask_id = h[j]
        cap_c = r["tab"].cap * self.a.lot
        pos = r["pos"]
        if side == "yes" and ask is not None and P >= ask + 1:
            qside, px, oid, size_q = "ask", ask, ask_id, asz
            share = 1.0 if P > ta * 100 + EPS else 0.25
            room = cap_c + pos
        elif side == "no" and bid is not None and P <= bid - 1:
            qside, px, oid, size_q = "bid", bid, bid_id, bsz
            share = 1.0 if P < tb * 100 - EPS else 0.25
            room = cap_c - pos
        else:
            return
        # one resting order fills at most its own size: the prints of one sweep share it (the 1-minute replay's
        # rule refills a full lot on every print, which is optimistic in bursts)
        left = self.rule_left.setdefault(oid, size_q)
        got = min(left, size * share, room)
        if got <= EPS:
            return
        self.rule_left[oid] = left - got
        self.log("rule_fill", tk=tk, side=qside, px=px, n=got, share=share, trade_p=P, order=oid)
        if not self.live:
            r["pos"] += got if qside == "bid" else -got
            self.paper_cash += (-got if qside == "bid" else got) * px / 100
            o = r["orders"][qside]
            if o is not None and o["id"] == oid:
                o["rem"] -= got
                if o["rem"] <= EPS:
                    r["orders"][qside] = None
            self.touched.add(tk)

    # ---- the fill ledger (live)
    CLOSED_STATUSES = ("closed", "determined", "finalized", "settled")

    def _recalc(self, tk):
        r = self.M.get(tk)
        if r is None:
            return
        if r["status"] in self.CLOSED_STATUSES and r["rest_pos"] is not None:
            r["pos"] = r["rest_pos"]                   # no fill can happen any more: the snapshot is complete
            return
        r["pos"] = self.base_pos.get(tk, 0.0) + sum(q for t_, q in self.ledger.values() if t_ == tk)

    def _outstanding(self, x):
        target = x["expect"] if x["final"] else x["n"]   # not final: the order may still fill up to its size
        return max(0.0, target - (self.by_order.get(x["oid"], 0.0) if x["oid"] else 0.0))

    def _reserved(self, tk, side):
        return sum(self._outstanding(x) for x in self.reserve.values() if x["tk"] == tk and x["side"] == side)

    def _reserve(self, key, tk, side, n, oid=None, cid=None, expect=None, t0=None):
        now = time.time()
        self.reserve[key] = dict(tk=tk, side=side, oid=oid, cid=cid, n=n, expect=expect, final=expect is not None,
                                 since=now, t0=t0 if t0 is not None else now, warned=False, absent=0, absent_since=None)
        self.touched.add(tk)

    def on_fill(self, f, source="ws"):
        oid = f.get("order_id")
        key = (f.get("trade_id"), oid)
        if key in self.ledger or key in self.base_keys:
            return
        tk = f.get("market_ticker") or f.get("ticker")
        n = float(f.get("count_fp") or 0); px = float(f.get("yes_price_dollars") or 0) * 100
        # our own orders: from the index; otherwise the fill's book_side (REST and WebSocket both carry it), then the
        # side purchased. (The legacy side/action pair is NOT usable: an ask fill reads side=no, action=sell.)
        side = self.order_index.get(oid, (tk, None))[1] or f.get("book_side")
        if side not in ("bid", "ask"):
            ps = f.get("purchased_side")
            side = "bid" if ps == "yes" else "ask" if ps == "no" else None
        if side is None:
            self.log("warn", tk=tk, msg="fill with no usable side; position left to the REST drift check", order=oid)
            return
        q = n if side == "bid" else -n
        self.ledger[key] = (tk, q)
        self.by_order[oid] = self.by_order.get(oid, 0.0) + n
        self.last_fill_t[tk] = time.time()
        for k, x in list(self.reserve.items()):            # an expected fill arrived: release once fully booked
            if x["oid"] == oid and x["final"] and self._outstanding(x) <= EPS:
                del self.reserve[k]
        self.log("fill", tk=tk, side=side, px=px, n=n, taker=f.get("is_taker"), order=oid, source=source,
                 ours=oid in self.order_index)
        r = self.M.get(tk)
        if r is None:
            self.log("unmanaged_position", tk=tk, msg="fill in a market this run does not quote")
            return
        self._recalc(tk)
        self.touched.add(tk)
        o = r["orders"][side]
        if o is not None and o.get("id") == oid:
            o["rem"] = min(o["n"] - self.by_order[oid], o.get("rest_rem", o["n"]))
            if o["rem"] <= EPS:
                r["orders"][side] = None

    def _rest_fills(self):
        out, cursor = [], None
        for _ in range(20):
            st, d = self.api.call("GET", "/portfolio/fills", {"min_ts": int(self.t_boot) - 60, "limit": 1000, "cursor": cursor})
            if st != 200:
                raise ApiError(f"fills HTTP {st}: {str(d)[:200]}")
            out += d.get("fills") or []
            cursor = d.get("cursor")
            if not cursor or not d.get("fills"):
                break
        return out

    def _rest_positions(self):
        pos, cursor = {}, None
        for _ in range(20):
            st, d = self.api.call("GET", "/portfolio/positions", {"limit": 1000, "count_filter": "position", "cursor": cursor})
            if st != 200:
                raise ApiError(f"positions HTTP {st}: {str(d)[:200]}")
            for p in d.get("market_positions") or []:
                pos[p["ticker"]] = (float(p.get("position_fp") or 0), float(p.get("market_exposure_dollars") or 0))
            cursor = d.get("cursor")
            if not cursor or not d.get("market_positions"):
                break
        return pos

    def _rest_resting(self, deadline=None):
        """All resting orders (paginated). With a deadline, no page is requested after it (cleanup's bound)."""
        resting, cursor = {}, None
        for _ in range(20):
            if deadline is not None and time.time() >= deadline:
                raise ApiError("cleanup deadline reached during pagination")
            st, d = self.api.call("GET", "/portfolio/orders", {"status": "resting", "limit": 1000, "cursor": cursor})
            if st != 200:
                raise ApiError(f"orders HTTP {st}: {str(d)[:200]}")
            for o in d.get("orders") or []:
                resting[o["order_id"]] = o
            cursor = d.get("cursor")
            if not cursor or not d.get("orders"):
                break
        return resting

    def bootstrap(self):
        """Startup snapshot: fills, positions, fills again -- consistent when no fill landed in between."""
        for _ in range(3):
            a_ = {(f.get("trade_id"), f.get("order_id")) for f in self._rest_fills()}
            pos = self._rest_positions()
            b_ = {(f.get("trade_id"), f.get("order_id")) for f in self._rest_fills()}
            if a_ == b_:
                break
        self.base_keys = b_
        self.base_pos = {tk: q for tk, (q, _) in pos.items()}
        for tk, r in self.M.items():
            self._recalc(tk)
            r["exposure"] = pos.get(tk, (0.0, 0.0))[1]
            r["rest_pos"] = pos.get(tk, (0.0, 0.0))[0]
        self.other_expo = sum(abs(q) for tk, (q, _) in pos.items() if tk not in self.M)

    def sync(self):
        """Full reconciliation: fills (ledger), resting orders (adopt, release, orphans), positions (drift)."""
        t_req = time.time()
        for f in self._rest_fills():
            self.on_fill(f, source="rest")
        resting = self._rest_resting()
        by_cid = {o.get("client_order_id"): o for o in resting.values()}
        mine = set()
        for tk, r in self.M.items():
            for side in ("bid", "ask"):
                o = r["orders"][side]
                if o is None:
                    continue
                if o.get("state") == "unknown":            # a placement whose response was lost
                    x = by_cid.get(o["cid"])
                    if x is not None:                      # it exists and rests: adopt it
                        oid = x["order_id"]
                        o.update(id=oid, state="live", ts=time.time())
                        self.order_index[oid] = (tk, side)
                        self.placed[oid] = (tk, r["xi"])
                        res = self.reserve.get(o["cid"])
                        if res is not None:                # fills it already had stay reserved until booked
                            res.update(oid=oid, expect=float(x.get("fill_count_fp") or 0), final=True)
                        self.log("order_unknown", tk=tk, side=side, cid=o["cid"], resolved="resting", id=oid)
                    else:
                        # not resting -- never created, or already filled / cancelled. The side is free, but the
                        # reservation stays until the exchange's order records say what happened
                        r["orders"][side] = None
                        self.touched.add(tk)
                        self.log("order_unknown", tk=tk, side=side, cid=o["cid"], resolved="not resting (pending)")
                    continue
                x = resting.get(o["id"])
                if x is None:
                    if t_req - o["ts"] > self.GONE_GRACE_S:  # gone without our cancel: worst case filled, until
                        left = o["n"] - self.by_order.get(o["id"], 0.0)   # exchange's record of it says otherwise
                        if left > EPS:
                            self._reserve(o["id"], tk, side, o["n"], oid=o["id"], t0=o.get("t0"))
                        self.log("order_gone", tk=tk, side=side, id=o["id"], px=o["px"], unaccounted=round(left, 2))
                        r["orders"][side] = None
                        self.touched.add(tk)
                    else:
                        mine.add(o["id"])
                else:
                    o["rest_rem"] = float(x.get("remaining_count_fp") or o["rem"])
                    o["rem"] = min(o["n"] - self.by_order.get(o["id"], 0.0), o["rest_rem"])
                    mine.add(o["id"])
        for oid, o in resting.items():                      # ours by prefix but not tracked, in ANY market
            if oid not in mine and (o.get("client_order_id") or "").startswith(PREFIX) \
                    and o.get("client_order_id") not in {x.get("cid") for r in self.M.values() for x in r["orders"].values() if x}:
                self.cancel_id(o.get("ticker"), oid, int(o.get("exchange_index") or 0), why="orphan")
        self.resolve_reservations(t_req)
        # position drift. A disagreement with REST makes the market UNRECONCILED once it is not explained by a fill in
        # flight (no fill in that market for 3 s) or has been seen on two consecutive syncs: it then quotes only to
        # reduce under BOTH views, and cap and collateral use the worse one. It is never "fixed" by adopting the REST
        # number -- which fills a snapshot includes cannot be told from direction or timing -- so it stays restricted
        # until the two agree (normally when the late fill reaches the ledger); a restart takes a fresh snapshot.
        pos = self._rest_positions()
        now = time.time()
        self.fast_sync = False
        for tk, r in self.M.items():
            new, expo = pos.get(tk, (0.0, 0.0))
            r["exposure"], r["rest_pos"] = expo, new
            if r["status"] in self.CLOSED_STATUSES:
                if abs(new - r["pos"]) > EPS or r["unrec"]:
                    self.log("position_closed_market", tk=tk, ours=r["pos"], exchange=new, status=r["status"])
                self._recalc(tk)
                r["unrec"], r["disagree"] = False, 0
                self.unrec_since.pop(tk, None)
                self.touched.add(tk)
                continue
            if abs(new - r["pos"]) > EPS:
                self.fast_sync = True
                r["disagree"] += 1
                quiet = now - self.last_fill_t.get(tk, 0.0) > 3
                if not (quiet or r["disagree"] >= 2):
                    continue
                if not r["unrec"]:
                    self.unrec_since[tk] = now
                    self.touched.add(tk)
                r["unrec"] = True
                if now - r["unrec_logged"] >= self.UNREC_LOG_EVERY_S:
                    r["unrec_logged"] = now
                    self.log("position_mismatch", tk=tk, ours=r["pos"], exchange=new,
                             since_s=round(now - self.unrec_since[tk], 1),
                             msg="restricted to reducing quotes until reconciled (a restart re-snapshots)")
            else:
                r["disagree"] = 0
                if r["unrec"]:
                    self.log("position_reconciled", tk=tk, pos=new, after_s=round(now - self.unrec_since.get(tk, now), 1))
                    self.touched.add(tk)
                r["unrec"] = False
                r["unrec_logged"] = 0.0
                self.unrec_since.pop(tk, None)
        self.other_expo = sum(abs(q) for tk, (q, _) in pos.items() if tk not in self.M)
        self.synced_ok_at = time.time()
        self.need_sync = False

    def resolve_reservations(self, t_req):
        """Settle reservations against the exchange's own order records (all statuses): the order's fill count
        becomes the expectation, and the reservation goes once the ledger has booked that many. A lost placement
        with no record at all was never created."""
        pending = [x for x in self.reserve.values() if not x["final"]]
        if pending:
            since = int(min(x.get("t0", x["since"]) for x in pending)) - 60
            recs, cursor = [], None
            for _ in range(20):
                st, d = self.api.call("GET", "/portfolio/orders", {"min_ts": since, "limit": 1000, "cursor": cursor})
                if st != 200:
                    raise ApiError(f"orders (all) HTTP {st}: {str(d)[:200]}")
                recs += d.get("orders") or []
                cursor = d.get("cursor")
                if not cursor or not d.get("orders"):
                    break
            by_id = {o.get("order_id"): o for o in recs}
            by_cid = {o.get("client_order_id"): o for o in recs if o.get("client_order_id")}
            tracked = {o.get("id") for r in self.M.values() for o in r["orders"].values() if o and o.get("id")}
            for k, x in list(self.reserve.items()):
                if x["final"]:
                    continue
                rec = by_id.get(x["oid"]) if x["oid"] else by_cid.get(x["cid"])
                if rec is not None:
                    x["oid"] = rec.get("order_id")
                    x["absent"], x["absent_since"] = 0, None
                    self.order_index.setdefault(x["oid"], (x["tk"], x["side"]))
                    if (rec.get("status") or "") == "resting" and x["oid"] not in tracked:
                        # live but not ours to track (a late-accepted lost placement, or one that vanished from the
                        # resting snapshot): cancel it; the exposure stays reserved until the cancel says what was left
                        r = self.M.get(x["tk"])
                        xi = int(rec.get("exchange_index") or (r["xi"] if r else 0))
                        try:
                            ok, reduced, gone = self.cancel_id(x["tk"], x["oid"], xi, why="discovered resting")
                        except ApiError:
                            ok, reduced, gone = False, None, False
                        if ok and not gone and reduced is not None:
                            total = float(rec.get("initial_count_fp") or x["n"])
                            x["expect"], x["final"] = total - reduced, True
                        self.log("order_discovered", tk=x["tk"], side=x["side"], id=x["oid"], cancelled=ok,
                                 reduced_by=reduced)
                    elif (rec.get("status") or "") != "resting":
                        x["expect"], x["final"] = float(rec.get("fill_count_fp") or 0), True
                elif x["oid"] is None:
                    # no record of a lost placement: "never created" only once it has stayed absent across several
                    # order listings spanning 30 s (an accept can be processed late)
                    x["absent"] += 1
                    x["absent_since"] = x["absent_since"] or t_req
                    if x["absent"] >= 3 and t_req - x["absent_since"] >= 30:
                        self.log("order_unknown", tk=x["tk"], side=x["side"], cid=x["cid"], resolved="never created")
                        del self.reserve[k]
        for k, x in list(self.reserve.items()):
            if x["final"] and x["oid"] is not None and self._outstanding(x) <= EPS:
                del self.reserve[k]
            elif not x["warned"] and time.time() - x["since"] > 600:
                x["warned"] = True                         # still held: conservative, but worth knowing about
                self.log("warn", tk=x["tk"], msg="reservation unresolved after 10 min", key=k, expect=x["expect"],
                         outstanding=round(self._outstanding(x), 2))

    def healthy(self, now):
        return (not self.live) or (not self.need_sync and now - self.synced_ok_at <= self.SYNC_STALE_S)

    def log_queue(self):
        """Contracts ahead of each of our resting orders (Kalshi's own count), to check the queue model. Logging only:
        it must never stop the trader, so any failure is recorded and ignored."""
        try:
            st, d = self.api.call("GET", "/portfolio/orders/queue_positions", {"market_tickers": ",".join(self.M)})
            if st != 200 or not isinstance(d, dict):
                return
            mine = {o["id"]: (tk, side, o["px"]) for tk, r in self.M.items() for side, o in r["orders"].items() if o}
            rows = [(q.get("order_id"), float(q.get("queue_position_fp") or 0)) for q in (d.get("queue_positions") or [])]
            self.log("queue", orders=[dict(tk=mine[i][0], side=mine[i][1], px=mine[i][2], ahead=a) for i, a in rows if i in mine])
        except Exception as e:  # noqa: BLE001
            self.log("error", where="queue_log", msg=f"{type(e).__name__}: {e}"[:200])

    # ---- orders
    def place(self, tk, r, side, px, n):
        cid = PREFIX + uuid.uuid4().hex[:20]
        if not self.live:
            r["orders"][side] = dict(id=cid, cid=cid, px=px, n=n, rem=n, ts=time.time(), state="live")
            self.log("place", tk=tk, side=side, px=px, n=n, id=cid)
            return
        # recorded before sending: if the response is lost, the order may exist -- its exposure stays reserved and
        # the side stays occupied until a sync finds it (by client id) or confirms it is not resting
        o = dict(id=None, cid=cid, px=px, n=n, rem=n, ts=time.time(), t0=time.time(), state="sending")
        r["orders"][side] = o
        body = dict(ticker=tk, side=side, price=f"{px / 100:.4f}", count=f"{n:.2f}", time_in_force="good_till_canceled",
                    post_only=True, self_trade_prevention_type="maker", client_order_id=cid, exchange_index=r["xi"],
                    cancel_order_on_pause=True)
        t_send = time.time()
        try:
            st, d = self.api.call("POST", "/portfolio/events/orders", body=body)
        except ApiError as e:
            o["state"] = "unknown"
            self._reserve(cid, tk, side, n, cid=cid, t0=o["t0"])
            self.need_sync = True
            self.log("order_unknown", tk=tk, side=side, px=px, n=n, cid=cid, msg=str(e))
            return
        rtt = round((time.time() - t_send) * 1000, 1)
        if st in (200, 201) and d.get("order_id"):
            oid = d["order_id"]
            self.order_index[oid] = (tk, side)
            self.placed[oid] = (tk, r["xi"])
            o.update(id=oid, state="live", ts=time.time())
            filled = float(d.get("fill_count") or 0)
            if filled > EPS:                               # post-only should never fill on entry; reserve if it did
                self._reserve(oid, tk, side, n, oid=oid, expect=filled, t0=o["t0"])
            o["rem"] = n - max(filled, self.by_order.get(oid, 0.0))
            if o["rem"] <= EPS:
                r["orders"][side] = None
            self.log("place", tk=tk, side=side, px=px, n=n, id=oid, filled=d.get("fill_count"), rtt_ms=rtt,
                     ack_ms=round(d["ts_ms"] - t_send * 1000, 1) if d.get("ts_ms") else None)
        else:
            r["orders"][side] = None
            self.log("order_reject", tk=tk, side=side, px=px, n=n, status=st, body=d, rtt_ms=rtt)

    def cancel_id(self, tk, oid, xi, why=""):
        """Returns (ok, contracts the exchange says it cancelled or None, gone = the exchange no longer had it)."""
        if not self.live:
            self.log("cancel", tk=tk, id=oid, why=why)
            return True, None, False
        t_send = time.time()
        st, d = self.api.call("DELETE", f"/portfolio/events/orders/{oid}", {"exchange_index": xi})
        gone = st == 404 or "not found" in json.dumps(d).lower()
        ok = st in (200, 204) or gone
        if ok:
            self.placed.pop(oid, None)
        reduced = None
        if st in (200, 204) and isinstance(d, dict) and d.get("reduced_by") is not None:
            try:
                reduced = float(d["reduced_by"])
            except (TypeError, ValueError):
                reduced = None
        if st in (200, 204) and reduced is None:
            self.log("warn", tk=tk, msg="cancel response without reduced_by: assuming the order filled until the next sync",
                     id=oid)
        self.log("cancel", tk=tk, id=oid, status=st, why=why, reduced_by=reduced, gone=gone,
                 rtt_ms=round((time.time() - t_send) * 1000, 1), **({} if ok else {"body": d}))
        return ok, reduced, gone

    def cancel(self, tk, r, side, why=""):
        o = r["orders"][side]
        if o is None:
            return True
        if not self.live:
            self.cancel_id(tk, o["id"], r["xi"], why)
            r["orders"][side] = None
            return True
        if o.get("state") != "live":                       # lost placement: no id to cancel yet; force a sync
            self.need_sync = True
            return False
        try:
            ok, reduced, gone = self.cancel_id(tk, o["id"], r["xi"], why)
        except ApiError as e:
            self.log("error", where="cancel", tk=tk, msg=str(e))
            return False
        if not ok:
            return False
        # whatever the cancel did not remove was filled: reserve what the ledger has not seen yet (worst case when
        # the exchange no longer knew the order)
        # final fills: exact from reduced_by; unknown (worst case, resolved from the order records) when the exchange
        # no longer had the order or did not say
        expect = None if (gone or reduced is None) else o["n"] - reduced
        if expect is None or expect - self.by_order.get(o["id"], 0.0) > EPS:
            self._reserve(o["id"], tk, side, o["n"], oid=o["id"], expect=expect, t0=o.get("t0"))
        r["orders"][side] = None
        return True

    def cancel_all(self, why):
        """Cancel every tracked order; returns True when none is left tracked."""
        clean = True
        for tk, r in self.M.items():
            for side in ("bid", "ask"):
                try:
                    if not self.cancel(tk, r, side, why):
                        clean = False
                except Exception:  # noqa: BLE001
                    clean = False
        return clean

    def cleanup(self, why):
        """Cancel tracked orders and every order this process placed (by id), then sweep the exchange for any resting
        order with our prefix (any market). Returns True only once the listing has stayed empty for LISTING_LAG_S.
        Bounded: no API call is started after CLEANUP_TIMEOUT_S, so the worst case is that deadline plus one call in
        flight (Client: 3 tries x 10 s) -- inside the service's TimeoutStopSec."""
        if not self.live:
            self.cancel_all(why)
            return True
        t_end = time.time() + self.CLEANUP_TIMEOUT_S

        def more():
            return time.time() < t_end
        empty_since = None
        i = 0
        while more():
            for tk, r in self.M.items():
                for side in ("bid", "ask"):
                    if more():
                        try:
                            self.cancel(tk, r, side, why)
                        except Exception:  # noqa: BLE001
                            pass
            # every order this process placed and has not seen confirmed dead, by id -- the listing may not show
            # a just-placed one yet; "not found" is a fine answer
            for oid, (tk, xi) in list(self.placed.items()):
                if more():
                    try:
                        self.cancel_id(tk, oid, xi, why=why)
                    except ApiError:
                        pass
            if not more():
                break
            try:
                left = {oid: o for oid, o in self._rest_resting(deadline=t_end).items()
                        if (o.get("client_order_id") or "").startswith(PREFIX)}
                for oid, o in left.items():
                    if more():
                        try:
                            self.cancel_id(o.get("ticker"), oid, int(o.get("exchange_index") or 0), why=why)
                        except ApiError:
                            pass
                now = time.time()
                if left or self.placed:
                    empty_since = None
                else:
                    # clean only once the listing has stayed empty for longer than it can lag behind
                    empty_since = empty_since or now
                    if now - empty_since >= self.LISTING_LAG_S:
                        for r in self.M.values():
                            r["orders"] = {"bid": None, "ask": None}
                        return True
            except ApiError:
                empty_since = None
            i += 1
            time.sleep(max(0.0, min(t_end - time.time(), 1.0 if empty_since else min(2.0 ** min(i, 3), 5.0))))
        return False

    # ---- the policy
    def collateral(self):
        c = 0.0
        for tk, r in self.M.items():
            if self.live:
                # $1 a contract for position (the worse of ours and REST's while unreconciled) and for fills that may
                # exist unseen -- the budget's worst case
                p = max(abs(r["pos"]), abs(r["rest_pos"] or 0.0)) if r["unrec"] else abs(r["pos"])
                c += p + self._reserved(tk, "bid") + self._reserved(tk, "ask")
            else:
                c += abs(r["pos"]) * ((r["top"][0] + r["top"][1]) / 2 if r["top"] else 1.0)
            for side in ("bid", "ask"):
                o = r["orders"][side]
                if o is not None:
                    c += o["rem"] * (o["px"] if side == "bid" else 100 - o["px"]) / 100
        return c + (self.other_expo if self.live else 0.0)

    def wanted(self, tk, r, now):
        if now >= self.t_end or r["top"] is None or r["status"] != "active" or not self.healthy(now):
            return None, None
        b, a_ = r["top"]
        if not (0 < b < a_ < 1):
            return None, None
        mid = (b + a_) / 2
        tab = r["tab"]
        bid, ask = tab.quote(now, mid, r["pos"] * tab.lot / self.a.lot)   # policy works in its own lot units
        cap_c = tab.cap * self.a.lot
        # room under the cap counts fills that may exist unseen on each side, and while the position disagrees with
        # REST, the worse of the two in each direction
        hi = lo = r["pos"]
        if r["unrec"] and r["rest_pos"] is not None:
            hi, lo = max(r["pos"], r["rest_pos"]), min(r["pos"], r["rest_pos"])
        room_b = cap_c - (hi + self._reserved(tk, "bid"))
        room_a = cap_c + (lo - self._reserved(tk, "ask"))
        if r["reduce_only"] or r["unrec"]:
            # no new risk: a bid only while short under both views, an ask only while long under both
            if not hi < -EPS:
                bid = None
            if not lo > EPS:
                ask = None
            room_b = min(room_b, -hi) if bid is not None else room_b
            room_a = min(room_a, lo) if ask is not None else room_a
        out = []
        if bid is not None:
            # never cross; with --no-improve also never above the best bid (off by default: research/election_2024/
            # touch_clamp_2024.md -- in 2024 the inside-the-spread fills paid)
            bid = min(bid, math.floor(b * 100 + 1e-9) if self.a.no_improve else math.ceil(a_ * 100 - 1e-9) - 1)
            n = math.floor(min(self.a.lot, room_b) + EPS)
            out.append((bid, n) if bid >= 1 and n >= 1 else None)
        else:
            out.append(None)
        if ask is not None:
            ask = max(ask, math.ceil(a_ * 100 - 1e-9) if self.a.no_improve else math.floor(b * 100 + 1e-9) + 1)
            n = math.floor(min(self.a.lot, room_a) + EPS)
            out.append((ask, n) if ask <= 99 and n >= 1 else None)
        else:
            out.append(None)
        if (out[0] is None) != (out[1] is None) and getattr(self.a, "two_sided_only", True):
            # one side only (near 0c / 100c, e.g. a race being called): keep it only if it REDUCES the position --
            # a lone inventory-adding quote sells long shots / buys near-certainties with nothing on the other side
            if out[0] is not None and not r["pos"] < -EPS:
                out[0] = None
            if out[1] is not None and not r["pos"] > EPS:
                out[1] = None
        return out[0], out[1]

    def step_market(self, tk, r, now):
        o_b, o_a = r["orders"]["bid"], r["orders"]["ask"]
        r["top"] = self.feed.top(tk, (o_b["px"], o_b["rem"]) if o_b else None, (o_a["px"], o_a["rem"]) if o_a else None)
        want = dict(zip(("bid", "ask"), self.wanted(tk, r, now)))
        want0 = dict(want)
        # Quotes that ADD inventory (a bid when flat or long, an ask when flat or short) go up together or not at all:
        # resting one of them alone is how a market ends up quoted on one side only and inventory runs one way.
        # The side that reduces inventory is never held back.
        pos = r["pos"]
        inc = [sd for sd in ("bid", "ask") if want[sd] is not None and (pos >= 0 if sd == "bid" else pos <= 0)]
        if inc:
            extra = 0.0
            for sd in inc:
                px, n = want[sd]; o = r["orders"][sd]
                new = n * (px if sd == "bid" else 100 - px) / 100
                old = o["rem"] * (o["px"] if sd == "bid" else 100 - o["px"]) / 100 if o else 0.0
                extra += max(0.0, new - old)
            blocked = now < r["blocked_until"]
            if blocked or (extra > EPS and self.collateral() + extra > self.a.max_collateral):
                for sd in inc:
                    want[sd] = None
                if not blocked and now - r["warned"] > 60:
                    r["warned"] = now
                    self.log("warn", tk=tk, msg="collateral cap: inventory-adding quotes withheld (both or neither)",
                             need=round(extra, 2), collateral=round(self.collateral(), 2))
        for side in ("bid", "ask"):
            w, o = want[side], r["orders"][side]
            if o is None and w is None:
                continue
            if o is not None and o.get("state") not in (None, "live"):
                self.need_sync = True                        # a placement is unresolved: leave this side alone
                continue
            if o is not None and w is not None:
                size_ok = 1 <= o["rem"] <= w[1] + EPS          # a partly filled order keeps its place
                d = abs(w[0] - o["px"])
                if d == 0 and size_ok:
                    r["want_since"][side] = None
                    continue
                inside = self.a.no_improve and r["top"] is not None and (
                    (side == "bid" and o["px"] > r["top"][0] * 100 + EPS) or (side == "ask" and o["px"] < r["top"][1] * 100 - EPS))
                if size_ok and d < 2 and not inside:
                    # a 1c difference must persist --persist-s before we give up our place in the queue
                    # (research/election_2026/requote_calibration.md); 2c or more is acted on at once
                    ws = r["want_since"][side]
                    if ws is None or ws[0] != w[0]:
                        r["want_since"][side] = (w[0], now)
                        continue
                    if now - ws[1] < self.a.persist_s:
                        continue
                if now - o["ts"] < self.a.min_requote_s:
                    continue                                 # throttle replacements; withdrawals are never delayed
            r["want_since"][side] = None
            if not self.cancel(tk, r, side, why="requote" if w else "withdraw"):
                continue
            if w is None:
                continue
            # size the replacement AFTER the cancel: a fill that raced it is now reserved against the cap
            w = dict(zip(("bid", "ask"), self.wanted(tk, r, now)))[side]
            if w is None or (side in inc and want[side] is None):
                continue
            self.place(tk, r, side, w[0], w[1])
        # flat, the policy wants both sides, and only one is resting (the other was rejected): take it down too and
        # hold both off for 30 s rather than quote one side
        o_b, o_a = r["orders"]["bid"], r["orders"]["ask"]
        if pos == 0 and want0["bid"] is not None and want0["ask"] is not None and (o_b is None) != (o_a is None) \
                and want["bid"] is not None and want["ask"] is not None:
            lone = "bid" if o_b is not None else "ask"
            self.log("warn", tk=tk, msg="one side failed to post while flat: withdrawing the other", side=lone)
            self.cancel(tk, r, lone, why="two-sided")
            r["blocked_until"] = now + 30
        o_b, o_a = r["orders"]["bid"], r["orders"]["ask"]
        st = (o_b["px"] if o_b else None, o_b["rem"] if o_b else 0, o_a["px"] if o_a else None, o_a["rem"] if o_a else 0,
              r["top"][0] if r["top"] else 0, r["top"][1] if r["top"] else 1, o_b.get("id") if o_b else None,
              o_a.get("id") if o_a else None)
        if not r["hist"] or r["hist"][-1][1:] != st:
            r["hist"].append((now,) + st)
            # the full quoting record: what rests, against which touch, at what position, and what the policy wanted
            self.log("q", tk=tk, bid=st[0], bsz=st[1], ask=st[2], asz=st[3], tb=st[4], ta=st[5], pos=r["pos"],
                     wb=want0["bid"][0] if want0["bid"] else None, wa=want0["ask"][0] if want0["ask"] else None)
            if len(r["hist"]) > 5000:
                r["hist"] = r["hist"][-2000:]

    def status(self, balance=True):
        try:
            mark = 0.0
            for r in self.M.values():
                if r["top"] and r["pos"]:
                    mark += r["pos"] * ((r["top"][0] + r["top"][1]) / 2)
            quoting = sum(1 for r in self.M.values() for s in ("bid", "ask") if r["orders"][s])
            books = sum(1 for tk in self.M if self.feed.books.get(tk) is not None)
            pos = {tk: r["pos"] for tk, r in self.M.items() if r["pos"]}
            self.log("status", quotes=quoting, books=books, positions=pos, collateral=round(self.collateral(), 2),
                     api_calls=self.api.calls, ws_connected=self.feed.connected, ws_msgs=self.feed.n_msgs,
                     ws_gaps=self.feed.n_gaps, ws_connects=self.feed.n_connects, ws_resnaps=self.feed.n_resnaps,
                     reserved={k: round(self._outstanding(x), 2) for k, x in self.reserve.items()},
                     unreconciled=[tk for tk, r in self.M.items() if r["unrec"]],
                     synced_s_ago=round(time.time() - self.synced_ok_at, 1) if self.live else None,
                     **({} if self.live else {"paper_pnl_mark": round(self.paper_cash + mark, 2)}))
            if self.live and balance:
                st, d = self.api.call("GET", "/portfolio/balance")
                if st == 200:
                    self.log("balance", body=d)
            Path(self.a.log_dir, "status.json").write_text(json.dumps(dict(t=time.time(), quotes=quoting, books=books,
                                                                           positions=pos, collateral=round(self.collateral(), 2),
                                                                           ws_connected=self.feed.connected)))
        except Exception as e:  # noqa: BLE001  -- reporting only
            self.log("error", where="status", msg=f"{type(e).__name__}: {e}"[:200])

    @staticmethod
    def code_hash():
        import hashlib
        try:
            return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        except OSError:
            return None

    # ---- main loop
    def startup(self):
        self.log("start", markets=len(self.M), lot=self.a.lot, cap_lots=next(iter(self.M.values()))["tab"].cap,
                 max_collateral=self.a.max_collateral, window_end=self.t_end, spec=self.man["spec_sha256"],
                 selected=self.selected, persist_s=self.a.persist_s, min_requote_s=self.a.min_requote_s,
                 no_improve=self.a.no_improve, two_sided_only=getattr(self.a, "two_sided_only", True),
                 runner_sha256=self.code_hash())
        self.refresh_markets(); self.last_markets = time.time()
        if self.live:
            st, d = self.api.call("GET", "/portfolio/balance")
            self.log("balance", status=st, body=d)
            print("balance:", st, json.dumps(d), flush=True)
            self.bootstrap()
            self.sync(); self.last_sync = time.time()
            self.need_sync = True                           # again once the feed is up (fills between now and then)

    def run(self):
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: setattr(self, "stop_reason", "signal"))
        self.startup()
        self.feed.start()
        while self.stop_reason is None:
            self.feed.wake.wait(timeout=0.5)
            self.feed.wake.clear()
            self.cycle()
        self.shutdown()

    def cycle(self):
        try:
            now = time.time()
            if Path(self.a.kill_file).exists():
                self.log("kill", file=self.a.kill_file); self.stop_reason = "kill file"; return
            if now >= self.t_end:
                self.stop_reason = "window end"; return
            dirty, trades, fills, events = self.feed.drain()
            for ev, kw in events:
                self.log(ev, **kw)
                if ev == "ws_up":
                    self.need_sync = True                    # fills may have been missed while disconnected
            for t in trades:
                self.on_trade(t)
            if now - self.last_markets >= 60:
                self.last_markets = now
                try:
                    self.refresh_markets()
                except ApiError as e:
                    self.log("error", where="markets", msg=str(e))
            if self.live:
                for f in fills:
                    self.on_fill(f)
                fast = self.need_sync or self.fast_sync or self.reserve or now - self.synced_ok_at > self.SYNC_EVERY_S
                due = self.SYNC_RETRY_S if fast else self.SYNC_EVERY_S
                if now - self.last_sync >= due:
                    self.last_sync = now
                    try:
                        self.sync()
                    except ApiError as e:
                        self.need_sync = True                # untrusted until a sync succeeds: withdraw now
                        self.log("error", where="sync", msg=str(e))
                if not self.healthy(time.time()):
                    dirty = set(self.M)                      # withdraw everywhere until state is trustworthy
                if now - self.last_queue >= 30:
                    self.last_queue = now
                    self.log_queue()
            dirty |= self.touched; self.touched = set()
            if now - self.last_sweep >= 2.0:                 # the policy also moves with time (poll-close bumps)
                self.last_sweep = now
                dirty = set(self.M)
            for tk, r in self.M.items():
                if tk in dirty:
                    self.step_market(tk, r, now)
            if now - self.last_status >= 300:
                self.last_status = now; self.status()
        except ApiError as e:
            self.log("error", where="cycle", msg=str(e))
        except Exception as e:  # noqa: BLE001  -- never leave quotes behind on an unexpected error
            try:
                self.cancel_all("exception")                 # cleanup first; logging may be what failed
            finally:
                self.log("error", where="cycle", msg=f"{type(e).__name__}: {e}")
            raise

    def shutdown(self):
        self.feed.stop = True
        ok = self.cleanup(self.stop_reason)
        self.status(balance=False)
        if not ok:
            self.log("shutdown_incomplete", reason=self.stop_reason, msg="orders may still rest; exiting non-zero")
            raise SystemExit(2)                              # systemd restarts; startup cleans up again
        self.log("stop", reason=self.stop_reason)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tables", type=Path, required=True)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--live", action="store_true", help="send real orders (default: paper)")
    ap.add_argument("--lot", type=int, default=1, help="contracts per quote; the policy's position is scaled to its lots")
    ap.add_argument("--max-collateral", type=float, default=150.0, help="dollars: positions + resting orders, all markets")
    ap.add_argument("--tickers", default="", help="comma-separated subset of the frozen markets")
    ap.add_argument("--max-markets", type=int, default=-1,
                    help="quote at most this many markets (most traded in 24 h first); -1 (default) = as many as "
                         "--max-collateral covers in the worst case when live, all when paper; 0 = all")
    ap.add_argument("--until", default="0", help="unix time to stop, or +SECONDS from now (default: the frozen window end)")
    ap.add_argument("--min-requote-s", type=float, default=0.25)
    ap.add_argument("--persist-s", type=float, default=5.0, help="a 1c change of the wanted price must last this long")
    ap.add_argument("--allow-one-sided", dest="two_sided_only", action="store_false",
                    help="keep a lone inventory-adding quote when the policy wants one side only (the frozen policy's "
                         "own behaviour; the paper run uses this). Default: drop it")
    ap.add_argument("--no-improve", action="store_true",
                    help="never quote inside the spread (bid <= best bid, ask >= best ask); default off")
    ap.add_argument("--kill-file", default="/opt/kalshi/ELECTION_MM_KILL")
    ap.add_argument("--check", action="store_true", help="read-only: authenticate, print balance, resting orders and "
                                                         "positions on the frozen markets, then exit")
    a = ap.parse_args()
    man, tables = load_tables(a.tables)
    if a.check:
        api = Client(signed=True)
        for path, params in (("/portfolio/balance", None), ("/portfolio/orders", {"status": "resting", "limit": 1000}),
                             ("/portfolio/positions", {"limit": 1000, "count_filter": "position"})):
            st, d = api.call("GET", path, params)
            if path == "/portfolio/orders":
                d = {"resting_on_frozen_markets": [o for o in d.get("orders", []) if o.get("ticker") in tables],
                     "resting_elsewhere": sum(o.get("ticker") not in tables for o in d.get("orders", []))}
            elif path == "/portfolio/positions":
                d = {"frozen_markets": [p for p in d.get("market_positions", []) if p.get("ticker") in tables],
                     "elsewhere": sum(p.get("ticker") not in tables for p in d.get("market_positions", []))}
            print(path, "HTTP", st, json.dumps(d))
        return
    if Path(a.kill_file).exists():
        # cleanup only: make sure nothing of ours rests, then exit 0 (no restart loop) -- or 2 if the exchange still
        # shows our orders, so systemd tries again
        print(f"kill file {a.kill_file} exists; cleanup only", flush=True)
        if a.live:
            R = Runner(a, man, tables)
            ok = R.cleanup("kill file at startup")
            R.log("stop" if ok else "shutdown_incomplete", reason="kill file at startup")
            sys.exit(0 if ok else 2)
        sys.exit(0)
    Runner(a, man, tables).run()


if __name__ == "__main__":
    main()
