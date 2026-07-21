# Dadi-Cart

Dadi-Cart is a Hindi/Hinglish voice-first assisted grocery-ordering prototype for an
older adult who is comfortable speaking but not navigating commerce apps.

The current v0 is deliberately constrained: it proves that a user can request groceries,
hear an exact cart and total, and confirm only that version by repeating the payable total.
It creates a conspicuously labelled local **mock order** and sends a second-bot guardian FYI.
It does not contact Zepto, collect payment, or place a real order.

## Working v0 journey

```text
Telegram Hindi voice note
  -> immediate acknowledgement
  -> gpt-4o-transcribe
  -> GPT-5.6 Sol Structured Output (low reasoning)
  -> deterministic validation
  -> versioned SQLite cart
  -> immutable fixed-catalog quote
  -> gpt-4o-mini-tts Hindi read-back
  -> exact-total confirmation within five minutes
  -> immutable MOCK ORDER
  -> Dadi Cart receipt + Dadi Guardian Demo FYI
```

The bot also supports cancellation and “repeat my last order.” Repeat-last copies the
historical mock order into a new editable draft; it never confirms or orders automatically.

## Safety boundaries

- Only one allowlisted private Telegram user is processed.
- GPT proposes schema-bound actions; deterministic code owns products, quantities, totals,
  versions, time windows and state transitions.
- Bare “haan,” wrong totals, expired totals, stale versions and unclear amounts cannot order.
- Quote and order arithmetic uses integer paise, never floating point.
- Telegram retries are idempotent. One confirmed quote can create at most one mock order.
- Every mock receipt and guardian message says that no real purchase was made.
- Tokens, `.env`, runtime audio and the SQLite database are excluded from Git.

See [V0_SPEC.md](V0_SPEC.md) for the product contract and [BUILD_LOG.md](BUILD_LOG.md)
for implementation and live-validation evidence. [V1.md](V1.md) describes the planned
Zepto MCP, COD/guardian-payment and preference-learning work.

## Requirements

- Windows PowerShell
- Python 3.11 or newer
- `ffmpeg` available on `PATH`
- Node.js with `npx` for the v1 Zepto MCP bridge
- An OpenAI API key
- Two Telegram bots created with BotFather:
  - the interactive Dadi Cart bot;
  - the outbound-only Dadi Guardian Demo bot.

Open each Telegram bot once and press **Start** before running the application.

## Setup

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Fill `.env` locally:

```dotenv
OPENAI_API_KEY=...
TELEGRAM_BOT_TOKEN=...
TELEGRAM_GUARDIAN_BOT_TOKEN=...
TELEGRAM_ALLOWED_CHAT_ID=...
```

Do not commit or share `.env`.

Verify audio conversion is available:

```powershell
ffmpeg -version
```

## Run

```powershell
.\.venv\Scripts\python.exe scripts\run_bot.py
```

The app uses Telegram long polling and stores local state in `.runtime\dadi_cart.db`.
Stop it with `Ctrl+C` when it is running in the foreground.

