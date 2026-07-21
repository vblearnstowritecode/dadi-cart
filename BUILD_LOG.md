# Dadi-Cart Build Log

This is the durable handoff for the main v0 implementation task. Read it with
`AGENTS.md` and `V0_SPEC.md` before resuming work in a different Codex task.

## Current status — 20 July 2026

### Product decision

v0 is a real Telegram Hindi voice experience backed by a five-item local catalog
and a clearly disclosed mock checkout. Its primary test is whether a user can
understand and transaction-specifically confirm the intended cart.

### Step 1 — Text cart-intent parser: complete

Built:

- Five fixed usual products with IDs, pack sizes, prices, and Hindi/Hinglish aliases.
- A structured schema for add, remove, replace, confirm, cancel, and clarify.
- GPT-5.6 Sol parsing through the Responses API with Structured Outputs and low reasoning.
- No model tools or function calls.
- Deterministic prechecks for corrections and mixed affirmation/negation.
- Deterministic validation of product IDs, quantities, action combinations, and confirmation totals.
- An isolated Python environment and automated tests.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 17 passed

.\.venv\Scripts\python.exe .\scripts\smoke_parser.py
# 5 live cases passed
```

Live cases covered:

- A normal two-item Hindi/Hinglish request.
- Ambiguous milk pack arithmetic.
- A mid-utterance quantity correction.
- A negative/exclusion request.
- Unrelated incidental speech.

Observed GPT-5.6 parser latency was directionally 4–6 seconds per model-backed
utterance. Per-stage instrumentation has not yet been added.

Security and repository hygiene:

- `.env` is ignored by Git.
- The repository secret scan was clean.
- No real cart, checkout, payment, Telegram, STT, TTS, or database exists yet.

### Step 2 — Voice-in: complete

Target flow:

```text
Telegram voice note
  -> immediate acknowledgement
  -> temporary audio download
  -> gpt-4o-transcribe
  -> transcript reply
  -> temporary file deletion
```

Boundaries:

- Allow exactly one configured Telegram chat/user.
- Do not connect the transcript to the cart parser yet.
- Do not retain audio.
- Record acknowledgement, download, STT, and total latency.

Done when:

- An allowed user sends a Hindi/Hinglish voice note and receives an accurate transcript.
- The acknowledgement is sent before transcription begins.
- An unapproved sender is ignored or rejected without downloading audio.
- Temporary audio is deleted after both successful and failed transcription.
- Offline tests and one live Telegram trial pass.

Implementation:

- A dedicated Telegram bot uses long polling and accepts only the configured chat ID.
- The acknowledgement is sent before Telegram audio is downloaded.
- Telegram OGG/Opus audio is converted to mono 16 kHz WAV with FFmpeg.
- `gpt-4o-transcribe` returns the Hindi/Hinglish transcript.
- A temporary directory removes source and converted audio after success or failure.
- The Telegram reply shows acknowledgement, download, conversion, STT, and total latency.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 27 passed
```

- A real FFmpeg OGG-to-WAV conversion passed.
- The bot token and allowlisted chat ID were validated against Telegram.
- The intended user sent “Doodh aur do kilo aloo bhej do” as a real voice note.
- The immediate acknowledgement and final transcript both worked correctly.
- The running bot log contains no traceback and no bot token.

Security incident and resolution:

- The first launch exposed the original Telegram token in routine HTTP request logs.
- Both bot processes were stopped and the ignored runtime logs were deleted.
- The token was revoked and replaced.
- HTTP request logs are now suppressed and a redaction filter plus regression test prevents recurrence.

### Step 3 — Connect voice to cart interpretation: complete

Target flow:

```text
Telegram voice note
  -> acknowledgement
  -> gpt-4o-transcribe
  -> GPT-5.6 structured cart parser
  -> deterministic validation
  -> Hindi text interpretation or clarification
```

This step will not persist a cart, calculate a quote, generate TTS, or create a
mock order. It only joins the two independently validated abilities.

Implementation:

- The STT transcript is passed to the GPT-5.6 Sol Structured Output parser.
- Deterministic validation runs before any user-facing interpretation.
- Deterministic rendering shows known catalog items and quantities.
- Clarification results show only the question and never an add instruction.
- The response and logs include STT, parser, and total latency without transcript or identity data in logs.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 31 passed
```

Two real Telegram voice trials passed:

1. Normal request: Amul Taaza 1L × 1 and Potatoes 1kg × 2 were interpreted correctly.
   - ack 0.80s; download 1.43s; conversion 0.11s; STT 2.39s; parse 3.46s; total 8.19s.
2. Ambiguous milk request: the bot asked for pack clarification and showed no add instruction.
   - ack 0.80s; download 1.45s; conversion 0.07s; STT 1.57s; parse 3.30s; total 7.19s.

The live log had no traceback and contained no bot token.

### Step 4 — Persist a versioned draft cart: offline complete, live trial pending

Target flow:

```text
validated add/remove/replace action
  -> deterministic cart engine
  -> SQLite transaction
  -> incremented cart version
  -> Telegram text summary
