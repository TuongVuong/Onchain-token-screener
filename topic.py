#!/usr/bin/env python3
"""
topic.py: type a theme, get a list of matching tokens on Robinhood Chain.

    python topic.py AI
    python topic.py animal
    python topic.py "big tech brands"
    python topic.py AI --max-mcap 100000

The first run is slow because it downloads the token list.
Later runs read the local cache and are almost instant.
"""

import argparse, json, os, re, sqlite3, sys, time
import requests

BLOCKSCOUT = "https://robinhoodchain.blockscout.com"
GT = "https://api.geckoterminal.com/api/v2"
GT_NET = os.environ.get("RH_GT_NET", "robinhood")
DB = "tokens.db"
UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "accept": "application/json",
    "accept-language": "en-US,en;q=0.9",
}


def num(x, d=0.0):
    """Convert to float, returning a default for missing or bad values."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def get(url, params=None, tries=3):
    """GET a JSON endpoint, backing off on HTTP 429 and retrying on errors."""
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=25)
            if r.status_code == 429:
                time.sleep(3 * (i + 1)); continue
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2)


# ---------------------------------------------------------------- 1. token list
def from_geckoterminal():
    """Fallback source when Blockscout blocks us: collect tokens from the pool lists."""
    seen = {}
    for endpoint in ("pools", "new_pools"):
        for page in range(1, 11):
            try:
                d = get(f"{GT}/networks/{GT_NET}/{endpoint}",
                        {"page": page, "include": "base_token"})
            except Exception as e:
                if page == 1:
                    print(f"  geckoterminal /{endpoint}: {e}")
                break
            inc = d.get("included", [])
            if not inc and not d.get("data"):
                break
            for it in inc:
                if it.get("type") != "token":
                    continue
                a = it.get("attributes", {})
                addr = (a.get("address") or "").lower()
                if addr and addr not in seen:
                    seen[addr] = {
                        "address": addr,
                        "name": a.get("name") or "",
                        "symbol": a.get("symbol") or "",
                        "supply": num(a.get("total_supply")) / (10 ** int(num(a.get("decimals"), 18)))
                                  if a.get("total_supply") else 0,
                        "holders": 0,
                    }
            print(f"  {len(seen)} tokens...", end="\r", flush=True)
            time.sleep(2.2)
    return list(seen.values())


def load_tokens(refresh=False):
    """Token list for the chain, cached in SQLite for 24 hours."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS t (
        address TEXT PRIMARY KEY, name TEXT, symbol TEXT,
        supply REAL, holders INT, fetched INT)""")

    have = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    fresh = conn.execute("SELECT MAX(fetched) FROM t").fetchone()[0] or 0
    if have and not refresh and (time.time() - fresh) < 86400:
        print(f"[cache] {have} tokens")
        return conn, [dict(r) for r in conn.execute("SELECT * FROM t")]

    print("[downloading the token list, first run only]")
    params, n = {"type": "ERC-20"}, 0
    for page in range(40):
        try:
            d = get(f"{BLOCKSCOUT}/api/v2/tokens", params)
        except Exception as e:
            print(f"  error on page {page}: {e}")
            break
        items = d.get("items", [])
        if not items:
            break
        for t in items:
            a = (t.get("address_hash") or t.get("address") or "").lower()
            if not a:
                continue
            dec = int(num(t.get("decimals"), 18))
            sup = num(t.get("total_supply")) / (10 ** dec) if t.get("total_supply") else 0
            conn.execute("INSERT OR REPLACE INTO t VALUES (?,?,?,?,?,?)",
                         (a, t.get("name") or "", t.get("symbol") or "", sup,
                          int(num(t.get("holders") or t.get("holders_count"))), int(time.time())))
            n += 1
        conn.commit()
        print(f"  {n} tokens...", end="\r", flush=True)
        nxt = d.get("next_page_params")
        if not nxt:
            break
        params = {"type": "ERC-20", **nxt}
        time.sleep(0.4)

    if n == 0:
        print("[Blockscout refused the request, switching to GeckoTerminal]")
        for t in from_geckoterminal():
            conn.execute("INSERT OR REPLACE INTO t VALUES (?,?,?,?,?,?)",
                         (t["address"], t["name"], t["symbol"], t["supply"],
                          t["holders"], int(time.time())))
            n += 1
        conn.commit()

    print(f"[done] {n} tokens          ")
    return conn, [dict(r) for r in conn.execute("SELECT * FROM t")]


# ---------------------------------------------------------------- 2. topic filter
PROMPT = """Theme: "{topic}"

Below are the names of some memecoins. Pick the ones that belong to the theme above.
Count indirect associations too: brands, characters, mascots, products, nicknames,
slang. For example, for the theme "AI", Clippy, NVIDIA, Optimus and Chips all count.
Skip names that only share letters by coincidence.

{names}

