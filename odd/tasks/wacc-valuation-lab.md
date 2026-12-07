# WACC + g Valuation Lab

Objective: FastAPI + HTML tool that computes WACC and g for famous Yahoo Finance tickers, persists results in SQLite, and recomputes when missing or stale.
Branch: feature/wacc-valuation-lab | Delivery: ask-on-risk | Test runner: `uv run pytest`

## Specs

S1. "una herramienta de html con fastapi por la cual pueda elegir de los tickers de yahoo finance mas famosos"
    Scope: Curated catalog of ~45 well-known Yahoo Finance tickers (name, sector, country) served by `GET /api/tickers`, plus a free-text ticker field in the UI so any Yahoo ticker can be loaded.
    Acceptance: The UI shows a picker of curated tickers; a free-text ticker that Yahoo does not know returns a clear error, not a crash.
    Checks: `uv run pytest tests/test_api.py -k ticker`

S2. "el calculo de su wacc y su g"
    Scope: WACC = we·Ke + wd·Kd·(1−t) with Ke = Rf + β·ERP. g = ROE × retention ratio by default. Every input is overridable by hand and recomputed on demand.
    Acceptance: Both engines are pure functions with unit tests; the WACC decomposition (Ke, after-tax Kd, weights, WACC) and the g derivation (raw, cap, reason) are returned to the UI.
    Checks: `uv run pytest tests/test_engines.py`

S3. "para la posterior valuacion"
    Scope: A simple FCFF-style DCF (5-year constant-growth projection, Gordon terminal value) that consumes the computed WACC and g, returning EV, equity value, value per share and upside vs. the current price.
    Acceptance: A company with negative FCF or g >= WACC is reported with a warning instead of a silently wrong number.
    Checks: `uv run pytest tests/test_engines.py`

S4. "usa sqlite para persistir , si no esta recalcula"
    Scope: SQLite storage of raw provider snapshots, computed analyses and manual overrides. A request for a ticker that is not stored computes it; a stored-but-stale ticker (TTL, default 24h) is recomputed; `refresh=true` forces recomputation.
    Acceptance: Two consecutive requests for the same ticker hit the provider once; the second response is flagged as served from cache.
    Checks: `uv run pytest tests/test_api.py`

S5. "esta api tiene una interfaz"
    Scope: Single-page HTML/CSS/JS interface served by FastAPI: ticker picker, input panel with overrides, WACC card, g card, valuation card, warnings area, refresh and reset actions.
    Acceptance: The page loads without a build step and performs the full flow from the browser.
    Checks: `uv run pytest tests/test_api.py -k static` + manual browser check

S7. "cuando no este disponible calcular los valores por alguna razon , usar un extractor analista con llm"
    Scope: A local LLM fills the five inputs Yahoo Finance could not compute (pre-tax cost of debt, effective tax rate, ROE, retention ratio, free cash flow margin). It never overwrites a Yahoo value, it never estimates a scale, and an unknown ticker is never handed to the model. Every value it writes is labelled `llm` in `field_sources`, carries a warning and shows an LLM badge in the interface.
    Acceptance: `?use_llm=false` returns the exact Yahoo values; `?use_llm=true` fills only the gaps; a model failure leaves the company untouched.
    Checks: `uv run pytest tests/test_llm.py tests/test_api.py -k analyst`

S11. "sigue intentando"
    Scope: A second review pass over the parts of the code the first one did not cover: the interface script, the edge cases of the engines, the concurrency of the store, and the inputs the user can actually type.
    Acceptance: The known defects of the second pass are fixed and pinned with a test, and the inputs that come from the user or from the network are covered.
    Checks: `uv run pytest -q`

S10. "arregla el punto de fcf normalizado y luego revisa el codigo para no tener bugs"
    Scope: The valuation base becomes the average of the last three fiscal years instead of the trailing twelve months, with both figures shown and a warning when they differ by more than 25%. Then a review pass over the whole code base.
    Acceptance: The base cash flow is the three year average, the trailing figure stays visible, and the review leaves no known defect behind.
    Checks: `uv run pytest -q`

