"""Analysis service: orchestrates provider, cache, overrides and engines."""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from .catalog import list_catalog
from .db import Store, utcnow_iso
from .engine.credit import market_cost_of_debt
from .engine.growth import GrowthInputs, apply_growth_caps, compute_growth
from .engine.multiples import (
    MULTIPLE_LABELS,
    CompanyFigures,
    PeerMultiples,
    compute_multiples,
    multiples_of,
)
from .engine.sensitivity import DEFAULT_SPAN, DEFAULT_STEP, compute_sensitivity
from .engine.valuation import ValuationInputs, compute_valuation
from .engine.wacc import WaccInputs, compute_wacc
from .models import (
    SNAPSHOT_SCHEMA_VERSION,
    AnalysisResult,
    CacheInfo,
    Fundamentals,
    GrowthBreakdown,
    MultiplesResultModel,
    NewsItem,
    Overrides,
    PeerMultiplesModel,
    ReviewNoteModel,
    SensitivityCellModel,
    SensitivityGridModel,
    ValuationBreakdown,
    WaccBreakdown,
)
from .policy import COST_OF_DEBT_RULE_ID, Policy
from .providers.analyst import (
    AnalystEstimate,
    AnalystExtractor,
    PeerSuggestion,
    missing_gaps,
)
from .providers.base import FundamentalsProvider, ProviderError
from .providers.news import NewsProvider

# How long a failure of the analyst model is remembered before it is asked
# again. The failure is not cached forever, so a model that comes back is
# used again; it is not forgotten at once either, so a request does not pay
# the whole timeout of the model every time it is made.
DEFAULT_ANALYST_FAILURE_TTL_SECONDS = 600.0

LOGGER = logging.getLogger("wacc_lab.service")

# What a Yahoo Finance symbol looks like. A symbol that the model invents
# that does not look like one is not even tried.
TICKER_PATTERN = re.compile(r"^[A-Z0-9.\-^]{1,15}$")

# How long the multiples of the comparable companies are kept. The market
# moves, and a comparison of a day old is still a comparison, but not of a
# week.
PEERS_TTL_SECONDS = 3600.0


class OverridesSavedError(RuntimeError):
    """The overrides were saved, but the analysis could not be computed."""


