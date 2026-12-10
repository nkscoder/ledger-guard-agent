"""Run the ledger checks and draft an underwriting note."""

import os
from pathlib import Path
from typing import Literal

import sentry_sdk
from openai import OpenAI, OpenAIError
from pydantic import BaseModel

from .tools import (
    Cashflow,
    Reconciliation,
    analyze_cashflow_and_emi,
    parse_statement_rows,
    verify_running_balance,
)
from .tracing import ai_span, trace_json

AGENT_NAME = "ledger-guard-agent"
AuditMode = Literal["buggy", "clean"]
AuditStatus = Literal["balance_mismatch", "reconciled"]


class BalanceMismatchError(ValueError):
    """A reported balance disagrees with the statement arithmetic."""


class AuditResult(BaseModel):
    status: AuditStatus
    reconciliation: Reconciliation
    cashflow: Cashflow
    cashflow_provisional: bool
    decision: str
    model_summary: str | None = None
    model_status: Literal["skipped", "completed", "unavailable"] = "skipped"
    trace_id: str
    sentry_event_id: str | None = None


class TriageModel:
    def __init__(self) -> None:
        self.provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
        if self.provider == "ollama":
            self.model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
            self.client = OpenAI(base_url="http://localhost:11434/v1", api_key="ollama", timeout=120, max_retries=0)
        elif self.provider == "openai":
            self.model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            self.client = OpenAI(timeout=60, max_retries=0)
        else:
            raise ValueError("LLM_PROVIDER must be openai or ollama")

    def chat(self, instructions: str, evidence: object, *, step: str) -> str:
        """Record provider, messages, usage, and latency for one model call."""
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": trace_json(evidence)},
        ]
        attributes = {
            "gen_ai.provider.name": self.provider,
            "gen_ai.request.model": self.model,
            "audit.step": step,
        }
        with ai_span("chat", self.model, **attributes) as span:
            span.set_data("gen_ai.input.messages", trace_json(messages))
            try:
                response = self.client.chat.completions.create(model=self.model, messages=messages)
                choice = response.choices[0]
                summary = (choice.message.content or "").strip()
                if not summary:
                    raise ValueError("Model returned an empty summary")
            except (OpenAIError, ValueError, IndexError):
                span.set_status("internal_error")
                raise
            span.set_data("gen_ai.response.model", response.model)
            span.set_data("gen_ai.response.id", response.id)
            span.set_data("gen_ai.response.finish_reasons", [choice.finish_reason])
            span.set_data("gen_ai.output.messages", trace_json([{"role": "assistant", "content": summary}]))
            if response.usage is not None:
                for key, count in (
                    ("input_tokens", response.usage.prompt_tokens),
                    ("output_tokens", response.usage.completion_tokens),
                    ("total_tokens", response.usage.total_tokens),
                ):
                    span.set_data(f"gen_ai.usage.{key}", count)
            return summary


def _capture_mismatch(reconciliation: Reconciliation, mode: AuditMode) -> str | None:
    first = reconciliation.mismatches[0]
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("audit.status", "balance_mismatch")
        scope.set_tag("mismatch.row", str(first.row))
        scope.set_context("reconciliation", {"mode": mode, **reconciliation.model_dump(mode="json")})
        try:
            raise BalanceMismatchError(f"Running balance mismatch at row {first.row}")
        except BalanceMismatchError as error:
            return sentry_sdk.capture_exception(error)


def run_audit(file_path: Path, mode: AuditMode, *, use_llm: bool = True) -> AuditResult:
    """Reconcile the ledger before asking the model to draft a triage note."""
    with ai_span("invoke_agent", AGENT_NAME, **{"gen_ai.agent.name": AGENT_NAME, "audit.mode": mode}) as span:
        span.set_data("gen_ai.input.messages", trace_json([{"role": "user", "content": f"Audit {file_path.name}"}]))
        try:
            statement = parse_statement_rows(file_path)
            reconciliation = verify_running_balance(statement.rows, statement.opening_balance)
            status: AuditStatus = "reconciled" if reconciliation.passed else "balance_mismatch"
            span.set_tag("audit.status", status)
            span.set_data("audit.status", status)
            event_id = None
            if reconciliation.mismatches:
                first = reconciliation.mismatches[0]
                span.set_tag("mismatch.row", str(first.row))
                span.set_data("mismatch.row", first.row)
                span.set_status("failed_precondition")
                event_id = _capture_mismatch(reconciliation, mode)
            cashflow = analyze_cashflow_and_emi(statement.rows)
        except Exception as error:
            span.set_status("internal_error")
            sentry_sdk.capture_exception(error)
            raise

        if not reconciliation.passed:
            decision = "Hold underwriting triage pending reconciliation. Cash-flow metrics are provisional."
        elif cashflow.bounce_flags:
            decision = "Ledger reconciled. Refer the historical NACH return and fee for manual review."
        else:
            decision = "Ledger reconciled. No NACH returns or return fees were detected."

        result = AuditResult(
            status=status,
            reconciliation=reconciliation,
            cashflow=cashflow,
            cashflow_provisional=not reconciliation.passed,
            decision=decision,
            trace_id=span.trace_id,
            sentry_event_id=event_id,
        )
        if use_llm:
            evidence = result.model_dump(
                mode="json",
                exclude={"trace_id", "sentry_event_id", "model_summary", "model_status"},
            )
            try:
                model = TriageModel()
                try:
                    interpretation = model.chat(
                        "Explain the reconciliation and cash-flow evidence in two brief sentences. Preserve all supplied figures.",
                        evidence,
                        step="interpret_evidence",
                    )
                    result.model_summary = model.chat(
                        "Write a short underwriting triage note. Treat the structured facts and decision as authoritative. "
                        "Preserve the hold if present and distinguish reconciliation from bounce history. "
                        "Use the draft interpretation only as supporting context. Never approve or decline credit.",
                        {"facts": evidence, "draft_interpretation": interpretation},
                        step="summarize_triage",
                    )
                    result.model_status = "completed"
                finally:
                    model.client.close()
            except (OpenAIError, ValueError, IndexError) as error:
                result.model_status = "unavailable"
                sentry_sdk.add_breadcrumb(category="audit.llm", message="Model assistance unavailable", level="error")
                sentry_sdk.capture_exception(error)

        span.set_data(
            "gen_ai.output.messages",
            trace_json([{"role": "assistant", "content": result.model_summary or result.decision}]),
        )
        return result
