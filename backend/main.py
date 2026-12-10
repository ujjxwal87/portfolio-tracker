import logging
import os
import threading
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from typing import List, Literal, Optional

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import auth
from db import get_db

load_dotenv()

app = FastAPI(title="Portfolio Tracker API")

_origins = [
    o.strip()
    for o in os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[auth.REFRESH_HEADER],
)


# ── Auth ───────────────────────────────────────────────────────────────────────

class LoginBody(BaseModel):
    username: str
    password: str


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str


class CredentialsBody(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None


def _session_payload(account: dict, token: str) -> dict:
    return {
        "token": token,
        "user": {
            "username": account["username"],
            "role": account["role"],
            "client_id": account["client_id"],
            "name": account["name"],
            "must_change_password": account["must_change_password"],
        },
    }


@app.post("/api/auth/login")
def login(body: LoginBody):
    account = auth.fetch_account(body.username)
    # Same message either way so the response can't be used to enumerate usernames.
    if not account or not auth.verify_password(body.password, account["password_hash"]):
        raise HTTPException(401, "Incorrect username or password")
    auth.touch_last_login(account["id"])
    return _session_payload(account, auth.token_for_account(account))


@app.get("/api/auth/me")
def me(user: auth.CurrentUser = Depends(auth.current_user)):
    account = auth.fetch_account_by_id(user.id)
    if not account:
        raise HTTPException(401, "Account no longer exists")
    return _session_payload(account, "")["user"]


@app.post("/api/auth/change-password")
def change_password(
    body: ChangePasswordBody, user: auth.CurrentUser = Depends(auth.current_user)
):
    account = auth.fetch_account_by_id(user.id)
    if not account or not auth.verify_password(body.current_password, account["password_hash"]):
        raise HTTPException(400, "Current password is incorrect")
    auth.validate_password(body.new_password)
    if auth.verify_password(body.new_password, account["password_hash"]):
        raise HTTPException(400, "New password must be different from the current one")
    auth.set_password(user.id, body.new_password)
    # Changing the password bumps the credential fingerprint, which retires every token issued
    # before it — including this request's. Hand back a fresh one so the caller stays signed in.
    updated = auth.fetch_account_by_id(user.id)
    return {"ok": True, "token": auth.token_for_account(updated)}


@app.post("/api/clients/{client_id}/credentials", status_code=201)
def upsert_client_credentials(
    client_id: str, body: CredentialsBody, user: auth.CurrentUser = Depends(auth.require_admin)
):
    """Create a client's login, or reset the password on an existing one.

    Returns the temporary password in plaintext — the only time it is ever visible.
    """
    auth.assert_owns_client(user, client_id)
    plain = body.password or auth.temp_password()
    auth.validate_password(plain)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name FROM portfolio_tracker.clients WHERE id = %s", (client_id,)
            )
            client = cur.fetchone()
            if not client:
                raise HTTPException(404, "Client not found")
            cur.execute(
                "SELECT id, username FROM portfolio_tracker.app_users WHERE client_id = %s",
                (client_id,),
            )
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """UPDATE portfolio_tracker.app_users
                          SET password_hash = %s, must_change_password = TRUE, updated_at = NOW()
                        WHERE id = %s""",
                    (auth.hash_password(plain), existing[0]),
                )
                username = existing[1]
            else:
                if not body.username:
                    raise HTTPException(400, "Username is required for a new login")
                cur.execute(
                    "SELECT 1 FROM portfolio_tracker.app_users WHERE LOWER(username) = LOWER(%s)",
                    (body.username,),
                )
                if cur.fetchone():
                    raise HTTPException(409, "That username is already taken")
                cur.execute(
                    """INSERT INTO portfolio_tracker.app_users
                           (username, password_hash, role, client_id)
                       VALUES (%s, %s, 'client', %s)""",
                    (body.username, auth.hash_password(plain), client_id),
                )
                username = body.username
    return {"username": username, "temporary_password": plain, "reset": bool(existing)}


# ── Guest demo slice ───────────────────────────────────────────────────────────

# Three real books shown to prospects under invented names. Real identities never leave the
# server: names are swapped and contact columns are blanked before anything is returned.
GUEST_CLIENTS = {
    "Om Gunjal": "Guest A",
    "Sohil Monpara": "Guest B",
    "Deepmala Chhajer": "Guest C",
}


