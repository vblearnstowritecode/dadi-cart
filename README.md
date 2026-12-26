# Dadi-Cart

A Hindi/Hinglish voice-first grocery ordering prototype on Telegram—built for an older adult who is comfortable speaking, not tapping through commerce apps.

## How It Works (3-Minute Demo)

[![Watch: Groceries For Grandma](https://img.youtube.com/vi/-EOr7dwI5AI/maxresdefault.jpg)](https://www.youtube.com/watch?v=-EOr7dwI5AI)

Watch the full walkthrough on YouTube: **[Groceries For Grandma (3:00)](https://www.youtube.com/watch?v=-EOr7dwI5AI)**

```text
Hindi/Hinglish voice note (Telegram)
  -> gpt-4o-transcribe (speech to text)
  -> GPT-5.6 structured output (parses intent only)
  -> Deterministic Python + SQLite + Swiggy Instamart preview
  -> Exact-total confirmation (within 5 min)
  -> Guardian FYI (<= Rs 500) or Approval (> Rs 500)
  -> gpt-4o-mini-tts speaks the exact cart and total back
```

## Safety Boundaries

* **LLM proposes, Python decides:** GPT only returns a structured action. Deterministic Python owns the cart, Swiggy IDs, integer-paise math, and state transitions.
* **No accidental orders:** A bare `"haan"` cannot order. Confirmation requires the exact spoken total within 5 minutes.
* **Guardian approval:** Totals above `Rs 500` route to a separate Guardian bot for approval.
* **Dry-run by default:** Live checkout is disabled in this demo; every receipt and Guardian message is clearly labelled as a dry run.

## Quick Start (Windows PowerShell)

**Requirements:** Python 3.11+, `ffmpeg` on `PATH`, Node.js (`npx`), an OpenAI API key, and two Telegram bots (Dadi Cart + Guardian).

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Fill in `.env` (`OPENAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_GUARDIAN_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`), then run:

```powershell
# Run the bot
.\.venv\Scripts\python.exe scripts\run_bot.py

# Run tests
.\.venv\Scripts\python.exe -m pytest -q
```

## Deep-Dive Docs

* [V0_SPEC.md](V0_SPEC.md) — product contract and safety guarantees
* [V1.md](V1.md) — live Swiggy COD preview, Guardian flow, and explicit memory
* [BUILD_LOG.md](BUILD_LOG.md) — implementation milestones and live validation log
* [MUM_MEMORY.md](MUM_MEMORY.md) — human-readable brand and pack preferences
