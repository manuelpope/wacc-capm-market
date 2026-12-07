"""The end to end test: the real application, the real Yahoo, the real model.

The rest of the suite never touches the network: it injects a fake provider
and a fake model. This one does not. It starts the application as it is
started in production, with the provider of Yahoo Finance and, when the
gateway answers, with the analyst model, and it walks the whole flow: pick a
ticker, read the analysis, change an input, read the grid, put everything
back.

It is not part of the normal run, because a test that needs the internet is
a test that fails when the internet is busy. It is run on purpose:

    WACC_LAB_E2E=1 .venv/bin/python -m pytest tests/test_e2e.py -q
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest

from wacc_lab.api import build_service, create_app
from wacc_lab.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not os.environ.get("WACC_LAB_E2E"),
    reason="the end to end test needs the network: run it with WACC_LAB_E2E=1",
)


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """The application as it is in production, on a database of its own.

    The store of the application is not the place to try the flow that
    writes an override and deletes it again: the test gets a file of its
    own, in a temporary directory.
    """
    patch = pytest.MonkeyPatch()
    if (PROJECT_ROOT / ".env").is_file():
        patch.setenv("WACC_LAB_ENV_FILE", str(PROJECT_ROOT / ".env"))
    patch.setenv(
        "WACC_LAB_DB", str(tmp_path_factory.mktemp("e2e") / "e2e.db")
    )
    try:
        settings = Settings.from_env()
        app = create_app(build_service(settings))
        from fastapi.testclient import TestClient

        with TestClient(app) as test_client:
            yield test_client
    finally:
        patch.undo()


def test_the_health_endpoint_answers(client):
    body = client.get("/api/health").json()

    assert body["status"] == "ok"
    assert body["database"]


def test_the_catalog_is_served(client):
    body = client.get("/api/tickers").json()

    assert body["count"] > 40
    tickers = {item["ticker"] for item in body["tickers"]}
    assert "AAPL" in tickers


def test_a_ticker_is_analysed_end_to_end(client):
    response = client.get("/api/analysis/AAPL")

    assert response.status_code == 200
    body = response.json()

    assert body["ticker"] == "AAPL"
    assert body["name"]
    # The answer is made of numbers, and every one of them is finite.
    for value in body["inputs"].values():
        if isinstance(value, float):
            assert math.isfinite(value)
    assert math.isfinite(body["wacc"]["wacc"])
    assert body["wacc"]["wacc"] > 0
    assert body["valuation"] is not None
    assert body["valuation"]["value_per_share"] is not None
    assert body["valuation"]["value_per_share"] > 0
    # The stages of the answer are timed, so a slow request can be read.
    assert "provider_ms" in body["timings_ms"]


def test_a_second_request_is_served_from_the_cache(client):
    client.get("/api/analysis/AAPL", params={"refresh": True})
    body = client.get("/api/analysis/AAPL").json()

    assert body["cache"]["status"] == "fresh"


def test_an_override_is_applied_and_then_put_back(client):
    before = client.get("/api/analysis/AAPL").json()

    response = client.post("/api/analysis/AAPL/overrides", json={"beta": 1.5})

    assert response.status_code == 200
    during = response.json()
    assert during["overrides"]["beta"] == 1.5
    assert during["inputs"]["beta"] == 1.5

    restored = client.delete("/api/analysis/AAPL/overrides")

    assert restored.status_code == 200
    after = restored.json()
    assert after["overrides"] is None
    assert after["inputs"]["beta"] == before["inputs"]["beta"]


def test_the_sensitivity_grid_is_built(client):
    response = client.get("/api/analysis/AAPL/sensitivity")

    assert response.status_code == 200
    body = response.json()

    assert len(body["wacc_axis"]) == len(body["g_axis"])
    assert len(body["cells"]) == len(body["g_axis"])
    # The base cell is the valuation that is shown above the grid.
    base = body["cells"][body["base_row"]][body["base_column"]]
    assert base["valid"] is True
    assert base["value_per_share"] > 0


def test_an_american_depository_receipt_is_valued_in_its_own_currency(client):
    # The accounts of ASML are in euros and its quote is in dollars. The
    # figures have to be converted before they are compared with the price.
    response = client.get("/api/analysis/ASML")

    assert response.status_code == 200
    body = response.json()

    assert body["financial_currency"] == "EUR"
    assert body["currency"] == "USD"
    assert body["currency_mismatch"] is False
    assert body["fx_rate"] > 1.0
    assert body["valuation"]["value_per_share"] > 0
    assert any(
        "converted" in warning for warning in body["warnings"]
    ), body["warnings"]


def test_a_company_of_the_same_currency_is_left_alone(client):
    body = client.get("/api/analysis/AAPL").json()

    assert body["financial_currency"] == body["currency"]
    assert body["fx_rate"] is None
    assert body["currency_mismatch"] is False


def test_a_ticker_that_does_not_exist_is_a_404(client):
    response = client.get("/api/analysis/NOTATICKERATALL")

    assert response.status_code == 404


def test_the_cost_of_the_debt_is_never_below_the_risk_free_rate(client):
    # The old rule used the coupon of the debt, and for a company whose
    # debt was issued when the rates were lower that coupon sits below the
    # risk-free rate, which is impossible for debt issued today.
    for symbol in ("T", "VZ", "DUK"):
        body = client.get(f"/api/analysis/{symbol}").json()

        assert body["inputs"]["pretax_cost_of_debt"] >= body["inputs"]["risk_free_rate"]
        assert body["inputs"]["synthetic_rating"] in {
            "AAA",
            "AA",
            "A",
            "BBB",
            "BB",
            "B",
            "CCC",
        }
        assert body["inputs"]["interest_coverage"] > 0


def test_the_coupon_of_an_old_debt_is_reported_next_to_its_yield(client):
    body = client.get("/api/analysis/T").json()

    assert body["inputs"]["trailing_cost_of_debt_coupon"] < body["inputs"][
        "pretax_cost_of_debt"
    ]
    assert any(
        "issued when the rates were lower" in warning for warning in body["warnings"]
    ), body["warnings"]


def test_the_comparable_companies_are_priced_with_real_data(client):
    body = client.get("/api/analysis/AAPL").json()

    multiples = body["multiples"]
    assert multiples is not None
    assert multiples["peers"], "the analyst model named no comparable company"
    for peer in multiples["peers"]:
        assert peer["ticker"]
        assert peer["pe"] is None or peer["pe"] > 0
    assert multiples["implied_value_per_share"] is not None
    assert multiples["implied_value_per_share"] > 0


def test_the_review_of_the_model_reaches_the_answer(client):
    body = client.get("/api/analysis/AAPL").json()

    # What the model finds depends on the model and on the company, so the
    # test does not insist that it finds something: it insists that what it
    # finds arrives well formed.
    assert isinstance(body["review"], list)
    for note in body["review"]:
        assert note["severity"] in {"high", "medium", "low"}
        assert note["issue"]