## Test

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q src scripts tests
```

Optional live GPT parser smoke test (uses the configured API key):

```powershell
.\.venv\Scripts\python.exe scripts\smoke_parser.py
```

Authenticated Zepto catalog smoke test (read-only):

```powershell
.\.venv\Scripts\python.exe scripts\smoke_zepto_search.py Amul Taaza Milk 1L
.\.venv\Scripts\python.exe scripts\smoke_zepto_search.py --usual amul_taaza_1l
```

This command can invoke only Zepto's `search_products` tool. It validates and retains only product
ID, variant/store IDs, name, pack size, integer-paise price, MRP and stock. OAuth is handled by
Zepto's documented `mcp-remote` bridge and stored outside the repository. It cannot view history,
change the Zepto cart, inspect payment methods or place an order. The approved milk usual resolves
only when brand/name, exact 1 L pack and positive stock identify exactly one result.

Authenticated Swiggy Instamart read-only smoke test:

```powershell
.\.venv\Scripts\python.exe scripts\smoke_swiggy_read.py
.\.venv\Scripts\python.exe scripts\smoke_swiggy_read.py "Amul Taaza milk" --address-label "Naya Ghar"
```

Set `DADI_CART_SWIGGY_MCP_AUTH_DIR` in `.env` to the isolated authenticated `mcp-remote`
credential directory. The command opens one persistent MCP session and can only list sanitized
address labels, inspect the current cart, and search products. It cannot change the cart, inspect
history, call checkout, place an order, or initiate payment.

To enable the deliberately narrow Telegram live-preview branch:

```dotenv
DADI_CART_SWIGGY_LIVE_PREVIEW=true
DADI_CART_SWIGGY_ADDRESS_LABEL=Naya Ghar
DADI_CART_SWIGGY_MCP_AUTH_DIR=...
```

When enabled, exactly one validated `add amul_taaza_1l quantity 1` action uses Swiggy. The service
requires an initially empty external cart, builds and validates the one-item live cart, checks COD,
captures the fee-complete total, clears and rechecks the cart, and only then renders the Telegram
preview. It does not save a v0 quote, generate confirmation TTS, accept a total, or expose checkout.
All other voice actions continue through the frozen v0 mock path.

The first approved Swiggy usual, `amul_taaza_1l`, resolves only the exact in-stock
`Amul Taaza Toned Milk` single 1-litre pack. A live reversible test produced a fee-complete
Rs 148.00 cart with COD available, then cleared and verified the cart. The feature-gated Telegram
branch displayed that temporary live preview successfully from a Hindi voice note; a follow-up MCP
read confirmed the external cart was empty. It is not connected to confirmation or checkout.

## Fixed v0 catalog

v0 resolves only five demo products with fixed, tax-inclusive prices:

- Amul Taaza milk, 1 litre
- Potatoes, 1 kilogram
- Tata Salt, 1 kilogram
- Fortune sunflower oil, 1 litre
- Parle-G biscuits, 800 grams

Delivery and handling are mocked and disclosed. COD and surge are represented explicitly,
even when their mocked fee is zero.

## Repository map

- `src/dadi_cart/telegram_bot.py` — serialized Telegram voice journey
- `src/dadi_cart/parser.py` — GPT-5.6 structured action extraction
- `src/dadi_cart/cart_store.py` — cart, session, cancellation and event state
- `src/dadi_cart/quote_store.py` — immutable quotes and consent attempts
- `src/dadi_cart/order_store.py` — immutable mock orders and delivery audit
- `src/dadi_cart/tts.py` — deterministic Hindi quote script and TTS adapter
- `src/dadi_cart/zepto.py` — strict read-only Zepto product-search boundary
- `src/dadi_cart/swiggy.py` — persistent allowlisted Swiggy catalog/cart/COD boundary
- `tests/` — deterministic safety, state, replay and delivery coverage

## Known v0 limitations

- The v1 branch proves live Zepto search, exact-pack resolution, reversible cart mutation, and a
  `confirmOrder=false` preview; Telegram still uses the fixed v0 catalog and mocked quote/order path.
- Checkout remains disabled because Zepto's payment-method and preview responses contradicted each
  other about COD, and the preview did not expose a stable quote ID or freshness contract.
- A separate live Swiggy Instamart probe proved cart-specific COD availability for one Naya Ghar
  Rs 101.00 test cart. The cart was cleared; the provider is not yet integrated into Telegram.
- No real provider order, payment or fulfillment is enabled.
- One user, one active cart and one Python polling process.
- Telegram allowlisting does not authenticate the physical speaker.
- Guardian and Mum roles are simulated through two bots on one disclosed Telegram account.
- Automatic inactivity expiry for an unconfirmed draft is deferred.
- Intended-user testing with Mum remains pending.

The product should be described as a constrained assisted-ordering prototype, not autonomous commerce.
