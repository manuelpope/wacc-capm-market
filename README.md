# WACC Lab

Version 1.0.0 — FastAPI + HTML tool to compute **WACC**, **g** and a simple DCF for
Yahoo Finance tickers. Results are stored in SQLite and recomputed when they are
missing or stale.

The flow is deliberately small: pick a ticker, get the numbers, override whatever
you disagree with, and read the valuation.

![stack](https://img.shields.io/badge/python-3.11%2B-blue) ![deps](https://img.shields.io/badge/deps-fastapi%20%7C%20yfinance%20%7C%20sqlite3-lightgrey)

---

## Quick start

```bash
cd projects/wacc-lab
uv venv --python 3.13
uv sync --extra dev            # or: uv pip install -e ".[dev]"

.venv/bin/python -m uvicorn wacc_lab.api:app --reload
```

`uv.lock` is committed, so `uv sync` installs the exact set of versions this
release was verified against.

Open <http://127.0.0.1:8000>.

The analyst model is read from the environment; the defaults point at the
Ollama running on this machine:

```bash
export WACC_LAB_LLM_BASE_URL=http://127.0.0.1:11434/v1
export WACC_LAB_LLM_MODEL=qwen3.5:9b-mlx
```

Those variables can live in a `.env` file next to the project instead of in
the shell. Copy the template and fill it in:

```bash
cp .env.example .env
```

The app reads it when it starts, and a real environment variable always wins
over the file. The short names of the gateway credentials file — `url`,
`model`, `user` and `MMX-API-KEY_VIRTUAL` — are read as aliases of the
canonical variables, and only from the file: they are generic enough that a
variable of the same name in the shell of the host is not the gateway.
`.env` is in `.gitignore` and
only the template is tracked.

Run it in Docker instead:

```bash
docker compose up --build
```

The store lives in a volume named `wacc-data`, and the env file is mounted
read-only at `/app/.env`, so the secrets never enter an image layer. The port
is published on the loopback of the host only: the tool is for local use, and
nothing of the machine it runs on is exposed to the network it is attached to.

A host without `/etc/resolv.conf` leaves the containers without a resolver,
and Yahoo Finance stops answering. When that is the case, give the service a
resolver in a `docker-compose.override.yml`:

```yaml
services:
  wacc-lab:
    ports: !override
      - "127.0.0.1:5001:8000"
    dns:
      - 192.168.0.160
```

`!override` replaces the list of ports instead of adding to it: without it
the container binds both 8000 and 5001.

Run the tests:

```bash
.venv/bin/python -m pytest -q
```

The test suite never touches the network: the API tests inject a fake provider.

There is one test that does, the end to end one: it starts the application as
it is started in production, with Yahoo Finance and the model gateway, and
walks the whole flow — pick a ticker, read the analysis, change an input, read
the grid, put everything back. It is not part of the normal run, and it uses a
database of its own so that it never touches yours:

```bash
WACC_LAB_E2E=1 .venv/bin/python -m pytest tests/test_e2e.py -q
```

It takes a few minutes: it pays for the model, and the model is asked for
the comparable companies and for the review of each company it sees.

---

## The documentation

There is a wiki in [`docs/`](docs/), written as plain HTML with no build step:
ten pages that cover the quick start, the methodology, why the model holds and
where it does not, the analyst fallback, the sensitivity grid, the interface,
the API, the architecture and the honest list of what the tool cannot do.

While the server is running it is served at
<http://127.0.0.1:8000/wiki/> (FastAPI keeps `/docs` for its own interactive
documentation), and the pages can also be opened straight from the filesystem.

---

## How it works

### 1. Where the inputs come from

Everything is pulled from Yahoo Finance through `yfinance` (quote profile plus the
quarterly income, balance and cash-flow statements).