Return ONLY a JSON array of the selected numbers, for example [3,17,42].
If none match, return []. No markdown, no explanation."""


def ask_claude(topic, batch, key):
    """Send one batch of numbered token names to Claude; return the indices it picked."""
    names = "\n".join(f"{i}. {t['name']} (${t['symbol']})" for i, t in batch)
    r = requests.post("https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": "claude-sonnet-4-6", "max_tokens": 2000,
              "messages": [{"role": "user",
                            "content": PROMPT.format(topic=topic, names=names)}]},
        timeout=120)
    r.raise_for_status()
    txt = "".join(b.get("text", "") for b in r.json().get("content", [])
                  if b.get("type") == "text")
    m = re.search(r"\[[\d,\s]*\]", txt)
    return json.loads(m.group(0)) if m else []


def filter_topic(topic, tokens, key, batch_size=200):
    """Classify all token names against the topic, batch_size names per request."""
    named = [t for t in tokens if (t["name"] or t["symbol"])]
    indexed = list(enumerate(named))
    picked, total = [], (len(named) + batch_size - 1) // batch_size
    for b in range(total):
        chunk = indexed[b * batch_size:(b + 1) * batch_size]
        print(f"  filtering {b+1}/{total}...", end="\r", flush=True)
        try:
            for i in ask_claude(topic, chunk, key):
                if isinstance(i, int) and 0 <= i < len(named):
                    picked.append(named[i])
        except Exception as e:
            print(f"\n  ! batch {b}: {e}")
    print(f"[matched the theme] {len(picked)} tokens        ")
    return picked


# ---------------------------------------------------------------- 3. market data
def add_market(tokens, deep=False):
    """Add price / market cap / volume for the tokens that matched the theme."""
    out = []
    for i, t in enumerate(tokens, 1):
        print(f"  prices {i}/{len(tokens)}...", end="\r", flush=True)
        try:
            d = get(f"{GT}/networks/{GT_NET}/tokens/{t['address']}/pools")
            best, liq = None, -1
            for p in d.get("data", []):
                a = p.get("attributes", {})
                if num(a.get("reserve_in_usd")) > liq:
                    liq, best = num(a.get("reserve_in_usd")), a
            if not best:
                continue
            t = dict(t)
            t["price"] = num(best.get("base_token_price_usd"))
            t["liq"] = liq
            t["vol24"] = num((best.get("volume_usd") or {}).get("h24"))
            t["mcap"] = num(best.get("fdv_usd")) or t["price"] * (t["supply"] or 0)
            t["ath"] = 0.0

            if deep and best.get("address"):
                c = get(f"{GT}/networks/{GT_NET}/pools/{best['address']}/ohlcv/day",
                        {"limit": 365, "currency": "usd"})
                lst = c.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
                if lst and t["supply"]:
                    t["ath"] = max(num(x[2]) for x in lst) * t["supply"]
                time.sleep(2.2)
            out.append(t)
        except Exception:
            pass
        time.sleep(2.2)
    print(" " * 40, end="\r")
    return out


# ---------------------------------------------------------------- 4. main
def load_key():
    """Read the API key from the environment, or from a .env file next to this script."""
    k = os.environ.get("ANTHROPIC_API_KEY")
    if k:
        return k.strip()
    envfile = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(envfile):
        for line in open(envfile, encoding="utf-8"):
            line = line.strip()
            if line.startswith("ANTHROPIC_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("topic", help='theme, e.g. AI / animal / "big tech"')
    ap.add_argument("--max-mcap", type=float, default=0, help="only keep tokens below this market cap")
    ap.add_argument("--min-vol", type=float, default=0, help="minimum 24h volume")
    ap.add_argument("--deep", action="store_true", help="also fetch the all-time high (slower)")
    ap.add_argument("--refresh", action="store_true", help="re-download the token list")
    ap.add_argument("--top", type=int, default=40)
    a = ap.parse_args()

    key = load_key()
    if not key:
        sys.exit("Missing API key.\n"
                 "Create a file named .env in the same folder as topic.py with one line:\n"
                 "  ANTHROPIC_API_KEY=sk-ant-...")

    conn, tokens = load_tokens(a.refresh)
    if not tokens:
        sys.exit("Could not download any tokens. Blockscout may be down.")

    hits = filter_topic(a.topic, tokens, key)
    if not hits:
        sys.exit("No tokens match this theme.")

    rows = add_market(hits, a.deep)
    if a.max_mcap:
        rows = [r for r in rows if 0 < r["mcap"] <= a.max_mcap]
    if a.min_vol:
        rows = [r for r in rows if r["vol24"] >= a.min_vol]
    rows.sort(key=lambda r: -r["vol24"])

    print(f"\n=== {a.topic.upper()}: {len(rows)} tokens ===\n")
    head = f"{'SYMBOL':<12} {'MCAP':>11} {'VOL 24H':>10} {'LIQ':>10}"
    if a.deep:
        head += f" {'ATH':>12} {'x':>6}"
    print(head + "  NAME")
    print("-" * (len(head) + 26))
    for r in rows[:a.top]:
        line = f"{(r['symbol'] or '')[:12]:<12} {r['mcap']:>11,.0f} {r['vol24']:>10,.0f} {r['liq']:>10,.0f}"
        if a.deep:
            x = r["ath"] / r["mcap"] if r["mcap"] else 0
            line += f" {r['ath']:>12,.0f} {x:>6.1f}"
        print(line + f"  {(r['name'] or '')[:24]}")
        print(f"    https://gmgn.ai/robinhood/token/{r['address']}")


if __name__ == "__main__":
    main()