```

Boundaries:

- One active cart for the allowlisted user.
- A clarification or parsing failure must not change the cart.
- Maximum five distinct lines and five packs per line.
- Every successful edit increments the cart version.
- No quote, fees, TTS, confirmation, or mock checkout yet.

Implementation:

- Built-in SQLite stores one active cart, its lines, and an append-only cart edit event per version.
- A complete utterance is applied as one `BEGIN IMMEDIATE` transaction and increments the version once.
- Cart line IDs survive quantity changes and replacements.
- Telegram chat/update IDs are stored as idempotency keys, so a retried update cannot be applied twice; replay replies are explicitly labelled.
- The Telegram response is rendered from the saved database snapshot, not from the model proposal.
- Clarifications never call the store. Invalid, impossible, duplicate-add, and colliding edits roll back fully.
- Adding a product already present fails closed and asks for the intended total quantity rather than guessing whether to set or increment it.
- Removing without a quantity deletes the line; removing a stated quantity decrements exactly that amount.
- Replacing preserves the source quantity unless a new quantity was explicitly stated.
- Current cart rows are mutable. `cart_events` is the audit history. Immutable `orders` and `order_lines` remain deferred until the mock-order step.
- A post-commit Telegram delivery failure never asks the user to repeat an edit that may already be saved.
- The runtime database path is anchored to the project root, pending updates survive restarts, and only the configured user in a private chat is authorized.

Offline validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 45 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

Covered persistence across a store restart, atomic multi-item edits, one version per utterance,
stable line IDs, partial/full removal, replacement, collision rollback, late-action rollback,
five-line capacity, failed-edit no-write behavior, and Telegram retry deduplication.

Live validation still required: send one new voice cart request, verify the saved versioned summary,
then send an ambiguous request and verify the version does not change.

Live validation completed:

- The persisted cart reached version 1 with Amul Taaza 1L × 1 and Potatoes 1kg × 2.
- SQLite contains exactly one cart edit event for that version.
- The user confirmed the Telegram result was correct.

### Step 5 — Deterministic text quote: offline complete, live trial pending

Target flow:

```text
saved cart snapshot
  -> integer-paise price calculation
  -> immutable quote + quote-line snapshots in SQLite
  -> disclosed Hindi demo text quote
```

Fee contract:

- Catalog prices are fixed and tax-inclusive.
- Mock delivery fee: ₹20.
- Mock handling fee: ₹5.
- Mock COD fee: ₹0.
- Mock surge fee: ₹0.
- GPT does not calculate, modify, or validate money.

Safety design:

- The quote is bound to the exact cart ID and version and snapshots display names, pack sizes, quantities, unit prices, and line totals.
- Re-preparing the same cart version returns the same quote instead of creating a duplicate.
- Any later successful cart edit invalidates the previous quote atomically while preserving it for audit.
- The text response is explicitly a demo quote and says no real order was placed.
- This step leaves the quote in `prepared` state with no expiry. It is not confirmation-ready.
- The future 60-second confirmation window starts only after the next TTS step successfully delivers the full voice read-back.

Offline validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 53 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

Covered exact line/fee/total arithmetic, empty-cart rejection, SQLite restart persistence,
same-version idempotency, stale-version rejection, immutable historical snapshots, edit
invalidation, deterministic Hindi rendering, and Telegram clarification/no-quote behavior.

Live validation still required: add one new product to the current version-1 cart and verify
that Telegram displays the version-2 text quote and exact payable total.

Live validation completed:

- The user added Tata Salt 1kg × 1 to the existing cart.
- Telegram displayed cart version 2, ₹165 item subtotal, ₹25 disclosed mocked fees, and ₹190 payable total.
- The user confirmed the text quote was correct.

### Step 6 — GPT TTS quote read-back: offline complete, live trial pending

Target flow:

```text
persisted prepared quote
  -> deterministic Hindi speech script
  -> gpt-4o-mini-tts (`marin`, Opus)
  -> Telegram voice-note delivery
  -> atomic quote=`presented`, cart=`quoted`, expiry=delivery+60s