def guest_client_map() -> dict:
    """{client_id: display label} for the demo clients that actually exist."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name FROM portfolio_tracker.clients WHERE name = ANY(%s)",
                (list(GUEST_CLIENTS),),
            )
            return {str(cid): GUEST_CLIENTS[name] for cid, name in cur.fetchall()}


# ── Pydantic models ────────────────────────────────────────────────────────────

class ClientCreate(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    joining_date: Optional[date] = None
    # Extra benchmarks beyond Nifty 50, which every client always gets.
    benchmark_keys: Optional[list[str]] = None
    # House money (ours, not a client's) — kept out of the all-clients dashboard aggregate.
    is_own_money: bool = False


class TradeCreate(BaseModel):
    client_id: str
    stock_symbol: str
    type: str  # BUY | SELL
    quantity: int
    price: float
    date: date
    notes: Optional[str] = None
    # Set on the BUY leg only; a SELL inherits from the lot it closes, so its value is never read.
    kind: Literal["trade", "investment"] = "trade"
    # Set on the BUY leg only. NULL = use the symbol's level (stock_levels) as before.
    stop_loss: Optional[float] = None


class TradeKind(BaseModel):
    kind: Literal["trade", "investment"]


class TradeCapital(BaseModel):
    # None clears it — the ledger anchor moves back to whichever earlier row still has one set.
    capital: Optional[float] = None


class TradeStop(BaseModel):
    # None clears this buy's own stop, so it falls back to the symbol's shared level.
    stop_loss: Optional[float] = None


class TradeKindBulk(BaseModel):
    ids: List[str]
    kind: Literal["trade", "investment"]


# ── Clients ────────────────────────────────────────────────────────────────────

@app.get("/api/clients")
def list_clients(user: auth.CurrentUser = Depends(auth.current_user)):
    cols = ("SELECT id, name, phone, email, joining_date, cash_balance, benchmark_keys, "
            "is_own_money, created_at, updated_at, trades_synced_at FROM portfolio_tracker.clients ")
    if user.is_guest:
        labels = guest_client_map()
        with get_db() as conn:
            with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
                cur.execute(cols + "WHERE id = ANY(%s::uuid[])", (list(labels),))
                rows = cur.fetchall()
        # Swap in the alias and drop every contact field — a prospect sees performance, not people.
        for r in rows:
            r["name"] = labels[str(r["id"])]
            # Contact details stay hidden; the joining date is kept — it is the track-record
            # length a prospect is being shown, and it identifies nobody on its own.
            r["phone"] = r["email"] = None
        return sorted(rows, key=lambda r: r["name"])

    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            if user.is_admin:
                # An admin's own book only. The two advisors are peers, not a hierarchy.
                cur.execute(cols + "WHERE owner_id = %s ORDER BY created_at DESC", (user.id,))
            else:
                cur.execute(cols + "WHERE id = %s", (user.client_id,))
            return cur.fetchall()


@app.post("/api/clients", status_code=201)
def create_client(body: ClientCreate, user: auth.CurrentUser = Depends(auth.require_admin)):
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO portfolio_tracker.clients (name, phone, email, joining_date, is_own_money, owner_id, benchmark_keys) "
                "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, '{}')) RETURNING id, name, phone, email, joining_date, "
                "         cash_balance, benchmark_keys, is_own_money, created_at, updated_at, trades_synced_at",
                (body.name, body.phone, body.email, body.joining_date, body.is_own_money, user.id,
                 _valid_benchmarks(body.benchmark_keys)),
            )
            return cur.fetchone()


@app.put("/api/clients/{client_id}")
def update_client(client_id: str, body: ClientCreate,
                  user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, client_id)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE portfolio_tracker.clients "
                "SET name=%s, phone=%s, email=%s, joining_date=%s, is_own_money=%s, "
                "    benchmark_keys=COALESCE(%s, benchmark_keys), updated_at=NOW() "
                "WHERE id=%s RETURNING id, name, phone, email, joining_date, cash_balance, benchmark_keys, "
                "         is_own_money, created_at, updated_at, trades_synced_at",
                (body.name, body.phone, body.email, body.joining_date, body.is_own_money,
                 _valid_benchmarks(body.benchmark_keys), client_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Client not found")
            return row


@app.delete("/api/clients/{client_id}", status_code=204)
def delete_client(client_id: str, user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, client_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM portfolio_tracker.clients WHERE id=%s", (client_id,)
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Client not found")


# ── Trades ─────────────────────────────────────────────────────────────────────

@app.get("/api/trades")
def list_trades(user: auth.CurrentUser = Depends(auth.current_user)):
    labels = guest_client_map() if user.is_guest else {}
    if user.is_admin:
        where, params = "WHERE c.owner_id = %s ", (user.id,)
    elif user.is_guest:
        where, params = "WHERE t.client_id = ANY(%s::uuid[]) ", (list(labels),)
    else:
        where, params = "WHERE t.client_id = %s ", (user.client_id,)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT t.id, t.client_id, c.name AS client_name,
                       t.stock_symbol, t.type, t.quantity, t.price,
                       t.date, t.notes, t.kind, t.capital, t.stop_loss, t.broker, t.charges, t.created_at, t.updated_at
                FROM portfolio_tracker.trades t
                JOIN portfolio_tracker.clients c ON t.client_id = c.id
                """ + where + "ORDER BY t.date ASC, t.created_at ASC",
                params,
            )
            rows = cur.fetchall()
    if labels:
        for r in rows:
            r["client_name"] = labels[str(r["client_id"])]
            r["notes"] = None  # notes are advisor shorthand, sometimes naming the person
    return rows


def _trade_client_id(trade_id: str) -> Optional[str]:
    """The client a trade belongs to, so ownership can be checked before touching it."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT client_id FROM portfolio_tracker.trades WHERE id=%s", (trade_id,))
            row = cur.fetchone()
            return str(row[0]) if row else None


@app.post("/api/trades", status_code=201)
def create_trade(body: TradeCreate, user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, body.client_id)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO portfolio_tracker.trades
                    (client_id, stock_symbol, type, quantity, price, date, notes, kind, stop_loss)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    body.client_id,
                    body.stock_symbol.upper(),
                    body.type,
                    body.quantity,
                    body.price,
                    body.date,
                    body.notes,
                    body.kind,
                    body.stop_loss if body.type == "BUY" else None,
                ),
            )
            new_id = cur.fetchone()["id"]
            cur.execute(
                """
                SELECT t.id, t.client_id, c.name AS client_name,
                       t.stock_symbol, t.type, t.quantity, t.price,
                       t.date, t.notes, t.kind, t.capital, t.stop_loss, t.broker, t.charges, t.created_at, t.updated_at
                FROM portfolio_tracker.trades t
                JOIN portfolio_tracker.clients c ON t.client_id = c.id
                WHERE t.id = %s
                """,
                (new_id,),
            )
            return cur.fetchone()


@app.put("/api/trades/{trade_id}")
def update_trade(trade_id: str, body: TradeCreate,
                 user: auth.CurrentUser = Depends(auth.require_admin)):
    # Both ends: the client it currently sits under, and the one it is being moved to.
    auth.assert_owns_client(user, _trade_client_id(trade_id))
    auth.assert_owns_client(user, body.client_id)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE portfolio_tracker.trades
                SET client_id=%s, stock_symbol=%s, type=%s, quantity=%s,
                    price=%s, date=%s, notes=%s, kind=%s, stop_loss=%s, updated_at=NOW(),
                    -- Statement charges belong to the trade as billed; once what was traded
                    -- changes they are stale, so fall back to the app's estimate (NULL).
                    charges = CASE WHEN (stock_symbol, type, quantity, price, date)
                                        IS NOT DISTINCT FROM (%s, %s, %s, %s::numeric, %s::date)
                                   THEN charges END
                WHERE id=%s
                RETURNING id
                """,
                (
                    body.client_id,
                    body.stock_symbol.upper(),
                    body.type,
                    body.quantity,
                    body.price,
                    body.date,
                    body.notes,
                    body.kind,
                    body.stop_loss if body.type == "BUY" else None,
                    body.stock_symbol.upper(), body.type, body.quantity, body.price, body.date,
                    trade_id,
                ),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Trade not found")
            cur.execute(
                """
                SELECT t.id, t.client_id, c.name AS client_name,
                       t.stock_symbol, t.type, t.quantity, t.price,
                       t.date, t.notes, t.kind, t.capital, t.stop_loss, t.broker, t.charges, t.created_at, t.updated_at
                FROM portfolio_tracker.trades t
                JOIN portfolio_tracker.clients c ON t.client_id = c.id
                WHERE t.id = %s
                """,
                (row["id"],),
            )
            return cur.fetchone()


@app.patch("/api/trades/kind")
def set_trade_kind_bulk(body: TradeKindBulk,
                        user: auth.CurrentUser = Depends(auth.require_admin)):
    if not body.ids:
        return {"updated": 0, "kind": body.kind}
    with get_db() as conn:
        with conn.cursor() as cur:
            # Every client touched must be one this admin owns — checked before anything is written.
            cur.execute(
                "SELECT DISTINCT client_id FROM portfolio_tracker.trades WHERE id = ANY(%s::uuid[])",
                (body.ids,),
            )
            owners = [str(r[0]) for r in cur.fetchall()]
            if not owners:
                raise HTTPException(status_code=404, detail="No such trades")
            for client_id in owners:
                auth.assert_owns_client(user, client_id)
            cur.execute(
                """UPDATE portfolio_tracker.trades SET kind=%s, updated_at=NOW()
                   WHERE id = ANY(%s::uuid[]) AND type = 'BUY'""",
                (body.kind, body.ids),
            )
            return {"updated": cur.rowcount, "kind": body.kind}


