"""API tests. They run against a fake provider, so they never touch the network."""

from __future__ import annotations

import inspect
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from wacc_lab.api import create_app
from wacc_lab.db import Store
from wacc_lab.models import Fundamentals
from wacc_lab.providers.analyst import AnalystExtractor
from wacc_lab.providers.base import TickerNotFoundError
from wacc_lab.service import AnalysisService

SAMPLE = Fundamentals(
    ticker="AAPL",
    name="Apple Inc.",
    sector="Technology",
    currency="USD",
    price=40.0,
    market_cap=4000.0,
    shares_outstanding=100.0,
    total_debt=1000.0,
    cash=200.0,
    net_debt=800.0,
    equity_book=2000.0,
    risk_free_rate=0.05,
    beta=1.0,
    beta_source="yahoo",
    pretax_cost_of_debt=0.068,
    trailing_cost_of_debt_coupon=0.04,
    pretax_income_ttm=400.0,
    interest_expense_ttm=100.0,
    ebit_ttm=500.0,
    interest_coverage=5.0,
    synthetic_rating="A",
    credit_spread=0.018,
    tax_rate=0.25,
    roe=0.20,
    retention_ratio=0.50,
    fcf_ttm=500.0,
    net_income_ttm=200.0,
    revenue_ttm=2000.0,
    fetched_at=datetime.now(UTC).isoformat(timespec="microseconds"),
    field_sources={
        "pretax_cost_of_debt": "market_synthetic_rating",
        "trailing_cost_of_debt_coupon": "yahoo",
        "interest_coverage": "yahoo",
        "synthetic_rating": "synthetic_rating_table",
        "credit_spread": "synthetic_rating_table",
        "tax_rate": "yahoo",
        "roe": "yahoo",
        "retention_ratio": "yahoo",
        "fcf_ttm": "yahoo",
    },
)


class FakeLLM:
    def __init__(self, response: str) -> None:
        self.response = response
        self.calls: list[str] = []

    def complete(self, prompt: str, system: str | None = None) -> str:
        self.calls.append(prompt)
        return self.response


KNOWN_TICKERS = {"AAPL", "MSFT", "NVDA"}


class FakeProvider:
    def __init__(self, fundamentals: Fundamentals) -> None:
        self.fundamentals = fundamentals
        self.calls: list[str] = []
        self.figure_calls: list[str] = []

    def fetch(self, ticker: str, use_llm: bool = True) -> Fundamentals:
        self.calls.append(ticker)
        if ticker.strip().upper() not in KNOWN_TICKERS:
            raise TickerNotFoundError(
                f"{ticker} is not a known Yahoo Finance ticker"
            )
        return self.fundamentals.model_copy(
            update={
                "ticker": ticker.upper(),
                "fetched_at": datetime.now(UTC).isoformat(timespec="microseconds"),
            }
        )

    def figures(self, ticker: str):
        """The figures of a comparable company, as the provider reads them."""
        from wacc_lab.engine.multiples import CompanyFigures

        self.figure_calls.append(ticker)
        return CompanyFigures(
            ticker=ticker.upper(),
            name=f"{ticker.upper()} Inc.",
            market_cap=1000.0,
            total_debt=200.0,
            cash=50.0,
            ebitda=100.0,
            revenue=500.0,
            net_income=60.0,
            book_equity=400.0,
            shares=10.0,
        )


def build_client(tmp_path, ttl_hours: float = 24.0, fundamentals=None):
    provider = FakeProvider(fundamentals or SAMPLE)
    store = Store(tmp_path / "test.db")
    service = AnalysisService(store=store, provider=provider, ttl_hours=ttl_hours)
    app = create_app(service)
    return TestClient(app), provider


@pytest.fixture
def client(tmp_path):
    test_client, provider = build_client(tmp_path)
    return test_client, provider


def test_tickers_endpoint_lists_the_curated_catalog(client):
    test_client, _ = client
    response = test_client.get("/api/tickers")

    assert response.status_code == 200
    body = response.json()
    assert body["count"] >= 40
    tickers = {item["ticker"] for item in body["tickers"]}
    assert {"AAPL", "MSFT", "NVDA", "SHEL"} <= tickers


