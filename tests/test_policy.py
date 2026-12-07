"""The rules of the business, one test each.

The tool is a model, and a model is only as good as the rules it applies.
These tests are the rules, written down: the cost of equity, the cost of
debt after tax, the weights of the capital structure, the growth of the
company, the base of the valuation and the terminal value. A rule that
changes in the code and stays the same here is a rule that changed.
"""

from __future__ import annotations

import pytest

from wacc_lab.db import utcnow_iso
from wacc_lab.engine.growth import (
    GrowthInputs,
    apply_growth_caps,
    compute_growth,
)
from wacc_lab.engine.normalization import normalized_average
from wacc_lab.engine.valuation import ValuationInputs, compute_valuation
from wacc_lab.engine.wacc import WaccInputs, compute_wacc
from wacc_lab.policy import Policy

# ---------------------------------------------------------- the cost of capital


def test_the_cost_of_equity_is_the_risk_free_rate_plus_the_beta_times_the_premium():
    # Ke = Rf + beta * ERP
    result = compute_wacc(
        WaccInputs(
            risk_free_rate=0.04,
            beta=1.5,
            pretax_cost_of_debt=0.06,
            tax_rate=0.25,
            debt_weight=0.2,
            equity_weight=0.8,
        ),
        equity_risk_premium=0.05,
    )

    assert result.cost_of_equity == pytest.approx(0.04 + 1.5 * 0.05)


def test_the_cost_of_debt_is_taken_after_tax():
    # Kd after tax = Kd * (1 - t)
    result = compute_wacc(
        WaccInputs(
            risk_free_rate=0.04,
            beta=1.0,
            pretax_cost_of_debt=0.08,
            tax_rate=0.25,
            debt_weight=0.0,
            equity_weight=1.0,
        )
    )

    assert result.after_tax_cost_of_debt == pytest.approx(0.08 * 0.75)


def test_the_wacc_is_the_weighted_sum_of_the_two_costs():
    # WACC = We * Ke + Wd * Kd after tax
    result = compute_wacc(
        WaccInputs(
            risk_free_rate=0.04,
            beta=1.0,
            pretax_cost_of_debt=0.08,
            tax_rate=0.25,
            debt_weight=0.4,
            equity_weight=0.6,
        ),
        equity_risk_premium=0.05,
    )

    assert result.wacc == pytest.approx(
        0.6 * (0.04 + 1.0 * 0.05) + 0.4 * (0.08 * 0.75)
    )


def test_a_tax_rate_outside_the_range_is_clamped_and_reported():
    result = compute_wacc(
        WaccInputs(
            risk_free_rate=0.04,
            beta=1.0,
            pretax_cost_of_debt=0.08,
            tax_rate=1.5,
            debt_weight=0.5,
            equity_weight=0.5,
        )
    )

    assert result.after_tax_cost_of_debt == 0.0
    assert any("tax rate" in warning for warning in result.warnings)


# ---------------------------------------------------------- the growth of g


def test_the_growth_is_the_return_on_equity_times_the_retention_ratio():
    # g = ROE * retention
    result = compute_growth(
        GrowthInputs(roe=0.20, retention_ratio=0.60, wacc=0.10)
    )

    # The raw growth is 12%, and the ceiling of 5% is what reaches the
    # valuation.
    assert result.raw_growth == pytest.approx(0.12)
    assert result.growth == pytest.approx(0.05)
    assert result.capped is True


def test_a_growth_that_is_above_the_ceiling_is_capped():
    result = apply_growth_caps(0.40, wacc=0.10, ceiling=0.05)

    assert result[0] == 0.05
    assert "ceiling" in result[1][0]


def test_the_growth_keeps_the_minimum_distance_from_the_wacc():
    # The spread is what keeps the denominator of the terminal value
    # meaningful: WACC - g >= 3%.
    result = apply_growth_caps(0.08, wacc=0.10, ceiling=None, max_wacc_spread=0.03)

    assert result[0] == 0.07
    assert "at least 3.0% between the WACC and g" in result[1][0]