@app.patch("/api/trades/{trade_id}/kind")
def set_trade_kind(trade_id: str, body: TradeKind,
                   user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, _trade_client_id(trade_id))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE portfolio_tracker.trades SET kind=%s, updated_at=NOW() WHERE id=%s RETURNING id",
                (body.kind, trade_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Trade not found")
    return {"id": trade_id, "kind": body.kind}


@app.patch("/api/trades/{trade_id}/stop-loss")
def set_trade_stop_loss(trade_id: str, body: TradeStop,
                        user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, _trade_client_id(trade_id))
    if body.stop_loss is not None and body.stop_loss <= 0:
        raise HTTPException(400, "Stop-loss must be positive")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE portfolio_tracker.trades SET stop_loss=%s, updated_at=NOW() "
                "WHERE id=%s AND type='BUY' RETURNING id",
                (body.stop_loss, trade_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Buy trade not found")
    return {"id": trade_id, "stop_loss": body.stop_loss}


@app.patch("/api/trades/{trade_id}/capital")
def set_trade_capital(trade_id: str, body: TradeCapital,
                      user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, _trade_client_id(trade_id))
    if body.capital is not None and body.capital < 0:
        raise HTTPException(400, "Capital can't be negative")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE portfolio_tracker.trades SET capital=%s, updated_at=NOW() WHERE id=%s RETURNING id",
                (body.capital, trade_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Trade not found")
    return {"id": trade_id, "capital": body.capital}


@app.delete("/api/trades/{trade_id}", status_code=204)
def delete_trade(trade_id: str, user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, _trade_client_id(trade_id))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM portfolio_tracker.trades WHERE id=%s", (trade_id,)
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Trade not found")


# ── Capital adjustments (lumpsum moves into/out of the risk-capital ledger) ─────────────────────

class CapitalAdjustmentCreate(BaseModel):
    client_id: str
    date: date
    amount: float
    notes: Optional[str] = None


@app.get("/api/capital-adjustments")
def list_capital_adjustments(user: auth.CurrentUser = Depends(auth.current_user)):
    if user.is_guest:
        return []  # a prospect's demo book carries no capital ledger
    if user.is_admin:
        where, params = "WHERE c.owner_id = %s ", (user.id,)
    else:
        where, params = "WHERE a.client_id = %s ", (user.client_id,)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT a.id, a.client_id, c.name AS client_name, a.date, a.amount, a.notes, a.created_at
                FROM portfolio_tracker.capital_adjustments a
                JOIN portfolio_tracker.clients c ON a.client_id = c.id
                """ + where + "ORDER BY a.date ASC, a.created_at ASC",
                params,
            )
            return cur.fetchall()


@app.post("/api/capital-adjustments", status_code=201)
def create_capital_adjustment(body: CapitalAdjustmentCreate,
                              user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, body.client_id)
    if body.amount == 0:
        raise HTTPException(400, "Amount can't be zero")
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO portfolio_tracker.capital_adjustments (client_id, date, amount, notes)
                VALUES (%s, %s, %s, %s)
                RETURNING id, client_id, date, amount, notes, created_at
                """,
                (body.client_id, body.date, body.amount, body.notes),
            )
            row = cur.fetchone()
            cur.execute("SELECT name FROM portfolio_tracker.clients WHERE id=%s", (body.client_id,))
            row["client_name"] = cur.fetchone()["name"]
            return row


@app.delete("/api/capital-adjustments/{adjustment_id}", status_code=204)
def delete_capital_adjustment(adjustment_id: str, user: auth.CurrentUser = Depends(auth.require_admin)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT client_id FROM portfolio_tracker.capital_adjustments WHERE id=%s", (adjustment_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Adjustment not found")
            auth.assert_owns_client(user, str(row[0]))
            cur.execute("DELETE FROM portfolio_tracker.capital_adjustments WHERE id=%s", (adjustment_id,))


_YF_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def _fetch_one_price(sym: str, retries: int = 2):
    # Yahoo throttles bursts of 30+ concurrent unauthenticated requests (exactly what a
    # full-book page load sends), so a lone failed attempt does not mean the symbol is bad.
    # A 404 is the exception: that symbol is not on the NSE, so retrying is pointless and the
    # BSE suffix earns one shot — NSE India itself is BSE-only, it cannot list on itself.
    last_err = None
    for suffix in (".NS", ".BO"):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}{suffix}"
        wrong_exchange = False
        for attempt in range(retries + 1):
            try:
                r = requests.get(url, headers=_YF_HEADERS, timeout=8)
                if r.status_code == 404:
                    wrong_exchange = True
                    last_err = requests.HTTPError(f"404 for {sym}{suffix}")
                    break
                r.raise_for_status()
                price = r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"]
                return sym, round(float(price), 2)
            except Exception as e:
                last_err = e
                if attempt < retries:
                    time.sleep(0.4 * (attempt + 1))
        if not wrong_exchange:
            break
    raise last_err


# ── Live prices (Yahoo Finance v8 chart API — free, no key needed) ─────────────

# Quotes are the slowest thing on a page load (100+ Yahoo fetches). They only move during market
# hours and every client shares the same symbols, so a short TTL makes reloads near-instant
# without ever showing a stale-looking price.
_PRICE_TTL = float(os.getenv("PRICE_CACHE_TTL", 90))
_price_cache: dict = {}
_price_cache_at: float = 0.0
_price_lock = threading.Lock()


def _warm_price_cache():
    """Populate quotes in the background at boot, so the first person to sign in doesn't wait
    for 100+ Yahoo fetches. Failures are silent — the endpoint just fetches on demand."""
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT stock_symbol FROM portfolio_tracker.trades")
                syms = [r[0].strip().upper() for r in cur.fetchall()]
        if not syms:
            return
        got = {}
        with ThreadPoolExecutor(max_workers=min(32, len(syms))) as ex:
            for fut in as_completed([ex.submit(_fetch_one_price, x) for x in syms]):
                try:
                    sym, price = fut.result()
                    got[sym] = price
                except Exception:
                    pass
        if got:
            global _price_cache, _price_cache_at
            with _price_lock:
                _price_cache.update(got)
                _price_cache_at = time.time()
            logger.info(f"Price cache warmed with {len(got)} symbols")
    except Exception as e:
        logger.warning(f"Price cache warm failed: {e}")


@app.on_event("startup")
def _on_startup():
    threading.Thread(target=_warm_price_cache, daemon=True).start()


@app.get("/api/prices")
def get_prices(symbols: Optional[str] = None, force: bool = False,
               _: auth.CurrentUser = Depends(auth.current_user)):
    """Omit `symbols` to price every stock currently in the trades table.

    The frontend uses that on first load so the price fetch can run in parallel with
    /clients and /trades instead of waiting for the symbol list to come back.
    """
    if symbols is None:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT stock_symbol FROM portfolio_tracker.trades")
                symbol_list = [r[0].strip().upper() for r in cur.fetchall()]
    else:
        symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    # An explicit Refresh must always go to the market. The cache exists to make page LOADS fast;
    # serving it to someone who just clicked "refresh" makes the button look broken.
    global _price_cache, _price_cache_at
    with _price_lock:
        fresh = (not force) and (time.time() - _price_cache_at) < _PRICE_TTL
        cached = {s: _price_cache[s] for s in symbol_list if s in _price_cache} if fresh else {}
    if cached and len(cached) == len(symbol_list):
        return cached

    prices = {}
    with ThreadPoolExecutor(max_workers=min(32, max(4, len(symbol_list)))) as ex:
        futures = {ex.submit(_fetch_one_price, s): s for s in symbol_list}
        for future in as_completed(futures):
            try:
                sym, price = future.result()
                prices[sym] = price
            except Exception as e:
                logger.warning(f"Price fetch failed for {futures[future]}: {e}")
    if prices:
        with _price_lock:
            _price_cache.update(prices)
            _price_cache_at = time.time()
    # A symbol that failed even after retries falls back to whatever price is still sitting in
    # the cache, however stale — a slightly-old real price beats reporting the holding as worth
    # zero, which is what silently omitting it here used to do to the P&L totals.
    missing = [s for s in symbol_list if s not in prices]
    if missing:
        with _price_lock:
            for s in missing:
                if s in _price_cache:
                    prices[s] = _price_cache[s]
        still_missing = [s for s in symbol_list if s not in prices]
        if still_missing:
            logger.warning(f"No price at all (fresh or stale) for: {still_missing}")
    return prices


# ── Monthly first-trading-day prices for portfolio stocks ──────────────────────

# Splits Yahoo's history misses: closes before the ex-date are still pre-split, while the trades
# (from the broker) are already adjusted. Without this, Groww's silver/gold ETFs look ~10x higher on
# 30 Jan 2026 and the charts show a fake ₹1.47L January gain. {symbol: [(ex_date ISO, ratio)]}
_MISSED_SPLITS = {
    "GROWWSLVR": [("2026-02-02", 10)],
    "GROWWGOLD": [("2026-02-02", 10)],
}


def _split_adjust(sym: str, day_iso: str, close: float) -> float:
    for ex_date, ratio in _MISSED_SPLITS.get(sym, []):
        if day_iso < ex_date:
            close = close / ratio
    return round(close, 2)


@app.get("/api/prices/monthly")
def get_monthly_prices(symbols: str, _: auth.CurrentUser = Depends(auth.current_user)):
    """Returns the closing price on the first trading day of each month from Jan 2026."""
    symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    end   = int(datetime.now(tz=timezone.utc).timestamp())

    def fetch_monthly(sym: str):
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}.NS",
            params={"period1": start, "period2": end, "interval": "1d"},
            headers=_YF_HEADERS,
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()["chart"]["result"][0]
        timestamps = data.get("timestamp", [])
        closes = data["indicators"]["quote"][0].get("close", [])
        daily = {
            datetime.utcfromtimestamp(ts).date(): _split_adjust(sym, datetime.utcfromtimestamp(ts).date().isoformat(), float(c))
            for ts, c in zip(timestamps, closes) if c is not None
        }
        monthly = {}
        year, month = 2026, 1
        now_date = datetime.now(tz=timezone.utc).date()
        while date(year, month, 1) <= now_date:
            label = datetime(year, month, 1).strftime("%b %y")
            for day in range(1, 8):
                try:
                    d = date(year, month, day)
                    if d in daily:
                        monthly[label] = daily[d]
                        break
                except ValueError:
                    break
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return sym, monthly

    result = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(fetch_monthly, s): s for s in symbol_list}
        for f in as_completed(futures):
            try:
                sym, monthly = f.result()
                result[sym] = monthly
            except Exception as e:
                logger.warning(f"Monthly price fetch failed for {futures[f]}: {e}")
    return result


