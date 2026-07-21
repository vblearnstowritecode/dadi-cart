# Dadi-Cart

Dadi-Cart is a Hindi/Hinglish voice-first assisted grocery-ordering prototype for an
older adult who is comfortable speaking but not navigating commerce apps.

The current demo lets Mum build a persistent shopping list from the wider Swiggy Instamart
catalogue, using remembered brand and pack preferences when applicable. It calculates every line
and the complete item subtotal, creates a temporary fee-complete COD preview when Swiggy is
available, and routes totals above Rs 500 to a separate Guardian bot for approval. Live checkout is
disabled for the submitted demo: confirmations and Guardian decisions are conspicuously labelled
dry runs and cannot place a real order.

## How we used Codex and GPT-5.6

### Codex as the development partner

We used Codex throughout the build to turn the initial PRD into small, testable milestones; inspect
Telegram and MCP logs; implement the Python application; write regression tests; and repeatedly
verify the Mum, Swiggy and Guardian journeys end to end. Codex also helped simplify the design as
the demo evolved, document each validated step in `BUILD_LOG.md`, and audit the public repository
for credentials and private runtime data before release. Codex is part of the development workflow,
not a hidden actor inside the shopping conversation at runtime.

### GPT-5.6 inside Dadi-Cart

At runtime, `gpt-5.6-sol` is the conversational intent layer. After `gpt-4o-transcribe` converts a
Hindi/Hinglish voice note to text, GPT-5.6 receives the new transcript together with the active
session history and relevant preference candidates. The Responses API returns a schema-bound
`ParseResult`: add, remove, replace, list query, completion, cancellation, confirmation, or a
clarifying question. We use low reasoning effort because this is a narrow interactive task where
latency matters.

GPT-5.6 does **not** directly change the list, call Swiggy, calculate money, approve an order, or
place one. Deterministic Python validates the structured result, owns the SQLite session state,
resolves Swiggy product IDs, calculates every amount in integer paise, and enforces the Guardian
threshold. Finally, `gpt-4o-mini-tts` speaks a deterministic response script so the audio and text
contain the same products, quantities and totals.

## Working v0 journey

```text
Telegram Hindi/Hinglish voice notes
  -> immediate acknowledgement + gpt-4o-transcribe
  -> GPT-5.6 Sol Structured Output (low reasoning)
  -> deterministic validation + current-session SQLite list
  -> preference-aware, read-only Swiggy catalogue discovery
  -> exact line totals and item subtotal
  -> temporary live COD preview, always followed by provider-cart cleanup
  -> exact-total confirmation within five minutes
  -> Guardian FYI at Rs 500 or below / approval above Rs 500
  -> explicitly disclosed dry-run result; no real checkout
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
for implementation and live-validation evidence. [V1.md](V1.md) describes the live
Swiggy COD, guardian and explicit-preference work now being validated.

## Requirements

- Windows PowerShell
- Python 3.11 or newer
- `ffmpeg` available on `PATH`
- Node.js with `npx` for the Swiggy MCP bridge
- An OpenAI API key
- Two Telegram bots created with BotFather:
  - the interactive Dadi Cart bot;
  - the Dadi Guardian Demo bot, which sends FYIs and receives quote-bound approvals.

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

The app uses one Telegram long poller per bot token in the same Python process and stores local state
in `.runtime\dadi_cart.db`.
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
DADI_CART_SWIGGY_CATALOG_DISCOVERY=false
DADI_CART_SWIGGY_LIVE_CHECKOUT=false
DADI_CART_GUARDIAN_APPROVAL_DRY_RUN=false
DADI_CART_SWIGGY_ADDRESS_LABEL=Naya Ghar
DADI_CART_SWIGGY_MCP_AUTH_DIR=...
```

When enabled, one to five unique approved menu items use Swiggy. The service requires an initially
empty external cart, builds and validates the complete live cart, checks COD,
captures the fee-complete total, clears and rechecks the cart, and only then renders the Telegram
preview. After Telegram accepts that message, the exact live snapshot is stored separately from v0
for five minutes. Confirmation requires the exact total plus explicit order and COD intent, such as
`₹148, COD से ऑर्डर करो`. All other voice actions continue through the frozen v0 mock path.