| Input | Source | Notes |
|---|---|---|
| Risk-free rate | `^TNX` (10Y Treasury) | Quoted in percent, normalized defensively for the legacy ×10 quoting |
| Beta | `info["beta"]` | Falls back to a 5-year monthly beta against `^GSPC`, then to 1.0 |
| Cost of equity | CAPM | `Rf + β × ERP`, ERP = 5.00% by default |
| Cost of debt | Interest expense ÷ total debt | Falls back to `Rf + 1.5%` |
| Tax rate | Tax provision ÷ pre-tax income (TTM) | Falls back to `info["taxRate"]`, then 21% |
| Capital structure | Total debt vs. market cap | Debt weight = D / (D + E) |
| ROE | TTM net income ÷ average book equity | Recomputed, never taken from Yahoo (see below) |
| Retention ratio | 1 − (dividends ÷ net income) | Annual fallback when no quarterly dividend row exists |
| Free cash flow | Annual `Free Cash Flow` series and TTM | Falls back to operating cash flow + capex |

**ROE is recomputed on purpose.** Yahoo's `returnOnEquity` is inflated for
companies that buy back stock (Apple reports ~142%). ROE is therefore taken from
trailing net income over average book equity, which is closer to the textbook
definition — but it is still inflated for companies shrinking their equity.
The two windows are the same one: the income of the last twelve months over
the book equity at the beginning of those twelve months and at their end.

### 2. The growth rate

`g = ROE × retention ratio` (sustainable internal growth) by default, then capped
twice:

- **at a 5% ceiling** — a perpetual growth rate above long-run nominal GDP is not
  sustainable;
- **so the WACC − g spread stays at least 3% wide** — a narrow spread makes the
  Gordon terminal value explode.

Every cap reports why it fired, in the `Growth` card and in the warnings list. A
manual growth rate skips the ceiling but still obeys the minimum spread.

### 3. The normalized free cash flow

The base cash flow is the **average of the last three fiscal years**, not the
last twelve months. The trailing number carries the noise of a single unusual
quarter (a tax payment, a working capital squeeze, a restructuring), and the
model then grows that base for five years.

Both figures are shown in the interface, and when they differ by more than 25%
the tool says so: for Exxon the normalized base is 32% below the trailing
twelve months, and for Apple it is 16% below, which moves the value per share
from $179 to $151.

### 4. The valuation

A deliberately simple FCFF-style DCF:

```
FCF_t      = FCF_0 × (1 + g)^t
PV explicit = Σ FCF_t / (1 + WACC)^t          for t = 1..5
TV          = FCF_5 × (1 + g) / (WACC − g)
EV          = PV explicit + TV / (1 + WACC)^5
Equity      = EV − net debt
Value/share = Equity / shares outstanding
```

The terminal value share of the EV is displayed on purpose: when it is above 85%
the result lives almost entirely on the perpetuity assumption, and the tool says so.

---

## The analyst fallback

When Yahoo Finance cannot supply a number, a local LLM is asked to estimate it.

**What it may touch.** Only five fields, and only when the provider marked them
as a fallback or as unavailable: the pre-tax cost of debt, the effective tax
rate, ROE, the retention ratio and the free cash flow margin. A value that
Yahoo computed is never overwritten.

**What it may not do.** It never estimates a scale: market cap, revenue, share
count and price always come from Yahoo. The free cash flow is a *margin* the
model provides, multiplied by the trailing revenue that Yahoo reported. A
ticker Yahoo does not know is never handed to the model.

**How the answer is validated.** Every value has to land inside a plausible band
for its field. A value that comes back as a whole percentage (`21`) is
normalized to a fraction (`0.21`) when the fraction is plausible; otherwise it
is discarded and reported. A field the model declines (`null`) stays missing. A
model that fails, times out or answers prose leaves the company exactly as it
was.

**How you know.** Every value the model writes is labelled `llm` in the
`field_sources` map, carries a warning, and shows an `LLM` badge in the inputs
table. The estimates are stored next to the snapshot, so a second request does
not pay for the model again, and the "Analyst model for missing data" switch
turns the whole step off.