# ── Daily price history (for period-boundary unrealized valuation) ─────────────

@app.get("/api/prices/history")
def get_price_history(symbols: str, start: str = "2026-01-01", _: auth.CurrentUser = Depends(auth.current_user)):
    """Returns daily closing prices per symbol: {sym: {'YYYY-MM-DD': close}}."""
    symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    try:
        start_dt = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    except ValueError:
        start_dt = datetime(2026, 1, 1, tzinfo=timezone.utc)
    p1 = int(start_dt.timestamp())
    p2 = int(datetime.now(tz=timezone.utc).timestamp())

    def fetch(sym: str):
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}.NS",
            params={"period1": p1, "period2": p2, "interval": "1d"},
            headers=_YF_HEADERS,
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()["chart"]["result"][0]
        timestamps = data.get("timestamp", [])
        closes = data["indicators"]["quote"][0].get("close", [])
        daily = {
            datetime.utcfromtimestamp(ts).date().isoformat(): _split_adjust(sym, datetime.utcfromtimestamp(ts).date().isoformat(), float(c))
            for ts, c in zip(timestamps, closes) if c is not None
        }
        return sym, daily

    result = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(fetch, s): s for s in symbol_list}
        for f in as_completed(futures):
            try:
                sym, daily = f.result()
                result[sym] = daily
            except Exception as e:
                logger.warning(f"History fetch failed for {futures[f]}: {e}")
    return result


# ── Nifty 50 monthly data (Yahoo Finance — from Jan 2026) ──────────────────────

@app.get("/api/nifty")
def get_nifty(_: auth.CurrentUser = Depends(auth.current_user)):
    start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    end   = int(datetime.now(tz=timezone.utc).timestamp())
    r = requests.get(
        "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI",
        params={"period1": start, "period2": end, "interval": "1mo"},
        headers=_YF_HEADERS,
        timeout=10,
    )
    r.raise_for_status()
    data = r.json()["chart"]["result"][0]
    timestamps = data.get("timestamp", [])
    closes = data["indicators"]["quote"][0].get("close", [])
    result = []
    for ts, close in zip(timestamps, closes):
        if close is not None:
            dt = datetime.utcfromtimestamp(ts)
            if dt.year >= 2026:
                result.append({"month": dt.strftime("%b %y"), "value": round(close, 2)})
    return result