```

Safety design:

- TTS receives a deterministic script built only from the persisted quote snapshot; it does not write or recalculate any amount.
- The script and Telegram caption disclose that the voice is AI-generated and the order is mocked.
- The script repeats the payable total and currently tells the user not to confirm because confirmation handling is the next slice.
- Quote activation occurs only after Telegram accepts the voice note.
- Activation atomically rechecks owner, cart version, draft state, prepared quote status, and the Telegram update that created that cart version.
- The stored script, source update ID, outbound voice message ID, presentation timestamp, and expiry bind the future consent check to this delivery.
- A duplicate activation cannot restart or extend the original 60-second window.
- TTS, text, voice-delivery, or activation failure leaves the quote unconfirmable.
- Temporary input/output audio is deleted after success and all tested failures.
- A clarification invalidates any prepared/presented quote without changing cart lines or version.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 61 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

One real OpenAI API smoke test passed against the stored ₹190 quote:

- `gpt-4o-mini-tts` returned a valid Ogg/Opus file (`OggS`, 464,515 bytes).
- TTS generation took 36.91 seconds for the 551-character Hindi script.
- The temporary audio file was deleted immediately.

Live validation still required: make one safe cart edit, receive both the exact text quote and
AI-generated Telegram voice note, then verify SQLite records the same quote as `presented` with
a 60-second expiry. Confirmation remains intentionally unsupported.

Live validation completed:

- The user added Fortune sunflower oil 1L × 1, creating cart version 3.
- Telegram displayed ₹320 item subtotal, ₹25 mocked fees, and ₹345 payable total.
- The AI-generated Hindi voice note clearly read the cart and ₹345 total; the user confirmed it worked.
- SQLite recorded quote 2 as `presented`, cart 3 as `quoted`, the exact 618-character spoken script,
  source Telegram update ID, outbound voice message ID, and an expiry exactly 60 seconds after presentation.
- Live timing: ack 0.84s; download 1.44s; conversion 0.09s; STT 4.35s; parse 2.32s;
  TTS 9.71s; total 21.89s.
- The live log contained no traceback. Telegram polling was stopped at the end of the session to avoid
  accidental overnight API usage.

## End-of-day checkpoint — 20 July 2026

Working journey:

```text
Hindi/Hinglish Telegram voice note
  -> immediate acknowledgement
  -> gpt-4o-transcribe
  -> GPT-5.6 Sol Structured Output
  -> deterministic validation
  -> atomic versioned SQLite cart
  -> immutable integer-paise mock quote
  -> deterministic Hindi script
  -> gpt-4o-mini-tts Opus voice note
  -> quote bound to cart version and 60-second presentation window
```

Current durable demo state:

- Cart version 3, state `quoted`.
- Amul Taaza milk 1L × 1.
- Potatoes 1kg × 2.
- Tata Salt 1kg × 1.
- Fortune sunflower oil 1L × 1.
- Presented mock payable total: ₹345.
- No confirmation, mock order, real checkout, or payment occurred.

Tomorrow's next step — total-specific consent:

1. Accept a spoken confirmation only when it contains the exact persisted ₹345 total.
2. Require current cart version 3, current quote ID, state `quoted`, matching source ordering,
   and arrival before the persisted expiry.
3. Reject bare “haan,” wrong totals, expired totals, and totals for an older cart version.
4. Do not create a mock order yet; first validate the confirmation state transition in isolation.
5. Because today's quote is expired, create a fresh cart version/read-back before the live consent trial;
   never silently extend quote 2's window.

Resume by reading `AGENTS.md`, `V0_SPEC.md`, and this file. Start the bot only when ready for a live test.

### Step 7 — Exact-total consent: happy path validated live

Implemented flow:

```text
spoken confirmation
  -> gpt-4o-transcribe
  -> GPT-5.6 Sol extracts one structured confirmation amount
  -> deterministic current quote/version/time/order checks
  -> cart + immutable quote become `confirmed` atomically
```

Safety behavior:

- A bare “haan” is not confirmation and does not consume or extend the live quote.
- The spoken amount must equal the persisted payable total exactly in paise.
- The quote and cart must be for the same current cart version and be in `presented`/`quoted` state.
- The confirmation Telegram update and message must follow the update and outbound voice message that presented the quote.
- Confirmation attempts are stored separately and replayed Telegram updates are idempotent.
- Wrong totals leave a still-live quote available for retry. Expired quotes return the cart to draft.
- Acceptance changes only the cart and quote states. It does not create a real order, mock order, checkout, or payment.
- Any later cart edit invalidates the prior confirmed quote and creates a new cart version.

Usability finding and decision:

- The first exact ₹435 live attempt arrived after the original 60-second window and was correctly rejected as expired.
- Because the timer begins when Telegram receives the audio—not when the user finishes listening—the read-back itself consumed too much of that window.
- The confirmation window was increased to 120 seconds. Exact-total, cart-version, ordering, and replay checks were left unchanged.
- The deterministic Hindi script now tells the user to repeat the total within two minutes.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 86 passed
```

One real GPT-5.6 parser smoke test passed:

- “हाँ” -> `clarify`, with no confirmation amount.
- “चार सौ पैंतीस रुपये” -> `confirm`, `43500` paise.

Live Telegram happy path completed:

- A fresh edit created cart version 8 and quote 7 with a ₹435 payable total.
- The quote was presented at `2026-07-21T07:40:25.240178+00:00` with expiry at
  `2026-07-21T07:42:25.240178+00:00`.