```bash
export WACC_LAB_LLM_BASE_URL=http://127.0.0.1:11434/v1   # Ollama, llmlite, llama.cpp, OpenAI
export WACC_LAB_LLM_MODEL=qwen3.5:9b-mlx
export WACC_LAB_LLM_API_KEY=                               # only for hosted providers
export WACC_LAB_LLM_TIMEOUT=180
export WACC_LAB_LLM_MODE=chat                              # "completions" for llama.cpp servers
export WACC_LAB_LLM_ENABLED=1
```

The client speaks the OpenAI-compatible API, so the same code drives Ollama,
llmlite, llama.cpp and the OpenAI API. Servers built on llama.cpp return the
answer in `reasoning_content` instead of `content`; that field is used as a
fallback, and `WACC_LAB_LLM_MODE=completions` switches to the plain
`/v1/completions` endpoint for those builds.

---

## The comparable companies and the review of the answer

The discounted cash flow says what the model believes. Two more things are put
next to it, and both come from the analyst model.

**The comparable companies.** The model is asked which companies are the
closest comparables of this one — it knows the industry, the application does
not. It answers with a list of symbols and a sentence for each; the application
reads their data and computes the multiples itself (EV/EBITDA, P/E, EV/Sales
and P/B), because the multiples Yahoo publishes are the multiples of the quote
and are sometimes the ones of another listing. Every multiple is applied on its
own and the answer is the median of what they say. When the model is not there,
the companies of the same sector in the catalogue are the fallback.

**The review of the answer.** The model is given the numbers the application
computed — the cost of equity and of debt, the weights, the growth rate, the
share of the value that the terminal value carries, the value per share and
the value by multiples — and is asked which of them do not hold together. It
does not compute anything and it does not get a calculator: it is given the
numbers and it points at the ones that disagree. The notes travel with the
answer, with a severity.

Both are the best effort: a model that cannot be reached leaves the answer
without comparables and without a review.

## Sensitivity (WACC x g)

A single value per share hides the question that matters: **how much of this
number depends on the two assumptions that carry the most weight?** The grid
answers it by recomputing the valuation for combinations of WACC and g around
the base case.

- **Axes**: the WACC and the g of the base case, plus or minus 2 percentage
  points in steps of 0.5 (`?span=0.02&step=0.005`). The size of the grid is
  bounded: `span` has to be between 0.001 and 0.25 and `step` between 0.0005
  and 0.05, and anything outside that is refused with a 422 instead of being
  allowed to build a grid of millions of cells.
- **Cells**: the value per share, shaded green when it is above the current
  price and red when it is below, with the intensity following the distance.
- **The outlined cell is the base case**, and it always matches the valuation
  shown above.
- **`n/a`** means the growth rate is not below the WACC, so the terminal value
  does not exist and no number is reported.
- **The dashed border** marks a cell where the WACC and g are less than 3%
  apart: the number is there, but the terminal value dominates it, which is
  exactly the corner a bull case lives in.

For Apple the grid runs from $100.65 (WACC 12.43%, g 3%) to $698.88 (WACC
8.43%, g 7%) — a sevenfold range around a base case of $179.43, and the two
most optimistic corners are the fragile ones.

---

## Recent news

The interface has a **Recent news** section, and those headlines are also the
context the analyst model reads before it estimates anything.

- **Source**: the Yahoo Finance news feed of the ticker, cached in SQLite with
  its own TTL (6 hours by default) so a second request does not re-fetch it.
- **Relevance**: Yahoo mixes market-wide stories into a ticker feed. The items
  that name the ticker or the company are ranked first, and the ones that say
  nothing about the company are dropped when enough relevant ones are left.
- **Context for the model**: each headline, its publisher, its date and a
  truncated summary go into the prompt, and the model is asked to take them
  into account (a debt issue, a dividend decision, an acquisition, an outage)
  and to say in the note when a headline drove the estimate.
- **It is context, not the analysis**: a news failure never takes the
  valuation down, it only means the model estimates without the headlines.

```bash
export WACC_LAB_NEWS_TTL_HOURS=6
export WACC_LAB_NEWS_LIMIT=8
```

---

## The interface