# ── Cash flows + money-weighted Nifty benchmark ────────────────────────────────

class CashFlowCreate(BaseModel):
    client_id: str
    date: date
    amount: float  # positive = deposit, negative = withdrawal
    broker: Optional[str] = None
    ref_id: Optional[str] = None
    notes: Optional[str] = None


@app.get("/api/cash-flows")
def list_cash_flows(client_id: Optional[str] = None, user: auth.CurrentUser = Depends(auth.current_user)):
    guest_ids = list(guest_client_map()) if user.is_guest else None
    client_id = auth.scope_client_id(user, client_id, guest_ids)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            if client_id:
                cur.execute(
                    "SELECT * FROM portfolio_tracker.cash_flows WHERE client_id=%s ORDER BY date",
                    (client_id,),
                )
            elif guest_ids is not None:
                cur.execute(
                    "SELECT * FROM portfolio_tracker.cash_flows WHERE client_id = ANY(%s::uuid[]) ORDER BY date",
                    (guest_ids,),
                )
            else:
                # Admin, no client named: their own book, not everyone's.
                cur.execute(
                    "SELECT f.* FROM portfolio_tracker.cash_flows f "
                    "JOIN portfolio_tracker.clients c ON c.id = f.client_id "
                    "WHERE c.owner_id = %s ORDER BY f.date", (user.id,))
            return cur.fetchall()


@app.post("/api/cash-flows", status_code=201)
def create_cash_flow(body: CashFlowCreate, user: auth.CurrentUser = Depends(auth.require_admin)):
    auth.assert_owns_client(user, body.client_id)
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO portfolio_tracker.cash_flows (client_id,date,amount,broker,ref_id,notes) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
                (body.client_id, body.date, body.amount, body.broker, body.ref_id, body.notes),
            )
            return cur.fetchone()


@app.delete("/api/cash-flows/{flow_id}", status_code=204)
def delete_cash_flow(flow_id: str, user: auth.CurrentUser = Depends(auth.require_admin)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM portfolio_tracker.cash_flows f USING portfolio_tracker.clients c "
                "WHERE f.id=%s AND c.id = f.client_id AND c.owner_id = %s", (flow_id, user.id))
            if cur.rowcount == 0:
                raise HTTPException(404, "Cash flow not found")
    return None


# ── Stop-loss / target levels (per symbol) ─────────────────────────────────────
# Typed in rather than fetched: these live as chart drawings on Dhan, which no API exposes. One
# row per symbol — the level is a price, and the same idea runs in every client's account.

class LevelBody(BaseModel):
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    notes: Optional[str] = None
    # None = the shared level every client holding this symbol gets. Set it to override for one
    # client only; their row wins over the shared one.
    client_id: Optional[str] = None


@app.get("/api/levels")
def list_levels(user: auth.CurrentUser = Depends(auth.current_user)):
    """Admins see every row. A client sees the shared levels plus their OWN overrides only —
    another client's override is none of their business, and the UI resolves the same either way."""
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            if user.is_admin:
                # This admin's shared rows, plus overrides on clients they own.
                cur.execute("SELECT s.* FROM portfolio_tracker.stock_levels s "
                            "LEFT JOIN portfolio_tracker.clients c ON c.id = s.client_id "
                            "WHERE (s.client_id IS NULL AND s.owner_id = %s) "
                            "   OR c.owner_id = %s "
                            "ORDER BY s.stock_symbol, s.client_id NULLS FIRST",
                            (user.id, user.id))
            else:
                cur.execute("SELECT * FROM portfolio_tracker.stock_levels "
                            "WHERE client_id IS NULL OR client_id=%s "
                            "ORDER BY stock_symbol, client_id NULLS FIRST",
                            (user.client_id,))
            return cur.fetchall()


@app.put("/api/levels/{symbol}")
def upsert_level(symbol: str, body: LevelBody,
                 user: auth.CurrentUser = Depends(auth.require_admin)):
    if body.client_id:
        auth.assert_owns_client(user, body.client_id)
    symbol = (symbol or "").strip().upper()
    if not symbol:
        raise HTTPException(400, "Symbol is required")
    if body.stop_loss is None and body.target is None:
        raise HTTPException(400, "Give a stop loss, a target, or both")
    for label, value in (("Stop loss", body.stop_loss), ("Target", body.target)):
        if value is not None and value <= 0:
            raise HTTPException(400, f"{label} must be greater than zero")
    # Long book only, so a target under the stop is a slip worth rejecting by name rather than
    # letting the CHECK constraint surface as a 500.
    if body.stop_loss is not None and body.target is not None and body.target <= body.stop_loss:
        raise HTTPException(400, "Target must be above the stop loss")
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            # Two upsert targets because the uniqueness is split across two partial indexes: the
            # shared row (client_id IS NULL) and a client's override.
            if body.client_id:
                cur.execute(
                    "INSERT INTO portfolio_tracker.stock_levels "
                    "(stock_symbol,stop_loss,target,notes,client_id) VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (client_id, stock_symbol) WHERE client_id IS NOT NULL "
                    "DO UPDATE SET stop_loss=EXCLUDED.stop_loss, target=EXCLUDED.target, "
                    "notes=EXCLUDED.notes, updated_at=NOW() RETURNING *",
                    (symbol, body.stop_loss, body.target, body.notes, body.client_id),
                )
            else:
                cur.execute(
                    "INSERT INTO portfolio_tracker.stock_levels "
                    "(stock_symbol,stop_loss,target,notes,owner_id) VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (owner_id, stock_symbol) WHERE client_id IS NULL "
                    "DO UPDATE SET stop_loss=EXCLUDED.stop_loss, target=EXCLUDED.target, "
                    "notes=EXCLUDED.notes, updated_at=NOW() RETURNING *",
                    (symbol, body.stop_loss, body.target, body.notes, user.id),
                )
            return cur.fetchone()


@app.delete("/api/levels/{symbol}", status_code=204)
def delete_level(symbol: str, client_id: Optional[str] = None,
                 user: auth.CurrentUser = Depends(auth.require_admin)):
    """No client_id clears the shared level; with one, clears just that client's override so they
    fall back to the shared level."""
    with get_db() as conn:
        with conn.cursor() as cur:
            if client_id:
                auth.assert_owns_client(user, client_id)
                cur.execute("DELETE FROM portfolio_tracker.stock_levels "
                            "WHERE stock_symbol=%s AND client_id=%s",
                            ((symbol or "").strip().upper(), client_id))
            else:
                cur.execute("DELETE FROM portfolio_tracker.stock_levels "
                            "WHERE stock_symbol=%s AND client_id IS NULL AND owner_id=%s",
                            ((symbol or "").strip().upper(), user.id))
            if cur.rowcount == 0:
                raise HTTPException(404, "No levels set for that symbol")
    return None