S9. "dale me parece interesante el siguiente paso"
    Scope: The next step proposed at the end of the previous increment: a WACC x g sensitivity grid, so the interface answers how much of the valuation depends on the two assumptions that carry the most weight, instead of showing a single number.
    Acceptance: The grid is centred on the base case, the base cell matches the valuation shown above it, a cell where g is not below the WACC reports no number, and a cell where the spread is under 3% is flagged as fragile.
    Checks: `uv run pytest tests/test_sensitivity.py tests/test_api.py -k sensitivity`

S8. "las unidades deben ser mas legibles cuando son modena , ademas , me gustaria una seccion de noticias reelvantes q se usan para cuando se usa el llm"
    Scope: Every monetary value in the interface is shown with the currency of the ticker, in compact notation (`$136.06B`, `$179.43`), never as a raw number. A "Recent news" section shows the headlines, and those headlines are the context the analyst model reads before estimating.
    Acceptance: The valuation card, the inputs table and the summary show the currency; the news section lists the stories with publisher and date; the prompt contains the headlines; the model is asked to take them into account and to say when a headline drove the estimate.
    Checks: `uv run pytest tests/test_news.py`

S6. "empezamos desde lo simple a lo complejo siempre"
    Scope: v1 ships the whole flow end-to-end (pick → compute → persist → value). Complexity is added by editing existing units, not by replacing them.
    Acceptance: README documents how to run, the methodology, and a "What it cannot do" section.
    Checks: manual readback

S12. "necesito q este proyecte tome mi .env, y agrega en el git ignore el .env, y preparemos el docker compose"
    Scope: The app reads a `.env` file next to it when it starts; the short names of the gateway credentials file (`url`, `model`, `user`, `MMX-API-KEY_VIRTUAL`) are read as aliases of the canonical `WACC_LAB_*` variables; the secret file is ignored by git and kept out of the image; a Dockerfile with a compose file runs the app, the store in a volume and the env file mounted read-only.
    Acceptance: `/api/health` reports the model, the base URL and the env file that were read; a real environment variable wins over the file; the file is never committed and never copied into an image layer; `docker compose up --build` serves the app on the port 8000 with the analyst answering through the gateway.
    Checks: `uv run pytest tests/test_config.py tests/test_deployment.py -q` and a live analysis against the gateway

## Tasks

T1 | S2, S3 | inline | done | f260f57 — engines + unit tests (14 tests, RED observed first)
T2 | S1, S4 | inline | done | f254be6 — SQLite store, catalog (69 tickers), provider, API
T3 | S2, S3, S4 | inline | done | ab1e795 — growth ceiling + minimum WACC-g spread, TV share
T4 | S5 | inline | done | f254be6 + ab1e795 — single-page interface, verified in the browser
T5 | S6 | inline | done | README.md — run instructions, methodology, "What it cannot do" (19 limits)
T6 | S7 | inline | done | analyst extractor: OpenAI-compatible client, range validation, provenance, toggle
T7 | S8 | inline | done | news provider + relevance ranking, prompt context, currency formatting, news card
T8 | S9 | inline | done | sensitivity engine, endpoint, grid card with the colour scale and the fragile marks
T9 | S10 | inline | done | normalization engine, provider series, valuation base, UI rows, bug review
T10 | S11 | inline | done | second review: interface script, engine edge cases, store concurrency, hostile inputs
T11 | S11 | inline | done | third review: unbounded grid parameters, hostile payloads, provider fragility, interface races
T12 | S6 | inline | done | the HTML wiki in docs/, served at /wiki, with tests that keep it honest
T13 | S12 | inline | done | the env file loader and its aliases, the gitignore, the Dockerfile and the compose file
T14 | S11 | inline | done | fourth review: the guards of the input and of the answer, the numbers that leave the range of a float
T15 | S11 | inline | done | fourth review: the request path never gets stuck, the deadline of the model, one flight per ticker
T16 | S10 | inline | done | fourth review: the currency of the accounts, the sign of the capex, the rules of g
T17 | S6 | inline | done | fourth review: the schema of the base, the log, the end to end test
T18 | S10 | inline | done | fifth review: the cost of the debt is the yield at market, not the coupon
T19 | S7 | inline | done | the comparable companies and the review of the answer, by the model
T20 | S6 | inline | done | the wiki page that says why the model holds, and where it does not