Single page, no build step: a ticker picker (curated catalog plus any Yahoo
ticker), the analysis cards (WACC, growth, valuation, inputs, news, warnings)
and an inputs table where every automatic value can be overridden by hand.

Monetary values are shown with the currency of the ticker — `$136.06B`,
`$3.36T`, `$179.43` — never as a raw number, and the values the analyst model
wrote carry an `LLM` badge.

---

## API

| Method | Route | What it does |
|---|---|---|
| `GET` | `/api/tickers` | The curated universe (69 tickers, grouped by sector) |
| `GET` | `/api/analysis/{ticker}` | The full analysis; `?refresh=true` forces a recompute, `?use_llm=false` skips the analyst and the news |
| `POST` | `/api/analysis/{ticker}/overrides` | Saves manual inputs and recomputes |
| `DELETE` | `/api/analysis/{ticker}/overrides` | Drops the overrides and goes back to automatic |
| `GET` | `/api/analysis/{ticker}/sensitivity` | The WACC x g grid; `?span=` and `?step=` size it (bounded, see above) |
| `GET` | `/api/health` | Database path, cache TTL and the analyst configuration |
| `GET` | `/` | The web interface |

`POST /api/analysis/{ticker}/overrides` accepts any subset of:

```json
{
  "beta": 1.2,
  "risk_free_rate": 0.045,
  "equity_risk_premium": 0.055,
  "pretax_cost_of_debt": 0.055,
  "tax_rate": 0.25,
  "debt_weight": 0.15,
  "growth_rate": 0.03,
  "base_fcf": 1.2e10,
  "projection_years": 5
}
```

Every one of them has to be a finite number. Python's JSON parser accepts
`NaN` and `Infinity` as literals, so a request can carry them; they are
refused with a 422, because a single one of them would turn every number of
the answer into a NaN while the response still said 200.

---

## Persistence

One SQLite file (`data/wacc_lab.db`) with four tables:

| Table | Content |
|---|---|
| `snapshots` | The raw fundamentals per ticker, with the fetch timestamp |
| `overrides` | The manual inputs per ticker |
| `llm_estimates` | What the analyst model estimated, next to the snapshot it belongs to |
| `news` | The headlines, with the timestamp of the fetch |
| `universe` | The curated ticker catalog |

Cache behaviour:

- ticker not stored → compute it and store it (`cache.status = "computed"`);
- stored but older than the TTL (24h by default) → recompute (`"stale"`);
- stored and fresh → serve from SQLite without touching Yahoo (`"fresh"`);
- `?refresh=true` → always recompute (`"refreshed"`).

Configuration via environment variables:

```bash
WACC_LAB_DB=/path/to/db.sqlite       # default: data/wacc_lab.db
WACC_LAB_TTL_HOURS=24                # default: 24
WACC_LAB_LOG_LEVEL=INFO              # DEBUG, INFO, WARNING or ERROR
```

The rules of the business live in one place (`src/wacc_lab/policy.py`) and
every answer reports the ones that were applied, so the reader knows which
policy produced the number:

```bash
WACC_LAB_EQUITY_RISK_PREMIUM=0.05      # the premium of the market over the risk-free rate
WACC_LAB_GROWTH_CEILING=0.05           # the ceiling of the perpetual growth
WACC_LAB_MAX_WACC_SPREAD=0.03          # the minimum distance between the WACC and g
WACC_LAB_NORMALIZATION_YEARS=3         # the years the base cash flow is the average of
WACC_LAB_PROJECTION_YEARS=5            # the years the cash flow is projected for
WACC_LAB_DEFAULT_TAX_RATE=0.21         # when the provider has no tax rate
WACC_LAB_DEFAULT_RISK_FREE_RATE=0.04   # when the 10-year yield cannot be read
WACC_LAB_COST_OF_DEBT_SPREAD=0.015     # when the cost of debt cannot be computed
WACC_LAB_DEFAULT_BETA=1.0              # when no beta can be read or computed
WACC_LAB_TERMINAL_VALUE_SHARE_LIMIT=0.85   # above this, the result lives on the perpetuity
WACC_LAB_EXTREME_UPSIDE_LIMIT=5.0      # above this, the answer is more sensitive than the price
WACC_LAB_RATING_BANDS=                 # the synthetic rating table, as a JSON list
WACC_LAB_COST_OF_DEBT_COUPON_GAP=0.01  # above this gap between coupon and yield, the answer warns
WACC_LAB_MAX_COST_OF_DEBT=0.20         # the ceiling of the cost of debt
```