INDEXES = {
    "nifty50": ("^NSEI", "Nifty 50"),
    "sensex": ("^BSESN", "BSE Sensex"),
    "midcap150": ("NIFTYMIDCAP150.NS", "Nifty Midcap 150"),
    "smallcap250": ("NIFTYSMLCAP250.NS", "Nifty Smallcap 250"),
}

# Broad-market indices every client sees. The cap-tier ones are an advisor's attribution tool —
# they answer "is this alpha or just small-cap beta", which is not a client-facing question.
CLIENT_INDEXES = ("nifty50", "sensex")

# A blended benchmark: each deposit is split across cap tiers instead of going wholly into one
# index. Same money-weighted rule per sleeve, so a deposit still buys units at ITS OWN day's
# close. Admin-only for now — it is not part of what clients are shown.
BLEND_KEY = "blend403030"
BLEND_LABEL = "40/30/30 Blend"
BLEND_WEIGHTS = {"smallcap250": 0.40, "midcap150": 0.30, "nifty50": 0.30}


def _valid_benchmarks(keys):
    """Keep only keys we can actually price, and never store nifty50 — it is implicit."""
    if keys is None:
        return None
    allowed = set(INDEXES) | {BLEND_KEY}
    return [k for k in dict.fromkeys(keys) if k in allowed and k != "nifty50"]


def _index_daily(symbol: str = "^NSEI", start: str = "2026-01-01"):
    s = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    e = int(datetime.now(tz=timezone.utc).timestamp())
    r = requests.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(symbol)}",
        params={"period1": s, "period2": e, "interval": "1d"},
        headers=_YF_HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    d = r.json()["chart"]["result"][0]
    out = {}
    for ts, close in zip(d.get("timestamp", []), d["indicators"]["quote"][0].get("close", [])):
        if close is not None:
            out[datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")] = round(close, 2)
    return dict(sorted(out.items()))


def _nifty_daily(start: str = "2026-01-01"):
    return _index_daily("^NSEI", start)


@app.get("/api/nifty/daily")
def get_nifty_daily(start: str = "2026-01-01", _: auth.CurrentUser = Depends(auth.current_user)):
    return _nifty_daily(start)


def _level_on_or_after(series, day):
    """Money added on a holiday can only be invested on the next trading day."""
    for d in series:
        if d >= day:
            return d, series[d]
    return None, None


def _xirr(flows):
    if len(flows) < 2:
        return None
    d0 = min(f[0] for f in flows)
    def npv(rate):
        return sum(a / (1.0 + rate) ** ((d - d0).days / 365.0) for d, a in flows)
    lo, hi = -0.9999, 100.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(300):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return round((lo + hi) / 2 * 100, 2)


@app.get("/api/benchmark")
def get_benchmark(client_id: str, portfolio_value: Optional[float] = None, user: auth.CurrentUser = Depends(auth.current_user)):
    client_id = auth.scope_client_id(user, client_id, list(guest_client_map()) if user.is_guest else None)
    """What the client's own deposits would be worth had each gone into Nifty 50 that day."""
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT date, amount FROM portfolio_tracker.cash_flows WHERE client_id=%s ORDER BY date",
                (client_id,),
            )
            flows = cur.fetchall()
    if not flows:
        raise HTTPException(400, "No cash flows recorded for this client")

    start = min(f["date"] for f in flows).strftime("%Y-%m-%d")
    net_invested = sum(float(f["amount"]) for f in flows)
    # High-water mark of capital actually staked. Withdrawing profit shrinks net_invested, which
    # inflates any return measured against it; the peak is what the client really put at risk.
    _run = 0.0
    peak_invested = 0.0
    for f in flows:
        _run += float(f["amount"])
        peak_invested = max(peak_invested, _run)
    xirr_flows = [(f["date"], -float(f["amount"])) for f in flows]

    # Hidden on the server, not just in the UI — a client cannot reach benchmarks they were not
    # given by calling the API directly. Admins see everything; a client sees Nifty 50 (always)
    # plus whatever benchmark_keys their record carries.
    if user.is_admin:
        wanted = INDEXES
        blend_wanted = True
    else:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT benchmark_keys FROM portfolio_tracker.clients WHERE id=%s", (client_id,))
                row = cur.fetchone()
        extra = set(row[0] or []) if row else set()
        blend_wanted = BLEND_KEY in extra
        # CLIENT_INDEXES is the floor every client keeps (Nifty 50 + Sensex); benchmark_keys only
        # ever ADDS. Making Nifty the sole constant would have quietly removed Sensex from views
        # that have always shown it.
        keys = list(CLIENT_INDEXES) + [k for k in extra if k in INDEXES and k not in CLIENT_INDEXES]
        # The blend is computed from its sleeves, so they must be priced even when not shown.
        needed = set(keys) | (set(BLEND_WEIGHTS) if blend_wanted else set())
        wanted = {k: INDEXES[k] for k in INDEXES if k in needed}
        shown = set(keys)

    indices, legs, latest_day = {}, [], None
    series_by_key, level_now = {}, {}
    for key, (symbol, label) in wanted.items():
        try:
            series = _index_daily(symbol, start)
        except Exception:
            continue
        if not series:
            continue
        day_i, level_i = list(series.items())[-1]
        series_by_key[key], level_now[key] = series, level_i
        units = 0.0
        for f in flows:
            day = f["date"].strftime("%Y-%m-%d")
            used_day, level = _level_on_or_after(series, day)
            if level is None:
                continue
            amt = float(f["amount"])
            units += amt / level
            if key == "nifty50":
                legs.append({
                    "date": day, "amount": amt, "priced_on": used_day,
                    "nifty_level": level, "units": round(amt / level, 6),
                    "deferred": used_day != day,
                })
        value = round(units * level_i, 2)
        end_i = datetime.strptime(day_i, "%Y-%m-%d").date()
        indices[key] = {
            "label": label, "as_of": day_i, "level_now": level_i,
            "value": value,
            "gain": round(value - net_invested, 2),
            "return_pct": round((value - net_invested) / net_invested * 100, 2) if net_invested else None,
            "xirr_pct": _xirr(xirr_flows + [(end_i, value)]),
        }
        if key == "nifty50":
            latest_day = day_i

    # Blend the sleeves once every component index has been priced.
    if blend_wanted and all(k in series_by_key for k in BLEND_WEIGHTS):
        blend_units = {k: 0.0 for k in BLEND_WEIGHTS}
        for f in flows:
            day = f["date"].strftime("%Y-%m-%d")
            amt = float(f["amount"])
            for k, w in BLEND_WEIGHTS.items():
                _, level = _level_on_or_after(series_by_key[k], day)
                if level:
                    blend_units[k] += (amt * w) / level
        b_value = round(sum(blend_units[k] * level_now[k] for k in BLEND_WEIGHTS), 2)
        b_day = max(indices[k]["as_of"] for k in BLEND_WEIGHTS)
        indices[BLEND_KEY] = {
            "label": BLEND_LABEL, "as_of": b_day, "level_now": None,
            "weights": {k: round(w * 100) for k, w in BLEND_WEIGHTS.items()},
            "value": b_value,
            "gain": round(b_value - net_invested, 2),
            "return_pct": round((b_value - net_invested) / net_invested * 100, 2) if net_invested else None,
            "xirr_pct": _xirr(xirr_flows + [(datetime.strptime(b_day, "%Y-%m-%d").date(), b_value)]),
        }

    if not user.is_admin:
        keep = shown | ({BLEND_KEY} if blend_wanted else set())
        indices = {k: v for k, v in indices.items() if k in keep}

    if "nifty50" not in indices:
        raise HTTPException(502, "Index data unavailable")
    n50 = indices["nifty50"]
    latest_level = n50["level_now"]
    bench_value = n50["value"]
    end = datetime.strptime(latest_day, "%Y-%m-%d").date()

    result = {
        "client_id": client_id,
        "net_invested": round(net_invested, 2),
        "peak_invested": round(peak_invested, 2),
        "as_of": latest_day,
        "nifty_now": latest_level,
        "benchmark_value": bench_value,
        "benchmark_gain": n50["gain"],
        "benchmark_return_pct": n50["return_pct"],
        "benchmark_xirr_pct": n50["xirr_pct"],
        "indices": indices,
        "legs": legs,
    }
    if portfolio_value is not None:
        result["portfolio_value"] = round(portfolio_value, 2)
        result["portfolio_gain"] = round(portfolio_value - net_invested, 2)
        result["portfolio_return_pct"] = (
            round((portfolio_value - net_invested) / net_invested * 100, 2) if net_invested else None
        )
        result["portfolio_return_pct_peak"] = (
            round((portfolio_value - net_invested) / peak_invested * 100, 2) if peak_invested else None
        )
        result["portfolio_xirr_pct"] = _xirr(xirr_flows + [(end, portfolio_value)])
        if result["portfolio_return_pct"] is not None and result["benchmark_return_pct"] is not None:
            result["alpha_pct_pp"] = round(result["portfolio_return_pct"] - result["benchmark_return_pct"], 2)
        if result["portfolio_xirr_pct"] is not None and result["benchmark_xirr_pct"] is not None:
            result["alpha_xirr_pp"] = round(result["portfolio_xirr_pct"] - result["benchmark_xirr_pct"], 2)
        for ix in result["indices"].values():
            if ix["return_pct"] is not None and result["portfolio_return_pct"] is not None:
                ix["alpha_pct_pp"] = round(result["portfolio_return_pct"] - ix["return_pct"], 2)
            if ix["xirr_pct"] is not None and result["portfolio_xirr_pct"] is not None:
                ix["alpha_xirr_pp"] = round(result["portfolio_xirr_pct"] - ix["xirr_pct"], 2)
    return result


