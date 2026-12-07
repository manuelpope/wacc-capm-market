"""Sensitivity grid: the value per share for combinations of WACC and g.

The grid is the answer to the question a single number cannot answer: how much
of this valuation depends on the two assumptions that carry the most weight.

Two kinds of cell exist:

* **invalid** — the growth rate is not below the WACC, so the terminal value
  does not exist and no number is reported;
* **fragile** — the spread between the WACC and g is under the minimum that
  keeps the Gordon denominator meaningful, so the number is reported but
  flagged: the terminal value dominates it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .valuation import DEFAULT_PROJECTION_YEARS, ValuationInputs, compute_valuation

DEFAULT_SPAN = 0.02
DEFAULT_STEP = 0.005
DEFAULT_MIN_SPREAD = 0.03

# The grid is a matrix of valuations, so its size has to be bounded: the
# span and the step arrive as query parameters and a careless pair of them
# would ask for millions of cells. The bound is also the bound of the
# response: every cell is a number that has to be built in memory and sent,
# so a grid of a hundred thousand cells is already a document of several
# megabytes. Twenty thousand cells are a grid of 141 by 141, which is far
# more than anyone reads.
MAX_AXIS_LENGTH = 401
MAX_CELLS = 20_000


@dataclass(frozen=True)
class SensitivityCell:
    valid: bool
    value_per_share: float | None = None
    upside_pct: float | None = None
    fragile: bool = False


@dataclass(frozen=True)
class SensitivityGrid:
    wacc_axis: list[float]
    g_axis: list[float]
    cells: list[list[SensitivityCell]]
    base_row: int
    base_column: int
    span: float
    step: float
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _axis(base: float, span: float, step: float) -> list[float]:
    if step <= 0:
        raise ValueError("the step of the grid has to be positive")
    if span <= 0:
        raise ValueError("the span of the grid has to be positive")
    half = round(span / step)
    if 2 * half + 1 > MAX_AXIS_LENGTH:
        raise ValueError(
            f"the grid would have {2 * half + 1} points per axis, the limit is "
            f"{MAX_AXIS_LENGTH}"
        )
    # The values are not rounded: the base of the axis has to be exactly the
    # base of the valuation, so that the base cell is that valuation.
    return [base + offset * step for offset in range(-half, half + 1)]


def compute_sensitivity(
    base_fcf: float,
    net_debt: float,
    shares_outstanding: float,
    current_price: float | None,
    base_wacc: float,
    base_growth: float,
    span: float = DEFAULT_SPAN,
    step: float = DEFAULT_STEP,
    min_spread: float = DEFAULT_MIN_SPREAD,
    years: int = DEFAULT_PROJECTION_YEARS,
) -> SensitivityGrid:
    if step <= 0:
        raise ValueError("the step of the grid has to be positive")

    wacc_axis = _axis(base_wacc, span, step)
    g_axis = _axis(base_growth, span, step)
    if len(wacc_axis) * len(g_axis) > MAX_CELLS:
        raise ValueError(
            f"the grid would have {len(wacc_axis) * len(g_axis)} cells, the limit "
            f"is {MAX_CELLS}"
        )
    base_row = len(g_axis) // 2
    base_column = len(wacc_axis) // 2

    warnings: list[str] = []
    if base_fcf <= 0:
        warnings.append(
            "the free cash flow is not positive, the grid has no values to show"
        )

    cells: list[list[SensitivityCell]] = []
    for growth in g_axis:
        row: list[SensitivityCell] = []
        for wacc in wacc_axis:
            if growth >= wacc:
                row.append(SensitivityCell(valid=False))
                continue
            try:
                result = compute_valuation(
                    ValuationInputs(
                        base_fcf=base_fcf,
                        growth_rate=growth,
                        wacc=wacc,
                        years=years,
                        net_debt=net_debt,
                        shares_outstanding=shares_outstanding,
                        current_price=current_price,
                    )
                )
            except (ValueError, OverflowError, ZeroDivisionError):
                # A cell that cannot be computed is not a number: it says so
                # instead of failing the whole grid.
                row.append(SensitivityCell(valid=False))
                continue
            row.append(
                SensitivityCell(
                    valid=True,
                    value_per_share=result.value_per_share,
                    upside_pct=result.upside_pct,
                    fragile=(wacc - growth) < min_spread,
                )
            )
        cells.append(row)

    return SensitivityGrid(
        wacc_axis=wacc_axis,
        g_axis=g_axis,
        cells=cells,
        base_row=base_row,
        base_column=base_column,
        span=span,
        step=step,
        warnings=tuple(warnings),
    )