## Log

L1 (2026-11-18): "/odd me gustaria tener una herramienta de html con fastapi por la cual pueda elegir de los tickers de yahoo finance mas famosos el calculo de su wacc y su g  para la posterior valuacion , es decir esta api tiene una interfaz y usa sqlite para persistir , si no esta recalcula , empezamos desde lo simple a lo complejo siempre"

L2 (2026-11-18): User decisions collected via questionnaire:
- g method: ROE × retention (sustainable internal growth) + manual override.
- WACC inputs: auto from Yahoo Finance + editable manual overrides.
- Ticker universe: curated catalog (~40) + free-text search.
- UI language: English.

L3 (2026-11-18): Environment probe. Yahoo Finance is reachable through `yfinance` 1.8.0 (info + quarterly statements + `^TNX` = 5.103). Raw `curl` to query1 returns HTTP 429, so every fetch must go through the library. Python 3.13.3, `uv` available, no global `yfinance` → project uses its own `.venv`.

L4 (2026-11-18): Observed data traps, to be handled explicitly:
- `info['returnOnEquity']` = 1.42 for AAPL (buyback-inflated). ROE is recomputed from quarterly net income over average book equity instead, and g is capped.
- `g` must stay strictly below WACC. Raw `ROE × retention` for AAPL-like ROE yields absurd values, so the growth engine caps at a ceiling and then at `WACC − spread`, and reports the reason.
- `^TNX` is quoted in percent (5.103 → 5.103%). Legacy quoting (×10) is normalized defensively.

Route: direct inline. Understanding fitted one bounded read batch; the work units are sequential and interdependent (provider → cache → engines → API → UI), so no Writer trigger applies.

L5 (2026-11-18): Implementation complete on branch `feature/wacc-valuation-lab`. The suite is 30 tests, all green, and it never touches the network (the API tests inject a fake provider).

L6 (2026-11-18): Model correction forced by the real data. The first run priced Apple at $2,190 per share against a $351 quote: with a 10% growth ceiling and a 10.47% WACC the Gordon denominator was 0.47% and the terminal value was 234x FCF. Two policy changes followed, both with tests:
- the perpetual growth ceiling moved from 10% to 5% (a perpetual rate above long-run nominal GDP is not sustainable);
- the minimum WACC-g spread moved from 1.5% to 3%, and it now applies to the final g in every path, not only when g exceeded the WACC.
XOM showed why the second one matters: its beta is genuinely low (0.14 reported, 0.19 computed against the S&P), so the WACC is 5.62% and a 5% g left a 0.62% spread, which put 97% of the EV in the terminal value. After the fix its g is 2.62% and the terminal value share is 87%, with both facts reported as warnings.

L7 (2026-11-18): Data traps found and handled, each with a warning attached: Yahoo's `returnOnEquity` is buyback-inflated (Apple 142%), so ROE is recomputed from trailing net income over average book equity; `^TNX` is quoted in percent but has legacy x10 quoting; an unknown ticker returns `{'trailingPegRatio': None}` instead of an empty dict, so the identity check has to look at `symbol`/`shortName`; companies that pay no dividend (Berkshire Hathaway) have no dividend row at all, which is not the same as zero, and the annual fallback sets retention to 1.0 with an explicit warning.