@app.get("/api/benchmark/by-client")
def get_benchmark_by_client(index: str = "nifty50", values: str = "", user: auth.CurrentUser = Depends(auth.current_user)):
    """Money-weighted (XIRR) return of every client the advisor owns vs one index, in one call.

    `values` is "client_id:portfolio_value,..." — the live portfolio value only the frontend knows
    (it holds the prices). Clients without deposits or without a value are skipped."""
    if not user.is_admin:
        raise HTTPException(403, "Admins only")
    if index != BLEND_KEY and index not in INDEXES:
        raise HTTPException(400, "Unknown index")
    pv = {}
    for part in values.split(","):
        if ":" in part:
            cid, val = part.split(":", 1)
            try:
                pv[cid.strip()] = float(val)
            except ValueError:
                pass
    if not pv:
        return {"index": index, "label": None, "index_xirr_pct": None, "clients": []}
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT f.client_id::text AS client_id, f.date, f.amount FROM portfolio_tracker.cash_flows f "
                "JOIN portfolio_tracker.clients c ON c.id = f.client_id WHERE c.owner_id = %s ORDER BY f.date",
                (user.id,),
            )
            rows = cur.fetchall()
    by_client = {}
    for r in rows:
        if r["client_id"] in pv:
            by_client.setdefault(r["client_id"], []).append(r)
    if not by_client:
        return {"index": index, "label": None, "index_xirr_pct": None, "clients": []}

    start = min(f["date"] for fl in by_client.values() for f in fl).strftime("%Y-%m-%d")
    keys = list(BLEND_WEIGHTS) if index == BLEND_KEY else [index]
    series = {}
    for k in keys:
        try:
            series[k] = _index_daily(INDEXES[k][0], start)
        except Exception:
            series[k] = None
        if not series[k]:
            raise HTTPException(502, "Index data unavailable")
    weights = BLEND_WEIGHTS if index == BLEND_KEY else {index: 1.0}
    label = BLEND_LABEL if index == BLEND_KEY else INDEXES[index][1]
    now_level, now_day = {}, {}
    for k in keys:
        d, lv = list(series[k].items())[-1]
        now_day[k], now_level[k] = d, lv
    end_day = datetime.strptime(max(now_day.values()), "%Y-%m-%d").date()

    def index_value(flows):
        total = 0.0
        for f in flows:
            day = f["date"].strftime("%Y-%m-%d")
            for k, w in weights.items():
                _, lv = _level_on_or_after(series[k], day)
                if lv:
                    total += float(f["amount"]) * w / lv * now_level[k]
        return total

    out = []
    for cid, flows in by_client.items():
        xf = [(f["date"], -float(f["amount"])) for f in flows]
        p_x = _xirr(xf + [(end_day, pv[cid])])
        i_x = _xirr(xf + [(end_day, index_value(flows))])
        out.append({"client_id": cid, "portfolio_xirr_pct": p_x, "index_xirr_pct": i_x,
                    "alpha_xirr_pp": round(p_x - i_x, 2) if p_x is not None and i_x is not None else None})
    return {"index": index, "label": label, "clients": out}


@app.get("/api/benchmark/series")
def get_benchmark_series(client_id: str, user: auth.CurrentUser = Depends(auth.current_user)):
    client_id = auth.scope_client_id(user, client_id, list(guest_client_map()) if user.is_guest else None)
    """Daily curve of the Nifty-equivalent value, for plotting against the real portfolio."""
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT date, amount FROM portfolio_tracker.cash_flows WHERE client_id=%s ORDER BY date",
                (client_id,),
            )
            flows = cur.fetchall()
    if not flows:
        raise HTTPException(400, "No cash flows recorded for this client")

    series = _nifty_daily(min(f["date"] for f in flows).strftime("%Y-%m-%d"))
    if not series:
        raise HTTPException(502, "Nifty data unavailable")

    pending = {}
    for f in flows:
        used_day, level = _level_on_or_after(series, f["date"].strftime("%Y-%m-%d"))
        if level:
            pending.setdefault(used_day, []).append((float(f["amount"]), level))

    out, units, invested = [], 0.0, 0.0
    for day, close in series.items():
        for amt, lvl in pending.get(day, []):
            units += amt / lvl
            invested += amt
        if invested <= 0 and not out:
            continue
        value = units * close
        out.append({
            "date": day,
            "nifty_close": close,
            "invested": round(invested, 2),
            "benchmark_value": round(value, 2),
            "benchmark_return_pct": round((value - invested) / invested * 100, 2) if invested else None,
        })
    return out