- The user spoke ₹435; GPT extracted `43500` paise.
- SQLite recorded both the spoken and expected amounts as `43500`, outcome `accepted`, at
  `2026-07-21T07:40:56+00:00`—31 seconds after presentation.
- Cart version 8 and quote 7 are both `confirmed`.
- There is still no `orders` table, so this acceptance could not create an order.

Still to validate live before closing the consent slice: bare “haan,” wrong total, expired total under
the new 120-second rule, and an old-version total. These cases already pass deterministic automated tests.

Live unsafe-trial findings and follow-up:

- On quote 8 for ₹378, bare “हाँ” was logged as `bare_affirmation`; the cart stayed `quoted` and the quote stayed `presented`.
- A spoken ₹377 was logged against expected ₹378 as `wrong_total`; the live quote again remained available for retry.
- A later amount attempt produced a clarification, which exposed an overly destructive behavior: every non-bare clarification invalidated the quote, even when the utterance looked like a total rather than a cart edit.
- The handler now distinguishes an unclear amount-like utterance from an unclear cart edit. The former is logged as `unclear_amount` and preserves the quote's original deadline; the latter still invalidates the quote.
- Amount-like detection never interprets or accepts a value. Acceptance still requires GPT's schema-valid positive amount followed by the exact deterministic quote checks.

Validation after the fix:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 98 passed
```

Live validation of the new `unclear_amount` retry behavior remains pending.

Live `unclear_amount` validation completed:

- Cart version 10 produced quote 9 for ₹435.
- The user deliberately said a corrected/ambiguous amount phrase. It was logged as `unclear_amount` at
  `2026-07-21T07:51:49+00:00` with expected amount `43500` paise and no extracted spoken amount.
- The cart remained `quoted`, quote 9 remained `presented`, and its original deadline did not change.
- The user then clearly spoke ₹435. The same quote was accepted at `2026-07-21T07:52:34+00:00` and both
  cart version 10 and quote 9 became `confirmed`.
- This proves an unclear amount can be retried without creating a new cart version or silently extending consent.

Final v0 usability decision for the confirmation window:

- The intended user may need more time to listen, understand, and respond than the prototype developer.
- New quotes now remain confirmable for five minutes (300 seconds), starting only after Telegram accepts the voice read-back.
- The script explicitly says “पाँच मिनट के अंदर.”
- Failed attempts still cannot restart or extend the stored deadline.
- Exact amount, current cart version, Telegram ordering, replay protection, and edit invalidation are unchanged.

Validation after the five-minute change:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 98 passed
```

### Step 8 — Immutable mock order + dual-bot guardian FYI: live validated

Implemented terminal flow:

```text
exact confirmed quote
  -> one immutable SQLite mock order
  -> Dadi Cart mock-order receipt
  -> Dadi Guardian Demo FYI
```

Design and safety behavior:

- A mock order can be created only from a quote and cart that are both `confirmed` at the same current cart version.
- The confirmed amount must still equal the persisted payable total exactly.
- `mock_orders.quote_id` is unique, so Telegram retries return the same order instead of creating another.
- The mock order copies every item, unit price, line total, subtotal, mocked fee, payment method, and payable total from the immutable quote.
- The user's receipt and guardian FYI delivery timestamps/message IDs are stored separately.
- A guardian delivery failure cannot duplicate the mock order; repeating the same total recovers the existing order and retries missing delivery.
- Both chats clearly disclose `MOCK ORDER`, `DEMO`, and that no real purchase was made.
- No Zepto, checkout, payment, fulfillment, or other commerce API is called.
- The Guardian bot is an outbound-only second Telegram bot. For the video, both roles are deliberately simulated on one Telegram account and this is disclosed in the FYI.
- Both Telegram tokens are redacted from runtime logging.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 107 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

Live dual-bot validation completed:

- Repeating the already-confirmed ₹435 total completed the terminal flow for cart version 10 and quote 9.
- Exactly one mock order was stored: `DC-0001`, status `mock_ordered`.
- The immutable snapshot contains five lines, ₹410 subtotal, ₹20 mock delivery, ₹5 mock handling,
  ₹0 mock COD, ₹0 mock surge, and ₹435 payable total.
- The stored confirmed amount is also ₹435.
- Dadi Cart receipt delivery was recorded with Telegram message ID 78.
- Dadi Guardian Demo FYI delivery was recorded with Telegram message ID 4.
- The user confirmed the two-chat experience worked on one phone.

### Step 9 — Cancellation, session boundary, and repeat-last: live validated

Implemented session rules:

- One user has one active cart session.
- Confirmation, mock ordering, or cancellation closes that session.
- The next ordinary grocery edit after a terminal state starts from an empty cart; it cannot silently modify the previous order.
- Old quotes, confirmations, mock orders, cancellations, and item snapshots remain immutable history.
- `repeat_last` copies the latest mock order into a new draft session. The copy is editable and receives a fresh quote; it is never automatically confirmed or ordered.
- Automatic inactivity expiry for unconfirmed drafts is deferred. Quote confirmation still has its separate five-minute window.

