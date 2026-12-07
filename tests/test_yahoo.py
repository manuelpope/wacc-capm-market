"""Tests for the Yahoo Finance provider.

The provider is the most fragile part of the application: it reads the
shapes of a third party and the shapes change. These tests use frames built
the way Yahoo builds them, and they pin the traps the code knows about: the
sign of the capital expenditure, the ten-year yield quoted two ways, a
company that reports fewer than four quarters, a company that reports no
dividend, and an American depository receipt whose accounts are in another
currency than its quote.
"""

from __future__ import annotations

import pandas as pd
import pytest

from wacc_lab.providers import yahoo
from wacc_lab.providers.base import TickerNotFoundError
from wacc_lab.providers.yahoo import YahooProvider

QUARTERS = ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"]
YEARS = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]


def frame(rows: dict[str, list[float]], columns: list[str]) -> pd.DataFrame:
    """A statement the way Yahoo returns one: the rows are the labels."""
    return pd.DataFrame(rows, index=columns).T


def history(closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {"Close": closes},
        index=pd.date_range("2026-10-01", periods=len(closes), freq="D"),
    )


class FakeTicker:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    @property
    def info(self) -> dict:
        return self.payload.get("info", {})

    @property
    def quarterly_income_stmt(self) -> pd.DataFrame:
        return self.payload.get("quarterly_income_stmt")

    @property
    def quarterly_balance_sheet(self) -> pd.DataFrame:
        return self.payload.get("quarterly_balance_sheet")

    @property
    def quarterly_cashflow(self) -> pd.DataFrame:
        return self.payload.get("quarterly_cashflow")

    @property
    def income_stmt(self) -> pd.DataFrame:
        return self.payload.get("income_stmt")

    @property
    def balance_sheet(self) -> pd.DataFrame:
        return self.payload.get("balance_sheet")

    @property
    def cashflow(self) -> pd.DataFrame:
        return self.payload.get("cashflow")

    def history(self, period: str | None = None) -> pd.DataFrame:
        return self.payload.get("history", history([1.0]))


@pytest.fixture
def yahoo_data(monkeypatch):
    """A registry of tickers that the provider can be pointed at."""
    registry: dict[str, FakeTicker] = {}

    def fake_ticker(symbol: str) -> FakeTicker:
        if symbol not in registry:
            raise AssertionError(f"the provider asked for {symbol}, which is not in the test")
        return registry[symbol]

    monkeypatch.setattr(yahoo.yf, "Ticker", fake_ticker)
    monkeypatch.setattr(
        yahoo.yf,
        "download",
        lambda *args, **kwargs: pytest.fail("the beta was downloaded instead of read"),
    )
    # The numbers that are shared between tickers are cached for a while, and
    # the cache would leak from one test into the next.
    yahoo.SHARED_NUMBERS.clear()
    yield registry
    yahoo.SHARED_NUMBERS.clear()


def simple_payload(**overrides) -> dict:
    payload = {
        "info": {
            "symbol": "TEST",
            "shortName": "Test Company",
            "sector": "Technology",
            "currency": "USD",
            "financialCurrency": "USD",
            "currentPrice": 100.0,
            "marketCap": 1000.0,
            "sharesOutstanding": 10.0,
            "beta": 1.0,
        },
        "quarterly_income_stmt": frame(
            {
                "Net Income": [100.0, 100.0, 100.0, 100.0],
                "Total Revenue": [500.0, 500.0, 500.0, 500.0],
                "Interest Expense": [20.0, 20.0, 20.0, 20.0],
                "Diluted Average Shares": [10.0, 10.0, 10.0, 10.0],
            },
            QUARTERS,
        ),
        "quarterly_balance_sheet": frame(
            {
                "Total Debt": [200.0, 200.0, 200.0, 200.0],
                "Stockholders Equity": [500.0, 480.0, 460.0, 440.0],
                "Cash Cash Equivalents And Short Term Investments": [50.0, 50.0, 50.0, 50.0],
            },
            QUARTERS,
        ),
        "quarterly_cashflow": frame(
            {
                "Free Cash Flow": [80.0, 80.0, 80.0, 80.0],
                "Cash Dividends Paid": [-20.0, -20.0, -20.0, -20.0],
            },
            QUARTERS,
        ),
        "income_stmt": frame(
            {
                "Net Income": [400.0, 380.0, 360.0, 340.0],
                "Interest Expense": [80.0, 80.0, 80.0, 80.0],
            },
            YEARS,
        ),
        "balance_sheet": frame(
            {"Total Debt": [200.0, 200.0, 200.0, 200.0]}, YEARS
        ),
        "cashflow": frame(
            {
                "Free Cash Flow": [300.0, 280.0, 260.0, 240.0],
                "Cash Dividends Paid": [-80.0, -80.0, -80.0, -80.0],
            },
            YEARS,
        ),
        "history": history([5.1]),
    }
    payload.update(overrides)
    return payload


# ------------------------------------------------------------- the money figures


