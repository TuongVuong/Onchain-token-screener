#!/usr/bin/env python3
"""
rh_scanner.py: Robinhood Chain "fallen angel" token scanner

Idea: do NOT chase brand-new tokens. Look for tokens that already pumped once,
were sold off, and now sit at a stable market cap while holders stay put,
then filter them by narrative to catch the dip before the trend returns.

Pipeline order (matters):
    probe    -> check which slugs and endpoints actually work
    ingest   -> pull every ERC-20 token on the chain into SQLite
    history  -> pull daily candles, compute ATH / drawdown / stability
    snapshot -> record holder counts once a day (run from cron); this data cannot be bought
    screen   -> keep "survivors" using plain arithmetic (cheap, drops most of the noise)
    similar  -> run semantic matching only on the remaining survivors

Chain: Robinhood Chain (Arbitrum Orbit L2, chain ID 4663)
  RPC       https://rpc.mainnet.chain.robinhood.com
  Explorer  https://robinhoodchain.blockscout.com
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import time
from typing import Any

import requests

DB_PATH = os.environ.get("RH_DB", "rh.db")
BLOCKSCOUT = "https://robinhoodchain.blockscout.com"
GT = "https://api.geckoterminal.com/api/v2"
RPC = "https://rpc.mainnet.chain.robinhood.com"
UA = {"User-Agent": "rh-scanner/0.2", "accept": "application/json"}
TIMEOUT = 25

# Robinhood Chain's network slug on GeckoTerminal; run `probe` to confirm it
GT_NET = os.environ.get("RH_GT_NET", "robinhood")


# ==========================================================================
# Utilities
# ==========================================================================
def get(url: str, params: dict | None = None, retries: int = 3) -> Any:
    """GET a JSON endpoint, backing off on HTTP 429 and retrying on errors."""
    for i in range(retries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=TIMEOUT)
            if r.status_code == 429:
                time.sleep(3 * (i + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(1.5 * (i + 1))
    return None


def f(x, default=0.0) -> float:
    """Convert to float, returning a default for missing or bad values."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def load_api_key() -> str | None:
    """Read ANTHROPIC_API_KEY from the environment, or from a .env file next to this script."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key.strip()
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_file):
        with open(env_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("ANTHROPIC_API_KEY"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# ==========================================================================
# Database
# ==========================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    address       TEXT PRIMARY KEY,
    name          TEXT,
    symbol        TEXT,
    decimals      INTEGER,
    total_supply  REAL,
    holders       INTEGER,
    creator       TEXT,
    created_at    TEXT,
    description   TEXT DEFAULT '',
    pool          TEXT,
    price_usd     REAL DEFAULT 0,
    liquidity_usd REAL DEFAULT 0,
    vol_24h       REAL DEFAULT 0,
    fdv_usd       REAL DEFAULT 0,
    -- historical metrics, filled in by the `history` command
    ath_fdv       REAL DEFAULT 0,
    ath_date      TEXT,
    drawdown      REAL DEFAULT 0,   -- 0.90 = down 90% from the peak
    days_listed   INTEGER DEFAULT 0,
    floor_cv      REAL DEFAULT 999, -- 14-day price coefficient of variation; smaller = flatter
    px_vs_low30   REAL DEFAULT 0,   -- current price / 30-day low
    active_days   INTEGER DEFAULT 0,-- days with volume in the last 14
    vol_med14     REAL DEFAULT 0,   -- 14-day median daily volume ("typical" volume)
    vol_cv14      REAL DEFAULT 999, -- volume consistency; small = steady, large = spike then dead
    updated_at    INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS holder_snap (
    address TEXT, day TEXT, holders INTEGER,
    PRIMARY KEY (address, day)
);
CREATE TABLE IF NOT EXISTS ohlcv (
    address TEXT, ts INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL,
    PRIMARY KEY (address, ts)
);
"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for col, decl in (("vol_med14", "REAL DEFAULT 0"), ("vol_cv14", "REAL DEFAULT 999")):
        try:
            conn.execute(f"ALTER TABLE tokens ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass  # column already exists
    return conn


# ==========================================================================
# STEP 0: PROBE, check which endpoints are actually alive
# ==========================================================================
def cmd_probe(args):
    print("=== 1. Blockscout ===")
    try:
        d = get(f"{BLOCKSCOUT}/api/v2/stats")
        print(f"  OK: total_addresses={d.get('total_addresses')} "
              f"total_transactions={d.get('total_transactions')}")
    except Exception as e:
        print(f"  ERROR: {e}")

    print("=== 2. Blockscout token list ===")
    try:
        d = get(f"{BLOCKSCOUT}/api/v2/tokens", {"type": "ERC-20"})
        items = d.get("items", [])
        print(f"  OK: {len(items)} tokens on the first page")
        for t in items[:3]:
            print(f"    {t.get('symbol'):<12} {t.get('name','')[:28]:<28} {t.get('address_hash') or t.get('address')}")
    except Exception as e:
        print(f"  ERROR: {e}")

    print("=== 3. GeckoTerminal: find the Robinhood Chain slug ===")
    found = None
    try:
        for page in (1, 2, 3, 4, 5):
            d = get(f"{GT}/networks", {"page": page})
            for n in d.get("data", []):
                nm = (n.get("attributes", {}).get("name") or "").lower()
                if "robinhood" in nm or "hood" in nm:
                    found = n.get("id")
                    print(f"  -> {n['id']}  ({n['attributes']['name']})")
            if not d.get("data"):
                break
    except Exception as e:
        print(f"  ERROR: {e}")
    if found:
        print(f"  SET THE ENVIRONMENT VARIABLE:  export RH_GT_NET={found}")
    else:
        print("  Robinhood Chain not found on GeckoTerminal.")
        print("  -> use Blockscout data only, or another provider such as Birdeye.")

    print("=== 4. Creators of the sample tokens ===")
    for addr in (args.check or []):
        try:
            d = get(f"{BLOCKSCOUT}/api/v2/addresses/{addr}")
            print(f"  {addr[:10]}... creator={d.get('creator_address_hash')}")
        except Exception as e:
            print(f"  {addr[:10]}... ERROR: {e}")
        time.sleep(0.3)


# ==========================================================================
# STEP 1: INGEST, build the token universe
# ==========================================================================
def cmd_ingest(args):
    conn = db()
    url = f"{BLOCKSCOUT}/api/v2/tokens"
    params: dict = {"type": "ERC-20"}
    n = 0
    for page in range(args.pages):
        try:
            d = get(url, params)
        except Exception as e:
            print(f"! page {page}: {e}")
            break
        items = d.get("items", [])
        if not items:
            break
        for t in items:
            addr = (t.get("address_hash") or t.get("address") or "").lower()
            if not addr:
                continue
            dec = int(f(t.get("decimals"), 18))
            supply = f(t.get("total_supply")) / (10 ** dec) if t.get("total_supply") else 0
            conn.execute(
                """INSERT INTO tokens (address,name,symbol,decimals,total_supply,holders,updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(address) DO UPDATE SET
                     name=excluded.name, symbol=excluded.symbol,
                     total_supply=excluded.total_supply,
                     holders=excluded.holders, updated_at=excluded.updated_at""",
                (addr, t.get("name") or "", t.get("symbol") or "", dec, supply,
                 int(f(t.get("holders") or t.get("holders_count"))), int(time.time())),
            )
            n += 1
        conn.commit()
        nxt = d.get("next_page_params")
        print(f"  page {page + 1}: +{len(items)} (total {n})")
        if not nxt:
            break
        params = {"type": "ERC-20", **nxt}
        time.sleep(0.5)

    total = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
    print(f"Done. Universe: {total} tokens")


# ==========================================================================
# STEP 2: HISTORY, daily candles -> ATH, drawdown, stability
# ==========================================================================
def gt_pool_for(address: str) -> tuple[str | None, dict]:
    """Find the token's deepest liquidity pool on GeckoTerminal."""
    d = get(f"{GT}/networks/{GT_NET}/tokens/{address}/pools")
    best, best_liq, attrs = None, -1.0, {}
    for p in d.get("data", []):
        a = p.get("attributes", {})
        liq = f(a.get("reserve_in_usd"))
        if liq > best_liq:
            best_liq, best, attrs = liq, a.get("address"), a
    return best, attrs


def cmd_history(args):
    conn = db()
    rows = conn.execute(
        "SELECT address, total_supply FROM tokens "
        "WHERE (updated_at > 0) ORDER BY holders DESC LIMIT ?", (args.limit,)
    ).fetchall()
    print(f"-> processing {len(rows)} tokens (GeckoTerminal free tier = 30 req/min, so this is slow)")

    for i, r in enumerate(rows, 1):
        addr = r["address"]
        try:
            pool, pattr = gt_pool_for(addr)
            if not pool:
                continue
            candles = get(f"{GT}/networks/{GT_NET}/pools/{pool}/ohlcv/day",
                          {"limit": 365, "currency": "usd"})
            lst = candles.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
            if len(lst) < 5:
                continue

            conn.executemany(
                "INSERT OR REPLACE INTO ohlcv VALUES (?,?,?,?,?,?,?)",
                [(addr, int(c[0]), f(c[1]), f(c[2]), f(c[3]), f(c[4]), f(c[5])) for c in lst],
            )

            lst = sorted(lst, key=lambda c: c[0])          # oldest -> newest
            supply = r["total_supply"] or 0
            highs = [(int(c[0]), f(c[2])) for c in lst]
            closes = [f(c[4]) for c in lst]
            vols = [f(c[5]) for c in lst]

            ath_ts, ath_px = max(highs, key=lambda x: x[1])
            price = f(pattr.get("base_token_price_usd")) or closes[-1]

            last14 = closes[-14:]
            mean14 = statistics.fmean(last14) if last14 else 0
            cv = (statistics.pstdev(last14) / mean14) if mean14 else 999
            low30 = min(closes[-30:]) if closes else 0

            v14 = vols[-14:]
            vol_med = statistics.median(v14) if v14 else 0
            vol_mean = statistics.fmean(v14) if v14 else 0
            vol_cv = (statistics.pstdev(v14) / vol_mean) if vol_mean else 999

            conn.execute(
                """UPDATE tokens SET pool=?, price_usd=?, liquidity_usd=?, vol_24h=?,
                       fdv_usd=?, ath_fdv=?, ath_date=?, drawdown=?, days_listed=?,
                       floor_cv=?, px_vs_low30=?, active_days=?,
                       vol_med14=?, vol_cv14=?, updated_at=?
                   WHERE address=?""",
                (pool, price, f(pattr.get("reserve_in_usd")),
                 f((pattr.get("volume_usd") or {}).get("h24")),
                 price * supply, ath_px * supply,
                 time.strftime("%Y-%m-%d", time.gmtime(ath_ts)),
                 (1 - price / ath_px) if ath_px else 0,
                 len(lst), cv, (price / low30) if low30 else 0,
                 sum(1 for v in v14 if v > 0), vol_med, vol_cv, int(time.time()), addr),
            )
            conn.commit()
        except Exception as e:
            print(f"  ! {addr[:10]}...: {e}")
        if i % 10 == 0:
            print(f"  ...{i}/{len(rows)}")
        time.sleep(2.2)   # stay under the free-tier rate limit
    print("Done.")


# ==========================================================================
# STEP 3: SNAPSHOT holder counts (run daily from cron)
# ==========================================================================
def cmd_snapshot(args):
    """No API sells historical holder counts, so we record our own from today on."""
    conn = db()
    day = time.strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT address FROM tokens WHERE liquidity_usd >= ? ORDER BY liquidity_usd DESC LIMIT ?",
        (args.min_liq, args.limit)).fetchall()
    for i, r in enumerate(rows, 1):
        try:
            d = get(f"{BLOCKSCOUT}/api/v2/tokens/{r['address']}/counters")
            h = int(f(d.get("token_holders_count")))
            conn.execute("INSERT OR REPLACE INTO holder_snap VALUES (?,?,?)",
                         (r["address"], day, h))
            conn.execute("UPDATE tokens SET holders=? WHERE address=?", (h, r["address"]))
        except Exception as e:
            print(f"  ! {r['address'][:10]}...: {e}")
        if i % 25 == 0:
            conn.commit()
            print(f"  ...{i}/{len(rows)}")
        time.sleep(0.25)
    conn.commit()
    print(f"Done. Snapshot {day}: {len(rows)} tokens")


