"""Yahoo Finance provider.

Everything the engines need is extracted from a single `yfinance` pull:
the quote info plus the quarterly income, balance and cash-flow statements.

Two data traps are handled explicitly:

* `info["returnOnEquity"]` is inflated for companies that buy back stock, so
  ROE is recomputed here from trailing net income over average book equity.
* `^TNX` is quoted in percent, but legacy Yahoo quoting multiplied it by ten.
  The value is normalized defensively.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timezone

import pandas as pd
import yfinance as yf

from ..engine.normalization import normalized_average
from ..models import Fundamentals
from ..policy import Policy
from .base import ProviderError, TickerNotFoundError

RISK_FREE_TICKER = "^TNX"
MARKET_TICKER = "^GSPC"

# The number of quarters of a year. The trailing figures are the sum of the
# last four of them, and the book equity that goes with them is the one at
# the beginning of the window.
QUARTERS_IN_A_YEAR = 4



class TTLCache:
    """A small cache for the numbers that are the same for every ticker.

    The risk-free rate, the market and the exchange rates do not change
    between two tickers of the same morning, and downloading them again for
    every company is the slowest part of a fetch.
    """

    def __init__(self, ttl_seconds: float = 900.0) -> None:
        self.ttl_seconds = ttl_seconds
        self._values: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> float | None:
        with self._lock:
            entry = self._values.get(key)
            if entry is None:
                return None
            value, stored_at = entry
            if time.monotonic() - stored_at > self.ttl_seconds:
                self._values.pop(key, None)
                return None
            return value

    def set(self, key: str, value: float) -> None:
        with self._lock:
            self._values[key] = (value, time.monotonic())

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


SHARED_NUMBERS = TTLCache()

INCOME_ROWS = {
    "net_income": (
        "Net Income",
        "Net Income Common Stockholders",
        "Net Income Including Noncontrolling Interests",
    ),
    "pretax_income": ("Pretax Income",),
    "tax_provision": ("Tax Provision",),
    "interest_expense": ("Interest Expense", "Interest Expense Non Operating"),
    "revenue": ("Total Revenue", "Operating Revenue"),
    "diluted_shares": ("Diluted Average Shares", "Basic Average Shares"),
}

CASHFLOW_ROWS = {
    "free_cash_flow": ("Free Cash Flow",),
    "operating_cash_flow": (
        "Operating Cash Flow",
        "Total Cash From Operating Activities",
    ),
    "capex": ("Capital Expenditure",),
    "dividends": ("Cash Dividends Paid", "Common Stock Dividend Paid"),
}

BALANCE_ROWS = {
    "total_debt": ("Total Debt",),
    "equity": (
        "Stockholders Equity",
        "Common Stock Equity",
        "Total Equity Gross Minority Interest",
    ),
    "cash": (
        "Cash Cash Equivalents And Short Term Investments",
        "Cash And Cash Equivalents",
    ),
}


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _scaled(value: float | None, rate: float) -> float | None:
    """A figure converted into another currency."""
    if value is None:
        return None
    return value * rate


def _row_series(df: pd.DataFrame | None, names: tuple[str, ...]) -> pd.Series | None:
    if df is None or getattr(df, "empty", True):
        return None
    index = {str(label).strip().lower(): label for label in df.index}
    for name in names:
        label = index.get(name.strip().lower())
        if label is None:
            continue
        row = df.loc[label]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[0]
        return row
    return None


def _value(series: pd.Series | None, position: int = 0) -> float | None:
    if series is None:
        return None
    try:
        return _to_float(series.iloc[position])
    except Exception:
        return None


def _recent_sum(series: pd.Series | None, periods: int = 4) -> float | None:
    value, _ = _ttm(series, periods)
    return value


def _ttm(series: pd.Series | None, periods: int = 4) -> tuple[float | None, int]:
    """The trailing twelve months and how many quarters went into it.

    Some companies do not report four quarters; a sum of fewer is not a year
    and the caller has to say so.
    """
    if series is None:
        return None, 0
    values: list[float] = []
    try:
        chunk = series.iloc[:periods]
    except Exception:
        return None, 0
    for raw in chunk:
        number = _to_float(raw)
        if number is not None:
            values.append(number)
    if len(values) < 2:
        return None, len(values)
    return sum(values), len(values)


class YahooProvider:
    """Fetches fundamentals for a ticker from Yahoo Finance.

    The rules of the business that belong to the provider — the horizon of
    the normalized cash flow, the values used when Yahoo has nothing — come
    from the policy, so that they are the same ones the rest of the
    application uses.
    """

    provider_name = "yahoo"

    def __init__(self, policy: Policy | None = None) -> None:
        self.policy = policy or Policy()

    def fetch(self, ticker: str, use_llm: bool = True) -> Fundamentals:
        symbol = ticker.strip().upper()
        if not symbol:
            raise TickerNotFoundError("no ticker was provided")

        warnings: list[str] = []
        handle = yf.Ticker(symbol)
        try:
            info = handle.info or {}
        except Exception as exc:  # network / parsing problems
            raise ProviderError(f"Yahoo Finance request failed for {symbol}: {exc}") from exc

        if not info or not (
            info.get("symbol") or info.get("shortName") or info.get("quoteType")
        ):
            if not self._has_price_history(handle):
                raise TickerNotFoundError(
                    f"{symbol} is not a known Yahoo Finance ticker"
                )
            raise ProviderError(
                f"Yahoo Finance returned no profile data for {symbol}"
            )

        try:
            q_income = handle.quarterly_income_stmt
            q_balance = handle.quarterly_balance_sheet
            q_cashflow = handle.quarterly_cashflow
            a_income = handle.income_stmt
            a_balance = handle.balance_sheet
            a_cashflow = handle.cashflow
        except Exception as exc:
            raise ProviderError(
                f"Yahoo Finance statement download failed for {symbol}: {exc}"
            ) from exc

        price = _to_float(info.get("currentPrice")) or _to_float(
            info.get("regularMarketPrice")
        )
        shares = _to_float(info.get("sharesOutstanding")) or _value(
            _row_series(q_income, INCOME_ROWS["diluted_shares"])
        )
        market_cap = _to_float(info.get("marketCap"))
        if market_cap is None and price is not None and shares is not None:
            market_cap = price * shares

        total_debt = _value(_row_series(q_balance, BALANCE_ROWS["total_debt"]))
        if total_debt is None:
            total_debt = _value(_row_series(a_balance, BALANCE_ROWS["total_debt"]))
        cash = _value(_row_series(q_balance, BALANCE_ROWS["cash"]))
        if cash is None:
            cash = _value(_row_series(a_balance, BALANCE_ROWS["cash"]))

        equity_series = _row_series(q_balance, BALANCE_ROWS["equity"])
        equity_latest = _value(equity_series, 0)
        # The net income that goes with the return on equity is the one of
        # the last twelve months, so the book equity that goes with it is
        # the one at the beginning of those twelve months and the one at
        # their end. The average of two consecutive quarters would be the
        # average of half a year.
        equity_opening = _value(equity_series, QUARTERS_IN_A_YEAR - 1)
        if equity_opening is None:
            equity_opening = _value(equity_series, 1)
        if equity_latest is None:
            equity_series = _row_series(a_balance, BALANCE_ROWS["equity"])
            equity_latest = _value(equity_series, 0)
            equity_opening = _value(equity_series, 1)

        net_income_ttm, quarters_income = _ttm(
            _row_series(q_income, INCOME_ROWS["net_income"])
        )
        pretax_ttm, _ = _ttm(_row_series(q_income, INCOME_ROWS["pretax_income"]))
        tax_ttm, _ = _ttm(_row_series(q_income, INCOME_ROWS["tax_provision"]))
        revenue_ttm, _ = _ttm(_row_series(q_income, INCOME_ROWS["revenue"]))
        interest_ttm, quarters_interest = _ttm(
            _row_series(q_income, INCOME_ROWS["interest_expense"])
        )
        if interest_ttm is None:
            # Annual statements hold years, not quarters: take the last fiscal year.
            interest_ttm = _value(
                _row_series(a_income, INCOME_ROWS["interest_expense"]), 0
            )

        fcf_ttm, quarters_cash = _ttm(
            _row_series(q_cashflow, CASHFLOW_ROWS["free_cash_flow"])
        )
        fcf_source = "yahoo" if fcf_ttm is not None else "unavailable"
        if fcf_ttm is None:
            operating_cf = _recent_sum(
                _row_series(q_cashflow, CASHFLOW_ROWS["operating_cash_flow"])
            )
            capex = _recent_sum(_row_series(q_cashflow, CASHFLOW_ROWS["capex"]))
            if operating_cf is not None and capex is not None:
                # Yahoo reports the capital expenditure as a negative number,
                # but the sign of a figure that arrives from a third party
                # is not a promise. The magnitude is what is subtracted.
                fcf_ttm = operating_cf - abs(capex)
                fcf_source = "yahoo_ocf_capex"

        # The annual free cash flow series, oldest first, is what the
        # normalized base is built from.
        annual_fcf_row = _row_series(a_cashflow, CASHFLOW_ROWS["free_cash_flow"])
        annual_series: list[float | None] = []
        if annual_fcf_row is not None:
            annual_series = [_to_float(value) for value in annual_fcf_row.iloc[::-1]]
        fcf_normalized, fcf_years = normalized_average(
            annual_series, years=self.policy.normalization_years
        )
        if fcf_normalized is None:
            # No annual series: the trailing twelve months are the base.
            fcf_normalized = fcf_ttm
            fcf_years = 1 if fcf_ttm is not None else 0
            fcf_normalized_source = "yahoo_ttm"
        else:
            fcf_normalized_source = "yahoo_annual"

        dividends_series = _row_series(q_cashflow, CASHFLOW_ROWS["dividends"])
        dividends_ttm, _ = _ttm(dividends_series)

        short_quarters = sorted(
            {
                count
                for count in (quarters_income, quarters_interest, quarters_cash)
                if 0 < count < 4
            }
        )
        if short_quarters:
            warnings.append(
                f"only {short_quarters[0]} quarters of statements are reported for this "
                "company, the trailing figures are shorter than a year"
            )

        risk_free_rate, rf_warning = self._risk_free_rate()
        if rf_warning:
            warnings.append(rf_warning)

        beta, beta_source = self._beta(symbol, info)
        if beta_source == "unavailable":
            warnings.append(
                "[beta] Yahoo Finance does not publish a beta for this ticker and none "
                "could be computed, 1.0 was used as a neutral assumption"
            )

        tax_rate, tax_source = self._tax_rate(tax_ttm, pretax_ttm, info, warnings)
        pretax_cost_of_debt, debt_source = self._cost_of_debt(
            interest_ttm, total_debt, risk_free_rate, warnings
        )
        roe = self._roe(net_income_ttm, equity_latest, equity_opening)
        roe_source = "yahoo" if roe is not None else "unavailable"

        retention = self._retention(dividends_ttm, net_income_ttm)
        retention_source = "yahoo" if retention is not None else "unavailable"
        if retention is None:
            # Some companies ( Berkshire Hathaway ) report no quarterly dividend row.
            retention, annual_note, retention_source = self._annual_retention(
                a_cashflow, a_income, warnings
            )
            if annual_note:
                warnings.append(annual_note)

        net_debt = (total_debt or 0.0) - (cash or 0.0)

        # The accounts of a company are not always in the currency of its
        # quote: an American depository receipt of a European company is
        # quoted in dollars and its accounts are in euros. Comparing the
        # cash flow of one with the price of the other gives a number that
        # looks fine and means nothing.
        quote_currency = info.get("currency")
        financial_currency = info.get("financialCurrency")
        fx_rate: float | None = None
        currency_mismatch = False
        if financial_currency and quote_currency and financial_currency != quote_currency:
            fx_rate = self._fx_rate(financial_currency, quote_currency)
            if fx_rate is None:
                currency_mismatch = True
                warnings.append(
                    f"[currency] the accounts of this company are in {financial_currency} "
                    f"and its quote is in {quote_currency}, and no exchange rate was "
                    "found: the cash flow and the debt are not comparable with the price"
                )
            else:
                warnings.append(
                    f"[currency] the accounts of this company are in {financial_currency} "
                    f"and its quote is in {quote_currency}: the figures were converted at "
                    f"{fx_rate:.4f}"
                )
                total_debt = _scaled(total_debt, fx_rate)
                cash = _scaled(cash, fx_rate)
                equity_latest = _scaled(equity_latest, fx_rate)
                equity_opening = _scaled(equity_opening, fx_rate)
                fcf_ttm = _scaled(fcf_ttm, fx_rate)
                fcf_normalized = _scaled(fcf_normalized, fx_rate)
                net_income_ttm = _scaled(net_income_ttm, fx_rate)
                revenue_ttm = _scaled(revenue_ttm, fx_rate)
                net_debt = (total_debt or 0.0) - (cash or 0.0)

        return Fundamentals(
            ticker=symbol,
            name=str(info.get("shortName") or info.get("longName") or symbol),
            sector=info.get("sector"),
            currency=quote_currency,
            financial_currency=financial_currency,
            fx_rate=fx_rate,
            currency_mismatch=currency_mismatch,
            provider=self.provider_name,
            price=price,
            market_cap=market_cap,
            shares_outstanding=shares,
            total_debt=total_debt,
            cash=cash,
            net_debt=net_debt,
            equity_book=equity_latest,
            risk_free_rate=risk_free_rate,
            beta=beta,
            beta_source=beta_source,
            pretax_cost_of_debt=pretax_cost_of_debt,
            tax_rate=tax_rate,
            roe=roe,
            retention_ratio=retention,
            fcf_ttm=fcf_ttm,
            fcf_normalized=fcf_normalized,
            fcf_years=fcf_years,
            net_income_ttm=net_income_ttm,
            revenue_ttm=revenue_ttm,
            fetched_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            field_sources={
                "risk_free_rate": "yahoo" if risk_free_rate is not None else "default",
                "beta": beta_source,
                "pretax_cost_of_debt": debt_source,
                "tax_rate": tax_source,
                "roe": roe_source,
                "retention_ratio": retention_source,
                "fcf_ttm": fcf_source,
                "fcf_normalized": fcf_normalized_source,
            },
            warnings=warnings,
        )

    # ------------------------------------------------------------------ parts
    @staticmethod
    def _fx_rate(source: str, target: str) -> float | None:
        """How many units of the target one unit of the source is worth.

        Yahoo quotes a currency pair the way a pair of instruments is
        quoted: EURUSD=X is the number of dollars of one euro.
        """
        if source == target:
            return 1.0
        key = f"{source}{target}"
        cached = SHARED_NUMBERS.get(f"fx:{key}")
        if cached is not None:
            return cached
        try:
            history = yf.Ticker(f"{key}=X").history(period="5d")
            close = history["Close"].dropna()
        except Exception:
            return None
        if close is None or close.empty:
            return None
        try:
            rate = float(close.iloc[-1])
        except (TypeError, ValueError, IndexError):
            return None
        if not math.isfinite(rate) or rate <= 0:
            return None
        SHARED_NUMBERS.set(f"fx:{key}", rate)
        return rate

    @staticmethod
    def _has_price_history(handle: "yf.Ticker") -> bool:
        try:
            history = handle.history(period="5d")
        except Exception:
            return False
        return history is not None and not history.empty

    def _risk_free_rate(self) -> tuple[float | None, str | None]:
        # The yield is the same for every company of the morning, so it is
        # read once and kept for a while.
        cached = SHARED_NUMBERS.get("risk_free_rate")
        if cached is not None:
            return cached, None
        try:
            history = yf.Ticker(RISK_FREE_TICKER).history(period="5d")
            close = history["Close"].dropna()
        except Exception:
            return None, "[risk_free_rate] the 10-year Treasury yield could not be read, 4.0% was used"
        if close.empty:
            return None, "[risk_free_rate] the 10-year Treasury yield could not be read, 4.0% was used"
        raw = float(close.iloc[-1])
        if raw > 20:  # legacy quoting: 51.0 means 5.10%
            raw = raw / 10.0
        rate = raw / 100.0
        if not 0.0 < rate < 0.25:
            return (
                None,
                "[risk_free_rate] the 10-year Treasury yield is out of range, 4.0% was used",
            )
        SHARED_NUMBERS.set("risk_free_rate", rate)
        return rate, None

    def _beta(self, symbol: str, info: dict) -> tuple[float, str]:
        reported = _to_float(info.get("beta"))
        if reported is not None and reported > 0:
            return reported, "yahoo"
        cached = SHARED_NUMBERS.get(f"beta:{symbol}")
        if cached is not None:
            return cached, "computed_vs_^GSPC"
        try:
            frame = yf.download(
                [symbol, MARKET_TICKER],
                period="5y",
                interval="1mo",
                progress=False,
                auto_adjust=True,
            )
        except Exception:
            return self.policy.default_beta, "unavailable"
        if frame is None or frame.empty:
            return self.policy.default_beta, "unavailable"
        try:
            closes = frame["Close"].dropna()
            returns = closes.pct_change().dropna()
            if not isinstance(returns, pd.DataFrame) or returns.shape[1] < 2:
                return self.policy.default_beta, "unavailable"
            columns = list(returns.columns)
            # Both series are picked by name: the order of the columns of a
            # multi-ticker download is not guaranteed, and a beta against the
            # wrong column is worse than no beta at all.
            if symbol not in columns or MARKET_TICKER not in columns:
                return self.policy.default_beta, "unavailable"
            market = returns[MARKET_TICKER]
            asset = returns[symbol]
            variance = float(market.var())
            if variance <= 0:
                return self.policy.default_beta, "unavailable"
            beta = float(asset.cov(market) / variance)
        except Exception:
            return self.policy.default_beta, "unavailable"
        if not math.isfinite(beta) or beta <= 0:
            return self.policy.default_beta, "unavailable"
        SHARED_NUMBERS.set(f"beta:{symbol}", beta)
        return beta, "computed_vs_^GSPC"

    def _tax_rate(
        self,
        tax_ttm: float | None,
        pretax_ttm: float | None,
        info: dict,
        warnings: list[str],
    ) -> tuple[float, str]:
        if pretax_ttm and pretax_ttm > 0 and tax_ttm is not None:
            rate = tax_ttm / pretax_ttm
            if 0.0 <= rate <= 1.0:
                return rate, "yahoo"
        reported = _to_float(info.get("taxRate"))
        if reported is not None and 0.0 <= reported <= 1.0:
            return reported, "yahoo_reported"
        warnings.append(
            "[tax_rate] the effective tax rate could not be read, 21.0% was used as a default"
        )
        return self.policy.default_tax_rate, "default"

    def _cost_of_debt(
        self,
        interest_ttm: float | None,
        total_debt: float | None,
        risk_free_rate: float | None,
        warnings: list[str],
    ) -> tuple[float, str]:
        if interest_ttm and total_debt and total_debt > 0 and interest_ttm > 0:
            return interest_ttm / total_debt, "yahoo"
        base = (
            risk_free_rate
            if risk_free_rate is not None
            else self.policy.default_risk_free_rate
        )
        warnings.append(
            "[pretax_cost_of_debt] interest expense is unavailable, the cost of debt was "
            "estimated as the risk-free rate plus 1.5%"
        )
        return base + self.policy.default_cost_of_debt_spread, "estimated_rf_plus_spread"

    @staticmethod
    def _roe(
        net_income_ttm: float | None,
        equity_latest: float | None,
        equity_previous: float | None,
    ) -> float | None:
        if net_income_ttm is None or equity_latest is None:
            return None
        if equity_previous is None:
            average = equity_latest
        else:
            average = (equity_latest + equity_previous) / 2.0
        if average <= 0:
            return None
        return net_income_ttm / average

    @staticmethod
    def _retention(
        dividends_ttm: float | None, net_income_ttm: float | None
    ) -> float | None:
        if dividends_ttm is None or net_income_ttm is None or net_income_ttm <= 0:
            return None
        dividends = abs(dividends_ttm)
        retention = 1.0 - dividends / net_income_ttm
        return min(max(retention, 0.0), 1.0)

    @staticmethod
    def _annual_retention(
        annual_cashflow: pd.DataFrame,
        annual_income: pd.DataFrame,
        warnings: list[str],
    ) -> tuple[float | None, str | None, str]:
        """Fallback for tickers without a quarterly dividend row.

        Uses the last fiscal year for both dividends and net income, so the
        payout ratio stays internally consistent even if the period differs
        from the TTM used elsewhere.
        """
        dividends = _value(_row_series(annual_cashflow, CASHFLOW_ROWS["dividends"]), 0)
        net_income = _value(_row_series(annual_income, INCOME_ROWS["net_income"]), 0)
        if net_income is None or net_income <= 0:
            return (
                None,
                "[retention_ratio] dividend data is unavailable, g cannot be derived from the retention ratio",
                "unavailable",
            )
        if dividends is None:
            # No dividend line at all: the company does not report dividends, so
            # assume it pays none and the whole profit is retained.
            warnings.append(
                "[retention_ratio] no dividend line is reported, the retention ratio was set "
                "to 1.0 assuming no dividends are paid"
            )
            return 1.0, None, "assumed_no_dividends"

        retention = min(max(1.0 - abs(dividends) / net_income, 0.0), 1.0)
        warnings.append(
            "[retention_ratio] the retention ratio uses the last fiscal year because "
            "quarterly dividends are not reported"
        )
        return retention, None, "yahoo_annual"
