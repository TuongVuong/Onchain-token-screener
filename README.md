# On-Chain Token Screener (Robinhood Chain)

Command-line tools that collect ERC-20 token data on Robinhood Chain (an Arbitrum
Orbit L2), shortlist tokens using simple price and volume statistics, and group
tokens by theme with the Claude API.

Built with AI-assisted development (Claude).

## Tools

### `rh_scanner.py`: "fallen angel" screener

Looks for tokens that once reached a high market cap, fell a long way, and now
trade sideways with steady volume. Run the steps in order:

| Command | What it does |
| --- | --- |
| `probe` | Checks that the Blockscout and GeckoTerminal endpoints respond |
| `ingest` | Downloads the ERC-20 token list from Blockscout into SQLite |
| `history` | Downloads daily candles and computes ATH, drawdown, 14-day price and volume variability |
| `snapshot` | Records today's holder counts (meant to run daily, e.g. from cron) |
| `screen` | Keeps tokens that pass the numeric filters and ranks them |
| `similar <token or theme>` | Ranks the screened tokens by how well they match a theme |

```
python rh_scanner.py probe
python rh_scanner.py ingest --pages 5
python rh_scanner.py history --limit 50
python rh_scanner.py screen
python rh_scanner.py similar "AI"
```

Run `python rh_scanner.py screen --help` to see every filter and its default.

### `topic.py`: find tokens by theme

```
python topic.py AI
python topic.py "big tech brands" --max-mcap 100000 --deep
```

Sends token names to the Claude API in batches of 200 and lists the ones that
match the theme, with market cap, 24h volume and liquidity.

## Setup

```
pip install -r requirements.txt
```

Create a `.env` file next to the scripts (it is ignored by git):

```
ANTHROPIC_API_KEY=your-key-here
```

`sentence-transformers` is optional; without it, `similar` falls back to keyword matching.

## Data sources

- Blockscout explorer API: https://robinhoodchain.blockscout.com
- GeckoTerminal public API (free tier, about 30 requests per minute, so `history` is slow)

## Notes

This is a personal research tool, not financial advice.