L8 (2026-11-18): Browser verification of the whole flow on the live server: catalog loaded, NVDA analyzed from the SQLite cache, a manual g override of 2.5% applied and recomputed, then reset back to the automatic value. The reset button did not fire on the first click; the cause was a stale click coordinate after the re-render, not an application defect — the live DELETE endpoint answered 200 and the same click with a fresh ref issued the DELETE.

L9 (2026-11-18): Next step for the user: pick the next increment. The cheapest high-value one is the WACC x g sensitivity grid, because the current output is a single number plus warnings and the sensitivity of the answer to those two inputs is the actual finding.

L10 (2026-11-18): Analyst fallback implemented on top of the existing provider. Design decisions, all pinned by tests:
- the model may fill only what the provider marked as a fallback or as unavailable: `pretax_cost_of_debt`, `tax_rate`, `roe`, `retention_ratio` and the free cash flow *margin*. The cash flow itself is the margin multiplied by the trailing revenue Yahoo reported, so the model never invents a scale;
- the provider now records the provenance of every field (`field_sources`), which is what decides whether a field is a gap;
- a value has to land inside a plausible band for its field; a whole percentage (`21`) is normalized to a fraction (`0.21`) when the fraction is plausible, otherwise the answer is discarded and reported;
- the estimates live in their own table next to the snapshot, so a second request costs nothing and `use_llm=false` ignores them completely;
- a ticker Yahoo does not know is never given to the model, and a Yahoo outage is an error, not an invitation to invent a company.

L11 (2026-11-18): The user corrected the model choice: `qwen3.5:9b-mlx` was already installed locally, and no model should be downloaded. The `qwen3:8b` pull (5.2 GB) that was started in the background was removed with `ollama rm`, and the default is now `qwen3.5:9b-mlx`.

L12 (2026-11-18): Latency finding that made the feature usable. A qwen3.5 request took about four minutes with the model defaults (thinking on, a 262k context). With `reasoning_effort: none` and `options: {num_ctx: 8192, num_predict: 600}` the same extraction takes under one second, so the client sends those parameters and falls back to plainer payloads when a server rejects them. A full analysis with a cold model is now under ten seconds and a cached one is under thirty milliseconds.

L13 (2026-11-18): Oracle exposed a modelling defect while verifying in the browser: its trailing free cash flow is negative (-28.7B), and the model reported a value per share of -210, which is arithmetic rather than valuation. The valuation engine no longer reports a value per share when the base cash flow is not positive, and says why.

L14 (2026-11-18): News section and the analyst context. The Yahoo news feed of a ticker is cached in its own table with a 6 hour TTL, ranked by whether the story names the ticker or the company, and the irrelevant ones are dropped when at least three relevant ones remain. Yahoo mixes market-wide stories into a ticker feed, so without the filter the context for the model was full of noise ("Planes, banks and the NSA all went down in one week"). The headlines, the publisher, the date and a truncated summary go into the prompt, and the model is asked to use them and to name the headline that drove the estimate. In the live run it answered: "recent outage news does not materially alter the cost of existing debt". A news failure never takes the valuation down.

L15 (2026-11-18): The units are now readable: the currency of the ticker is carried through the whole response and the interface shows `$136.06B`, `$3.36T`, `$179.43` instead of `127006000000`. Three bugs were found and fixed on the way, all of them in the new code: the news never reached the builder (the service built the analysis before the news were loaded), the legacy flat news shape read `publisher` instead of `provider`, the relevance ranking had its sign inverted (the least relevant stories came first), and the company name was compared in lower case against an upper case haystack.

