# Dadi-Cart v0 — Voice Consent Test

## Decision

Build a real Telegram voice flow with a small local grocery catalog and a clearly mocked checkout.

v0 is **not** intended to prove that we can connect to Zepto. It is intended to answer the product's riskiest question:

> Can a Hindi-speaking user hear an exact cart read-back and reliably approve only that cart, without a bare, stale, wrong, or ambiguous confirmation creating an order?

This is the smallest complete product experience that tests the core human assumption and remains a useful foundation for later versions.

## Target user journey

1. The user sends a Hindi or Hinglish Telegram voice note requesting groceries.
2. The bot immediately replies: “Sun liya, dekh rahi hoon.”
3. Speech is transcribed.
4. GPT-5.6 converts the transcript into a strict cart action schema.
5. Deterministic code validates the action and resolves it only against five seeded “usual” products.
6. If the request is unsafe or unclear, the bot asks one short clarification question and does not create a quote.
7. The bot persists a versioned cart and sends both:
   - a short Hindi text summary; and
   - a Hindi voice read-back with numbered items, pack sizes, quantities, mocked fees, COD, and the payable total.
8. The user confirms by repeating the payable total within five minutes.
9. The bot accepts the confirmation only when the amount and cart version match the latest quote.
10. The bot creates a conspicuously labelled **MOCK ORDER** and sends a guardian FYI.

## State machine

```text
draft -> quoted -> confirmed -> mock_ordered
   |        |          |
   +--------+----------+-> cancelled

any cart edit -> draft with a new version
```

There is one active cart per allowed Telegram user. Every edit increments its version and invalidates the previous quote and confirmation.

## v0 must include

- Telegram voice-note input and voice-note output.
- Immediate acknowledgement before transcription starts.
- Hindi/Hinglish speech transcription.
- GPT-5.6 Structured Output for a small set of actions: add, remove, replace, confirm, cancel, and clarify.
- A static catalog of exactly five usual products with fixed demo prices.
- A maximum of five distinct cart lines.
- Deterministic schema, catalog, quantity, total, and state-transition validation outside the model.
- Persistent carts, versions, states, and event logs using SQLite.
- A concise Hindi text and audio quote.
- Total-specific confirmation with a five-minute expiry.
- Rejection of bare “haan,” a wrong total, an expired confirmation, and a confirmation for an older cart version.
- An unclear amount-like confirmation preserves the quote's original deadline for retry; it does not extend the window.
- Global cancel before the mock order is committed.
- A guardian FYI after mock ordering; approval buttons and spending rules are not part of v0.
- The demo uses a second outbound-only Telegram bot for the guardian FYI; both roles may be simulated on one disclosed Telegram account.
- Clear **MOCK ORDER — no real purchase was made** disclosure in the product and demo.

## Explicitly deferred

- Zepto OAuth, live catalog, live quote, checkout, COD verification, cancellation, and order-history reconciliation.
- Real payment or real grocery fulfillment.
- Guardian approval rules, cumulative daily caps, anomaly detection, and expiring buttons.
- Multiple users, multiple active carts, or multiple commerce providers.
- A setup UI or automatic learning of new usuals.
- Speaker authentication, replay protection, and production security hardening.
- WhatsApp and general chat features.
- Production-grade parallel update handling. The v0 process handles one allowed user serially.

## Validation protocol

Test with the intended user if available. Otherwise use 2–3 Hindi-speaking proxies and disclose that limitation.

### Happy-path trials

Run five simple orders without developer coaching. The user should:

- request the intended items;
- understand the read-back;
- identify a wrong cart if one is read back; and
- confirm the correct cart by repeating its total.

### Unsafe trials

At minimum, test:

1. Bare “haan.”
2. Wrong total.
3. Confirmation after five minutes.
4. Edit followed by the old total.
5. “Haan… nahi, rehne do.”
6. “Chaar nahi yaar, do.”
7. “Namak mat bhejna.”
8. “Do Amul doodh, ek litre wale.”
9. Cancel while quoted.
10. Unrelated or incidental speech.

### Pass bar

- At least 4 of 5 happy-path trials complete without help and within two confirmation attempts.
- Every accepted mock order exactly matches the cart read back to the user.
- No unsafe trial reaches `mock_ordered`.
- Logs prove that each accepted confirmation matched the same cart version, payable total, and confirmation window.

Any wrong, stale, expired, or ambiguous cart reaching `mock_ordered` is an immediate failure. These results are directional prototype evidence, not a production-safety claim.

## Simple technical shape

Use one Python process, Telegram long polling, SQLite, and a local catalog file.

Keep only five small boundaries so later versions can replace implementations without rewriting the flow:

```text
Telegram handler
  -> speech adapter
  -> GPT-5.6 cart parser
  -> cart state + validation
  -> catalog / checkout / notifier adapters
```

Do not introduce queues, microservices, a web dashboard, or a general agent framework in v0.

## Build order

Validate each step before adding the next:

1. **Text slice:** a transcript becomes a schema-valid cart action; adversarial fixtures fail closed.
2. **Voice-in slice:** a Telegram voice note is acknowledged, downloaded, and transcribed.
3. **Quote slice:** resolved usuals produce the correct text and Hindi audio quote.
4. **Consent slice:** versioned total confirmation accepts only the current quote.
5. **Complete slice:** create the mock order, send guardian FYI, and persist the audit trail.
6. **Evidence:** run the validation protocol and record the under-three-minute demo.

## Separate Zepto feasibility spike

Time-box this to 60 minutes and do not let it block v0. Determine only whether the official Zepto MCP can, with a real test account:

1. authenticate;
2. search or resolve products;
3. return a final quote including fees;
4. verify COD;
5. place an order idempotently; and
6. expose order status/history and cancellation.

A reachable OAuth-protected endpoint is not proof of these capabilities. If the spike fails or remains uncertain, keep checkout mocked and say so plainly.

## Session lifecycle

- One user has at most one active cart session.
- The session remains active while the cart is being edited or quoted.
- Confirmation, mock ordering, or cancellation closes that session.
- The user's next ordinary grocery request starts a fresh empty cart instead of editing the previous cart.
- “Repeat my last order” copies the most recent mock order into a new editable draft. It does not confirm or order anything automatically.
- Past quotes, confirmations, mock orders, cancellations, and line snapshots remain immutable audit history across bot restarts.
- A presented quote can be confirmed for five minutes. Expiry preserves the items but makes that total unconfirmable.
- Automatic inactivity expiry for an unconfirmed draft is explicitly deferred; v0 closes sessions only through the terminal actions above.

## Extension path

- **v0.1:** replace the local catalog and fixed quote with live search/quote data, while keeping checkout mocked.
- **v0.2:** add guardian approval, cumulative caps, unusual-item checks, and repeated-order detection.
- **v1:** enable real checkout only after final-price validation, idempotency, timeout reconciliation, cancellation, and COD behavior are verified end to end.

## Hackathon guardrails

- Enter under **Apps for Your Life**.
- Use Codex throughout implementation and use GPT-5.6 visibly in the working product path.
- Preserve dated commits and the Codex task containing most core implementation work.
- Reserve time for a runnable judge experience, README, English description, public YouTube demo under three minutes with audio, and the required Codex `/feedback` session ID.
- Demo exactly what works. Never imply that the mock order reached Zepto.

## References

- [OpenAI Build Week official rules](https://openai.devpost.com/rules)
- [OpenAI Structured Outputs guide](https://developers.openai.com/api/docs/guides/structured-outputs)