The analyst model takes its configuration the same way:

```bash
WACC_LAB_LLM_BASE_URL=http://127.0.0.1:11434/v1   # the OpenAI-compatible endpoint
WACC_LAB_LLM_MODEL=qwen3.5:9b-mlx
WACC_LAB_LLM_API_KEY=                               # only for a gateway that asks for one
WACC_LAB_LLM_USER=                                  # the account the request is billed to
WACC_LAB_LLM_TIMEOUT=180
WACC_LAB_LLM_MODE=chat                              # "completions" for llama.cpp servers
WACC_LAB_LLM_REASONING_EFFORT=none                 # "omit" leaves the field out
WACC_LAB_LLM_ENABLED=1
```

A base URL that carries only a host and a port gets the `/v1` prefix of the
OpenAI-compatible API. The short names of the gateway credentials file are
read as aliases — `url`, `model`, `user` and `MMX-API-KEY_VIRTUAL` — and the
canonical name always wins. The aliases are read from the file only, never
from the shell of the host: a variable called `model` or `user` in the shell
is not the gateway. The timeout is the deadline of the whole call, the three
payloads the client tries included, so a model that does not answer holds a
request for that long and no longer.

---

## What it cannot do

This is the honest list. None of these are hidden behind defaults.

1. **It is not a full DCF.** One FCF base growing at one rate, discounted at one
   rate. There is no working capital schedule, no capex plan, no debt schedule,
   no three-statement model, and no mid-year convention.
2. **The normalization is an average, not an adjustment.** The base is the mean
   of the last three fiscal years, which smooths the noise but does not correct
   for a known one-off (a restructuring, a year of heavy capex, a litigation
   charge). For a growing company the average sits below the latest year, so
   the model grows from a lower base than the trailing number would give.
   Three years is a short window for a cyclical business.
3. **g is an identity, not a forecast.** `ROE × retention` says what growth the
   current returns can fund; it says nothing about what the market expects. It is
   also inflated by buybacks, which is why it usually hits the 5% ceiling.
4. **The caps are policy, not finance.** The 5% ceiling and the 3% minimum spread
   move the answer. They exist to keep the perpetuity meaningful; they are not
   derived from anything.
5. **Beta is raw.** Yahoo's 5-year monthly beta, with no Blume adjustment, no
   country risk, no size premium and no idiosyncratic risk adjustment. The ERP is
   a fixed 5.00%, not estimated.
6. **The cost of debt is a synthetic estimate.** The debt trades at the
   risk-free rate plus the spread of the rating that the interest coverage
   implies, following the method of Damodaran. The spread table is a set of
   published averages, not the yield of the bonds of this particular company:
   the tool does not know the maturity of its debt, so it cannot price it, and
   the debt is carried in the weights at its book value. The trailing coupon is
   reported next to the estimate, and the answer warns when the two differ by
   more than a point, which is what happens with a debt issued when the rates
   were lower. For a bank or an insurer the rule does not apply at all: their
   debt is deposits, so the analyst model is asked for the cost of the debt and
   the answer says that the valuation of a financial company is indicative at
   best.
7. **The capital structure is incomplete.** Market cap plus total debt. Operating
   leases, pensions, minority interests, preferred stock and unfunded obligations
   are ignored.
8. **The tax rate is effective, not marginal.** Trailing tax provision over
   trailing pre-tax income. Net operating losses, credits and deferred taxes are
   ignored.
9. **No currency conversion.** Every figure stays in the reporting currency of the
   ticker. Comparing a US dollar DCF with a euro or yen one is not meaningful.