def test_the_trailing_cash_flow_is_the_sum_of_the_four_quarters(yahoo_data):
    yahoo_data["TEST"] = FakeTicker(simple_payload())
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.fcf_ttm == 320.0
    assert fundamentals.net_income_ttm == 400.0
    assert fundamentals.revenue_ttm == 2000.0
    assert fundamentals.total_debt == 200.0
    assert fundamentals.cash == 50.0
    assert fundamentals.net_debt == 150.0


def test_the_capex_is_subtracted_whichever_sign_yahoo_reports(yahoo_data):
    # Yahoo reports the capital expenditure as a negative number. A build
    # that reported it as a positive one used to double it.
    payload = simple_payload()
    payload["quarterly_cashflow"] = frame(
        {
            "Operating Cash Flow": [100.0, 100.0, 100.0, 100.0],
            "Capital Expenditure": [-20.0, -20.0, -20.0, -20.0],
        },
        QUARTERS,
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.fcf_ttm == 320.0
    assert fundamentals.field_sources["fcf_ttm"] == "yahoo_ocf_capex"


def test_the_capex_is_subtracted_when_it_arrives_as_a_positive_number(yahoo_data):
    payload = simple_payload()
    payload["quarterly_cashflow"] = frame(
        {
            "Operating Cash Flow": [100.0, 100.0, 100.0, 100.0],
            "Capital Expenditure": [20.0, 20.0, 20.0, 20.0],
        },
        QUARTERS,
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.fcf_ttm == 320.0


def test_a_company_with_fewer_than_four_quarters_says_so(yahoo_data):
    payload = simple_payload()
    payload["quarterly_income_stmt"] = frame(
        {"Net Income": [100.0, 100.0]},
        QUARTERS[:2],
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert any("quarters" in warning for warning in fundamentals.warnings)


def test_the_return_on_equity_is_recomputed_and_not_taken_from_yahoo(yahoo_data):
    # Yahoo's own returnOnEquity is inflated for a company that buys back
    # stock. The provider computes it from the net income and the book
    # equity instead.
    payload = simple_payload()
    payload["info"]["returnOnEquity"] = 1.42
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    # 400 of net income over the average of the book equity at the end of
    # the twelve months (500) and at their beginning (440).
    assert fundamentals.roe == pytest.approx(400.0 / 470.0)
    assert fundamentals.field_sources["roe"] == "yahoo"


def test_the_return_on_equity_pairs_a_year_of_income_with_a_year_of_equity(yahoo_data):
    # The average of two consecutive quarters would be the average of half
    # a year, and the income that goes with it is a year.
    payload = simple_payload()
    payload["quarterly_balance_sheet"] = frame(
        {
            "Total Debt": [200.0, 200.0, 200.0, 200.0],
            "Stockholders Equity": [1000.0, 800.0, 600.0, 400.0],
            "Cash Cash Equivalents And Short Term Investments": [50.0, 50.0, 50.0, 50.0],
        },
        QUARTERS,
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    # The average of the equity at the end (1000) and a year ago (400).
    assert fundamentals.roe == pytest.approx(400.0 / 700.0)


def test_a_company_without_a_dividend_row_is_assumed_to_retain_everything(yahoo_data):
    payload = simple_payload()
    payload["quarterly_cashflow"] = frame(
        {"Free Cash Flow": [80.0, 80.0, 80.0, 80.0]}, QUARTERS
    )
    payload["cashflow"] = frame({"Free Cash Flow": [300.0, 280.0, 260.0, 240.0]}, YEARS)
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.retention_ratio == 1.0
    assert fundamentals.field_sources["retention_ratio"] == "assumed_no_dividends"


def test_the_ten_year_yield_quoted_the_old_way_is_normalized(yahoo_data):
    yahoo_data["TEST"] = FakeTicker(simple_payload())
    # The legacy quoting multiplied the yield by ten: 51.0 means 5.10%.
    yahoo_data["^TNX"] = FakeTicker({"history": history([51.0])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.risk_free_rate == pytest.approx(0.051)


def test_a_ten_year_yield_out_of_range_is_refused(yahoo_data):
    yahoo_data["TEST"] = FakeTicker(simple_payload())
    yahoo_data["^TNX"] = FakeTicker({"history": history([0.0])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.risk_free_rate is None
    assert fundamentals.field_sources["risk_free_rate"] == "default"


# ------------------------------------------------------------------ the currency


def test_the_accounts_are_converted_into_the_currency_of_the_quote(yahoo_data):
    payload = simple_payload()
    payload["info"]["currency"] = "USD"
    payload["info"]["financialCurrency"] = "EUR"
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})
    yahoo_data["EURUSD=X"] = FakeTicker({"history": history([1.1])})

    fundamentals = YahooProvider().fetch("TEST")

    # The cash flow was 320 in euros, and one euro is 1.1 dollars.
    assert fundamentals.fcf_ttm == pytest.approx(352.0)
    assert fundamentals.fx_rate == pytest.approx(1.1)
    assert fundamentals.currency_mismatch is False


def test_the_quote_and_the_accounts_are_flagged_when_no_rate_is_found(yahoo_data):
    payload = simple_payload()
    payload["info"]["currency"] = "USD"
    payload["info"]["financialCurrency"] = "EUR"
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.currency_mismatch is True
    assert fundamentals.fx_rate is None
    # The figures are left as they are, in the currency of the accounts.
    assert fundamentals.fcf_ttm == 320.0
    assert any("currency" in warning for warning in fundamentals.warnings)


def test_a_company_in_one_currency_keeps_its_figures(yahoo_data):
    yahoo_data["TEST"] = FakeTicker(simple_payload())
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.fcf_ttm == 320.0
    assert fundamentals.fx_rate is None
    assert fundamentals.currency_mismatch is False


# ------------------------------------------------------------------ the ticker


def test_an_unknown_ticker_is_reported_as_such(yahoo_data):
    yahoo_data["NOPE"] = FakeTicker({"info": {}, "history": pd.DataFrame()})

    with pytest.raises(TickerNotFoundError) as raised:
        YahooProvider().fetch("NOPE")

    assert "not a known Yahoo Finance ticker" in str(raised.value)


# ------------------------------------------------------------------ the credit


def test_the_provider_computes_the_coverage_and_the_rating(yahoo_data):
    payload = simple_payload()
    # A pre-tax income of 120 and an interest of 20 by quarter: an EBIT of
    # 140 over an interest of 20 is a coverage of seven times.
    payload["quarterly_income_stmt"] = frame(
        {
            "Net Income": [100.0, 100.0, 100.0, 100.0],
            "Pretax Income": [120.0, 120.0, 120.0, 120.0],
            "Total Revenue": [500.0, 500.0, 500.0, 500.0],
            "Interest Expense": [20.0, 20.0, 20.0, 20.0],
            "Diluted Average Shares": [10.0, 10.0, 10.0, 10.0],
        },
        QUARTERS,
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.ebit_ttm == pytest.approx(560.0)
    assert fundamentals.interest_coverage == pytest.approx(7.0)
    assert fundamentals.synthetic_rating == "A"
    assert fundamentals.credit_spread == pytest.approx(0.0105)
    # The cost of the debt that the WACC uses is the yield at market.
    assert fundamentals.pretax_cost_of_debt == pytest.approx(0.051 + 0.0105)
    assert fundamentals.field_sources["pretax_cost_of_debt"] == "market_synthetic_rating"


def test_the_coupon_stays_as_a_diagnostic(yahoo_data):
    yahoo_data["TEST"] = FakeTicker(simple_payload())
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    # The coupon is what the company pays: eighty of interest over two
    # hundred of debt.
    assert fundamentals.trailing_cost_of_debt_coupon == pytest.approx(0.40)


def test_a_company_that_does_not_cover_its_interest_gets_the_worst_rating(yahoo_data):
    payload = simple_payload()
    payload["quarterly_income_stmt"] = frame(
        {
            "Net Income": [-100.0, -100.0, -100.0, -100.0],
            "Pretax Income": [-120.0, -120.0, -120.0, -120.0],
            "Total Revenue": [500.0, 500.0, 500.0, 500.0],
            "Interest Expense": [20.0, 20.0, 20.0, 20.0],
        },
        QUARTERS,
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.interest_coverage <= 0
    assert fundamentals.synthetic_rating == "CCC"
    assert fundamentals.credit_spread == pytest.approx(0.08)
    assert any("does not cover" in warning for warning in fundamentals.warnings)


def test_a_company_without_an_interest_expense_falls_back(yahoo_data):
    payload = simple_payload()
    payload["quarterly_income_stmt"] = frame(
        {"Net Income": [100.0, 100.0, 100.0, 100.0]}, QUARTERS
    )
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.credit_spread is None
    assert fundamentals.pretax_cost_of_debt == pytest.approx(0.051 + 0.015)
    assert (
        fundamentals.field_sources["pretax_cost_of_debt"]
        == "estimated_rf_plus_spread"
    )


def test_a_bank_is_flagged_and_gets_no_cost_of_debt(yahoo_data):
    payload = simple_payload()
    payload["info"]["sector"] = "Financial Services"
    payload["info"]["industry"] = "Banks - Diversified"
    yahoo_data["TEST"] = FakeTicker(payload)
    yahoo_data["^TNX"] = FakeTicker({"history": history([5.1])})

    fundamentals = YahooProvider().fetch("TEST")

    assert fundamentals.is_financial_company is True
    assert fundamentals.synthetic_rating is None
    assert fundamentals.credit_spread is None
    assert fundamentals.pretax_cost_of_debt is None
    assert (
        fundamentals.field_sources["pretax_cost_of_debt"]
        == "not_applicable_financial"
    )
    assert any("deposits" in warning for warning in fundamentals.warnings)
