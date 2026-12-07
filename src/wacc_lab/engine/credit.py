"""The credit of a company: the cost of the debt at market.

The trailing coupon of a debt is not the cost of that debt. A company that
borrowed at 1% when the ten-year yield was 0.5% still carries a coupon of
1% in its accounts, but the market prices that debt at the yield it would
pay today, and the cost of capital of a company is the yield of its debt,
not the coupon it signed.

The rule here is the synthetic rating: the interest coverage of a company
decides the rating it would get, and the rating decides the spread it pays
over the risk-free rate. It is a rule of the business, and it lives in the
policy; this module is the arithmetic of it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..policy import RatingBand


@dataclass(frozen=True)
class CreditAssessment:
    """What is known about the credit of a company.

    The reason says why the assessment is what it is: the coverage was
    computed, the company does not report an interest expense, its EBIT is
    negative, or it is a financial company whose debt is deposits.
    """

    coverage: float | None = None
    rating: str | None = None
    spread: float | None = None
    reason: str = "coverage"


def synthetic_rating(
    coverage: float | None,
    bands: tuple[RatingBand, ...],
    worst_rating: str,
    worst_spread: float,
) -> tuple[str, float]:
    """The rating that a coverage implies, and the spread of that rating.

    The bands are read from the top: the first one whose lower bound the
    coverage clears is the rating of the company. A company that does not
    cover its interest gets the worst rating of the table.
    """
    if coverage is None:
        return worst_rating, worst_spread
    if not math.isfinite(coverage) or coverage <= 0:
        # Without a positive EBIT there is nothing to cover the interest
        # with: the credit is the worst one of the table.
        return worst_rating, worst_spread
    for band in bands:
        if coverage > band.min_coverage or (
            band.inclusive and coverage == band.min_coverage
        ):
            return band.rating, band.spread
    return worst_rating, worst_spread


def market_cost_of_debt(
    risk_free_rate: float, spread: float, max_cost_of_debt: float
) -> float:
    """The yield that the debt of a company trades at.

    It is the risk-free rate plus the spread of its rating, with a ceiling
    so that a company in distress does not send the discount rate to the
    moon.
    """
    cost = risk_free_rate + spread
    if not math.isfinite(cost):
        return max_cost_of_debt
    return max(0.0, min(cost, max_cost_of_debt))


def interest_coverage(
    ebit: float | None, interest_expense: float | None
) -> float | None:
    """How many times the operating profit covers the interest.

    It is the number that decides the synthetic rating.
    """
    if ebit is None or interest_expense is None:
        return None
    if interest_expense <= 0:
        return None
    coverage = ebit / interest_expense
    if not math.isfinite(coverage):
        return None
    return coverage


def is_financial_company(
    sector: str | None,
    industry: str | None,
    sectors: tuple[str, ...],
    industries: tuple[str, ...],
) -> bool:
    """Whether the company is a bank, an insurer or another financial.

    For them the "debt" is deposits, the interest is what the bank pays
    to its depositors, and the interest coverage says nothing about its
    credit. A WACC is not the discount rate a financial company is valued
    with.
    """
    if sector:
        names = {value.strip().casefold() for value in sectors}
        if sector.strip().casefold() in names:
            return True
    if industry:
        prefixes = tuple(value.strip().casefold() for value in industries)
        if industry.strip().casefold().startswith(prefixes):
            return True
    return False