def holder_trend(conn, address: str, days: int = 14) -> float:
    """Current holders / holders N days ago. >1 = accumulating, <1 = holders leaving."""
    rows = conn.execute(
        "SELECT holders FROM holder_snap WHERE address=? ORDER BY day DESC LIMIT ?",
        (address, days)).fetchall()
    if len(rows) < 2:
        return 1.0
    now, then = rows[0]["holders"], rows[-1]["holders"]
    return (now / then) if then else 1.0


# ==========================================================================
# STEP 4: SCREEN, the "survivor" filter
# ==========================================================================
def survivors(conn, args) -> list[dict]:
    q = """
    SELECT * FROM tokens
    WHERE ath_fdv      >= :min_ath      -- 1. once reached a real market cap
      AND fdv_usd      >= :min_mcap     -- 2. not completely dead
      AND fdv_usd      <= :max_mcap     --    and currently below your ceiling
      AND vol_med14    >= :min_vol      -- 3. median daily volume still healthy
      AND vol_cv14     <= :max_vol_cv   --    and steady, not a spike that died
      AND active_days  >= :min_active
      AND liquidity_usd>= :min_liq      -- you can get in and out
      AND days_listed  >= :min_age
      AND drawdown     >= :min_dd
      AND floor_cv     <= :max_cv       -- trading sideways, no longer in free fall
    """
    rows = [dict(r) for r in conn.execute(q, {
        "min_ath": args.min_ath, "min_mcap": args.min_mcap, "max_mcap": args.max_mcap,
        "min_vol": args.min_vol, "max_vol_cv": args.max_vol_cv,
        "min_active": args.min_active, "min_liq": args.min_liq,
        "min_age": args.min_age, "min_dd": args.min_dd, "max_cv": args.max_cv,
    })]
    for r in rows:
        # score = how big it once was x how solid the floor is x how steady the volume is
        upside = (r["ath_fdv"] / r["fdv_usd"]) if r["fdv_usd"] else 0
        r["score"] = (
            min(upside, 100) * 1.5                        # room to return to the peak
            + max(0, 1 - r["floor_cv"]) * 30              # solid price floor
            + max(0, 1 - min(r["vol_cv14"], 2) / 2) * 25  # steady volume
            + (r["active_days"] / 14) * 15                # trades every day
            - max(0, r["px_vs_low30"] - 2) * 10           # penalty if already far off the bottom
        )
    return sorted(rows, key=lambda r: -r["score"])