10. **No consensus estimates and no scenarios.** There is no analyst forecast and
    no bull/base/bear case. There *is* a WACC × g grid, which is a sensitivity
    table and not a forecast: it moves the two inputs of the model and says
    nothing about what the business will do.
11. **Yahoo Finance data is scraped, not contracted.** `yfinance` reads
    non-public endpoints. Row names change, fields go missing, and rate limiting
    happens. A missing field silently becomes a fallback with a warning, never a
    crash.
12. **TTM assumes four quarters.** If a company has fewer quarters reported, the
    sum covers a shorter period and the tool does not say so.
13. **Value per share ignores future dilution.** It uses current shares
    outstanding; stock-based compensation and convertible instruments are not
    projected.
14. **One local user, one file.** No authentication, no multi-user isolation, no
    migration story beyond the `CREATE TABLE IF NOT EXISTS` schema. The database
    is local and unencrypted.
15. **Only the latest analysis is kept.** There is no valuation history per
    ticker, so you cannot see how the WACC moved over time.
16. **Manual growth is still constrained.** A manual g is not subject to the 5%
    ceiling, but it is forced to keep the minimum spread below the WACC. The
    result reports that it was capped.
17. **The analyst fallback is a model, not data.** An LLM estimate is a
    plausible guess based on the sector and the company profile. It is labelled,
    range-checked and never allowed to overwrite Yahoo, but it is still a guess:
    treat every `llm` value as an assumption, not as a fact.
18. **The analyst cannot rescue a broken snapshot.** If Yahoo Finance is
    unreachable, the request fails with an error instead of quietly serving an
    invented company. The fallback fills gaps, it does not replace the source.
19. **The analyst is slow.** A first call pays the model load plus the
    inference (tens of seconds); the estimate is then cached with the snapshot.
20. **The news are headlines, not articles.** The model reads the title, the
    publisher, the date and a truncated summary. It does not read the full
    story, and Yahoo's own relevance ranking decides what reaches the feed.
21. **The news filter is textual.** A story that mentions the company in one
    sentence is kept, and a story about the company that never says its name
    is dropped. The order of the headlines is a heuristic, not a judgement.
22. **The grid moves one thing at a time.** It perturbs the WACC and the g of a
    simple model, so it inherits every weakness of that model and it ignores
    the correlation between the two inputs: a WACC that falls because the
    business got safer usually comes with a g that falls too, and the grid
    does not show that path.
23. **The fragile flag is a threshold, not a measurement.** A cell is flagged
    when the WACC and g are less than 3% apart, because below that the Gordon
    denominator stops meaning anything. How bad the number is in that corner
    is left to the reader.

---

## Layout

```
src/wacc_lab/
  api.py             FastAPI routes
  service.py         Provider + cache + overrides + analyst + engines
  config.py          The settings, read from the environment and the env file
  db.py              SQLite store
  models.py          Pydantic models
  catalog.py         The curated ticker universe
  engine/
    wacc.py          CAPM, after-tax cost of debt, weights
    growth.py        g = ROE × b, with the ceiling and the minimum-spread rule
    valuation.py     The simple DCF
    normalization.py The average of the last fiscal years
    sensitivity.py   The WACC x g grid
  providers/
    yahoo.py         Everything that talks to Yahoo Finance
    analyst.py       The gap detector, the prompt and the range validation
    llm.py           The OpenAI-compatible client
    news.py          The news feed and its relevance ranking
  static/            index.html, app.js, styles.css (no build step)
tests/               Engine, analyst and API tests, all offline
odd/tasks/           The feature document used while building this
Dockerfile           The image of the app
docker-compose.yml   The app with its store in a volume
.env.example         The template of the env file
```

---

## Where this goes next

Built simple first, on purpose. The next increments, in order of value:

1. Valuation history per ticker, so you can see the WACC move over time.
2. A WACC × g sensitivity grid, which is where the real insight is.
3. Normalized FCF (3-year average) and a scenario per company.
4. A second provider (SEC filings / financialmodelingprep) to cross-check Yahoo.