Cancellation behavior:

- `cancel` is a schema-valid terminal GPT action with no product or amount payload.
- Cancelling an active draft/quote invalidates its confirmation path and closes the session.
- Cancelling a stored mock order changes only its local status to `mock_cancelled`; no external commerce cancellation is claimed.
- A matching Dadi Guardian Demo cancellation update is sent and its Telegram delivery evidence is stored.
- Cancellation and repeat-last Telegram updates are idempotent.

Preference/history foundation:

- The latest mock order can be reused by saying “पिछली बार वाला कार्ट फिर से बनाओ.”
- This produces a normal editable draft, allowing Mum to remove, add, or replace items before hearing and confirming a new total.
- Broader preference learning is specified separately for v1 in `V1.md`; v0 does not silently infer permanent preferences.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 120 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

Real GPT-5.6 parser smoke tests:

- “रद्द कर दो” -> `cancel`.
- “पिछली बार वाला कार्ट फिर से बनाओ” -> `repeat_last`.

Live Telegram cancellation:

- Cart version 10 / mock order `DC-0001` was cancelled.
- Cart advanced to version 11, state `cancelled`.
- `DC-0001` became `mock_cancelled`; its ₹435 snapshot remained intact.
- Guardian cancellation FYI delivery was recorded with message ID 5.

Live repeat-last:

- The user requested the previous cart again.
- Cart version 12 contains the same five items as a new session and quote 10 was presented for ₹435.
- The state is `quoted`, not confirmed or ordered.
- The mock-order count remains exactly one, and `DC-0001` remains historical `mock_cancelled`.

## v0 closeout — 21 July 2026

- The leftover repeated-cart quote was administratively cancelled through the persisted `cancel_current` transaction using a non-Telegram closeout request key.
- Cart version 13 is `cancelled`; this was housekeeping, not an additional user-validation claim.
- Added `README.md` with Windows setup, environment variables, run/test commands, architecture, safety boundaries, repository map, fixed catalog, and limitations.
- Updated `AGENTS.md` to require reading `V1.md` before Zepto MCP, live checkout, guardian-payment, or preference-learning work.
- Added `V1.md` covering the planned Zepto MCP proof, COD/guardian-payment choice, and explicit/correctable preference learning.

Final v0 verification:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 120 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed

git diff --check
# passed (line-ending notices only)
```

Security closeout:

- `.env` and `.runtime/dadi_cart.db` are confirmed ignored by Git.
- No common OpenAI/Telegram credential pattern was found in tracked files.
- No exact value loaded from `.env` was found in any tracked file.
- Secret values were never printed by the closeout scan.

Next bounded step: preserve this state as the v0 Git checkpoint, then begin a read-only Zepto MCP capability test using the requirements and failure modes in `PRD.txt` and `V1.md`.

## v1.0a Step 1 — Zepto MCP public capability gate

The v0 checkpoint was preserved as commit `2491233` with annotated tag `v0`. Zepto work now
continues separately on branch `codex/zepto-mcp-v1`.

Read-only checks completed without OAuth, account access, tool invocation, cart mutation, or order
placement:

- The official endpoint `https://mcp.zepto.co.in/mcp` is live and uses Streamable HTTP.
- An unauthenticated MCP `initialize` request returns `401 Unauthorized` and advertises protected
  resource metadata plus the `tools:read` scope.
- The protected-resource metadata advertises separate `tools:read` and `tools:write` scopes and the
  authorization server `https://auth.zepto.co.in`.
- The authorization server advertises authorization-code and refresh-token grants, PKCE `S256`,
  dynamic client registration, and public clients.
- Zepto's official README documents live search, account-synchronized cart management, real order
  placement, order history, and COD. It explicitly states that there is no sandbox.

This proves reachability and the public authentication contract only. It does not yet prove tool
schemas, account access, search quality, a fee-complete final quote, address/cart-specific COD,
quote freshness, checkout idempotency, timeout reconciliation, substitutions, or cancellation.

Next bounded step: authenticate through Zepto's official mobile-number/OTP flow with read-only scope,
then list and classify the available tools without invoking any cart or order mutation.

## v1.0a Step 2 — Authenticated discovery and live search

Authentication and read-only discovery were validated against a real Zepto account:

