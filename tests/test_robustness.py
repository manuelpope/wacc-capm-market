"""The guards that keep a hostile or absurd input from breaking the answer.

These are the defects of the fourth review pass: the numbers that leave the
range of a float, the horizons that make the projection loop run for a
billion years and the directories that did not exist when the store was
opened. Each one is pinned here.
"""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from wacc_lab.db import Store
from wacc_lab.models import (
    AnalysisResult,
    CacheInfo,
    GrowthBreakdown,
    Overrides,
    ValuationBreakdown,
    WaccBreakdown,
)


def build_result(**valuation_overrides) -> AnalysisResult:
    valuation_values = {
        "base_fcf": 100.0,
        "growth_rate": 0.03,
        "wacc": 0.09,
        "years": 5,
        "projected_fcf": [100.0] * 5,
        "pv_explicit": 400.0,
        "terminal_value": 2000.0,
        "pv_terminal": 1200.0,
        "enterprise_value": 1600.0,
        "net_debt": 0.0,
        "equity_value": 1600.0,
        "terminal_value_share": 0.75,
        "value_per_share": 16.0,
        "upside_pct": 0.1,
    }
    valuation_values.update(valuation_overrides)
    valuation = ValuationBreakdown(**valuation_values)
    return AnalysisResult(
        ticker="AAPL",
        name="Apple Inc.",
        cache=CacheInfo(status="computed", ttl_hours=24.0),
        inputs={"beta": 1.2},
        wacc=WaccBreakdown(
            cost_of_equity=0.10,
            after_tax_cost_of_debt=0.03,
            wacc=0.09,
            debt_weight=0.1,
            equity_weight=0.9,
            equity_risk_premium=0.05,
        ),
        growth=GrowthBreakdown(
            method="roe_retention", raw_growth=0.05, growth=0.03, capped=False
        ),
        valuation=valuation,
    )


# --------------------------------------------------------------- the overrides


@pytest.mark.parametrize(
    "payload",
    [
        {"projection_years": 10**9},
        {"projection_years": 0},
        {"projection_years": 25},
        {"beta": 1e308},
        {"beta": -1e308},
        {"growth_rate": 100.0},
        {"base_fcf": 1e308},
        {"debt_weight": 2.0},
        {"equity_risk_premium": 50.0},
    ],
)
def test_an_override_outside_its_range_is_refused(payload):
    with pytest.raises(ValidationError):
        Overrides(**payload)


def test_an_override_inside_its_range_is_accepted():
    overrides = Overrides(
        beta=1.2,
        risk_free_rate=0.045,
        equity_risk_premium=0.05,
        pretax_cost_of_debt=0.06,
        tax_rate=0.21,
        debt_weight=0.15,
        growth_rate=0.025,
        base_fcf=1e12,
        projection_years=10,
    )

    assert overrides.beta == 1.2
    assert overrides.projection_years == 10


# ------------------------------------------------------- the numbers of a reply


def test_a_number_that_is_not_finite_is_left_out_and_reported():
    result = build_result(terminal_value=float("inf"))

    assert result.valuation.terminal_value is None
    assert any(
        "not finite" in warning for warning in result.warnings
    ), result.warnings


def test_a_number_that_is_not_finite_anywhere_in_the_answer_is_caught():
    result = build_result()
    result.wacc.wacc = float("nan")

    from wacc_lab.models import _replace_non_finite

    _value, changed = _replace_non_finite(result)

    assert changed is True
    assert result.wacc.wacc is None


def test_an_infinite_number_in_the_inputs_does_not_survive():
    result = build_result()
    result.inputs["beta"] = float("inf")

    from wacc_lab.models import _replace_non_finite

    _value, changed = _replace_non_finite(result)

    assert changed is True
    assert result.inputs["beta"] is None


def test_every_number_of_a_normal_answer_is_finite():
    result = build_result()

    assert math.isfinite(result.valuation.enterprise_value)
    assert math.isfinite(result.wacc.wacc)


# ----------------------------------------------------------------- the store


def test_a_store_opens_a_database_in_a_directory_that_did_not_exist(tmp_path):
    store = Store(tmp_path / "fresh" / "nested" / "wacc.db")

    universe = store.list_universe()

    assert len(universe) > 40
    assert (tmp_path / "fresh" / "nested" / "wacc.db").exists()


def test_building_a_store_still_touches_nothing(tmp_path):
    path = tmp_path / "not_yet" / "lazy.db"

    Store(path)

    assert not path.parent.exists()