class AnalysisService:
    def __init__(
        self,
        store: Store,
        provider: FundamentalsProvider,
        ttl_hours: float = 24.0,
        analyst: AnalystExtractor | None = None,
        news_provider: NewsProvider | None = None,
        news_ttl_hours: float = 6.0,
        news_limit: int = 8,
        analyst_failure_ttl_seconds: float = DEFAULT_ANALYST_FAILURE_TTL_SECONDS,
        policy: Policy | None = None,
    ) -> None:
        self.store = store
        self.provider = provider
        self.ttl_hours = ttl_hours
        self.analyst = analyst
        self.news_provider = news_provider
        self.news_ttl_hours = news_ttl_hours
        self.news_limit = news_limit
        self.analyst_failure_ttl_seconds = analyst_failure_ttl_seconds
        # The rules of the business: the premium of the market, the ceiling
        # of the growth, the horizons and the values used when the provider
        # cannot supply one.
        self.policy = policy or Policy()
        # One lock per ticker: the requests that ask for the same company
        # wait for each other instead of downloading it and asking the model
        # several times at once.
        self._ticker_locks: dict[str, threading.Lock] = {}
        self._ticker_locks_guard = threading.Lock()
        # The comparable companies and the review are asked to the model once
        # and kept: the comparables do not change between two requests, and
        # the review only changes when the numbers it reads change.
        self._peers_cache: dict[str, tuple[list[PeerSuggestion], str]] = {}
        self._peers_multiples_cache: dict[str, tuple[float, list[PeerMultiples]]] = {}
        self._review_cache: dict[tuple[str, str, str], list[ReviewNoteModel]] = {}
        self._cache_guard = threading.Lock()

    # ------------------------------------------------------------- public API
    def analyze(
        self, ticker: str, refresh: bool = False, use_llm: bool = True
    ) -> AnalysisResult:
        symbol = ticker.strip().upper()
        timings: dict[str, float] = {}
        with self._lock_for(symbol):
            started = time.monotonic()
            fundamentals, status = self._snapshot(symbol, refresh)
            timings["provider_ms"] = (time.monotonic() - started) * 1000.0

            started = time.monotonic()
            news = self._news_step(symbol, refresh, use_llm, fundamentals.name)
            timings["news_ms"] = (time.monotonic() - started) * 1000.0

            if use_llm and self.analyst is not None:
                started = time.monotonic()
                fundamentals = self._analyst_step(symbol, fundamentals, news)
                timings["analyst_ms"] = (time.monotonic() - started) * 1000.0

            started = time.monotonic()
            overrides = self.store.get_overrides(symbol)
            result = self._build(symbol, fundamentals, overrides, status, news)
            timings["compute_ms"] = (time.monotonic() - started) * 1000.0
            result.cache.computed_at = utcnow_iso()
            result.timings_ms = {key: round(value, 1) for key, value in timings.items()}

            if use_llm and self.analyst is not None:
                started = time.monotonic()
                multiples = self._multiples_step(symbol, fundamentals)
                result.multiples = multiples
                timings["multiples_ms"] = (time.monotonic() - started) * 1000.0

                started = time.monotonic()
                result.review = self._review_step(
                    symbol,
                    fundamentals,
                    result,
                    news,
                    self.store.get_overrides(symbol).model_dump_json()
                    if self.store.get_overrides(symbol)
                    else "",
                )
                timings["review_ms"] = (time.monotonic() - started) * 1000.0
                result.timings_ms = {
                    key: round(value, 1) for key, value in timings.items()
                }
            LOGGER.info(
                "%s analysed (%s) in %.0fms: %s",
                symbol,
                status,
                sum(timings.values()),
                ", ".join(f"{key}={value:.0f}" for key, value in timings.items()),
            )
            return result

    def _lock_for(self, symbol: str) -> threading.Lock:
        """The lock of a ticker, created the first time it is asked for."""
        with self._ticker_locks_guard:
            lock = self._ticker_locks.get(symbol)
            if lock is None:
                lock = threading.Lock()
                self._ticker_locks[symbol] = lock
            return lock

    # ------------------------------------------------------------ comparables
    def _multiples_step(
        self, symbol: str, fundamentals: Fundamentals
    ) -> MultiplesResultModel | None:
        """The value of the company by the multiples of the ones like it.

        The analyst model names the comparable companies, because it knows
        the industry; the application reads their data and computes the
        multiples, because it knows how to read it. When the model is not
        there, the catalogue of the same sector is the fallback.
        """
        figures_of = getattr(self.provider, "figures", None)
        if figures_of is None:
            return None

        suggestions, source = self._peer_suggestions(symbol, fundamentals)
        if not suggestions:
            return None

        target = self._company_figures(symbol, fundamentals)
        with self._cache_guard:
            cached = self._peers_multiples_cache.get(symbol)
            if cached is not None and time.monotonic() - cached[0] < PEERS_TTL_SECONDS:
                peers = cached[1]
            else:
                peers = None
        if peers is None:
            # The comparables are read at the same time: six requests that
            # wait for each other take three times longer.
            with ThreadPoolExecutor(max_workers=4) as pool:
                fetched = list(
                    pool.map(
                        lambda suggestion: self._peer_multiples(
                            suggestion, figures_of
                        ),
                        suggestions,
                    )
                )
            peers = [peer for peer in fetched if peer is not None]
            with self._cache_guard:
                self._peers_multiples_cache[symbol] = (time.monotonic(), peers)

        result = compute_multiples(target, peers, peer_source=source)
        return MultiplesResultModel(
            peers=[
                PeerMultiplesModel(
                    ticker=peer.ticker,
                    name=peer.name,
                    reason=peer.reason,
                    ev_ebitda=peer.ev_ebitda,
                    pe=peer.pe,
                    ev_sales=peer.ev_sales,
                    price_to_book=peer.price_to_book,
                )
                for peer in result.peers
            ],
            peer_source=result.peer_source,
            median_multiples=result.median_multiples,
            implied_by=result.implied_by,
            implied_value_per_share=result.implied_value_per_share,
            warnings=list(result.warnings),
        )

    @staticmethod
    def _peer_multiples(suggestion, figures_of):
        """The multiples of one comparable company, or nothing."""
        if not TICKER_PATTERN.match(suggestion.ticker.strip().upper()):
            # A symbol the model invented that does not look like one is
            # not even tried.
            return None
        try:
            figures = figures_of(suggestion.ticker)
        except ProviderError:
            # A comparable company that cannot be read is left out; the
            # median of the others is still a median.
            return None
        return PeerMultiples(
            ticker=figures.ticker,
            name=figures.name,
            reason=suggestion.reason,
            **multiples_of(figures),
        )

    def _peer_suggestions(
        self, symbol: str, fundamentals: Fundamentals
    ) -> tuple[list[PeerSuggestion], str]:
        """The comparable companies, and where the list came from.

        They are asked to the model once per company: the industry does not
        change between two requests.
        """
        with self._cache_guard:
            cached = self._peers_cache.get(symbol)
        if cached is not None:
            return cached
        if self.analyst is not None:
            suggested = self.analyst.suggest_peers(symbol, fundamentals)
            if suggested:
                with self._cache_guard:
                    self._peers_cache[symbol] = (suggested, "analyst")
                return suggested, "analyst"

        same_sector = [
            item
            for item in list_catalog()
            if item.sector == fundamentals.sector and item.ticker != symbol
        ]
        fallback = (
            [
                PeerSuggestion(ticker=item.ticker, reason=f"same sector: {item.name}")
                for item in same_sector[:8]
            ],
            "sector",
        )
        with self._cache_guard:
            self._peers_cache[symbol] = fallback
        return fallback

    @staticmethod
    def _company_figures(
        symbol: str, fundamentals: Fundamentals
    ) -> CompanyFigures:
        """The figures of the company that is being valued."""
        return CompanyFigures(
            ticker=symbol,
            name=fundamentals.name,
            market_cap=fundamentals.market_cap,
            total_debt=fundamentals.total_debt,
            cash=fundamentals.cash,
            ebitda=fundamentals.ebitda_ttm,
            revenue=fundamentals.revenue_ttm,
            net_income=fundamentals.net_income_ttm,
            book_equity=fundamentals.equity_book,
            shares=fundamentals.shares_outstanding,
        )

    # --------------------------------------------------------------- review
    def _review_step(
        self,
        symbol: str,
        fundamentals: Fundamentals,
        result: AnalysisResult,
        news: list[NewsItem],
        overrides_key: str = "",
    ) -> list[ReviewNoteModel]:
        """What does not hold together in the answer.

        The model reads the numbers the application computed and says which
        of them do not agree with each other. It is the best effort: a
        model that cannot be reached simply leaves the answer without a
        review.
        """
        if self.analyst is None:
            return []
        key = (symbol, fundamentals.fetched_at, overrides_key)
        with self._cache_guard:
            cached = self._review_cache.get(key)
        if cached is not None:
            return cached
        notes = self.analyst.review(
            symbol,
            fundamentals,
            self._review_numbers(result),
            news,
            warnings=result.warnings,
        )
        reviewed = [
            ReviewNoteModel(
                severity=note.severity, issue=note.issue, about=note.about
            )
            for note in notes
        ]
        with self._cache_guard:
            self._review_cache[key] = reviewed
        return reviewed

    @staticmethod
    def _review_numbers(result: AnalysisResult) -> dict[str, str]:
        """The numbers the model is asked to look at.

        They are written with their unit, because a number without one is
        a number the model reads wrong: the cost of debt and the cost of
        equity are percentages, and the value per share is an amount.
        """
        valuation = result.valuation
        multiples = result.multiples
        inputs = result.inputs

        def percent(key: str) -> str | None:
            value = inputs.get(key)
            if isinstance(value, (int, float)):
                return f"{value:.2%}"
            return None

        def amount(key: str) -> str | None:
            value = inputs.get(key)
            if isinstance(value, (int, float)):
                return f"{value:,.2f}"
            return None

        numbers: dict[str, str] = {
            "price": f"{result.price:,.2f}" if result.price is not None else "",
            "cost of equity (Ke)": (
                f"{result.wacc.cost_of_equity:.2%}"
                if result.wacc.cost_of_equity is not None
                else ""
            ),
            "cost of debt before tax (Kd)": percent("pretax_cost_of_debt") or "",
            "cost of debt after tax": (
                f"{result.wacc.after_tax_cost_of_debt:.2%}"
                if result.wacc.after_tax_cost_of_debt is not None
                else ""
            ),
            "credit spread": percent("credit_spread") or "",
            "interest coverage": (
                f"{inputs['interest_coverage']:.2f}x"
                if isinstance(inputs.get("interest_coverage"), (int, float))
                else ""
            ),
            "synthetic rating": str(inputs.get("synthetic_rating") or ""),
            "debt weight": (
                f"{result.wacc.debt_weight:.2%}"
                if result.wacc.debt_weight is not None
                else ""
            ),
            "equity weight": (
                f"{result.wacc.equity_weight:.2%}"
                if result.wacc.equity_weight is not None
                else ""
            ),
            "wacc": (
                f"{result.wacc.wacc:.2%}" if result.wacc.wacc is not None else ""
            ),
            "growth rate used": (
                f"{result.growth.growth:.2%}"
                if result.growth.growth is not None
                else ""
            ),
            "raw growth rate": (
                f"{result.growth.raw_growth:.2%}"
                if result.growth.raw_growth is not None
                else ""
            ),
            "return on equity": percent("roe") or "",
            "retention ratio": percent("retention_ratio") or "",
            "base free cash flow": amount("base_fcf") or "",
            "net debt": amount("net_debt") or "",
            "shares outstanding": amount("shares_outstanding") or "",
        }
        if valuation is not None:
            numbers["value per share (DCF)"] = (
                f"{valuation.value_per_share:,.2f}"
                if valuation.value_per_share is not None
                else "not reported"
            )
            numbers["implied upside"] = (
                f"{valuation.upside_pct:.1%}"
                if valuation.upside_pct is not None
                else ""
            )
            numbers["share of the value in the terminal value"] = (
                f"{valuation.terminal_value_share:.1%}"
                if valuation.terminal_value_share is not None
                else ""
            )
            numbers["projection years"] = str(valuation.years)
        if multiples is not None:
            numbers["value per share (by multiples)"] = (
                f"{multiples.implied_value_per_share:,.2f}"
                if multiples.implied_value_per_share is not None
                else "not computed"
            )
            for multiple, value in multiples.implied_by.items():
                numbers[f"value by {MULTIPLE_LABELS.get(multiple, multiple)}"] = (
                    f"{value:,.2f}"
                )
        return {key: value for key, value in numbers.items() if value}

    def set_overrides(
        self, ticker: str, overrides: Overrides, use_llm: bool = True
    ) -> AnalysisResult:
        symbol = ticker.strip().upper()
        self.store.save_overrides(symbol, overrides)
        try:
            return self.analyze(symbol, use_llm=use_llm)
        except ProviderError as exc:
            # The overrides are already saved. Saying only that the request
            # failed would leave the reader thinking that nothing changed.
            raise OverridesSavedError(
                f"the overrides were saved, but the analysis could not be computed: {exc}"
            ) from exc

    def clear_overrides(self, ticker: str, use_llm: bool = True) -> AnalysisResult:
        symbol = ticker.strip().upper()
        self.store.delete_overrides(symbol)
        return self.analyze(symbol, use_llm=use_llm)

    def sensitivity(
        self,
        ticker: str,
        use_llm: bool = True,
        span: float = DEFAULT_SPAN,
        step: float = DEFAULT_STEP,
    ) -> SensitivityGridModel:
        """The value per share for combinations of WACC and g around the base case."""
        symbol = ticker.strip().upper()
        analysis = self.analyze(symbol, use_llm=use_llm)

        valuation = analysis.valuation
        if valuation is None:
            return SensitivityGridModel(
                ticker=symbol,
                currency=analysis.currency,
                price=analysis.price,
                base={
                    "wacc": analysis.wacc.wacc,
                    "g": analysis.growth.growth,
                    "value_per_share": None,
                },
                warnings=[
                    "the valuation is not available for this company, the grid is empty"
                ],
            )

        shares = float(analysis.inputs.get("shares_outstanding") or 0.0)
        grid = compute_sensitivity(
            base_fcf=valuation.base_fcf,
            net_debt=valuation.net_debt,
            shares_outstanding=shares,
            current_price=analysis.price,
            base_wacc=analysis.wacc.wacc,
            base_growth=analysis.growth.growth,
            span=span,
            step=step,
            years=valuation.years,
        )

        base_cell = grid.cells[grid.base_row][grid.base_column] if grid.cells else None
        return SensitivityGridModel(
            ticker=symbol,
            currency=analysis.currency,
            price=analysis.price,
            base={
                "wacc": analysis.wacc.wacc,
                "g": analysis.growth.growth,
                "value_per_share": base_cell.value_per_share if base_cell else None,
                "upside_pct": base_cell.upside_pct if base_cell else None,
                "price": analysis.price,
            },
            wacc_axis=grid.wacc_axis,
            g_axis=grid.g_axis,
            cells=[
                [
                    SensitivityCellModel(
                        valid=cell.valid,
                        value_per_share=cell.value_per_share,
                        upside_pct=cell.upside_pct,
                        fragile=cell.fragile,
                    )
                    for cell in row
                ]
                for row in grid.cells
            ],
            base_row=grid.base_row,
            base_column=grid.base_column,
            span=grid.span,
            step=grid.step,
            warnings=list(grid.warnings),
        )

    # -------------------------------------------------------------- internals
    def _news_step(
        self,
        symbol: str,
        refresh: bool,
        use_llm: bool,
        company_name: str | None = None,
    ) -> list[NewsItem]:
        """Load the stories that feed the analyst, with a cache of their own."""
        if not use_llm or self.news_provider is None:
            return []
        age = self.store.news_age_hours(symbol)
        if refresh or age is None or age > self.news_ttl_hours:
            try:
                items = self.news_provider.fetch(
                    symbol, limit=self.news_limit, company_name=company_name
                )
            except ProviderError:
                # The news are context, not the analysis: a failure here must not
                # take the whole valuation down.
                items = []
            if items:
                self.store.save_news(symbol, [item.model_dump() for item in items])
        return [
            NewsItem(**row) for row in self.store.get_news(symbol, self.news_limit)
        ]

    def _snapshot(self, symbol: str, refresh: bool) -> tuple[Fundamentals, str]:
        if refresh:
            fundamentals, status = self._fetch(symbol), "refreshed"
        else:
            fundamentals = self.store.get_snapshot(symbol)
            if fundamentals is None:
                fundamentals, status = self._fetch(symbol), "computed"
            elif (
                not fundamentals.field_sources
                or fundamentals.schema_version != SNAPSHOT_SCHEMA_VERSION
                or fundamentals.cost_of_debt_rule != COST_OF_DEBT_RULE_ID
            ):
                # A snapshot written by an older version cannot be used: it would
                # be read with missing fields and the analyst step would not know
                # what Yahoo really computed.
                fundamentals, status = self._fetch(symbol), "stale"
            else:
                age = self.store.snapshot_age_hours(symbol)
                if age is not None and age > self.ttl_hours:
                    fundamentals, status = self._fetch(symbol), "stale"
                else:
                    status = "fresh"

        return fundamentals, status

    def _analyst_step(
        self,
        symbol: str,
        fundamentals: Fundamentals,
        news: list[NewsItem] | None = None,
    ) -> Fundamentals:
        """Fill the gaps the provider left with the analyst model.

        The estimates are stored next to the snapshot, so a second request
        does not pay for the model again, and a request with the analyst
        switched off simply ignores them.
        """
        gaps = missing_gaps(fundamentals)
        if not gaps:
            return fundamentals

        stored = self.store.get_llm_estimates(symbol)
        for_this_snapshot = bool(stored) and stored.get("snapshot_at") == (
            fundamentals.fetched_at
        )
        cached_error = stored.get("error") if stored else None

        if for_this_snapshot and cached_error:
            if self._failure_is_recent(stored.get("failed_at")):
                # The model was asked and it failed. Asking it again on every
                # request would pay the whole timeout of the model every
                # time, which is what made a model that was down feel like a
                # tool that was down.
                estimate = AnalystEstimate(error=str(cached_error))
            else:
                # The wait is over: the model is given another chance.
                estimate = self.analyst.estimate(
                    symbol, fundamentals, gaps, news=news
                )
                self._save_estimate(symbol, fundamentals, estimate)
        elif for_this_snapshot:
            # The model already answered for this snapshot, so it is not
            # asked again. The answer is kept even when it was empty: a model
            # that declined every field is an answer too, and asking again on
            # every request would pay the latency of the model for nothing.
            estimate = AnalystEstimate(
                values=stored.get("values", {}), notes=stored.get("notes", {})
            )
        else:
            estimate = self.analyst.estimate(symbol, fundamentals, gaps, news=news)
            self._save_estimate(symbol, fundamentals, estimate)
        return self.analyst.apply(fundamentals, estimate)

    def _save_estimate(
        self, symbol: str, fundamentals: Fundamentals, estimate: AnalystEstimate
    ) -> None:
        """Keep the answer of the model, or the failure of it.

        Both are kept: the failure is remembered for a short while, so that
        a model that is down is not asked again on every single request.
        """
        self.store.save_llm_estimates(
            ticker=symbol,
            snapshot_at=fundamentals.fetched_at,
            model=self.analyst.model_label if self.analyst else "the analyst model",
            values=estimate.values,
            notes=estimate.notes,
            error=estimate.error,
        )

    def _failure_is_recent(self, failed_at: object) -> bool:
        """Whether a failure of the model happened a moment ago."""
        if not isinstance(failed_at, str) or not failed_at:
            return False
        try:
            when = datetime.fromisoformat(failed_at)
        except ValueError:
            return False
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - when).total_seconds()
        return age < self.analyst_failure_ttl_seconds

    def _fetch(self, symbol: str) -> Fundamentals:
        fundamentals = self.provider.fetch(symbol)
        self.store.save_snapshot(fundamentals)
        return fundamentals

    def _build(
        self,
        symbol: str,
        fundamentals: Fundamentals,
        overrides: Overrides | None,
        status: str,
        news: list[NewsItem] | None = None,
    ) -> AnalysisResult:
        active = overrides or Overrides()
        warnings: list[str] = [
            re.sub(r"^\[[a-z_]+\] ", "", warning) for warning in fundamentals.warnings
        ]

        risk_free_rate = self._resolve(
            active.risk_free_rate,
            fundamentals.risk_free_rate,
            self.policy.default_risk_free_rate,
            "the risk-free rate was not available, 4.0% was used",
            warnings,
        )
        beta = self._resolve(
            active.beta,
            fundamentals.beta,
            1.0,
            "beta was not available, 1.0 was used as a neutral assumption",
            warnings,
        )
        equity_risk_premium = self._resolve(
            active.equity_risk_premium,
            self.policy.equity_risk_premium,
            self.policy.equity_risk_premium,
            "",
            warnings,
        )
        pretax_cost_of_debt = self._resolve_cost_of_debt(
            active, fundamentals, risk_free_rate, warnings
        )
        tax_rate = self._resolve(
            active.tax_rate,
            fundamentals.tax_rate,
            self.policy.default_tax_rate,
            "the tax rate was not available, 21.0% was used",
            warnings,
        )

        if fundamentals.is_financial_company:
            warnings.append(
                "this is a bank or an insurer: its debt is deposits, the interest "
                "coverage says nothing about its credit, and the capital structure of "
                "a financial company is not comparable with the one of an industrial "
                "one, so this valuation is indicative at best"
            )

        debt_weight, equity_weight = self._capital_structure(
            fundamentals, active.debt_weight, warnings
        )

        wacc_result = compute_wacc(
            WaccInputs(
                risk_free_rate=risk_free_rate,
                beta=beta,
                pretax_cost_of_debt=pretax_cost_of_debt,
                tax_rate=tax_rate,
                debt_weight=debt_weight,
                equity_weight=equity_weight,
            ),
            equity_risk_premium=equity_risk_premium,
        )
        warnings.extend(wacc_result.warnings)

        growth = self._growth(fundamentals, active, wacc_result.wacc, warnings)

        valuation = self._valuation(
            fundamentals, active, wacc_result.wacc, growth.growth, warnings
        )

        inputs: dict[str, Any] = {
            "risk_free_rate": risk_free_rate,
            "equity_risk_premium": equity_risk_premium,
            "beta": beta,
            "beta_source": fundamentals.beta_source,
            "pretax_cost_of_debt": pretax_cost_of_debt,
            "cost_of_debt_source": fundamentals.field_sources.get(
                "pretax_cost_of_debt", "unavailable"
            ),
            "trailing_cost_of_debt_coupon": fundamentals.trailing_cost_of_debt_coupon,
            "interest_coverage": fundamentals.interest_coverage,
            "synthetic_rating": fundamentals.synthetic_rating,
            "credit_spread": fundamentals.credit_spread,
            "ebit_ttm": fundamentals.ebit_ttm,
            "interest_expense_ttm": fundamentals.interest_expense_ttm,
            "pretax_income_ttm": fundamentals.pretax_income_ttm,

            "tax_rate": tax_rate,
            "total_debt": fundamentals.total_debt,
            "cash": fundamentals.cash,
            "market_cap": fundamentals.market_cap,
            "equity_book": fundamentals.equity_book,
            "debt_weight": wacc_result.debt_weight,
            "equity_weight": wacc_result.equity_weight,
            "capital_structure_basis": self._capital_structure_basis(
                fundamentals, active.debt_weight
            ),
            "roe": fundamentals.roe,
            "retention_ratio": fundamentals.retention_ratio,
            "base_fcf": fundamentals.fcf_normalized
            if fundamentals.fcf_normalized is not None
            else fundamentals.fcf_ttm,
            "fcf_ttm": fundamentals.fcf_ttm,
            "fcf_years": fundamentals.fcf_years,
            "net_debt": fundamentals.net_debt,
            "shares_outstanding": fundamentals.shares_outstanding,
            "price": fundamentals.price,
            "net_income_ttm": fundamentals.net_income_ttm,
            "revenue_ttm": fundamentals.revenue_ttm,
            "currency": fundamentals.currency,
            "financial_currency": fundamentals.financial_currency,
            "fx_rate": fundamentals.fx_rate,
        }

        return AnalysisResult(
            ticker=symbol,
            name=fundamentals.name,
            sector=fundamentals.sector,
            currency=fundamentals.currency,
            financial_currency=fundamentals.financial_currency,
            fx_rate=fundamentals.fx_rate,
            currency_mismatch=fundamentals.currency_mismatch,
            is_financial_company=fundamentals.is_financial_company,
            industry=fundamentals.industry,
            price=fundamentals.price,
            field_sources=fundamentals.field_sources,
            cache=CacheInfo(
                status=status,
                snapshot_at=fundamentals.fetched_at,
                computed_at=None,
                ttl_hours=self.ttl_hours,
            ),
            inputs=inputs,
            overrides=overrides,
            wacc=WaccBreakdown(
                cost_of_equity=wacc_result.cost_of_equity,
                after_tax_cost_of_debt=wacc_result.after_tax_cost_of_debt,
                wacc=wacc_result.wacc,
                debt_weight=wacc_result.debt_weight,
                equity_weight=wacc_result.equity_weight,
                equity_risk_premium=equity_risk_premium,
            ),
            growth=growth,
            valuation=valuation,
            news=news or [],
            warnings=warnings,
            policy=self.policy.as_dict(),
        )

    @staticmethod
    def _resolve(
        override: float | None,
        automatic: float | None,
        fallback: float,
        warning: str,
        warnings: list[str],
    ) -> float:
        if override is not None:
            return override
        if automatic is not None:
            return automatic
        if warning:
            warnings.append(warning)
        return fallback

    def _resolve_cost_of_debt(
        self,
        overrides: Overrides,
        fundamentals: Fundamentals,
        risk_free_rate: float,
        warnings: list[str],
    ) -> float:
        """The cost of the debt that the WACC uses.

        The order is: what the analyst asked for by hand, then the yield of
        the debt at market, then whatever the provider could read, and
        finally the risk-free rate plus a spread.

        The market estimate is recomputed here with the risk-free rate that
        was resolved, so that a risk-free rate set by hand moves the cost of
        the debt with it.
        """
        if overrides.pretax_cost_of_debt is not None:
            if fundamentals.credit_spread is not None:
                warnings.append(
                    f"the cost of debt was set by hand "
                    f"({overrides.pretax_cost_of_debt:.2%}) and the market estimate "
                    f"({risk_free_rate + fundamentals.credit_spread:.2%}) was not used"
                )
            return overrides.pretax_cost_of_debt

        if fundamentals.credit_spread is not None:
            cost = market_cost_of_debt(
                risk_free_rate,
                fundamentals.credit_spread,
                self.policy.max_cost_of_debt,
            )
            coupon = fundamentals.trailing_cost_of_debt_coupon
            if coupon is not None and abs(coupon - cost) > self.policy.coupon_gap_warning:
                direction = "lower" if coupon < cost else "higher"
                warnings.append(
                    f"the coupon of the debt is {coupon:.2%} but its yield at market is "
                    f"{cost:.2%}: the debt was issued when the rates were "
                    f"{direction}, and the WACC uses the market yield"
                )
            return cost

        if fundamentals.pretax_cost_of_debt is not None:
            return fundamentals.pretax_cost_of_debt

        warnings.append(
            "the cost of debt was not available, the risk-free rate plus "
            f"{self.policy.default_cost_of_debt_spread:.1%} was used"
        )
        return risk_free_rate + self.policy.default_cost_of_debt_spread

    @staticmethod
    def _capital_structure(
        fundamentals: Fundamentals,
        override: float | None,
        warnings: list[str],
    ) -> tuple[float, float]:
        if override is not None:
            debt_weight = min(max(override, 0.0), 1.0)
            return debt_weight, 1.0 - debt_weight

        debt = fundamentals.total_debt or 0.0
        equity = fundamentals.market_cap or fundamentals.equity_book
        if fundamentals.market_cap is None and fundamentals.equity_book:
            # The weights of the capital structure are market values on both
            # sides. The equity has no market value here, so the book value
            # is used and the answer says so.
            warnings.append(
                "the market value of the equity is unavailable, the book value was "
                "used for the capital structure"
            )
        if not equity or equity <= 0:
            if debt > 0:
                warnings.append(
                    "the market value of equity is unavailable, the capital structure was set to all debt"
                )
                return 1.0, 0.0
            warnings.append(
                "neither debt nor equity could be read, the capital structure was set to all equity"
            )
            return 0.0, 1.0

        debt_weight = debt / (debt + equity)
        return debt_weight, 1.0 - debt_weight

    def _growth(
        self,
        fundamentals: Fundamentals,
        overrides: Overrides,
        wacc: float,
        warnings: list[str],
    ) -> GrowthBreakdown:
        ceiling = (
            overrides.growth_ceiling
            if overrides.growth_ceiling is not None
            else self.policy.growth_ceiling
        )
        min_spread = (
            overrides.max_wacc_spread
            if overrides.max_wacc_spread is not None
            else self.policy.max_wacc_spread
        )
        if overrides.growth_rate is not None:
            manual = overrides.growth_rate
            growth, reasons, growth_warnings = apply_growth_caps(
                manual, wacc=wacc, ceiling=None, max_wacc_spread=min_spread
            )
            warnings.extend(growth_warnings)
            implied = self._implied_growth(fundamentals)
            if implied is not None and abs(manual - implied) > 0.02:
                warnings.append(
                    f"the manual growth rate ({manual:.1%}) is far from the one the "
                    f"fundamentals imply ({implied:.1%}, the product of the return on "
                    "equity and the retention ratio): the reinvestment the terminal "
                    "value assumes does not follow from this number"
                )
            return GrowthBreakdown(
                method="manual",
                raw_growth=manual,
                growth=growth,
                capped=bool(reasons),
                reason="; ".join(reasons) if reasons else None,
                manual=True,
                ceiling=None,
                min_spread=min_spread,
            )

        result = compute_growth(
            GrowthInputs(
                roe=fundamentals.roe,
                retention_ratio=fundamentals.retention_ratio,
                wacc=wacc,
                ceiling=ceiling,
                max_wacc_spread=min_spread,
            )
        )
        warnings.extend(result.warnings)
        return GrowthBreakdown(
            method=result.method,
            raw_growth=result.raw_growth,
            growth=result.growth,
            capped=result.capped,
            reason=result.reason,
            manual=False,
            ceiling=ceiling,
            min_spread=min_spread,
        )

    @staticmethod
    def _capital_structure_basis(
        fundamentals: Fundamentals, override: float | None
    ) -> str:
        """On what the weights of the capital structure are based.

        The weights of a cost of capital are market values on both sides.
        The equity has one, and the debt is carried at the value it was
        issued at. The answer says which is which.
        """
        if override is not None:
            return "the weight was set by hand"
        if fundamentals.market_cap:
            return "the market value of the equity against the book value of the debt"
        if fundamentals.equity_book:
            return "the book value of the equity against the book value of the debt"
        return "no capital structure could be read"

    @staticmethod
    def _implied_growth(fundamentals: Fundamentals) -> float | None:
        """The growth the fundamentals imply, when they imply one."""
        roe = fundamentals.roe
        retention = fundamentals.retention_ratio
        if roe is None or retention is None or roe <= 0:
            return None
        return roe * retention

    def _valuation(
        self,
        fundamentals: Fundamentals,
        overrides: Overrides,
        wacc: float,
        growth: float,
        warnings: list[str],
    ) -> ValuationBreakdown | None:
        if overrides.base_fcf is not None:
            base_fcf = overrides.base_fcf
        elif fundamentals.fcf_normalized is not None:
            base_fcf = fundamentals.fcf_normalized
        else:
            base_fcf = fundamentals.fcf_ttm

        if (
            overrides.base_fcf is None
            and fundamentals.fcf_ttm
            and fundamentals.fcf_normalized
        ):
            difference = (
                fundamentals.fcf_normalized - fundamentals.fcf_ttm
            ) / abs(fundamentals.fcf_ttm)
            if abs(difference) > 0.25:
                direction = "above" if difference > 0 else "below"
                extreme = ""
                if abs(difference) > 0.5:
                    extreme = (
                        " The trailing figure looks like a cycle extreme, so the "
                        "normalized base is the one to question."
                    )
                warnings.append(
                    f"the normalized free cash flow "
                    f"({fundamentals.fcf_years} years, {fundamentals.fcf_normalized:,.0f}) is "
                    f"{abs(difference):.0%} {direction} the trailing twelve months "
                    f"({fundamentals.fcf_ttm:,.0f}), the valuation uses the normalized one."
                    f"{extreme}"
                )
        years = overrides.projection_years or self.policy.projection_years
        if base_fcf is None:
            warnings.append(
                "free cash flow is unavailable, the valuation was not computed"
            )
            return None
        try:
            result = compute_valuation(
                ValuationInputs(
                    base_fcf=base_fcf,
                    growth_rate=growth,
                    wacc=wacc,
                    years=years,
                    net_debt=fundamentals.net_debt,
                    shares_outstanding=fundamentals.shares_outstanding or 0.0,
                    current_price=fundamentals.price,
                ),
                terminal_value_share_limit=self.policy.terminal_value_share_limit,
                extreme_upside_limit=self.policy.extreme_upside_limit,
            )
        except (OverflowError, ZeroDivisionError):
            # An overflow is not a wrong answer, it is the absence of one: the
            # discount factor or the terminal value left the range of the
            # floats. The valuation is not reported and the reason is.
            warnings.append(
                "the valuation could not be computed: the numbers left the range "
                "that a float can carry"
            )
            return None
        except ValueError as exc:
            warnings.append(f"the valuation could not be computed: {exc}")
            return None

        warnings.extend(result.warnings)
        value_per_share = result.value_per_share
        upside_pct = result.upside_pct
        if fundamentals.currency_mismatch:
            # The accounts are in one currency and the price in another, and
            # no rate could be found. The cash flow per share would be a
            # number in one currency divided by a price in another, so it is
            # not reported at all.
            value_per_share = None
            upside_pct = None
            warnings.append(
                f"the accounts of this company are in {fundamentals.financial_currency} "
                f"and its quote is in {fundamentals.currency}, and no exchange rate was "
                "found, so the value per share is not reported"
            )
        return ValuationBreakdown(
            base_fcf=base_fcf,
            growth_rate=growth,
            wacc=wacc,
            years=years,
            projected_fcf=result.projected_fcf,
            pv_explicit=result.pv_explicit,
            terminal_value=result.terminal_value,
            pv_terminal=result.pv_terminal,
            enterprise_value=result.enterprise_value,
            net_debt=fundamentals.net_debt,
            equity_value=result.equity_value,
            terminal_value_share=result.terminal_value_share,
            value_per_share=value_per_share,
            upside_pct=upside_pct,
        )