def show(rows: list[dict], limit: int):
    print(f"\n{'SYMBOL':<12} {'MCAP':>9} {'ATH':>11} {'DD':>5} {'x':>6} "
          f"{'pxCV':>5} {'VOL/d':>9} {'vCV':>5} {'act':>4}  NAME")
    print("-" * 100)
    for r in rows[:limit]:
        up = (r["ath_fdv"] / r["fdv_usd"]) if r["fdv_usd"] else 0
        print(f"{(r['symbol'] or '')[:12]:<12} {r['fdv_usd']:>9,.0f} {r['ath_fdv']:>11,.0f} "
              f"{r['drawdown']*100:>4.0f}% {up:>6.1f} {r['floor_cv']:>5.2f} "
              f"{r['vol_med14']:>9,.0f} {r['vol_cv14']:>5.2f} {r['active_days']:>3}/14"
              f"  {(r['name'] or '')[:24]}")
        print(f"    {r['address']}")


def cmd_screen(args):
    conn = db()
    rows = survivors(conn, args)
    print(f"-> {len(rows)} tokens passed the survivor filter")
    show(rows, args.top)


# ==========================================================================
# STEP 5: SIMILAR, narrative matching, run on survivors only
# ==========================================================================
EXPAND = """Seed token: "{seed}"

Infer its narrative or theme, then list 30-40 keywords, proper names, brands,
characters, mascots, products, nicknames and abbreviations that a memecoin with
the SAME theme might use as its name or ticker. Include indirect associations.

First line: the theme name, short.
Then return ONLY a JSON array of strings. No markdown."""


