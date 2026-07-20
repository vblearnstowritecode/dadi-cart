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