- Codex's native MCP OAuth client reached Zepto but dynamic client registration returned `403
  Forbidden` twice. This is a Zepto OAuth compatibility/reliability risk, not a Dadi-Cart failure.
- Zepto's officially documented `mcp-remote` fallback completed the mobile-number/OTP flow.
- OAuth material is held in `mcp-remote`'s user-local credential store outside this repository. Token,
  verifier, callback, and OTP values were not printed or copied into project files.
- Authenticated `tools/list` succeeded and returned 23 tools.
- Tool schemas were classified before invocation. Search, address listing, cart viewing, payment-method
  discovery, payment-status checks, and order/history reads advertise read-only hints. Cart/address/user
  updates and checkout tools were not invoked.
- The order tools' annotations cannot be trusted as a safety boundary: several order-creation tools omit
  `readOnlyHint` and report `destructiveHint: false` even though their descriptions say they place real
  orders. Dadi-Cart must enforce its own explicit allowlist.
- A first search correctly failed closed with `Store not selected`.
- The user selected the saved address label `new home`; Zepto resolved it to a serviceable store.
- A live read-only search for `Amul Taaza Milk 1L` then returned ten results. The relevant result was
  `Amul Taaza Homogenised Toned Milk (Tetra Pack)`, `1 pack (1 L)`, ₹77, with stock available.

No past-order/history tool, cart mutation, payment tool, or order-placement tool was called.

Next bounded step: build a small Dadi-Cart Zepto client that performs authenticated read-only product
search through a strict output schema and explicit tool allowlist, then replace one fixed-catalog lookup
with a live Zepto lookup while leaving quote and checkout disabled.

## v1.0a Step 3 — Read-only Zepto catalog client

Implemented `src/dadi_cart/zepto.py` as a narrow MCP boundary:

- The public API exposes only `search_products`; there is no generic model-selectable tool call.
- The subprocess command is a fixed argument list with no shell execution.
- The official bridge and inspector versions are pinned for repeatability.
- OAuth credentials remain in the bridge's user-local credential store and are never read or logged by
  Dadi-Cart.
- Only product ID, variant/store product IDs, name, pack size, integer-paise price/MRP and stock enter
  the application. Descriptions, reviews, widget metadata and all unknown fields are discarded.
- Missing IDs, pack size or price, malformed JSON, unsafe counts, invalid prices, server errors and
  subprocess failures fail closed.
- A hard timeout terminates the complete Windows subprocess tree rather than leaving an MCP bridge
  running in the background.

Added `scripts/smoke_zepto_search.py` for a developer-visible live lookup. It prints only sanitized
catalog fields and uses ASCII currency formatting so Windows PowerShell cannot corrupt the result.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 136 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed

.\.venv\Scripts\python.exe scripts\smoke_zepto_search.py Amul Taaza Milk 1L
# passed against the authenticated `new home` store
```

The live result included `Amul Taaza Homogenised Toned Milk (Tetra Pack)`, `1 pack (1 L)`,
Rs 77.00, stock 10. No history, cart, payment or order tool was called.

The first ranked milk result was a 500 ml pouch, not the requested 1 L pack. An explicit usual
resolver was therefore added for `amul_taaza_1l`. It requires the `amul`, `taaza`, and `milk` name
tokens, an exact 1 L/1000 ml pack, positive known stock, and exactly one matching live SKU. Wrong
packs, zero/unknown stock, multiple matches, and unapproved local product IDs fail closed. The live
usual-resolution smoke test selected the 1 L tetra pack at Rs 77.00.

Next bounded step: verify whether Zepto can produce a fee-complete, address-specific preview with COD
availability while `confirmOrder` is false. This requires an explicitly approved temporary Zepto cart
mutation; no order-placement test should occur until that preview contract is understood.

## v1.0a Step 4 - Isolated write authentication and safe order preview

A fresh-context investigation showed that the earlier `invalid_grant` did not mean Zepto rejected
write access. The failure came from local OAuth state: concurrent or stale `mcp-remote` processes on
Windows can share and overwrite the PKCE verifier used during the browser/OTP flow. Authentication
succeeded when one client process used a dedicated `MCP_REMOTE_CONFIG_DIR`, requested
`tools:read tools:write`, and was allowed to complete without another bridge process.

The original read-only credential profile was restored unchanged. The isolated read/write profile is
stored outside the repository. No OTP, access token, refresh token, verifier, callback URL, saved
address, or account identifier was written to tracked files or printed in the recorded result.

The second issue was the test client. Separate Inspector CLI calls did not preserve the same MCP
transport session, and its command-line encoding did not deliver the `cartItems` array as Zepto
expected. A single Streamable HTTP MCP session, with the real JSON array passed directly, fixed the
problem.

Live capability probe, performed only after explicit approval:

1. Selected the already approved saved address and searched for the exact Amul Taaza 1 L usual.
2. Added exactly one `Amul Taaza Homogenised Toned Milk (Tetra Pack)` at Rs 77.00.
3. Verified the live Zepto cart contained exactly that one item.
4. Called `create_order` only with `confirmOrder=false`.
5. Received a preview for Rs 107.00: Rs 77.00 item price plus Rs 30.00 delivery fee.
6. Verified the response was a preview, was deliverable, required confirmation, and did not change
   the latest order in order history.
