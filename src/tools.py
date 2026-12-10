"""Statement parsing, reconciliation, and NACH return checks."""

import json
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Literal

import sentry_sdk
from pydantic import BaseModel, BeforeValidator, Field, model_validator

from .tracing import traced_tool

PAISE = Decimal("0.01")
ZERO = Decimal("0.00")


def _exact_input(value: object) -> object:
    if isinstance(value, (str, int, Decimal)) and not isinstance(value, bool):
        return value
    raise ValueError("Money must be a decimal string, integer, or Decimal")


Money = Annotated[Decimal, Field(decimal_places=2), BeforeValidator(_exact_input)]


class Row(BaseModel):
    """One transaction in original statement order."""

    date: date
    kind: Literal["UPI", "NEFT", "SALARY", "NACH_EMI", "NACH_RETURN", "RETURN_FEE"]
    narration: str
    credit: Money = Field(ge=ZERO)
    debit: Money = Field(ge=ZERO)
    balance: Money

    @model_validator(mode="after")
    def validate_direction(self) -> "Row":
        if (self.credit == ZERO) == (self.debit == ZERO):
            raise ValueError("Exactly one of credit and debit must be positive")
        return self


class Statement(BaseModel):
    """Opening balance and chronologically ordered transactions."""

    opening_balance: Money
    rows: list[Row] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_order(self) -> "Statement":
        dates = [row.date for row in self.rows]
        if dates != sorted(dates):
            raise ValueError("Statement dates must be in ascending order")
        return self


class Mismatch(BaseModel):
    """A row where the calculated and printed balances differ."""

    row: int
    expected: Decimal
    reported: Decimal
    variance: Decimal


class Reconciliation(BaseModel):
    """Row-level verification and maximum absolute variance."""

    passed: bool
    max_absolute_variance: Decimal
    mismatches: list[Mismatch]


class Bounce(BaseModel):
    """Explicit return or return fee from a synthetic bank posting."""

    row: int
    date: date
    kind: Literal["NACH_RETURN", "RETURN_FEE"]
    narration: str
    amount: Decimal


class Cashflow(BaseModel):
    """Cash-flow indicators derived from the supplied statement."""

    eod_average_daily_balance: Decimal
    calendar_days: int
    salary_inflow: Decimal
    emi_debits: Decimal
    emi_bounce_count: int
    bounce_flags: list[Bounce]


@traced_tool
def parse_statement_rows(file_path: str | Path) -> Statement:
    """Read debit and credit by column name, with blank cells treated as zero."""
    with Path(file_path).open(encoding="utf-8") as source:
        statement = json.load(source, parse_float=Decimal)
    for row in statement["rows"]:
        for column in ("credit", "debit"):
            if row[column] == "":
                row[column] = ZERO
    return Statement.model_validate(statement)


@traced_tool
def verify_running_balance(rows: Sequence[Row], opening_balance: Decimal) -> Reconciliation:
    """Use the prior printed balance so one bad posting does not cascade."""
    prior_balance = opening_balance
    mismatches = []
    for number, row in enumerate(rows, start=1):
        expected = (prior_balance + row.credit - row.debit).quantize(PAISE)
        variance = (expected - row.balance).quantize(PAISE)
        if variance != ZERO:
            mismatches.append(
                Mismatch(row=number, expected=expected, reported=row.balance, variance=variance)
            )
        prior_balance = row.balance

    if mismatches:
        first = mismatches[0]
        span = sentry_sdk.get_current_span()
        if span is not None:
            span.set_status("failed_precondition")
            span.set_tag("audit.status", "balance_mismatch")
            span.set_tag("mismatch.row", str(first.row))
            span.set_data("audit.status", "balance_mismatch")
            span.set_data("mismatch.row", first.row)
        sentry_sdk.add_breadcrumb(
            category="audit.reconciliation",
            message="Running balance invariant failed",
            level="error",
            data=first.model_dump(mode="json"),
        )

    return Reconciliation(
        passed=not mismatches,
        max_absolute_variance=max((abs(item.variance) for item in mismatches), default=ZERO),
        mismatches=mismatches,
    )


@traced_tool
def analyze_cashflow_and_emi(rows: Sequence[Row]) -> Cashflow:
    """Carry closing balances across non-posting days and flag NACH returns and fees."""
    if not rows:
        raise ValueError("Cash-flow analysis requires at least one transaction")
    closing_balances = {row.date: row.balance for row in rows}
    dates = sorted(closing_balances)
    days = (dates[-1] - dates[0]).days + 1
    balance_days = sum(
        (closing_balances[day] * (next_day - day).days for day, next_day in zip(dates, dates[1:])),
        closing_balances[dates[-1]],
    )
    flags = [
        Bounce(row=number, date=row.date, kind=row.kind, narration=row.narration, amount=row.credit + row.debit)
        for number, row in enumerate(rows, start=1)
        if row.kind in {"NACH_RETURN", "RETURN_FEE"}
    ]
    return Cashflow(
        eod_average_daily_balance=(balance_days / days).quantize(PAISE, rounding=ROUND_HALF_UP),
        calendar_days=days,
        salary_inflow=sum((row.credit for row in rows if row.kind == "SALARY"), ZERO).quantize(PAISE),
        emi_debits=sum((row.debit for row in rows if row.kind == "NACH_EMI"), ZERO).quantize(PAISE),
        emi_bounce_count=sum(flag.kind == "NACH_RETURN" for flag in flags),
        bounce_flags=flags,
    )