def test_a_manual_growth_rate_is_not_subject_to_the_ceiling():
    # A manual rate is a belief: it is allowed to be above the ceiling, and
    # it is not.
    below, reasons, _ = apply_growth_caps(0.08, wacc=0.20, ceiling=0.05)
    above, reasons_above, _ = apply_growth_caps(0.08, wacc=0.20, ceiling=None)
    assert any("ceiling" in reason for reason in reasons)

    assert below == 0.05
    assert above == 0.08
    assert not any("ceiling" in reason for reason in reasons_above)


def test_a_growth_without_the_fundamentals_is_zero_and_says_so():
    result = compute_growth(GrowthInputs(roe=None, retention_ratio=None, wacc=0.10))

    assert result.growth == 0.0
    assert "insufficient data" in (result.reason or "")


# ------------------------------------------------------ the base of the value


def test_the_base_is_the_average_of_the_last_fiscal_years():
    # The base of the valuation is what the business earned on average, not
    # what it earned in one unusual year.
    average, years = normalized_average([100.0, 200.0, 300.0, 400.0], years=3)

    assert average == pytest.approx(300.0)
    assert years == 3


def test_a_base_with_fewer_years_than_the_horizon_uses_what_there_is():
    average, years = normalized_average([100.0, 200.0], years=3)

    assert average == pytest.approx(150.0)
    assert years == 2


def test_a_missing_figure_is_skipped_and_a_zero_is_kept():
    average, years = normalized_average([100.0, None, 300.0], years=3)

    assert average == pytest.approx(200.0)
    assert years == 2


# ------------------------------------------------------------ the valuation


def test_the_valuation_projects_the_cash_flow_and_discounts_it():
    # FCF grows at g for n years, and the terminal value is the Gordon
    # perpetuity of the last year.
    result = compute_valuation(
        ValuationInputs(
            base_fcf=100.0,
            growth_rate=0.03,
            wacc=0.10,
            years=5,
            net_debt=0.0,
            shares_outstanding=10.0,
        )
    )

    assert result.projected_fcf[0] == pytest.approx(103.0)
    assert result.terminal_value == pytest.approx(
        result.projected_fcf[-1] * 1.03 / (0.10 - 0.03)
    )
    assert result.enterprise_value == pytest.approx(
        result.pv_explicit + result.pv_terminal
    )
    assert result.value_per_share == pytest.approx(result.equity_value / 10.0)


def test_the_equity_value_is_the_enterprise_value_without_the_net_debt():
    result = compute_valuation(
        ValuationInputs(
            base_fcf=100.0,
            growth_rate=0.03,
            wacc=0.10,
            years=5,
            net_debt=40.0,
            shares_outstanding=10.0,
        )
    )

    assert result.equity_value == pytest.approx(result.enterprise_value - 40.0)


def test_a_growth_that_is_not_below_the_wacc_has_no_valuation():
    with pytest.raises(ValueError):
        compute_valuation(
            ValuationInputs(
                base_fcf=100.0, growth_rate=0.10, wacc=0.10, shares_outstanding=10.0
            )
        )


def test_a_negative_cash_flow_has_no_value_per_share():
    result = compute_valuation(
        ValuationInputs(
            base_fcf=-100.0,
            growth_rate=0.0,
            wacc=0.10,
            years=5,
            shares_outstanding=10.0,
        )
    )

    assert result.value_per_share is None
    assert any("not positive" in warning for warning in result.warnings)


def test_a_result_that_lives_on_the_perpetuity_is_reported():
    # A narrow spread puts almost the whole enterprise value in the
    # terminal value, and the reader has to know it.
    result = compute_valuation(
        ValuationInputs(
            base_fcf=100.0,
            growth_rate=0.08,
            wacc=0.10,
            years=5,
            shares_outstanding=10.0,
        )
    )

    assert result.terminal_value_share > 0.85
    assert any("terminal value" in warning for warning in result.warnings)


# --------------------------------------------------------------- the policy