def test_analysis_computes_then_serves_from_cache(client):
    test_client, provider = client

    first = test_client.get("/api/analysis/AAPL")
    assert first.status_code == 200
    body = first.json()
    assert body["cache"]["status"] == "computed"
    assert provider.calls == ["AAPL"]

    second = test_client.get("/api/analysis/AAPL")
    assert second.status_code == 200
    assert second.json()["cache"]["status"] == "fresh"
    assert provider.calls == ["AAPL"]


def test_refresh_forces_a_new_provider_call(client):
    test_client, provider = client

    test_client.get("/api/analysis/AAPL")
    refreshed = test_client.get("/api/analysis/AAPL", params={"refresh": "true"})

    assert refreshed.status_code == 200
    assert refreshed.json()["cache"]["status"] == "refreshed"
    assert provider.calls == ["AAPL", "AAPL"]


def test_a_stale_snapshot_is_recomputed(tmp_path):
    test_client, provider = build_client(tmp_path, ttl_hours=0.0)

    test_client.get("/api/analysis/AAPL")
    second = test_client.get("/api/analysis/AAPL")

    assert second.json()["cache"]["status"] == "stale"
    assert provider.calls == ["AAPL", "AAPL"]


def test_wacc_decomposition_matches_the_sample_numbers(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()
    wacc = body["wacc"]

    # Ke = 0.05 + 1.0 * 0.05, Kd after tax = (0.05 + 0.018) * 0.75
    assert wacc["cost_of_equity"] == pytest.approx(0.10)
    assert wacc["after_tax_cost_of_debt"] == pytest.approx(0.068 * 0.75)
    # D = 1000, E = 4000
    assert wacc["debt_weight"] == pytest.approx(0.20)
    assert wacc["equity_weight"] == pytest.approx(0.80)
    assert wacc["wacc"] == pytest.approx(0.8 * 0.10 + 0.2 * 0.068 * 0.75)


def test_growth_is_capped_at_the_ceiling_and_stays_below_the_wacc(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()
    growth = body["growth"]

    assert growth["raw_growth"] == pytest.approx(0.10)
    assert growth["capped"] is True
    assert growth["growth"] == pytest.approx(0.05)
    assert growth["growth"] < body["wacc"]["wacc"]


def test_valuation_is_consistent_with_the_wacc_and_growth(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()
    valuation = body["valuation"]

    assert valuation["base_fcf"] == pytest.approx(500.0)
    assert len(valuation["projected_fcf"]) == 5
    assert valuation["enterprise_value"] == pytest.approx(
        valuation["pv_explicit"] + valuation["pv_terminal"]
    )
    assert valuation["equity_value"] == pytest.approx(
        valuation["enterprise_value"] - 800.0
    )
    assert valuation["value_per_share"] == pytest.approx(
        valuation["equity_value"] / 100.0
    )
    assert valuation["upside_pct"] == pytest.approx(
        (valuation["value_per_share"] - 40.0) / 40.0
    )
    assert valuation["terminal_value_share"] == pytest.approx(
        valuation["pv_terminal"] / valuation["enterprise_value"]
    )


def test_overrides_are_applied_and_persisted(client):
    test_client, provider = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"beta": 2.0}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["wacc"]["cost_of_equity"] == pytest.approx(0.15)
    assert body["overrides"]["beta"] == pytest.approx(2.0)

    # The override survives a new request and does not hit the provider again.
    again = test_client.get("/api/analysis/AAPL")
    assert again.json()["overrides"]["beta"] == pytest.approx(2.0)
    assert again.json()["wacc"]["cost_of_equity"] == pytest.approx(0.15)
    assert provider.calls == ["AAPL"]


def test_clearing_overrides_goes_back_to_the_automatic_values(client):
    test_client, provider = client

    test_client.post("/api/analysis/AAPL/overrides", json={"beta": 2.0})
    cleared = test_client.delete("/api/analysis/AAPL/overrides")

    assert cleared.status_code == 200
    body = cleared.json()
    assert body["overrides"] is None
    assert body["wacc"]["cost_of_equity"] == pytest.approx(0.10)
    assert provider.calls == ["AAPL"]


def test_a_manual_growth_rate_is_capped_below_the_wacc(client):
    test_client, _ = client

    body = test_client.post(
        "/api/analysis/AAPL/overrides", json={"growth_rate": 0.50}
    ).json()

    assert body["growth"]["manual"] is True
    assert body["growth"]["capped"] is True
    assert body["growth"]["growth"] < body["wacc"]["wacc"]


def test_a_manual_growth_rate_keeps_the_minimum_spread_below_the_wacc(client):
    test_client, _ = client

    body = test_client.post(
        "/api/analysis/AAPL/overrides", json={"growth_rate": 0.065}
    ).json()

    assert body["growth"]["manual"] is True
    assert body["growth"]["capped"] is True
    assert body["growth"]["growth"] == pytest.approx(body["wacc"]["wacc"] - 0.03)


def test_an_unknown_ticker_returns_404(client):
    test_client, _ = client

    response = test_client.get("/api/analysis/NOPE")

    assert response.status_code == 404
    assert "NOPE" in response.json()["detail"]


def test_the_web_interface_is_served(client):
    test_client, _ = client

    response = test_client.get("/")

    assert response.status_code == 200
    assert "WACC" in response.text


def test_the_wiki_is_served(client):
    test_client, _ = client

    response = test_client.get("/wiki/")

    if response.status_code == 404:
        pytest.skip("the wiki is not part of this installation")
    assert response.status_code == 200
    assert "WACC Lab" in response.text


def test_health_endpoint_reports_the_configuration(client):
    test_client, _ = client

    response = test_client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["ttl_hours"] == pytest.approx(24.0)


# ------------------------------------------------------------- analyst fallback


def build_client_with_analyst(tmp_path, response: str, fundamentals: Fundamentals):
    provider = FakeProvider(fundamentals)
    store = Store(tmp_path / "test.db")
    analyst = AnalystExtractor(
        FakeLLM(response), model_label="the analyst model (test)"
    )
    service = AnalysisService(
        store=store, provider=provider, ttl_hours=24, analyst=analyst
    )
    return TestClient(create_app(service)), provider


def test_the_analyst_fills_a_missing_input_and_the_source_is_reported(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, _ = build_client_with_analyst(
        tmp_path, '{"roe": 0.35, "notes": {"roe": "typical for the sector"}}', gap
    )

    body = test_client.get("/api/analysis/AAPL").json()

    assert body["inputs"]["roe"] == pytest.approx(0.35)
    assert body["field_sources"]["roe"] == "llm"
    assert any("roe" in warning for warning in body["warnings"])


def test_the_analyst_is_skipped_when_it_is_switched_off(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, provider = build_client_with_analyst(
        tmp_path, '{"roe": 0.35}', gap
    )

    body = test_client.get("/api/analysis/AAPL", params={"use_llm": "false"}).json()

    assert body["inputs"]["roe"] is None
    assert body["field_sources"]["roe"] == "unavailable"


def test_the_analyst_estimates_are_reused_instead_of_being_asked_again(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, provider = build_client_with_analyst(
        tmp_path, '{"roe": 0.35}', gap
    )

    first = test_client.get("/api/analysis/AAPL")
    second = test_client.get("/api/analysis/AAPL")

    assert first.json()["inputs"]["roe"] == pytest.approx(0.35)
    assert second.json()["inputs"]["roe"] == pytest.approx(0.35)
    assert provider.calls == ["AAPL"]


def build_client_with_a_counted_analyst(
    tmp_path, response: str, fundamentals, failure_ttl_seconds: float = 600.0
):
    provider = FakeProvider(fundamentals)
    store = Store(tmp_path / "test.db")
    llm = FakeLLM(response)
    analyst = AnalystExtractor(llm, model_label="the analyst model (test)")
    service = AnalysisService(
        store=store,
        provider=provider,
        ttl_hours=24,
        analyst=analyst,
        analyst_failure_ttl_seconds=failure_ttl_seconds,
    )
    return TestClient(create_app(service)), llm


def estimate_calls(llm) -> list[str]:
    """The calls that ask the model for an input, and nothing else.

    The model is also asked for the comparable companies and for the review
    of the answer, and those are other calls.
    """
    return [prompt for prompt in llm.calls if "Estimate the missing inputs" in prompt]


def test_the_model_is_not_asked_again_when_it_declines_every_field(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, llm = build_client_with_a_counted_analyst(
        tmp_path, '{"roe": null}', gap
    )

    first = test_client.get("/api/analysis/AAPL")
    second = test_client.get("/api/analysis/AAPL")

    # A model that declines every field is an answer too: asking it again on
    # every request would pay its latency for nothing.
    assert first.json()["inputs"]["roe"] is None
    assert second.json()["inputs"]["roe"] is None
    assert len(estimate_calls(llm)) == 1


def test_a_failure_of_the_model_is_remembered_for_a_while(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, llm = build_client_with_a_counted_analyst(
        tmp_path, "I cannot answer that.", gap
    )

    test_client.get("/api/analysis/AAPL")
    test_client.get("/api/analysis/AAPL")

    # The model may well be reachable on the next request, so the failure is
    # not kept forever. But asking again on every request means paying the
    # whole timeout of the model every time, so the failure is remembered
    # for a while first.
    assert len(estimate_calls(llm)) == 1


def test_the_model_is_asked_again_once_the_failure_is_old(tmp_path):
    gap = SAMPLE.model_copy(
        update={
            "roe": None,
            "field_sources": {**SAMPLE.field_sources, "roe": "unavailable"},
        }
    )
    test_client, llm = build_client_with_a_counted_analyst(
        tmp_path, "I cannot answer that.", gap, failure_ttl_seconds=0.0
    )

    test_client.get("/api/analysis/AAPL")
    test_client.get("/api/analysis/AAPL")

    assert len(estimate_calls(llm)) == 2


# ------------------------------------------------------------------ sensitivity


def test_the_sensitivity_endpoint_returns_the_grid(client):
    test_client, _ = client

    response = test_client.get("/api/analysis/AAPL/sensitivity")
    assert response.status_code == 200
    body = response.json()

    assert len(body["wacc_axis"]) == 9
    assert len(body["g_axis"]) == 9
    assert len(body["cells"]) == 9
    assert len(body["cells"][0]) == 9

    base_cell = body["cells"][body["base_row"]][body["base_column"]]
    assert base_cell["valid"] is True
    assert base_cell["value_per_share"] == pytest.approx(body["base"]["value_per_share"])


def test_the_sensitivity_grid_is_centred_on_the_base_case(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL/sensitivity").json()

    # Ke = 0.05 + 1.0 * 0.05, Kd after tax = (0.05 + 0.018) * 0.75,
    # weights 0.8 and 0.2.
    assert body["base"]["wacc"] == pytest.approx(0.8 * 0.10 + 0.2 * 0.068 * 0.75)
    assert body["wacc_axis"][body["base_column"]] == pytest.approx(body["base"]["wacc"])
    assert body["g_axis"][body["base_row"]] == pytest.approx(body["base"]["g"])


def test_the_sensitivity_grid_marks_a_cell_that_cannot_be_computed(client):
    test_client, _ = client

    # A wide enough grid has cells where the growth rate is not below the
    # WACC, and those have no number.
    body = test_client.get(
        "/api/analysis/AAPL/sensitivity", params={"span": "0.05"}
    ).json()

    invalid = [
        cell
        for row in body["cells"]
        for cell in row
        if not cell["valid"]
    ]
    assert invalid, "the grid should contain at least one invalid cell"


def test_the_sensitivity_endpoint_rejects_a_negative_span(client):
    test_client, _ = client

    response = test_client.get(
        "/api/analysis/AAPL/sensitivity", params={"span": "-1"}
    )

    assert response.status_code == 422


def test_the_sensitivity_endpoint_rejects_a_zero_step(client):
    test_client, _ = client

    response = test_client.get(
        "/api/analysis/AAPL/sensitivity", params={"step": "0"}
    )

    assert response.status_code == 422


def test_the_sensitivity_endpoint_rejects_a_grid_that_would_be_too_big(client):
    test_client, _ = client

    response = test_client.get(
        "/api/analysis/AAPL/sensitivity",
        params={"span": "10", "step": "0.0001"},
    )

    assert response.status_code == 422


def test_an_override_that_is_not_a_number_is_rejected(client):
    test_client, _ = client

    # Python's JSON parser accepts NaN and Infinity as literals, and they
    # would spread through the whole model as NaN.
    response = test_client.post(
        "/api/analysis/AAPL/overrides",
        content=b'{"beta": NaN}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    # The error body quotes the offending value back, and a body cannot hold
    # an infinity, so the error itself has to stay renderable.
    assert "beta" in response.text


def test_an_override_of_infinity_is_rejected(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides",
        content=b'{"growth_rate": Infinity}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert "growth_rate" in response.text


@pytest.mark.parametrize(
    "payload",
    [
        {"projection_years": 10**9},
        {"projection_years": 0},
        {"beta": 1e308},
        {"base_fcf": 1e308},
        {"growth_rate": 100.0},
        {"debt_weight": 2.0},
    ],
)
def test_an_override_outside_its_range_is_refused(client, payload):
    test_client, _ = client

    # A horizon of a billion years makes the projection loop run for a
    # billion years, and a beta of 1e308 makes the discount rate overflow.
    # Both used to end in a 500.
    response = test_client.post("/api/analysis/AAPL/overrides", json=payload)

    assert response.status_code == 422


def test_a_saved_override_survives_the_new_limits(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"projection_years": 10, "beta": 1.2}
    )

    assert response.status_code == 200
    assert response.json()["valuation"]["years"] == 10
    assert response.json()["overrides"]["beta"] == 1.2


def test_a_negative_manual_growth_rate_is_reported_as_zero(client):
    test_client, _ = client

    body = test_client.post(
        "/api/analysis/AAPL/overrides", json={"growth_rate": -0.02}
    ).json()

    assert body["growth"]["growth"] == pytest.approx(0.0)
    assert "negative" in body["growth"]["reason"].lower()


# ------------------------------------------------------------------ adversarial


def test_a_lower_case_ticker_is_accepted(client):
    test_client, provider = client

    response = test_client.get("/api/analysis/aapl")

    assert response.status_code == 200
    assert response.json()["ticker"] == "AAPL"
    assert provider.calls == ["AAPL"]


def test_a_ticker_that_is_not_a_ticker_returns_404(client):
    test_client, _ = client

    response = test_client.get("/api/analysis/ZZZZNOTATICKER")

    assert response.status_code == 404


def test_a_ticker_that_is_not_a_symbol_is_rejected(client):
    test_client, _ = client

    # A blank ticker is not a symbol that Yahoo does not know, it is not a
    # symbol at all: it is refused before it reaches the provider.
    response = test_client.get("/api/analysis/%20")

    assert response.status_code == 422


def test_a_sql_injection_attempt_harms_nothing(client):
    test_client, _ = client

    response = test_client.get("/api/analysis/AAPL%27%3B%20DROP%20TABLE%20snapshots%3B--")

    # The ticker is not a symbol, so it is refused before it reaches the
    # provider or the database.
    assert response.status_code == 422

    tables = test_client.get("/api/health").json()
    assert tables["status"] == "ok"

    # And the store still answers with the catalog.
    assert test_client.get("/api/tickers").json()["count"] > 40


def test_two_requests_for_the_same_ticker_in_parallel_both_answer(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    test_client, provider = build_client(tmp_path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(
            pool.map(lambda _: test_client.get("/api/analysis/AAPL"), range(8))
        )

    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["ticker"] == "AAPL" for response in responses)


def test_writes_and_reads_in_parallel_do_not_collide(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    test_client, _ = build_client(tmp_path)

    def mixed(index: int):
        if index % 2 == 0:
            return test_client.get("/api/analysis/AAPL").status_code
        return test_client.post(
            "/api/analysis/AAPL/overrides", json={"beta": 1.0 + index / 100}
        ).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(mixed, range(12)))

    assert all(code == 200 for code in codes)


# ------------------------------------------------------- the service under load


def test_two_requests_for_the_same_ticker_in_parallel_download_it_once(tmp_path):
    class SlowProvider(FakeProvider):
        def fetch(self, ticker, use_llm=True):
            time.sleep(0.4)
            return super().fetch(ticker, use_llm)

    provider = SlowProvider(SAMPLE)
    store = Store(tmp_path / "test.db")
    service = AnalysisService(store=store, provider=provider, ttl_hours=24)
    test_client = TestClient(create_app(service))

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(
            pool.map(lambda _: test_client.get("/api/analysis/AAPL"), range(8))
        )

    assert all(response.status_code == 200 for response in responses)
    # The eight requests wait for each other instead of downloading the same
    # company eight times.
    assert provider.calls == ["AAPL"]


def test_the_health_endpoint_does_not_wait_for_the_threadpool(tmp_path):
    # A synchronous route runs in the threadpool, the same pool the slow
    # analyses use. A health check that waits for a free thread is a health
    # check that times out when the application is busy, and a container
    # whose health check times out is a container that restarts itself. The
    # route is asynchronous on purpose, so it never waits for a thread.
    app = create_app(
        AnalysisService(
            store=Store(tmp_path / "test.db"), provider=FakeProvider(SAMPLE)
        )
    )

    route = next(
        route
        for route in app.routes
        if getattr(route, "path", "") == "/api/health"
    )

    assert inspect.iscoroutinefunction(route.endpoint)


def test_the_health_endpoint_answers_while_the_analysis_is_stuck(tmp_path):
    class BlockingProvider:
        """A provider that holds every request until it is released."""

        def __init__(self) -> None:
            self.entered = threading.Semaphore(0)
            self.release = threading.Event()
            self.calls: list[str] = []

        def fetch(self, ticker: str, use_llm: bool = True) -> Fundamentals:
            self.calls.append(ticker)
            self.entered.release()
            self.release.wait(timeout=5.0)
            return SAMPLE.model_copy(update={"ticker": ticker.upper()})

    provider = BlockingProvider()
    store = Store(tmp_path / "test.db")
    service = AnalysisService(store=store, provider=provider, ttl_hours=24)
    test_client = TestClient(create_app(service))

    with ThreadPoolExecutor(max_workers=8) as pool:
        slow = [
            pool.submit(test_client.get, f"/api/analysis/TICK{index}")
            for index in range(8)
        ]
        for _ in range(8):
            assert provider.entered.acquire(timeout=5.0)

        started = time.monotonic()
        health = test_client.get("/api/health")
        elapsed = time.monotonic() - started

        provider.release.set()

    assert health.status_code == 200
    # The health endpoint does not wait for the analyses that are running.
    assert elapsed < 1.0
    for request in slow:
        request.result()


# ------------------------------------------------------------- the currency


def test_the_value_per_share_is_not_reported_when_the_currencies_do_not_match(
    tmp_path,
):
    # The accounts of the company are in one currency and its quote in
    # another, and no rate was found: a cash flow per share would be a
    # number in one currency divided by a price in another.
    mismatch = SAMPLE.model_copy(
        update={
            "currency": "USD",
            "financial_currency": "EUR",
            "currency_mismatch": True,
        }
    )
    test_client, _ = build_client(tmp_path, fundamentals=mismatch)

    response = test_client.get("/api/analysis/AAPL")

    assert response.status_code == 200
    body = response.json()
    assert body["valuation"]["value_per_share"] is None
    assert body["valuation"]["upside_pct"] is None
    assert any("exchange rate" in warning for warning in body["warnings"])


def test_the_value_per_share_is_reported_when_the_currencies_match(tmp_path):
    test_client, _ = build_client(tmp_path)

    body = test_client.get("/api/analysis/AAPL").json()

    assert body["valuation"]["value_per_share"] is not None


# ------------------------------------------------------- the rules of g


def test_the_rules_of_the_growth_are_reported(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()

    assert body["growth"]["ceiling"] == 0.05
    assert body["growth"]["min_spread"] == 0.03


def test_the_rules_of_the_growth_can_be_overridden(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides",
        json={"growth_ceiling": 0.02, "max_wacc_spread": 0.05},
    )

    body = response.json()
    assert body["growth"]["ceiling"] == 0.02
    assert body["growth"]["min_spread"] == 0.05


def test_a_manual_growth_rate_that_contradicts_the_fundamentals_is_reported(client):
    test_client, _ = client

    # The sample earns 20% on the equity and keeps half of it, so the
    # fundamentals imply a growth of 10%.
    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"growth_rate": 0.25}
    )

    body = response.json()
    assert any("fundamentals imply" in warning for warning in body["warnings"])


def test_a_manual_growth_rate_that_agrees_with_the_fundamentals_is_quiet(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"growth_rate": 0.10}
    )

    body = response.json()
    assert not any("fundamentals imply" in warning for warning in body["warnings"])


def test_the_policy_is_reported_in_every_answer(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()

    # The rules of the business that produced the answer travel with it.
    assert body["policy"]["equity_risk_premium"] == 0.05
    assert body["policy"]["growth_ceiling"] == 0.05
    assert body["policy"]["max_wacc_spread"] == 0.03
    assert body["policy"]["projection_years"] == 5
    assert body["policy"]["normalization_years"] == 3


# ------------------------------------------------------------------ the credit


def test_the_cost_of_debt_used_is_the_risk_free_rate_plus_the_spread(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()

    # The risk-free rate of the sample is 5% and the spread of its rating
    # is 1.8%: the debt trades at 6.8%, not at the 4% coupon it was signed
    # at.
    assert body["inputs"]["pretax_cost_of_debt"] == pytest.approx(0.05 + 0.018)
    assert body["inputs"]["cost_of_debt_source"] == "market_synthetic_rating"
    assert body["inputs"]["synthetic_rating"] == "A"
    assert body["inputs"]["interest_coverage"] == 5.0


def test_a_risk_free_rate_set_by_hand_moves_the_cost_of_debt(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"risk_free_rate": 0.06}
    )

    body = response.json()
    assert body["inputs"]["pretax_cost_of_debt"] == pytest.approx(0.06 + 0.018)


def test_a_cost_of_debt_set_by_hand_wins_over_the_market_estimate(client):
    test_client, _ = client

    response = test_client.post(
        "/api/analysis/AAPL/overrides", json={"pretax_cost_of_debt": 0.05}
    )

    body = response.json()
    assert body["inputs"]["pretax_cost_of_debt"] == 0.05
    assert any("set by hand" in warning for warning in body["warnings"])


def test_the_coupon_and_the_market_yield_that_differ_are_reported(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()

    # The coupon of the sample is 4% and its yield at market is 6.8%.
    assert body["inputs"]["trailing_cost_of_debt_coupon"] == 0.04
    assert any("issued when the rates were lower" in warning for warning in body["warnings"])


def test_the_inputs_report_the_credit_of_the_company(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()
    inputs = body["inputs"]

    assert inputs["synthetic_rating"] == "A"
    assert inputs["credit_spread"] == 0.018
    assert inputs["interest_coverage"] == 5.0
    assert inputs["ebit_ttm"] == 500.0
    assert inputs["interest_expense_ttm"] == 100.0
    assert body["is_financial_company"] is False


def test_a_bank_is_asked_for_its_cost_of_debt_and_the_answer_says_so(tmp_path):
    bank = SAMPLE.model_copy(
        update={
            "name": "Bank of Testing",
            "sector": "Financial Services",
            "industry": "Banks - Diversified",
            "is_financial_company": True,
            "credit_spread": None,
            "synthetic_rating": None,
            "interest_coverage": None,
            "pretax_cost_of_debt": None,
            "trailing_cost_of_debt_coupon": None,
            "field_sources": {
                **SAMPLE.field_sources,
                "pretax_cost_of_debt": "not_applicable_financial",
            },
        }
    )
    test_client, _ = build_client(tmp_path, fundamentals=bank)

    response = test_client.get("/api/analysis/AAPL")

    assert response.status_code == 200
    body = response.json()
    # The cost of the debt of a bank is asked to the analyst model, as it
    # is asked for any other input that cannot be read.
    assert body["inputs"]["cost_of_debt_source"] == "not_applicable_financial"
    assert any("deposits" in warning for warning in body["warnings"])


# ---------------------------------------------- the comparable companies


PEERS_ANSWER = json.dumps(
    {
        "peers": [
            {"ticker": "MSFT", "reason": "the same business"},
            {"ticker": "ORCL", "reason": "the same business"},
        ]
    }
)

REVIEW_ANSWER = json.dumps(
    {
        "issues": [
            {
                "severity": "high",
                "issue": "the value per share is far from the price",
                "about": "value per share",
            },
            {"severity": "low", "issue": "the terminal value carries the answer"},
        ]
    }
)


class ScriptedLLM:
    """A model that answers according to what it is asked."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, prompt: str, system: str | None = None) -> str:
        self.calls.append(prompt)
        if "closest comparables" in prompt:
            return PEERS_ANSWER
        if "do not hold together" in prompt:
            return REVIEW_ANSWER
        return '{"roe": null}'


def build_client_with_a_reviewer(tmp_path):
    """A client whose model proposes comparables and reviews the answer."""
    provider = FakeProvider(SAMPLE)
    store = Store(tmp_path / "test.db")
    llm = ScriptedLLM()
    analyst = AnalystExtractor(llm, model_label="the analyst model (test)")
    service = AnalysisService(store=store, provider=provider, ttl_hours=24, analyst=analyst)
    return TestClient(create_app(service)), llm, provider


def test_the_model_proposes_the_comparable_companies(tmp_path):
    test_client, _llm, provider = build_client_with_a_reviewer(tmp_path)

    body = test_client.get("/api/analysis/AAPL").json()

    multiples = body["multiples"]
    assert multiples is not None
    assert multiples["peer_source"] == "analyst"
    assert [peer["ticker"] for peer in multiples["peers"]] == ["MSFT", "ORCL"]
    assert provider.figure_calls == ["MSFT", "ORCL"]


def test_the_value_by_multiples_is_reported_next_to_the_dcf(tmp_path):
    test_client, _llm, _provider = build_client_with_a_reviewer(tmp_path)

    body = test_client.get("/api/analysis/AAPL").json()

    multiples = body["multiples"]
    # The comparable companies are priced at 1000 of market cap over 60 of
    # earnings, so their P/E is 16.67.
    assert multiples["median_multiples"]["pe"] == pytest.approx(1000.0 / 60.0)
    # The company earns 200 over a hundred shares, so the P/E says 33.33.
    assert multiples["implied_by"]["pe"] == pytest.approx(
        (1000.0 / 60.0) * 200.0 / 100.0
    )
    assert multiples["implied_value_per_share"] is not None


def test_the_review_of_the_model_travels_with_the_answer(tmp_path):
    test_client, _llm, _provider = build_client_with_a_reviewer(tmp_path)

    body = test_client.get("/api/analysis/AAPL").json()

    review = body["review"]
    assert len(review) == 2
    assert review[0]["severity"] == "high"
    assert "far from the price" in review[0]["issue"]
    assert review[1]["severity"] == "low"


def test_the_comparables_and_the_review_are_asked_only_once(tmp_path):
    test_client, llm, _provider = build_client_with_a_reviewer(tmp_path)

    test_client.get("/api/analysis/AAPL")
    test_client.get("/api/analysis/AAPL")

    # The industry does not change between two requests, and the review
    # only changes when the numbers it reads change.
    peer_calls = [p for p in llm.calls if "closest comparables" in p]
    review_calls = [p for p in llm.calls if "do not hold together" in p]
    assert len(peer_calls) == 1
    assert len(review_calls) == 1


def test_without_a_model_there_is_no_review_and_no_comparables(client):
    test_client, _ = client

    body = test_client.get("/api/analysis/AAPL").json()

    assert body["review"] == []
    assert body["multiples"] is None