def claude(prompt: str, max_tokens: int = 1200) -> str:
    key = load_api_key()
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set (environment variable or .env file)")
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": "claude-sonnet-4-6", "max_tokens": max_tokens,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=90)
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json().get("content", [])
                   if b.get("type") == "text")


def expand(seed: str) -> tuple[str, list[str]]:
    """Ask Claude for the seed's theme and related keywords; fall back to splitting the seed."""
    try:
        txt = claude(EXPAND.format(seed=seed))
        m = re.search(r"\[.*\]", txt, re.S)
        kws = json.loads(m.group(0)) if m else []
        theme = txt.split("\n")[0].strip() or seed
        return theme, kws
    except Exception as e:
        print(f"  ! keyword expansion fell back to plain words ({e})")
        return seed, [w for w in re.split(r"[\s/,+]+", seed) if len(w) > 2]


def cmd_similar(args):
    conn = db()
    seed = args.seed
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", seed):
        row = conn.execute("SELECT name, symbol FROM tokens WHERE address=?",
                           (seed.lower(),)).fetchone()
        if row:
            seed = f"{row['name']} ({row['symbol']})"
        print(f"-> seed token: {seed}")

    theme, kws = expand(seed)
    print(f"-> theme: {theme}")
    print(f"-> keywords: {', '.join(kws[:18])}...")

    pool = survivors(conn, args)
    print(f"-> {len(pool)} survivors to match against the narrative")
    if not pool:
        print("  Loosen the filters (--min-ath, --min-vol, --min-liq) or run `history` on more tokens.")
        return

    for r in pool:
        r["blob"] = f"{r['name']} {r['symbol']} {r.get('description','')}"

    try:
        import numpy as np  # noqa: F401  (needed by sentence-transformers)
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer("paraphrase-multilingual-MiniLM-L12-v2")
        qv = model.encode([theme + " " + " ".join(kws)], normalize_embeddings=True)[0]
        mv = model.encode([r["blob"] for r in pool], normalize_embeddings=True, batch_size=64)
        for r, s in zip(pool, mv @ qv):
            r["sem"] = float(s)
    except Exception as e:
        print(f"  ! embeddings unavailable ({e}); using plain keyword matching")
        for r in pool:
            b = r["blob"].lower()
            r["sem"] = max((1.0 if k.lower() in b else 0.0) for k in kws) if kws else 0.0

    for r in pool:
        r["score"] = r["sem"] * 100 + r["score"] * 0.3
    pool.sort(key=lambda r: -r["score"])
    show(pool, args.top)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(pool[: args.top], fh, ensure_ascii=False, indent=2, default=str)
        print(f"\nSaved {args.json}")


