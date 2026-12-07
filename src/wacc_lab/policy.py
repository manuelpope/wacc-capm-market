"""The rules of the business, in one place.

Every constant that is a decision and not a fact lives here: the premium
of the market, the ceiling of the perpetual growth, the distance that the
WACC and the growth keep between them, the horizons, and the values that are
used when the provider cannot supply one.

They were spread over the engines and the service, which meant that a rule
could not be read without reading the code, and that a rule that changed in
one place did not change in the other. They live here now, they can be
changed from the environment, and every answer reports the ones that were
applied, so that the reader knows which policy produced the number.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass


def _float_env(name: str, fallback: float, low: float, high: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        return fallback
    if not math.isfinite(value):
        return fallback
    return max(low, min(high, value))


def _int_env(name: str, fallback: int, low: int, high: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return max(low, min(high, value))


@dataclass(frozen=True)
class Policy:
    """The decisions the application takes when the data does not say.

    They are not the truth about a company: they are the truth about this
    tool. A company with no beta is given one of `default_beta`, a company
    with no tax rate is given `default_tax_rate`, and so on. Every one of
    them says so in the answer.
    """

    # The premium of the market over the risk-free rate. It is the largest
    # single assumption of the cost of equity.
    equity_risk_premium: float = 0.05
    # The ceiling of the perpetual growth: a rate above the long-run nominal
    # growth of an economy is not sustainable.
    growth_ceiling: float = 0.05
    # The distance that the WACC and the growth rate keep between them. A
    # narrow gap makes the denominator of the terminal value explode.
    max_wacc_spread: float = 0.03
    # The number of fiscal years that the base cash flow is the average of.
    normalization_years: int = 3
    # The number of years that the cash flow is projected for.
    projection_years: int = 5
    # The values used when the provider cannot supply one.
    default_tax_rate: float = 0.21
    default_risk_free_rate: float = 0.04
    default_cost_of_debt_spread: float = 0.015
    default_beta: float = 1.0
    # Above this share of the enterprise value in the terminal value, the
    # result is reported as living on the perpetuity assumption.
    terminal_value_share_limit: float = 0.85
    # Above this implied upside, the answer is reported as more sensitive to
    # the assumptions than to the price.
    extreme_upside_limit: float = 5.0

    @classmethod
    def from_env(cls) -> Policy:
        """The rules as the environment asks for them."""
        return cls(
            equity_risk_premium=_float_env(
                "WACC_LAB_EQUITY_RISK_PREMIUM", 0.05, 0.0, 0.25
            ),
            growth_ceiling=_float_env("WACC_LAB_GROWTH_CEILING", 0.05, 0.0, 0.5),
            max_wacc_spread=_float_env("WACC_LAB_MAX_WACC_SPREAD", 0.03, 0.0, 0.5),
            normalization_years=_int_env("WACC_LAB_NORMALIZATION_YEARS", 3, 1, 10),
            projection_years=_int_env("WACC_LAB_PROJECTION_YEARS", 5, 1, 20),
            default_tax_rate=_float_env(
                "WACC_LAB_DEFAULT_TAX_RATE", 0.21, 0.0, 1.0
            ),
            default_risk_free_rate=_float_env(
                "WACC_LAB_DEFAULT_RISK_FREE_RATE", 0.04, 0.0, 0.25
            ),
            default_cost_of_debt_spread=_float_env(
                "WACC_LAB_COST_OF_DEBT_SPREAD", 0.015, 0.0, 0.25
            ),
            default_beta=_float_env("WACC_LAB_DEFAULT_BETA", 1.0, 0.0, 10.0),
            terminal_value_share_limit=_float_env(
                "WACC_LAB_TERMINAL_VALUE_SHARE_LIMIT", 0.85, 0.0, 1.0
            ),
            extreme_upside_limit=_float_env(
                "WACC_LAB_EXTREME_UPSIDE_LIMIT", 5.0, 0.0, 100.0
            ),
        )

    def as_dict(self) -> dict[str, float]:
        """The rules, as they are reported in every answer."""
        return {key: value for key, value in asdict(self).items()}
