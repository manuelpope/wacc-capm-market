"""Data models shared by the provider, the store, the service and the API."""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from .policy import COST_OF_DEBT_RULE_ID

# Bumped whenever the shape of a snapshot changes, so a snapshot written by
# an older version is refreshed instead of being read with missing fields.
SNAPSHOT_SCHEMA_VERSION = 3


class Fundamentals(BaseModel):
    """Raw market and financial facts for one ticker, as seen by the provider."""

    ticker: str
    name: str
    sector: str | None = None
    industry: str | None = None
    # A bank, an insurer or another financial company: its "debt" is
    # deposits and the interest coverage says nothing about its credit.
    is_financial_company: bool = False
    currency: str | None = None
    # The currency of the accounts. It is not always the currency of the
    # quote: an American depository receipt of a European company is
    # quoted in dollars and its accounts are in euros.
    financial_currency: str | None = None
    # How many units of the quote currency one unit of the accounts is
    # worth. It is empty when the two currencies are the same, and also
    # when no rate could be found.
    fx_rate: float | None = None
    # The accounts are in another currency and could not be converted, so
    # the figures of the company and the price are not comparable.
    currency_mismatch: bool = False
    provider: str = "yahoo"

    price: float | None = None
    market_cap: float | None = None
    shares_outstanding: float | None = None

    total_debt: float | None = None
    cash: float | None = None
    net_debt: float = 0.0
    equity_book: float | None = None

    risk_free_rate: float | None = None
    beta: float | None = None
    beta_source: str = "unavailable"
    # The cost of the debt that the WACC uses. It is the yield of the debt
    # at market, not the coupon that the debt was signed at.
    pretax_cost_of_debt: float | None = None
    # The coupon of the debt: what the company actually pays. It is kept as
    # a diagnostic, because it says whether the debt was issued in another
    # rate environment.
    trailing_cost_of_debt_coupon: float | None = None
    # The credit of the company: how many times the operating profit
    # covers the interest, the rating that implies and the spread it pays.
    pretax_income_ttm: float | None = None
    interest_expense_ttm: float | None = None
    ebit_ttm: float | None = None
    interest_coverage: float | None = None
    synthetic_rating: str | None = None
    credit_spread: float | None = None
    # Which rule produced the cost of the debt. A snapshot that was
    # computed with another rule is not read as if it had been computed
    # with this one.
    cost_of_debt_rule: str = COST_OF_DEBT_RULE_ID
    tax_rate: float | None = None

    roe: float | None = None
    retention_ratio: float | None = None

    ebitda_ttm: float | None = None
    fcf_ttm: float | None = None
    fcf_normalized: float | None = None
    fcf_years: int = 0
    net_income_ttm: float | None = None
    revenue_ttm: float | None = None

    fetched_at: str
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    field_sources: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class Overrides(BaseModel):
    """Manual inputs that win over whatever the provider returned.

    Every field carries a range. A number outside it is refused with a 422
    instead of travelling through the whole model: an absurd horizon makes the
    projection loop run for a billion years, and an absurd beta makes the
    discount rate overflow. The ranges are wide enough for any honest
    assumption and narrow enough to catch a typo.
    """

    beta: float | None = Field(default=None, ge=-10.0, le=10.0)
    risk_free_rate: float | None = Field(default=None, ge=-0.05, le=0.25)
    equity_risk_premium: float | None = Field(default=None, ge=-0.05, le=0.25)
    pretax_cost_of_debt: float | None = Field(default=None, ge=-0.05, le=0.50)
    tax_rate: float | None = Field(default=None, ge=-1.0, le=2.0)
    debt_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    growth_rate: float | None = Field(default=None, ge=-0.5, le=0.5)
    base_fcf: float | None = Field(default=None, ge=-1e15, le=1e15)
    projection_years: int | None = Field(default=None, ge=1, le=20)
    # The rules that govern the growth rate. They are usually left alone:
    # they are the policy of the tool, not a number of the company.
    growth_ceiling: float | None = Field(default=None, ge=0.0, le=0.5)
    max_wacc_spread: float | None = Field(default=None, ge=0.0, le=0.5)

    @field_validator("*", mode="after")
    @classmethod
    def _has_to_be_finite(cls, value: object) -> object:
        """Reject NaN and infinity.

        The JSON parser of Python accepts `NaN` and `Infinity` as literals,
        so a request can carry them. They would then spread through the whole
        model: every number of the answer would become a NaN and the response
        would look successful while saying nothing.
        """
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("an override has to be a finite number")
        return value


def _replace_non_finite(value: object) -> tuple[object, bool]:
    """Replace every non-finite float with None.

    Returns the value and whether anything was replaced. A number that is not
    finite cannot be carried by a JSON response: the answer would either fail
    with a 500 or, worse, come back as a null that nobody noticed. Leaving it
    out and saying so is the honest version of both.
    """
    if isinstance(value, float):
        if math.isfinite(value):
            return value, False
        return None, True
    if isinstance(value, BaseModel):
        changed = False
        for name in type(value).model_fields:
            current = getattr(value, name, None)
            replaced, hit = _replace_non_finite(current)
            if hit:
                changed = True
                try:
                    setattr(value, name, replaced)
                except (AttributeError, ValueError, TypeError):
                    pass
        return value, changed
    if isinstance(value, dict):
        changed = False
        for key, item in list(value.items()):
            replaced, hit = _replace_non_finite(item)
            if hit:
                changed = True
                value[key] = replaced
        return value, changed
    if isinstance(value, (list, tuple)):
        changed = False
        items: list[object] = []
        for item in value:
            replaced, hit = _replace_non_finite(item)
            changed = changed or hit
            items.append(replaced)
        if isinstance(value, tuple):
            return tuple(items), changed
        value[:] = items
        return value, changed
    return value, False