# ==========================================================================
# CLI
# ==========================================================================
def add_screen_args(p):
    p.add_argument("--min-ath", type=float, default=1_000_000, help="minimum all-time-high market cap")
    p.add_argument("--min-mcap", type=float, default=10_000, help="market cap floor; below this the token is dead")
    p.add_argument("--max-mcap", type=float, default=100_000, help="current market cap ceiling")
    p.add_argument("--min-vol", type=float, default=3_000, help="14-day median daily volume")
    p.add_argument("--max-vol-cv", type=float, default=1.2, help="volume variability; smaller = steadier")
    p.add_argument("--min-active", type=int, default=12, help="days with volume, out of 14")
    p.add_argument("--min-liq", type=float, default=8_000, help="minimum pool liquidity in USD")
    p.add_argument("--min-age", type=int, default=14, help="minimum number of daily candles")
    p.add_argument("--min-dd", type=float, default=0.80, help="minimum drawdown from ATH (0.80 = down 80%%)")
    p.add_argument("--max-cv", type=float, default=0.35, help="maximum 14-day price variability")
    p.add_argument("--top", type=int, default=25)


def main():
    ap = argparse.ArgumentParser(description="Robinhood Chain fallen-angel scanner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="check endpoints and find the GeckoTerminal slug")
    p.add_argument("--check", nargs="*", help="token addresses to look up creators for")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("ingest", help="pull the ERC-20 token list into the database")
    p.add_argument("--pages", type=int, default=20)
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("history", help="pull daily candles and compute ATH / drawdown / stability")
    p.add_argument("--limit", type=int, default=300)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("snapshot", help="record today's holder counts (run from cron)")
    p.add_argument("--limit", type=int, default=500)
    p.add_argument("--min-liq", type=float, default=5000)
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("screen", help="keep survivors using numeric filters")
    add_screen_args(p)
    p.set_defaults(func=cmd_screen)

    p = sub.add_parser("similar", help="find survivors with the same narrative as a seed token")
    p.add_argument("seed", help="a token address, or a text description of a theme")
    p.add_argument("--json", default=None, help="also save the results to this JSON file")
    add_screen_args(p)
    p.set_defaults(func=cmd_similar)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
