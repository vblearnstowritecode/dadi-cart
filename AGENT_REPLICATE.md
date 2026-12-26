# Agent Replication Guide — Dadi-Cart

Exact technical instructions to clone, configure, run, and test **Dadi-Cart** locally.

## Prerequisites

- Windows PowerShell + Python 3.11+
- `ffmpeg` on `PATH`
- Node.js with `npx` (for Swiggy / Zepto MCP bridge)
- OpenAI API key
- Two Telegram bots (BotFather): interactive Dadi Cart bot + Guardian Demo bot (press **Start** on each once)

## Setup

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Fill `.env` locally (never commit `.env`):

```dotenv
OPENAI_API_KEY=...
TELEGRAM_BOT_TOKEN=...
TELEGRAM_GUARDIAN_BOT_TOKEN=...
TELEGRAM_ALLOWED_CHAT_ID=...
```

Optional Swiggy Instamart live-preview flags (checkout stays disabled by default):

```dotenv
DADI_CART_SWIGGY_LIVE_PREVIEW=true
DADI_CART_SWIGGY_CATALOG_DISCOVERY=false
DADI_CART_SWIGGY_LIVE_CHECKOUT=false
DADI_CART_GUARDIAN_APPROVAL_DRY_RUN=false
DADI_CART_SWIGGY_ADDRESS_LABEL=Naya Ghar
DADI_CART_SWIGGY_MCP_AUTH_DIR=...
```

## Run & Test

```powershell
# Verify ffmpeg
ffmpeg -version

# Run bot (stores local SQLite state in .runtime\dadi_cart.db)
.\.venv\Scripts\python.exe scripts\run_bot.py

# Deterministic test suite + syntax check
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q src scripts tests
```

## Key Source Modules & Deep-Dive Docs

- `src/dadi_cart/telegram_bot.py` — serialized Telegram voice journey
- `src/dadi_cart/parser.py` — GPT-5.6 structured action extraction
- `src/dadi_cart/cart_store.py`, `quote_store.py`, `order_store.py` — SQLite state & integer-paise arithmetic
- `src/dadi_cart/swiggy.py`, `live_checkout.py`, `guardian_bot.py`, `preferences.py` — Swiggy MCP preview, Guardian approval, and explicit memory
- Specs & logs: [V0_SPEC.md](./V0_SPEC.md), [V1.md](./V1.md), [BUILD_LOG.md](./BUILD_LOG.md), [MUM_MEMORY.md](./MUM_MEMORY.md)
