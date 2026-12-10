"""Audit a bundled synthetic bank statement."""

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sentry_sdk
from fastapi import FastAPI

from .agent import AuditMode, AuditResult, run_audit
from .tracing import PROJECT_ROOT, init_sentry


def audit_sample(mode: AuditMode, *, use_llm: bool = True) -> AuditResult:
    file_path = PROJECT_ROOT / "data" / f"sample_statement_{mode}.json"
    with sentry_sdk.start_transaction(op="audit.run", name=f"ledger audit {mode}") as transaction:
        transaction.set_tag("audit.mode", mode)
        result = run_audit(file_path, mode, use_llm=use_llm)
        transaction.set_tag("audit.status", result.status)
        if result.status == "balance_mismatch":
            transaction.set_status("failed_precondition")
        return result


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_sentry()
    try:
        yield
    finally:
        sentry_sdk.flush(timeout=5)


app = FastAPI(title="Ledger Guard Agent", lifespan=lifespan)


@app.post("/audit/{mode}", response_model=AuditResult)
def api_audit(mode: AuditMode, use_llm: bool = True) -> AuditResult:
    """Run one of the two bundled statement demonstrations."""
    return audit_sample(mode, use_llm=use_llm)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("buggy", "clean"))
    parser.add_argument("--no-llm", action="store_true", help="Run the deterministic audit without model calls.")
    args = parser.parse_args()

    init_sentry()
    try:
        result = audit_sample(args.mode, use_llm=not args.no_llm)
        print(result.model_dump_json(indent=2))
    finally:
        sentry_sdk.flush(timeout=5)


if __name__ == "__main__":
    main()