L16 (2026-11-18): Sensitivity grid. The axes are the base WACC and the base g plus or minus 2 percentage points in steps of 0.5, which is nine by nine cells. Two kinds of cell are not numbers: a cell where g is not below the WACC has no terminal value and reports `n/a`, and a cell where the spread is under 3% is reported but marked as fragile, because the terminal value dominates it. The grid does not apply the growth ceiling of the base case, because exploring assumptions above the ceiling is the point of a grid; it applies only the mathematical rule. For Apple the grid runs from $100.65 to $698.88 around a base case of $179.43, and the two most optimistic corners are exactly the fragile ones, which is the finding the grid exists to deliver.

L17 (2026-11-18): The grid is what makes the earlier corrections legible. The 5% ceiling and the 3% minimum spread are not visible as numbers in the base case, but the grid shows that the whole optimistic corner of the table lives inside the fragile zone, so a bull case built on a narrow spread is arithmetically large and economically weak.

L18 (2026-11-18): Normalized free cash flow. The base is now the average of the last three fiscal years of the `Free Cash Flow` line of the annual statement, instead of the trailing twelve months. Both are kept: the trailing figure stays visible in the interface, and when the two differ by more than 25% the tool says which way and by how much. The effect is not cosmetic: Apple's base drops from $136.06B to $114.54B and the value per share from $179.43 to $151.53, and Exxon's base drops from $42.96B to $29.26B.

L19 (2026-11-18): Review pass. Ten defects found and fixed, each one pinned with a test:
1. `with sqlite3.connect(...)` does not close the connection, only the transaction: fifteen connections leaked per store call. A session manager now commits and closes.
2. Importing the module created the database file, because the module level app was built at import time and the store created its schema in the constructor. The schema is now created on the first use.
3. A snapshot written by an older version was read as if it were current, and the analysis ran with missing fields. Snapshots carry a schema version and the outdated ones are fetched again.
4. The warning about the normalized cash flow said the opposite of what it meant: it reported the normalized base as "32% above" the trailing figure when it was 32% below.
5. The analyst could replace a computed normalized cash flow with its own estimate when only the trailing figure was missing. It no longer overwrites a base that Yahoo computed.
6. A short ticker matched every headline: "T" (AT&T) appeared in every story. Short symbols now have to appear as a word of their own.
7. The grid hid its own warnings when it had cells, so a company with a negative cash flow showed an empty grid with no explanation.
8. The health endpoint reported the environment configuration instead of the service that was running.
9. The inputs table looked for a provenance key that did not exist, so a cash flow estimated by the model never got its LLM badge.
10. The grid stayed stale after saving or resetting an override, and the provider downloaded the annual cash flow statement twice.

L20 (2026-11-18): The same kind of mistake appeared in the tooling itself twice: two patches did not apply because the anchor text had changed, and both were caught only by running the code afterwards. Every patch in this increment is verified against the real behaviour, not against the diff.

L21 (2026-11-18): Second review pass, on the parts the first one did not cover. Ten more defects fixed:
1. Two XSS holes in the interface: the error message and the grid warning were injected as raw HTML. Both are text now.
2. The "automatic" value of the growth override showed the raw growth (106% for Apple) instead of the growth the model used (5%).
3. A race in the interface: two requests could arrive out of order and the older answer overwrote the newer one.
4. An override typed with a comma decimal was ignored without a word. The interface now says which fields it could not read.
5. Amounts under a thousand were rounded to zero.
6. The axes of the grid were rounded to six decimals, so the base cell was not exactly the valuation shown above it. The rounding is gone.
7. "database is locked" under concurrent requests: the journal mode pragma was executed on every connection and needs an exclusive lock that the busy timeout does not wait for. It is set once, when the schema is created.
8. A trailing figure made of fewer than four quarters was presented as a year. The provider now counts the quarters and says so.
9. The share of the terminal value was computed over a negative enterprise value, where the ratio means nothing.
10. The `analyses` table was written on every request and never read: the snapshot is the cache. The table is gone.

