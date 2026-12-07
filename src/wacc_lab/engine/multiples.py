"""The value of a company by the multiples of the companies like it.

The discounted cash flow says what the model believes. The multiples say
what the market pays for the companies that do the same thing, which is a
different question and a useful one to put next to the other.

The multiples are computed here, from the figures the application already
uses, and not taken from a third party: the enterprise value that Yahoo
publishes is the enterprise value of the quote, and for an American
depository receipt it is sometimes the enterprise value of a share count
that belongs to another listing.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

# The multiples that are computed, and the name they have in the answer.
MULTIPLES = ("ev_ebitda", "pe", "ev_sales", "price_to_book")

MULTIPLE_LABELS = {
    "ev_ebitda": "EV/EBITDA",
    "pe": "P/E",
    "ev_sales": "EV/Sales",
    "price_to_book": "P/B",
}


@dataclass(frozen=True)
class CompanyFigures:
    """The figures that a multiple is computed from."""

    ticker: str
    name: str | None = None
    market_cap: float | None = None
    total_debt: float | None = None
    cash: float | None = None
    ebitda: float | None = None
    revenue: float | None = None
    net_income: float | None = None
    book_equity: float | None = None
    shares: float | None = None

    @property
    def net_debt(self) -> float:
        return (self.total_debt or 0.0) - (self.cash or 0.0)

    @property
    def enterprise_value(self) -> float | None:
        if self.market_cap is None:
            return None
        return self.market_cap + self.net_debt


@dataclass(frozen=True)
class PeerMultiples:
    """The multiples of one comparable company."""

    ticker: str
    name: str | None = None
    reason: str | None = None
    ev_ebitda: float | None = None
    pe: float | None = None
    ev_sales: float | None = None
    price_to_book: float | None = None


@dataclass(frozen=True)
class MultiplesResult:
    peers: list[PeerMultiples] = field(default_factory=list)
    peer_source: str = "analyst"
    median_multiples: dict[str, float] = field(default_factory=dict)
    implied_by: dict[str, float] = field(default_factory=dict)
    implied_value_per_share: float | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)


def multiples_of(figures: CompanyFigures) -> dict[str, float | None]:
    """The multiples of one company, computed from its figures."""
    enterprise_value = figures.enterprise_value
    book_equity = figures.book_equity

    return {
        "ev_ebitda": (
            enterprise_value / figures.ebitda
            if enterprise_value is not None
            and figures.ebitda is not None
            and figures.ebitda > 0
            else None
        ),
        "pe": (
            figures.market_cap / figures.net_income
            if figures.market_cap is not None
            and figures.net_income is not None
            and figures.net_income > 0
            else None
        ),
        "ev_sales": (
            enterprise_value / figures.revenue
            if enterprise_value is not None
            and figures.revenue is not None
            and figures.revenue > 0
            else None
        ),
        "price_to_book": (
            figures.market_cap / book_equity
            if figures.market_cap is not None
            and book_equity is not None
            and book_equity > 0
            else None
        ),
    }


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def implied_value_per_share(
    target: CompanyFigures, median_multiple: float, multiple: str
) -> float | None:
    """What a multiple of the comparable companies says the share is worth."""
    if target.shares is None or target.shares <= 0:
        return None

    if multiple == "pe":
        if target.net_income is None:
            return None
        return median_multiple * target.net_income / target.shares

    if multiple == "price_to_book":
        if target.book_equity is None:
            return None
        return median_multiple * target.book_equity / target.shares

    if multiple == "ev_ebitda":
        if target.ebitda is None:
            return None
        enterprise_value = median_multiple * target.ebitda
        return (enterprise_value - target.net_debt) / target.shares

    if multiple == "ev_sales":
        if target.revenue is None:
            return None
        enterprise_value = median_multiple * target.revenue
        return (enterprise_value - target.net_debt) / target.shares

    return None


def compute_multiples(
    target: CompanyFigures,
    peers: list[PeerMultiples],
    peer_source: str = "analyst",
) -> MultiplesResult:
    """The value of the company by the multiples of its comparables.

    Every multiple is applied on its own, and the answer is the median of
    what they say. A multiple that the comparables do not agree on is not
    a value, it is a disagreement, and the answer says so.
    """
    warnings: list[str] = []
    medians: dict[str, float] = {}
    for multiple in MULTIPLES:
        values = [
            getattr(peer, multiple)
            for peer in peers
            if getattr(peer, multiple) is not None and getattr(peer, multiple) > 0
        ]
        median = _median(values)
        if median is not None:
            medians[multiple] = median

    implied: dict[str, float] = {}
    for multiple, median in medians.items():
        value = implied_value_per_share(target, median, multiple)
        if value is not None:
            implied[multiple] = value

    headline = _median(list(implied.values())) if implied else None

    if not peers:
        warnings.append(
            "there are no comparable companies for this one, the value by multiples "
            "could not be computed"
        )
    elif len(peers) < 3:
        warnings.append(
            f"only {len(peers)} comparable company was found, the multiples are not "
            "a median of anything"
        )
    if len(implied) > 1:
        values = [value for value in implied.values() if value > 0]
        if len(values) > 1 and max(values) / min(values) > 2.0:
            warnings.append(
                "the multiples of the comparable companies do not agree with each "
                "other: the value by multiples is a range, not a number"
            )

    # The comparables themselves can disagree, and that is worth saying even
    # when only one multiple could be applied.
    for multiple, median in medians.items():
        values = [
            getattr(peer, multiple)
            for peer in peers
            if getattr(peer, multiple) is not None and getattr(peer, multiple) > 0
        ]
        if len(values) > 1 and max(values) / min(values) > 3.0:
            warnings.append(
                f"the {MULTIPLE_LABELS.get(multiple, multiple)} of the comparable "
                "companies do not agree with each other: the median is a number "
                "that none of them has"
            )

    return MultiplesResult(
        peers=peers,
        peer_source=peer_source,
        median_multiples=medians,
        implied_by=implied,
        implied_value_per_share=headline,
        warnings=tuple(warnings),
    )