7. Removed the test item in the same authenticated session and verified the Zepto cart was empty.

`confirmOrder=true` was never sent. No order was placed, no payment was initiated, and the live cart
was returned to its original empty state.

The probe exposed two checkout blockers:

- `get_payment_methods` said online payment was available and COD was unavailable for this order,
  while the `create_order(confirmOrder=false)` preview selected `COD`. Dadi-Cart must fail closed and
  cannot treat either response alone as proof that COD is available.
- The preview exposed no stable quote ID, expiry/freshness contract, or delivery ETA. Its structured
  subtotal, packaging fee, taxes, and discount fields were null even though the item price, delivery
  fee, and total reconciled arithmetically.

Conclusion: Zepto MCP read/write authentication, real cart mutation, and a non-ordering order preview
are proven. A safe production adapter and a reconciled, freshness-bound payment/quote contract remain
required before any real checkout can be enabled.

## v1.0a Step 5 - Swiggy Instamart COD capability probe

Because Zepto returned contradictory COD signals, the official Swiggy Instamart MCP at
`https://mcp.swiggy.com/im` was tested as the COD provider fallback.

Authentication and discovery:

- OAuth completed through Swiggy's phone/OTP browser flow using an isolated local credential profile.
- Authenticated `tools/list` returned 14 Instamart tools.
- `get_cart` and `get_payment_options` are read-only. `checkout` is destructive, non-idempotent, and
  places the real order; it was never called.
- The initial live Instamart cart was empty.

The first mutation attempt through separate Inspector processes failed without changing the cart.
The same correctly shaped request then succeeded when search, cart mutation, and payment discovery
used one persistent authenticated MCP transport session. This mirrors the session-lifecycle issue
found during the Zepto probe and means the production adapter must preserve one MCP session across a
commerce operation.

Live Naya Ghar capability probe:

1. Resolved one in-stock `Amul Taaza Milky Milk`, 500 ml, Rs 30.00 and added quantity one.
2. `get_cart` returned a fee-complete payable total of Rs 101.00: Rs 30.00 item, Rs 12.00 handling,
   Rs 20.00 small-cart fee, Rs 30.00 delivery, and Rs 9.00 GST/charges.
3. `get_payment_options` explicitly returned `cod.available=true`, display name `Pay on delivery`,
   and enabled payment code `Cash` for that exact live address/cart.
4. `clear_cart` was called exactly once and the final `get_cart` verified zero items, absent cart,
   and zero total.

No checkout, order, payment, or saved-address mutation occurred. The live result proves that Swiggy
Instamart offered COD for this exact address and Rs 101.00 cart at probe time. Availability must still
be checked again on every real cart immediately before Dadi-Cart reads back the final total.

Provider decision: build the v1 COD path against Swiggy Instamart. Keep Zepto checkout disabled unless
its payment-method and COD-preview contradiction is resolved. No real checkout is enabled yet.

## v1.0a Step 6 - Persistent Swiggy MCP client boundary

Implemented `src/dadi_cart/swiggy.py` as the production foundation for the selected COD provider:

- One long-lived `mcp-remote` stdio bridge carries all calls to Swiggy's Streamable HTTP endpoint,
  preserving the authenticated transport session that Instamart cart operations require.
- OAuth material remains in an isolated user-local credential directory selected by
  `DADI_CART_SWIGGY_MCP_AUTH_DIR`; Dadi-Cart never reads or logs token contents.
- The hard allowlist contains only saved-address listing, product search, cart replacement, cart
  review, payment-option discovery, and cart clearing.
- `checkout`, order/history, tracking, address mutation, and support-report tools are inaccessible.
- Only sanitized address labels/IDs, live SKU IDs, names, packs, display prices, cart items, bounded
  fee lines, payable total, and enabled payment codes cross the MCP boundary.
- Cart requests are bounded to five lines and five units per line. Duplicate live SKUs, unsafe text,
  malformed responses, unknown errors, missing totals, and unverified cleanup fail closed.
- Every successful cart replacement is followed by an authoritative `get_cart`; every clear is
  followed by an empty-cart verification.
- Windows process-tree cleanup prevents a timed-out bridge from being left in the background.

Added `scripts/smoke_swiggy_read.py`, which exposes only sanitized address labels, current cart state,
and optional product search. It has no mutating or checkout path.

Validation:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 152 passed