L22 (2026-11-18): One suspicion turned out not to be a defect. Samsung's trailing cash flow looked four times its annual figure, which is the signature of cumulative quarters. The quarterly statements were checked against the annual ones for four companies: the quarters are discrete (Apple's four quarters sum to 478.9 against an annual 478.8), so the trailing figure was right. The gap is real: Samsung's 2026 is a cycle extreme and the three year average includes a negative 2023. The tool says so, and now the warning names the cycle when the difference is extreme.

L23 (2026-11-18): The second pass added the kind of tests that were missing: property tests over the engines with seeded random inputs (the invariants hold for every input: the growth never reaches the discount rate, the value falls when the discount rate rises and rises when growth rises, nothing is ever a NaN, the base cell of the grid is the valuation), hostile inputs against the API (a SQL injection attempt, an empty ticker, a lowercase ticker, eight parallel requests, and parallel reads and writes), and a test for the store that proves the database file is not touched at import.

L24 (2026-11-24): Third review pass, before the first release. Ten defects found and fixed, each one pinned with a test:
1. The grid took its size from two query parameters with no bounds. A negative span built an empty axis and the endpoint died with an index error (a 500), and a large span asked for millions of cells. The span and the step are now bounded in the API and in the engine, and a grid that is still too big is refused with a 422.
2. Python's JSON parser accepts `NaN` and `Infinity` as literals, so an override could carry one. It was accepted, and then every number of the answer was a NaN while the response said 200. The overrides now have to be finite numbers.
3. A malformed story (a publication date that was not a string, a title that was not text) raised a pydantic error that is not a provider error, and it took the whole analysis down. The news are context, not the analysis: a story that cannot be read is now dropped.
4. The model was asked again on every request when it declined to fill a field, because only an answer with values was cached. A refusal is an answer too, and it is now cached with the snapshot. A failure of the model is still not cached, so it is retried.
5. The news were never pruned, so a story Yahoo stopped publishing stayed in the cache for good and could still be shown to the model. The feed is now replaced instead of accumulated.
6. The beta was computed against `returns.iloc[:, 1]`, which assumes the order of the columns of a multi-ticker download. Both series are now picked by name, and a beta that cannot be computed is reported as unavailable instead of being computed against the wrong column.
7. A negative manual growth rate was reported as "the WACC is below the minimum spread", which named the wrong cause. The reason now names the real one.
8. The interface let a late answer overwrite a newer one: the guard was only on the happy path of the analysis, and the overrides and the grid did not take part in it at all. Every request now carries an id.
9. A value per share of exactly zero was rendered as "—", because the code asked whether the number was true instead of whether it was there.
10. The README still said the tool had no WACC × g grid, which it has had for two increments.

The test suite could not be run in this environment (the shell that executes Python was blocked for the whole session), so the changes were verified by reading the code and the arithmetic of each case, not by running it.

L25 (2026-11-24): The documentation was the last thing missing. There is now a wiki in `docs/`: nine pages of plain HTML with no build step, covering the quick start, the methodology, the analyst fallback, the sensitivity grid, the interface, the API, the architecture and the honest list of limits. Two decisions worth recording:
- the navigation is built by `docs/assets/wiki.js` from one list, so every page keeps the same links and only the content is duplicated;
- the pages are served by the application at `/wiki`, and FastAPI keeps `/docs` for its own interactive documentation.
The wiki is part of the repository, so it is tested like the rest of the code: `tests/test_docs.py` parses every page, checks that it is well-formed, that it has a title, a navigation and its assets, and that every local link points at a file that exists. A broken link in the documentation is a small thing, but it is the kind of thing nobody notices for a year. The suite is 140 tests, all green.