`DADI_CART_SWIGGY_LIVE_CHECKOUT` is a separate destructive switch and defaults to false. While it is
false, valid consent is audited but no checkout-capable MCP client is constructed. The guarded code
rebuilds and compares the exact SKU, prices, complete fee set, total, address and Cash availability;
it commits a one-attempt SQLite barrier before the single checkout call. An ambiguous result is
checked against order history and is never retried automatically. Do not enable this switch until
the deliberately approved real-order validation step.

`DADI_CART_SWIGGY_CATALOG_DISCOVERY=true` enables a separate read-only arbitrary-item path. A single
spoken product is first matched against `MUM_MEMORY.md`; a hit becomes a narrow brand-and-pack query.
Without a memory match, GPT produces one concise query plus at most two brand-neutral keyword
synonyms. A hard read-only MCP client can call only saved-address lookup and `search_products`, and
the bot shows and speaks at most three relevant variants with truthful stock. It cannot read or
mutate the cart, discover payment methods, checkout, history, or orders.

For a memory hit, the bot first searches the remembered brand and pack. If that exact preference is
not confirmed in stock, it relaxes only the brand, keeps the remembered pack, and presents only the
best two alternatives to avoid overwhelming Mum. Exact-pack filtering happens before the three-result
provider cap; combos, bundles, multipacks, wrong product families and pack mismatches are rejected.
An available exact preference is added directly to the pending local shopping list with no numbered
choice step. If the exact preference is unavailable, the bot discloses the fallback and never selects
or adds an alternative until Mum explicitly chooses it.

Displayed choices and the pending arbitrary-item draft live in a restart-safe SQLite shopping
session. Explicit ordinal phrases such as `first option`, `पहला वाला`, `second option`, and
`दूसरी वाली` resolve to the exact displayed Swiggy IDs before GPT; bare quantities do not. Other
utterances are parsed with a bounded summary of the active numbered choices and pending draft, while
the current utterance remains the only source of a new intent. The session has no short timer: a new
search replaces only the numbered choices, and cancellation or a confirmed real order closes the
session. The separate final-price quote still expires after five minutes.

The live COD policy is enforced in SQLite:

- totals of **₹500 or less** can proceed after Mum's exact-total COD confirmation; Guardian receives
  a post-order FYI;
- totals **above ₹500** create a five-minute Guardian request containing the exact items, packs,
  fees, address and total; checkout cannot be reserved until its delivered Approve button is used;
- Decline, expiry, a wrong chat/user/message, a changed cart or a replay cannot place an order;
- the existing ₹1,000 prototype hard ceiling still fails closed.

For a disclosed rehearsal only, keep checkout disabled and explicitly set
`DADI_CART_GUARDIAN_APPROVAL_DRY_RUN=true`. This enables the Guardian buttons, but every message says
DRY RUN, approval reports that no real order was made, and no checkout-capable MCP client is built.
Without that flag, checkout-disabled mode creates no actionable Guardian request.

After a persisted real order, the Dadi Guardian bot receives a live-order FYI with the exact total,
COD, saved-address label and provider order ID. An uncertain checkout instead sends an urgent manual
check alert. Guardian delivery happens after provider state is stored and can never retry checkout.

The five approved Swiggy menu items resolve only these exact in-stock names and packs:

- `Amul Taaza Toned Milk`, 1 ltr
- `Potato (Batate)`, 1 kg
- `Tata Salt, Iodised Namak, Vacuum Evaporated Salt`, 1 kg
- `Fortune REF Sunflower Oil`, 870 g
- `Parle Parle-G Original Glucose Biscuits`, 800 g

The oil is deliberately labelled 870 g because Swiggy did not return an exact Fortune 1 L match.
A live reversible milk test produced a fee-complete
Rs 148.00 cart with COD available, then cleared and verified the cart. The feature-gated Telegram
branch displayed that temporary live preview successfully from a Hindi voice note; a follow-up MCP
read confirmed the external cart was empty. The confirmation and controlled-checkout boundary is
implemented and offline-tested, but real checkout remains disabled and has not been invoked.