def test_the_policy_carries_the_rules_of_the_tool():
    policy = Policy()

    assert policy.equity_risk_premium == 0.05
    assert policy.growth_ceiling == 0.05
    assert policy.max_wacc_spread == 0.03
    assert policy.normalization_years == 3
    assert policy.projection_years == 5
    assert policy.default_tax_rate == 0.21
    assert policy.default_risk_free_rate == 0.04
    assert policy.default_cost_of_debt_spread == 0.015
    assert policy.default_beta == 1.0


def test_the_policy_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("WACC_LAB_EQUITY_RISK_PREMIUM", "0.06")
    monkeypatch.setenv("WACC_LAB_GROWTH_CEILING", "0.04")
    monkeypatch.setenv("WACC_LAB_PROJECTION_YEARS", "7")

    policy = Policy.from_env()

    assert policy.equity_risk_premium == 0.06
    assert policy.growth_ceiling == 0.04
    assert policy.projection_years == 7


def test_a_number_of_the_environment_that_is_not_finite_is_ignored(monkeypatch):
    monkeypatch.setenv("WACC_LAB_EQUITY_RISK_PREMIUM", "inf")
    monkeypatch.setenv("WACC_LAB_PROJECTION_YEARS", "many")

    policy = Policy.from_env()

    assert policy.equity_risk_premium == 0.05
    assert policy.projection_years == 5


def test_the_capital_structure_says_on_what_it_is_based(tmp_path):
    from fastapi.testclient import TestClient

    from wacc_lab.api import create_app
    from wacc_lab.db import Store
    from wacc_lab.models import Fundamentals
    from wacc_lab.service import AnalysisService

    class OneProvider:
        def fetch(self, ticker, use_llm=True):
            return Fundamentals(
                ticker=ticker,
                name="Apple Inc.",
                currency="USD",
                price=100.0,
                market_cap=1000.0,
                shares_outstanding=10.0,
                total_debt=200.0,
                cash=50.0,
                net_debt=150.0,
                risk_free_rate=0.05,
                beta=1.0,
                pretax_cost_of_debt=0.06,
                tax_rate=0.25,
                roe=0.20,
                retention_ratio=0.50,
                fcf_ttm=100.0,
                fetched_at=utcnow_iso(),
                field_sources={"roe": "yahoo"},
            )

    service = AnalysisService(store=Store(tmp_path / "test.db"), provider=OneProvider())
    test_client = TestClient(create_app(service))

    body = test_client.get("/api/analysis/AAPL").json()

    # The weights of a cost of capital are market values on both sides. The
    # equity has one and the debt is carried at the value it was issued at,
    # so the answer says which is which.
    assert "market value of the equity" in body["inputs"]["capital_structure_basis"]
    assert body["inputs"]["debt_weight"] + body["inputs"]["equity_weight"] == pytest.approx(1.0)


def test_the_policy_carries_the_synthetic_rating_table():
    policy = Policy()

    ratings = [band.rating for band in policy.rating_bands]
    assert ratings == ["AAA", "AA", "A", "BBB", "BB", "B"]
    # The spread grows as the rating falls.
    spreads = [band.spread for band in policy.rating_bands]
    assert spreads == sorted(spreads)
    assert policy.worst_rating == "CCC"
    assert policy.worst_rating_spread > spreads[-1]
    assert policy.coupon_gap_warning == 0.01
    assert policy.max_cost_of_debt == 0.20


def test_the_rating_table_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv(
        "WACC_LAB_RATING_BANDS",
        '[{"rating": "AAA", "min_coverage": 10, "spread": 0.01}]',
    )

    policy = Policy.from_env()

    assert len(policy.rating_bands) == 1
    assert policy.rating_bands[0].rating == "AAA"


def test_a_rating_table_that_cannot_be_read_is_ignored(monkeypatch):
    monkeypatch.setenv("WACC_LAB_RATING_BANDS", "not json")

    policy = Policy.from_env()

    assert len(policy.rating_bands) == 6


def test_the_policy_reports_the_rating_table_it_applied():
    reported = Policy().as_dict()["rating_bands"]

    assert reported[0] == {"rating": "AAA", "min_coverage": 15.0, "spread": 0.0054}
    assert len(reported) == 6