L26 (2026-11-25): The app now takes its env file, and the secret in it is kept out of the repository and out of the image. Four decisions worth recording:
- the env file is read with `python-dotenv`, now a direct dependency of the project. A parser of its own was written first, to also understand the `KEY:VALUE` form of the credentials file, and it was dropped when the file was rewritten in the standard form: a library does the reading better than hand-written code does, and there was no reason left to keep the custom one;
- a real environment variable always wins over the file, so an export in the shell overrides it without anyone editing anything;
- the short names of the credentials file are read as aliases of the canonical variables: `url`, `model`, `user` and `MMX-API-KEY_VIRTUAL`. The canonical name always wins. A base URL that carries only a host and a port gets the `/v1` prefix of the OpenAI-compatible API, because the client appends `/chat/completions` to it;
- the env file is mounted read-only into the container and never copied into an image layer. The app reads it with the same code it uses outside a container, so the compose file does not depend on the parser of Docker.

Two things the gateway said that changed the code. `reasoning_effort: "none"` is rejected by a model that always thinks, so the effort became configurable and `omit` leaves the field out of the request. And the account the request is billed to travels as the `user` field of the body, which the OpenAI-compatible API defines.

The suite is 172 tests, all green.

L27 (2026-12-07): Fourth review pass, on the robustness of the product and not on its features. Thirty findings, twenty four of them kept once the ones that only matter on a shared network were set aside: the tool is for local use, so the authentication, the rate limit and the headers of security are not defects here. Four increments, each one with its tests:

1. **No answer breaks any more.** The numbers a user can type are inside a range, so a horizon of a billion years is a 422 and not a 500; a number that is not finite is left out of the answer and reported, instead of coming back as a null that nobody noticed; the store opens a database in a directory that did not exist; the grid is bounded by the size of the reply; and a ticker that is not a Yahoo symbol is refused before it reaches the provider or the prompt of the model.
2. **The server never gets stuck.** The timeout of the model is the deadline of the whole call and not the timeout of each of the three payloads it tries; a failure of the model is remembered for a while instead of being paid again on every request; the requests for the same ticker wait for each other instead of downloading it several times at once; the health endpoint is asynchronous and never waits for the pool the analyses use; the short names of the gateway are read from the env file only, so that a variable called `model` in the shell of the host is not the gateway.
3. **The number is the right one.** The accounts of a company are not always in the currency of its quote: the figures of an American depository receipt are converted with the exchange rate of the day, and when no rate can be found the value per share is not reported at all. The capital expenditure is subtracted whatever sign Yahoo gives it. A discount rate that is not positive is refused. The rules that govern the growth rate are configurable and reported in every answer, and a manual growth rate that contradicts the fundamentals says so. The provider of Yahoo, which had no test at all, now has twelve.
4. **The base keeps up and the flow is tested.** The database carries the version of its schema and is brought forward when it is opened. The overrides and the estimates of the model are validated when they are read. The application says what it does: every request is logged with an identifier and every answer carries the time of each stage. And there is an end to end test, against the real Yahoo Finance and the real model, that walks the whole flow on a database of its own.

The suite is 248 tests, 239 of them offline and 9 of them end to end. The end to end run is the one that matters: it starts the application as it is started in production and walks the flow — pick a ticker, read the analysis, change an input, read the grid, put everything back — against the real data.

L28 (2026-12-07): The user said that what matters most is the rules of the business, and asked whether the debt was an error. It was, and it was bigger than it looked.

**The finding.** The cost of the debt was `interest expense ÷ total debt`, which is the *coupon* the company signed at, not the yield its debt trades at. Measured against the real data of that morning, with the ten-year yield at 5.02%:

| ticker | coupon | coverage | |
|---|---|---|---|
| T (AT&T) | 4.19% | 3.4x | below the risk-free rate |
| VZ | 4.04% | 3.9x | below the risk-free rate |
| DUK | 4.09% | 2.7x | below the risk-free rate |
| MSFT | 5.63% | 56.1x | fine |
| BAC | 14.16% | — | a bank: its debt is deposits |

