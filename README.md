# Dadi-Cart

A Hindi/Hinglish voice-first grocery ordering prototype on Telegram—built for an older adult who is comfortable speaking, not tapping through commerce apps.

---

## For Humans

### Watch How It Works (3:00 Demo)

[![Watch: Groceries For Grandma](https://img.youtube.com/vi/-EOr7dwI5AI/maxresdefault.jpg)](https://www.youtube.com/watch?v=-EOr7dwI5AI)

Watch on YouTube: **[Groceries For Grandma (3:00)](https://www.youtube.com/watch?v=-EOr7dwI5AI)**

### The Big Idea

```text
Hindi/Hinglish voice note (Telegram)
  -> gpt-4o-transcribe (speech to text)
  -> GPT-5.6 structured output (parses intent only)
  -> Deterministic Python + SQLite + Swiggy Instamart preview
  -> Exact-total confirmation (within 5 min)
  -> Guardian FYI (<= Rs 500) or Approval (> Rs 500)
  -> gpt-4o-mini-tts speaks the exact cart and total back
```

* **LLM proposes, Python decides:** Deterministic code owns products, integer-paise math, and state.
* **No accidental orders:** A bare `"haan"` cannot order—confirmation requires the exact spoken total within 5 minutes.
* **Guardian guardrail:** Orders above `Rs 500` route to a separate Guardian bot. Live checkout is disabled (dry-run mode).

---

## For Agents

Need exact setup, environment variables, Swiggy MCP config, run commands, and test suites to replicate this repo?

👉 Read **[AGENT_REPLICATE.md](./AGENT_REPLICATE.md)**