# ── Stock symbol autocomplete (Yahoo Finance search — free, no key needed) ─────

@app.get("/api/stocks/search")
def search_stocks(q: str = "", _: auth.CurrentUser = Depends(auth.current_user)):
    if not q or len(q) < 1:
        return []
    try:
        resp = requests.get(
            "https://query1.finance.yahoo.com/v1/finance/search",
            params={"q": q, "lang": "en-US", "region": "IN", "quotesCount": 10, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        resp.raise_for_status()
        results = []
        for quote in resp.json().get("quotes", []):
            symbol = quote.get("symbol", "")
            if symbol.endswith(".NS"):
                nse_symbol = symbol[:-3]
                name = quote.get("shortname") or quote.get("longname") or nse_symbol
                results.append({"symbol": nse_symbol, "name": name})
        return results[:10]
    except Exception as e:
        logger.error(f"Stock search error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Trade reviews (Performance tab retrospect journal) ──────────────────────────
# Admin-only. One row per closed FIFO match, keyed by (buy_trade_id, sell_trade_id).
# Reviews aren't date-scoped themselves — the frontend already has every closed match's
# dates from `trades`/`matchDetails`, so this just returns every review and lets the
# client filter client-side by whichever month/client is selected.

class TradeReviewBody(BaseModel):
    buy_trade_id: str
    # None = the entry plan for a still-open lot (see migrations/017_trade_review_open_plan.sql).
    sell_trade_id: Optional[str] = None
    strategy: Optional[str] = None
    planned_entry: Optional[float] = None
    planned_sl: Optional[float] = None
    planned_target: Optional[float] = None
    followed_plan: Optional[bool] = None
    plan_partly: Optional[bool] = None
    entry_reason: Optional[str] = None
    exit_reason: Optional[str] = None
    emotion: Optional[str] = None
    discipline: Optional[int] = None
    mistakes: Optional[List[str]] = None
    # A base64 data: URI, not a file path/object-storage URL — see migrations/015_trade_reviews.sql
    # for why (the backend's own filesystem doesn't survive a redeploy on the free Render tier).
    chart_url: Optional[str] = None
    reviewed: Optional[bool] = None


@app.get("/api/trade-reviews")
def list_trade_reviews(user: auth.CurrentUser = Depends(auth.require_admin)):
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            # Only reviews of this advisor's own clients' trades — the two advisors are peers.
            cur.execute(
                "SELECT r.* FROM portfolio_tracker.trade_reviews r "
                "JOIN portfolio_tracker.trades t ON t.id::text = r.buy_trade_id::text "
                "JOIN portfolio_tracker.clients c ON c.id = t.client_id "
                "WHERE c.owner_id = %s",
                (user.id,),
            )
            return cur.fetchall()


@app.put("/api/trade-reviews")
def upsert_trade_review(body: TradeReviewBody, user: auth.CurrentUser = Depends(auth.require_admin)):
    # Only fields the client actually sent get written — an omitted field leaves whatever is
    # already stored untouched (COALESCE against the existing row), so autosaving one field at a
    # time never clobbers the rest of the journal entry.
    fields = body.model_dump(exclude_unset=True, exclude={"buy_trade_id", "sell_trade_id"})
    if body.discipline is not None and not (1 <= body.discipline <= 5):
        raise HTTPException(400, "discipline must be between 1 and 5")
    cols = ["strategy", "planned_entry", "planned_sl", "planned_target", "followed_plan", "plan_partly",
            "entry_reason", "exit_reason", "emotion", "discipline", "mistakes", "chart_url", "reviewed"]
    values = {c: fields.get(c) for c in cols}
    # A field the client sent — even as null — overwrites, so deselecting a strategy/emotion or
    # removing a chart sticks. A field it left out keeps whatever is stored.
    present = [c for c in cols if c in fields]
    set_sql = ", ".join(
        ("mistakes = COALESCE(EXCLUDED.mistakes, '{}')" if c == "mistakes"
         else "reviewed = COALESCE(EXCLUDED.reviewed, FALSE)" if c == "reviewed"
         else "plan_partly = COALESCE(EXCLUDED.plan_partly, FALSE)" if c == "plan_partly"
         else f"{c} = EXCLUDED.{c}")
        for c in present)
    set_sql = (set_sql + ", " if set_sql else "") + "updated_at = NOW()"
    # NULLs never collide in a plain unique constraint, so an open-trade plan row upserts
    # against its own partial unique index instead.
    conflict = ("(buy_trade_id, sell_trade_id)" if body.sell_trade_id is not None
                else "(buy_trade_id) WHERE sell_trade_id IS NULL")
    with get_db() as conn:
        with conn.cursor(cursor_factory=__import__("psycopg2").extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT 1 FROM portfolio_tracker.trades t JOIN portfolio_tracker.clients c ON c.id = t.client_id "
                "WHERE t.id::text = %s AND c.owner_id = %s", (body.buy_trade_id, user.id))
            if not cur.fetchone():
                raise HTTPException(404, "Trade not found")
            cur.execute(
                """
                INSERT INTO portfolio_tracker.trade_reviews
                    (buy_trade_id, sell_trade_id, strategy, planned_entry, planned_sl, planned_target,
                     followed_plan, plan_partly, entry_reason, exit_reason, emotion, discipline, mistakes,
                     chart_url, reviewed, updated_at)
                VALUES (%(buy_trade_id)s, %(sell_trade_id)s, %(strategy)s, %(planned_entry)s, %(planned_sl)s,
                        %(planned_target)s, %(followed_plan)s, COALESCE(%(plan_partly)s, FALSE), %(entry_reason)s, %(exit_reason)s,
                        %(emotion)s, %(discipline)s, COALESCE(%(mistakes)s, '{}'), %(chart_url)s,
                        COALESCE(%(reviewed)s, FALSE), NOW())
                ON CONFLICT """ + conflict + """ DO UPDATE SET """ + set_sql + """
                RETURNING *
                """,
                {"buy_trade_id": body.buy_trade_id, "sell_trade_id": body.sell_trade_id, **values},
            )
            conn.commit()
            return cur.fetchone()