Three companies with a cost of debt below the risk-free rate: their debt was issued when the rates were between zero and three per cent, and the coupon is not what the market charges today. With the debt at about half the weight, the WACC was understated by 150 basis points for AT&T and Duke and 94 for Verizon, which on a five year model with a terminal value is around a quarter of the valuation.

**The rule.** The synthetic rating: the interest coverage of a company (EBIT over its interest, both of which the provider already reads) decides the rating it would get, and the rating decides the spread it pays over the risk-free rate. The table of spreads is the published one for the companies of the United States, and it lives in the policy with the rest of the rules, so it is configurable and it is reported in every answer. The coupon is not thrown away: it stays as a diagnostic, and the answer warns when the two differ by more than a point, because that is exactly what tells that the debt was issued in another rate environment.

**The bank.** The user decided that a financial company is resolved by the analyst model, as it already is for any other input that cannot be read: the provider reports that its "debt" is deposits, the model estimates the cost of the debt, and the answer carries a loud warning that the capital structure of a bank is not comparable with the one of an industrial company, so the valuation is indicative at best.

**The measurement.** Before and after, with the real provider: AT&T 5.24% → 6.76%, Verizon 4.72% → 5.66%, Duke 5.07% → 6.55%, Microsoft 10.21% → 10.21%. The suite is 308 tests, 297 offline and 11 end to end.

L29 (2026-12-07): The user asked for the kind of thing the model should resolve: the inconsistencies, and a method of multiples over comparable companies. Both are now in.

**The comparable companies.** The model is asked which companies are the closest of this one — it knows the industry, the application does not — and it answers with a list of symbols and a reason for each. The application then reads their data and computes the multiples *itself*: EV/EBITDA, P/E, EV/Sales and P/B. The multiples Yahoo publishes are the multiples of the quote, and for an American depository receipt they are sometimes the ones of another listing: the enterprise value of ASML came back as 28 billion billion. Every multiple is applied on its own and the answer is the median of what they say; when the comparables do not agree with each other, that is said, because a median that none of them has is not a value.

For AT&T the model named Verizon, T-Mobile, Comcast and Deutsche Telekom; for Microsoft, Oracle, Amazon, Alphabet, IBM and SAP. The value by multiples landed at $31 for AT&T against a price of $23.40, and at $460 for Microsoft against a price of $457 — while the discounted cash flow said $75 and $193. That divergence is the finding, not a bug.

**The review.** The model is given the numbers the application computed, with their units, and is asked which of them do not hold together. It does not compute anything and it never changes a number. On AT&T it found that the value of the cash flow was more than double what the market pays and twice what the comparables say, that the terminal value carries 87% of the answer, and that the spread of the rating is too narrow for a company with 3.4 times coverage. On Microsoft it found that the growth rate used is far below the one the fundamentals imply, and it named the EV/Sales as the outlier among the relative valuations.

Two lessons from the implementation. The first version of the review prompt carried the news headlines, and the call took 33 seconds; without them it takes one. The second is that the numbers have to be given *with their units*: the model was told "cost of debt" and complained that the WACC could not be below it, when it was looking at the cost before tax and the WACC uses the one after tax. Both are in the prompt now.

The comparable companies and the review are asked to the model once and kept, so the second request for the same company is instant, and the comparables are read four at a time instead of one after the other. The suite is 322 tests, 309 offline and 13 end to end.

The last change is the review itself: it is given the warnings the application has already produced, so that it does not spend an issue on what has already been said — and, when it thinks the application is wrong about one of them, it says so. The first wording of that instruction made the review come back empty, because the model concluded that everything had been said already. The wording that works asks it to disagree when it thinks it should: on AT&T the review went from repeating the terminal value warning to the two things the application does not know, that the value of the cash flow is more than three times the price, and that the cost of equity looks too low for a company with three and a half times interest coverage.

The end to end run against the real Yahoo Finance and the real model gateway: 13 passed in 798 seconds, thirteen minutes that are the model's, not the application's.