.\.venv\Scripts\python.exe -m compileall -q src scripts tests
# passed
```

A live read-only smoke test reused the authenticated isolated profile through the new transport:

- Eight saved address labels were sanitized successfully; no address line, phone number, or ID was
  printed.
- `get_cart` verified the Instamart cart remained empty with zero payable total.
- An address-specific search for `Amul Taaza milk` returned 39 validated variants.
- No cart mutation, payment, order, history, or checkout tool was called.

Next bounded step: resolve one approved Dadi-Cart usual to exactly one Swiggy SKU/pack, then validate
cart replacement and fee/COD parsing live while keeping checkout inaccessible.

## v1.0a Step 7 - First Swiggy usual and live COD cart

Added the first explicit Swiggy usual mapping, `amul_taaza_1l`:

- Search phrase: `Amul Taaza Milk 1L`.
- Exact normalized product name: `Amul Taaza Toned Milk`.
- Exact single-pack size: `1 ltr`, `1 l`, or `1000 ml`; multipacks do not match.
- The address-specific search result must expose `isInStockAndAvailable=true`.
- Zero matches, multiple matches, unknown stock, a renamed product, a different milk, and an
  unapproved local product ID all fail closed before cart mutation.

The live search returned another distinct single-litre Amul Taaza product plus several multipacks.
The stricter mapping correctly selected only `Amul Taaza Toned Milk`, `1 ltr`, Rs 77.00, in stock.

The first live cart read exposed Swiggy's actual non-empty response shape: item name and price use
`itemName` and `discountedFinalPrice`, while bill lines are nested under
`billBreakdown.lineItems`. The sanitizer was updated and covered with regression tests before the
final probe.

Final reversible Naya Ghar probe through one persistent session:

- Cart contained exactly one mapped milk, quantity one, unit and line price Rs 77.00.
- Bill lines were Item Total Rs 77.00, Handling Fee Rs 12.00, Small Cart Fee Rs 20.00,
  Delivery Partner Fee Rs 30.00, and GST and Charges Rs 9.00.
- The authoritative payable total was Rs 148.00.
- `get_payment_options` returned COD available with display name `Pay on delivery` and payment code
  `Cash`. It also advertised UPI, but no online-payment path was tested or invoked.
- `clear_cart` ran exactly once after the probe; the final cart had zero items and zero total.

`checkout` remained outside the client's allowlist. No order, payment, history, tracking, or address
mutation occurred.

Next bounded step: connect a one-item Swiggy live-cart/fee/COD preparation path to the Telegram
journey while leaving both exact-total acceptance and real checkout disconnected.

## v1.0a Step 8 - Feature-gated Telegram live preview

Implemented a deliberately narrow Telegram-to-Swiggy preparation branch:

```text
one validated add action: amul_taaza_1l x 1
  -> temporary persistent Swiggy session
  -> require uniquely selected saved-address label and initially empty external cart
  -> resolve exact in-stock usual
  -> replace cart with exactly one live SKU
  -> authoritative cart items, bill lines, total, and COD check
  -> clear and re-read external cart
  -> Telegram text preview only after verified cleanup
```

Safety boundaries:

- The branch is disabled by default and requires `DADI_CART_SWIGGY_LIVE_PREVIEW=true`, an explicit
  saved-address label, and the isolated MCP credential directory.
- Only one `add amul_taaza_1l quantity 1` action is eligible. Multiple items, other products,
  corrections, confirmations, cancellation, repeat-last, and clarifications remain on v0.
- The live branch does not call the SQLite cart/quote stores, TTS, confirmation handling, guardian
  notification, order history, payment, tracking, or checkout.
- A nonempty pre-existing Swiggy cart aborts without mutation.
- Once cart mutation is attempted, cleanup runs in `finally` after success, COD unavailability,
  response mismatch, or MCP failure. Telegram renders a live preview only after cleanup is verified.
- If cleanup cannot be verified, Telegram tells the user to inspect the Swiggy app and does not imply
  the cart is empty. No checkout or order tool is available to this code path.

The deterministic live-preview text discloses that no order occurred, shows the live item, every
sanitized bill line, exact total, and COD availability, and states that the temporary cart was
cleared and confirmation is not connected.

Offline validation covers successful ordering of operations, pre-existing-cart rejection, COD
unavailability with cleanup, unexpected item cleanup, cleanup uncertainty, unsupported products and
quantities, uncleared-preview rendering rejection, exact Telegram routing, and no v0 quote/TTS calls.

Live Telegram validation passed using the Hindi voice request
`एक लीटर अमूल ताज़ा दूध भेज दो।`:

- Telegram selected the Swiggy branch (`swiggy_live_previewed=True`) and did not present the v0
  quote (`quote_presented=False`).
- The reply showed the exact live item and Rs 148 total, including the live fee breakdown, and COD
  availability. The user confirmed the preview was correct.
- Processing completed in 19.90 seconds: acknowledgement 0.79s, download 1.42s, audio conversion
  1.44s, transcription 4.56s, and command parsing 3.60s. TTS was deliberately skipped.
- A separate read-only MCP check after the reply confirmed the external Swiggy cart had zero items
  and zero payable total.
- No checkout, order, or payment action occurred.

This validates the bounded v1 preparation loop. The next step is a separately approved design for
confirmation and real COD checkout; neither is connected yet.