## Explicit usual cart and memory

`MUM_MEMORY.md` is the human-readable functional preference memory used before catalogue search.
Its initial 37 rows are visibly labelled `demo_seed`; they are starting assumptions, not claims about
Mum. A hit narrows Swiggy search, while a miss uses only brand-neutral LLM query normalization.
One note can contain two to five remembered products; each exact match is searched in spoken order
and added replay-safely to the pending local draft. The bot reports anything unresolved and warns
that an unrecognized item must be said separately. Discovery never changes the provider cart.
Spoken totals are converted against the remembered pack: for example, two kilograms of remembered
1 kg dal adds two packs, while two lemons adds one remembered two-piece pack. A voice question such
as “how many items are in my list?” is interpreted by GPT-5.6; deterministic code then answers from
SQLite with the current item lines and total packs. No Swiggy call is needed.

Broad `dal` is not a toor-dal default. GPT asks which dal is wanted unless Mum explicitly names the
type or a confirmed/corrected preference already establishes it. Demo-seed memory alone cannot
silently resolve that ambiguity. The pending clarification is stored in the active SQLite session,
so a reply such as “toor dal” completes the original dal-and-lemon request rather than losing the
other items; it is cleared after resolution or session closure.

After a successful real order, Mum receives a memory review listing only the ordered items and
already-active memories. Nothing is learned or deleted automatically, and a bare “haan” changes
nothing. An explicit answer updates the SQLite audit record and atomically rewrites
`MUM_MEMORY.md`, then refreshes the bot's in-process memory. Searches, drafts, previews and mock
orders cannot write this file. Examples:

- `दूध और नमक याद रखो` saves only those ordered-item preferences.
- `तेल भूल जाओ` soft-deletes that preference while preserving order/audit history.
- `इस order को usual cart बनाओ` replaces the single saved usual with the latest successful order.
- `मेरा usual cart बनाओ` performs fresh MCP discovery, stock, price, fee and COD checks, then creates
  a new five-minute quote requiring exact-total consent; it never reuses stale price or SKU data.
- `usual cart भूल जाओ` removes the reusable cart but not its source order.

## Five-item catalog

The current v1 branch exposes five bounded products. The v0 tag preserves its original 1 L oil demo;
the live v1 menu uses the exact available 870 g pack:

- Amul Taaza milk, 1 litre
- Potatoes, 1 kilogram
- Tata Salt, 1 kilogram
- Fortune REF sunflower oil, 870 grams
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
- `src/dadi_cart/live_checkout.py` — immutable live quotes and once-only COD checkout state
- `src/dadi_cart/guardian_bot.py` — authenticated high-value Approve/Decline callback flow
- `src/dadi_cart/preferences.py` — versioned usual cart and explicit, soft-deletable item memories
- `tests/` — deterministic safety, state, replay and delivery coverage

## Known v0 limitations

- The v1 branch proves live Zepto search, exact-pack resolution, reversible cart mutation, and a
  `confirmOrder=false` preview; Telegram still uses the fixed v0 catalog and mocked quote/order path.
- Checkout remains disabled because Zepto's payment-method and preview responses contradicted each
  other about COD, and the preview did not expose a stable quote ID or freshness contract.
- Swiggy does not expose an Instamart cancellation tool through this MCP. A placed order must be
  cancelled through Swiggy's app/customer-care flow; Dadi-Cart must not claim in-bot cancellation.
- No real provider order, payment or fulfillment is enabled.
- One allowlisted user, one active cart and one Python process with two token-specific pollers.
- Telegram allowlisting does not authenticate the physical speaker.
- Guardian and Mum roles are simulated through two bots on one disclosed Telegram account.
- Automatic inactivity expiry for an unconfirmed draft is deferred.
- Intended-user testing with Mum remains pending.

The product should be described as a constrained assisted-ordering prototype, not autonomous commerce.
