# Team-5: Klarbuch support agent

First-line support agent for the Klarbuch ticket queue. It answers the **quick** tickets (plan questions,
advisor prices, invoice explanations, double charges, how-tos) from verified data and hands everything
else (fraud, privacy, cancellations/retention, advisor complaints, anything unverifiable) to a human.
Pro > Business > Start are handled first.

## How it works
- `src/run.py` polls `GET /events`, fetches each ticket, lets the agent decide, then `POST /tickets/{id}/actions`
  (`reply` / `escalate` / `close`, idempotency key per event). Customer follow-ups arrive as events; "that was all" closes without an LLM call.
- `src/agent.py` holds the rules + a tool-calling loop. `src/tools.py` are read-only data lookups; `src/prices.py` quotes advisor prices
  **only** from `data/prices.db` (net, tier-aware, with source file and valid-from date).
- `scripts/extract_prices.py` builds `data/prices.db` from the advisor PDFs (de-dup, regex header/footer, price-page detection,
  LLM row extraction, gross->net, per-advisor versioning, cross-check against invoices). `scripts/check_prices.py` runs the acceptance tests.
- `src/llm.py` is provider-agnostic (any OpenAI-compatible endpoint, default Vercel AI Gateway).

## Setup
```
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
# .env (never commit): QUEUE, TEAM_ID, API_KEY, WEBHOOK_SECRET (from the team dashboard) + LLM_API_KEY, LLM_MODEL (e.g. anthropic/claude-sonnet-5.5)
# data/: snapshot.db and price-lists/ from the dashboard downloads (git-ignored)
python scripts/extract_prices.py && python scripts/check_prices.py   # ~4 min, 17 acceptance tests
python -m src.run --dry-run --once    # decide + log, do not act
python -m src.run                     # live
```
The webhook is not needed (polling). Verifying a webhook on the dashboard starts the real 4-hour run.

## Status (sandbox, 20 tickets)
- Price DB: 99 advisors with a current list, 17/17 acceptance tests pass.
- Live sandbox run: 20 tickets handled, 5 closed / 15 escalated, 0 errors.
- Known gaps: no refund tool in the API (a confirmed duplicate is only replied to, not refunded); decisions not yet scored against the
  closed tickets in snapshot.db; a customer email registered for several companies always gets a "which company?" question.
