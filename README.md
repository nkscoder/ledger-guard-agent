# Ledger Guard Agent

Ledger Guard audits 15 synthetic Indian bank statement entries. It checks each running balance to the paise, flags NACH EMI returns and fees, and can draft an underwriting note with OpenAI or Ollama. Sentry ties each audit to its tool calls, model calls, and reconciliation errors.

Built for the DEV.to Sentry Agent Tracing Challenge with Python 3.11+.

## Architecture

```mermaid
flowchart TD
    Entry["CLI or FastAPI"] --> Agent["Ledger Guard Agent · gen_ai.invoke_agent"]
    Agent --> Parse["1. Parse statement · gen_ai.execute_tool"]
    Agent --> Verify["2. Reconcile each row · gen_ai.execute_tool"]
    Verify -->|Mismatch| Issue["Sentry BalanceMismatchError"]
    Agent --> Cashflow["3. Compute EOD ABB and detect returns · gen_ai.execute_tool"]
    Agent --> Interpret["4. Interpret evidence · gen_ai.chat"]
    Interpret --> Summarize["5. Write triage note · gen_ai.chat"]
    Summarize --> Result["JSON evidence, decision and trace ID"]
    Agent -->|Model skipped or unavailable| Result
```

The audit uses `Decimal` throughout and returns amounts as strings in JSON. For average bank balance (ABB), it takes the last posted balance each day and carries it forward on days without transactions. The calculation covers the first through the last posting date. A NACH return counts as one bounce, with any return fee flagged separately.

## Set up Python and Sentry

Run these commands from the project root.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

1. Create or select a Python project in Sentry. Copy its DSN from **Settings → Projects → your project → Client Keys (DSN)** into `SENTRY_DSN` in `.env`.
2. Set `SENTRY_ENVIRONMENT` to the environment you want to filter on. The demo defaults to `development`, samples every trace, and enables `send_default_pii`.
3. Choose a provider below. Both use the same `gen_ai.chat` spans for messages, model names, duration, and reported token counts. OpenAI auto-instrumentation is disabled to avoid duplicate chat spans.

[Sentry Agent Monitoring](https://sentry.io/solutions/ai-observability/) · [Sentry GenAI span conventions](https://conventions.sentry.dev/attributes/gen_ai/)

### OpenAI

Set these values in `.env` and replace the key with your own.

```dotenv
LLM_PROVIDER=openai
OPENAI_API_KEY=your-openai-api-key
OPENAI_MODEL=gpt-4o-mini
```

### Ollama

With Ollama installed, start its local service in one terminal if it is not already running.

```sh
ollama serve
```

In another terminal, pull the model.

```sh
ollama pull qwen2.5:7b
```

Set `LLM_PROVIDER=ollama` and `OLLAMA_MODEL=qwen2.5:7b` in `.env`. The agent connects to `http://localhost:11434/v1`. If the provider fails, the report still includes the ledger checks and sets `model_status` to `unavailable`.

### Run the demo

```sh
python -m src.main --mode buggy
python -m src.main --mode clean
```

Add `--no-llm` to run just the ledger checks. Leave `SENTRY_DSN` blank to run entirely locally. A completed audit prints JSON and exits with status zero even if it finds a mismatch. When the model is enabled, its note appears in `model_summary`.

## Reproduce and fix the row-9 defect

1. **Buggy.** Row 9 is a ₹4,500.00 NACH EMI debit. The simulated OCR export puts it in Credit and leaves Debit blank. The parser reads the blank as zero. Starting from ₹41,475.00, the verifier calculates ₹45,975.00 against a printed balance of ₹36,975.00, a **+₹9,000.00** variance. Each check starts from the previous printed balance, so the discrepancy stays on row 9.
2. **Clean.** The corrected export puts `4500.00` in Debit and `0.00` in Credit. The calculated balance now matches ₹36,975.00 and the maximum variance is **₹0.00**.
3. **Triage.** The buggy audit puts underwriting on hold and marks cash flow provisional. The clean audit reports an ABB of ₹39,397.07 and salary inflow of ₹42,000.00. The ₹3,200.00 NACH return and ₹250.00 fee still go to manual review.

## Inspect both runs in Sentry

1. In **Explore → Traces**, select your project and environment and find each run using the `trace_id` printed by the CLI. Look for the `ledger audit buggy` and `ledger audit clean` transactions.
2. Expand `invoke_agent ledger-guard-agent`. Its three `execute_tool` children show arguments, results, and duration. With a working model, two `chat` children also show durations, messages, and any reported token counts.
3. Select `execute_tool verify_running_balance` in the buggy trace. Look for `audit.status=balance_mismatch`, `mismatch.row=9`, and the ₹9,000.00 variance in the tool result.
4. In **Issues**, find `BalanceMismatchError` and match the event to the CLI's `sentry_event_id`. Inspect its tags, reconciliation context, and error breadcrumb. In the clean trace, verify that the reconciliation result contains an empty mismatch list and `max_absolute_variance="0.00"`.

## Sentry Traces & Issue Capture

### Buggy audit

Trace `d9127374f3a541f286216adddd9dd57b` shows `ledger audit buggy`, the agent invocation, and its nested tool spans. The waterfall links to the row-9 `BalanceMismatchError`.

![Buggy audit waterfall with the agent invocation, tool spans, and row-9 error](docs/screenshots/buggy-trace.png)

### Structured issue

`LEDGER-GUARD-AGENT-1` records `mismatch.row=9` and a ₹9,000.00 variance. The reconciliation breadcrumb and stack-frame locals show the expected and reported balances.

![Sentry issue showing the row-9 tag, balance variance, breadcrumbs, and local variables](docs/screenshots/structured-issue.png)

### Clean audit

Trace `7a562172356240029a12ee3c1d4d7017` shows the corrected run with 17 spans and zero issues. The ledger reconciled to ₹0.00 variance.

![Clean audit waterfall with 17 spans and zero issues](docs/screenshots/clean-trace.png)

## API and tests

```sh
python -m uvicorn src.main:app
```

From another terminal, call the API. Add `?use_llm=false` for deterministic-only execution.

```sh
curl -s -X POST 'http://127.0.0.1:8000/audit/buggy?use_llm=false'
curl -s -X POST 'http://127.0.0.1:8000/audit/clean'
python -m pytest -q
```
