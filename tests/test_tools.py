from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.tools import Row, analyze_cashflow_and_emi, parse_statement_rows, verify_running_balance
from src.tracing import PROJECT_ROOT


@pytest.mark.parametrize(
    ("mode", "variance", "mismatch_rows", "emi_debit"),
    [("buggy", "9000.00", [9], "0.00"), ("clean", "0.00", [], "4500.00")],
)
def test_demo_reconciliation(
    mode: str, variance: str, mismatch_rows: list[int], emi_debit: str
) -> None:
    statement = parse_statement_rows(PROJECT_ROOT / "data" / f"sample_statement_{mode}.json")
    report = verify_running_balance(statement.rows, statement.opening_balance)
    assert len(statement.rows) == 15
    assert report.max_absolute_variance == Decimal(variance)
    assert report.passed is (mode == "clean")
    assert [item.row for item in report.mismatches] == mismatch_rows
    assert statement.rows[8].debit == Decimal(emi_debit)


def test_exact_paise_and_direction_of_variance() -> None:
    row = Row(date="2026-11-01", kind="UPI", narration="UPI test", credit="0.10", debit="0", balance="0.29")
    report = verify_running_balance([row], Decimal("0.20"))
    assert report.mismatches[0].expected == Decimal("0.30")
    assert report.mismatches[0].variance == Decimal("0.01")


def test_reject_sub_paise_amounts() -> None:
    with pytest.raises(ValidationError):
        Row(date="2026-11-01", kind="UPI", narration="UPI test", credit="0.001", debit="0", balance="0.30")


def test_cashflow_carries_closing_balances_and_counts_one_bounce() -> None:
    statement = parse_statement_rows(PROJECT_ROOT / "data" / "sample_statement_clean.json")
    result = analyze_cashflow_and_emi(statement.rows)
    daily_balances = [
        "53650", "53225", "40225", "41725", "38525", "41475", "36975",
        "35425", "35425", "37525", "36526", "36526", "34676", "34676", "34377",
    ]
    assert result.eod_average_daily_balance == (sum(map(Decimal, daily_balances)) / 15).quantize(Decimal("0.01"))
    assert result.calendar_days == 15
    assert result.salary_inflow == Decimal("42000.00")
    assert result.emi_debits == Decimal("9550.00")
    assert result.emi_bounce_count == 1
    assert [(flag.row, flag.kind, flag.amount) for flag in result.bounce_flags] == [
        (7, "NACH_RETURN", Decimal("3200.00")),
        (8, "RETURN_FEE", Decimal("250.00")),
    ]