class CacheInfo(BaseModel):
    status: str
    snapshot_at: str | None = None
    computed_at: str | None = None
    ttl_hours: float


class StoredEstimate(BaseModel):
    """What the store keeps of the answer of the analyst model.

    The values are checked when they are read: a payload that carries a
    number that is not finite, or a field that is not a number at all, is
    ignored instead of travelling through the whole answer.
    """

    values: dict[str, float] = Field(default_factory=dict)
    notes: dict[str, str] = Field(default_factory=dict)
    error: str | None = None
    failed_at: str | None = None


class WaccBreakdown(BaseModel):
    cost_of_equity: float | None
    after_tax_cost_of_debt: float | None
    wacc: float | None
    debt_weight: float | None
    equity_weight: float | None
    equity_risk_premium: float | None


class GrowthBreakdown(BaseModel):
    method: str
    raw_growth: float | None
    growth: float | None
    capped: bool
    reason: str | None = None
    manual: bool = False
    # The rules that were applied, so that the answer says which policy
    # produced it.
    ceiling: float | None = None
    min_spread: float | None = None


class ValuationBreakdown(BaseModel):
    base_fcf: float | None
    growth_rate: float | None
    wacc: float | None
    years: int
    projected_fcf: list[float | None]
    pv_explicit: float | None
    terminal_value: float | None
    pv_terminal: float | None
    enterprise_value: float | None
    net_debt: float | None
    equity_value: float | None
    terminal_value_share: float | None = None
    value_per_share: float | None = None
    upside_pct: float | None = None


class AnalysisResult(BaseModel):
    ticker: str
    name: str
    sector: str | None = None
    industry: str | None = None
    # A bank, an insurer or another financial company: its "debt" is
    # deposits and the interest coverage says nothing about its credit.
    is_financial_company: bool = False
    currency: str | None = None
    # The currency of the accounts, and the rate that was used to bring
    # them into the currency of the quote. They are the same for most of
    # the companies and different for an American depository receipt.
    financial_currency: str | None = None
    fx_rate: float | None = None
    currency_mismatch: bool = False
    price: float | None = None
    cache: CacheInfo
    inputs: dict[str, float | str | None]
    field_sources: dict[str, str] = Field(default_factory=dict)
    overrides: Overrides | None = None
    wacc: WaccBreakdown
    growth: GrowthBreakdown
    valuation: ValuationBreakdown | None = None
    # The value by the multiples of the comparable companies, and what the
    # analyst model thinks of the whole answer.
    multiples: MultiplesResultModel | None = None
    review: list[ReviewNoteModel] = Field(default_factory=list)
    news: list[NewsItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # How long each stage of the answer took. It is the difference between
    # a slow model and a slow download.
    timings_ms: dict[str, float] = Field(default_factory=dict)
    # The rules of the business that produced the answer: the premium of
    # the market, the ceiling of the growth, the horizons and the values
    # that were used when the provider could not supply one.
    policy: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _no_number_is_not_finite(self) -> AnalysisResult:
        """Leave out the numbers that JSON cannot carry, and say so.

        An infinity in the answer used to come back as a null with no
        explanation: the response looked successful and said nothing.
        """
        _value, changed = _replace_non_finite(self)
        if changed:
            self.warnings.append(
                "some of the numbers of this answer were not finite and were left out"
            )
        return self


class NewsItem(BaseModel):
    title: str
    publisher: str | None = None
    published_at: str | None = None
    link: str | None = None
    summary: str | None = None
    relevance: int = 0


class PeerMultiplesModel(BaseModel):
    """The multiples of one comparable company."""

    ticker: str
    name: str | None = None
    reason: str | None = None
    ev_ebitda: float | None = None
    pe: float | None = None
    ev_sales: float | None = None
    price_to_book: float | None = None


class MultiplesResultModel(BaseModel):
    """The value of the company by the multiples of its comparables."""

    peers: list[PeerMultiplesModel] = Field(default_factory=list)
    peer_source: str = "analyst"
    median_multiples: dict[str, float] = Field(default_factory=dict)
    implied_by: dict[str, float] = Field(default_factory=dict)
    implied_value_per_share: float | None = None
    warnings: list[str] = Field(default_factory=list)


class ReviewNoteModel(BaseModel):
    """An inconsistency that the analyst model found in the answer."""

    severity: str = "medium"
    issue: str
    about: str | None = None


class SensitivityCellModel(BaseModel):
    valid: bool
    value_per_share: float | None = None
    upside_pct: float | None = None
    fragile: bool = False


class SensitivityGridModel(BaseModel):
    ticker: str
    currency: str | None = None
    price: float | None = None
    base: dict[str, float | str | None] = Field(default_factory=dict)
    wacc_axis: list[float | None] = Field(default_factory=list)
    g_axis: list[float | None] = Field(default_factory=list)
    cells: list[list[SensitivityCellModel]] = Field(default_factory=list)
    base_row: int = 0
    base_column: int = 0
    span: float = 0.0
    step: float = 0.0
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_number_is_not_finite(self) -> SensitivityGridModel:
        """Leave out the numbers that JSON cannot carry, and say so."""
        _value, changed = _replace_non_finite(self)
        if changed:
            self.warnings.append(
                "some of the numbers of this grid were not finite and were left out"
            )
        return self


class TickerInfo(BaseModel):
    ticker: str
    name: str
    sector: str | None = None
    country: str | None = None
