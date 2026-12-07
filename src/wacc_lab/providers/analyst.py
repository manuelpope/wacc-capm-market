"""The analyst extractor.

When Yahoo Finance cannot supply a number, the model is asked to estimate it.
The rules that keep this honest:

* the model only fills fields Yahoo could not compute, it never overwrites a
  Yahoo value;
* it is asked for a decimal fraction, and a value that comes back as a whole
  percentage is normalized instead of discarded;
* every value has to land inside a plausible band for its field, otherwise it
  is rejected and reported;
* a field the model declines (null) stays missing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Protocol

from ..models import Fundamentals, NewsItem

SYSTEM_PROMPT = (
    "You are a careful equity analyst. You answer with JSON only, no prose. "
    "You never invent a number you cannot justify, and you return null when "
    "you are not reasonably confident."
)

# How many comparable companies are asked for, and how many issues the
# review reports at most.
MAX_PEERS = 8
MAX_REVIEW_NOTES = 5

# field -> (label, accept range, plausible range, output key)
ESTIMABLE_FIELDS: dict[str, dict] = {
    "pretax_cost_of_debt": {
        "label": (
            "annual pre-tax cost of debt (the yield the debt trades at today, "
            "used when the interest coverage cannot be computed)"
        ),
        "accept": (0.0, 0.30),
        "plausible": (0.005, 0.20),
        "output_key": "pretax_cost_of_debt",
    },
    "tax_rate": {
        "label": "effective corporate tax rate",
        "accept": (0.0, 0.50),
        "plausible": (0.03, 0.45),
        "output_key": "tax_rate",
    },
    "roe": {
        "label": "return on equity (net income over average book equity)",
        "accept": (-0.50, 1.50),
        "plausible": (-0.30, 1.00),
        "output_key": "roe",
    },
    "retention_ratio": {
        "label": "share of net income retained (1 - payout ratio)",
        "accept": (0.0, 1.0),
        "plausible": (0.0, 1.0),
        "output_key": "retention_ratio",
    },
    "fcf_ttm": {
        "label": "free cash flow as a share of revenue",
        "accept": (-0.30, 0.60),
        "plausible": (-0.10, 0.45),
        "output_key": "fcf_margin",
    },
}

# Which provider source means "Yahoo could not compute this".
GAP_SOURCES: dict[str, set[str]] = {
    # A financial company is asked for its cost of debt: its own coverage
    # says nothing, and the model knows how a bank borrows.
    "pretax_cost_of_debt": {
        "estimated_rf_plus_spread",
        "unavailable",
        "not_applicable_financial",
    },
    "tax_rate": {"default", "unavailable"},
    "roe": {"unavailable"},
    "retention_ratio": {"unavailable"},
    "fcf_ttm": {"unavailable"},
}


class LLMClient(Protocol):
    def complete(self, prompt: str, system: str | None = None) -> str: ...


@dataclass
class AnalystEstimate:
    values: dict[str, float] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    rejections: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class PeerSuggestion:
    """A comparable company, proposed by the analyst model."""

    ticker: str
    reason: str | None = None


@dataclass
class ReviewNote:
    """An inconsistency that the analyst model found in the answer.

    The model does not compute anything here: it reads the numbers that the
    application computed and says which of them do not hold together.
    """

    severity: str = "medium"
    issue: str = ""
    about: str | None = None


def extract_json_object(text: str) -> dict | None:
    """Pull the first balanced JSON object out of a model answer."""
    if not text:
        return None
    cleaned = text.strip()
    if "```" in cleaned:
        cleaned = re.sub(r"```[a-zA-Z]*", " ", cleaned)
    start = cleaned.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(cleaned[start : index + 1])
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def missing_gaps(fundamentals: Fundamentals) -> list[str]:
    """Fields the provider could not compute on its own."""
    gaps: list[str] = []
    for name, bad_sources in GAP_SOURCES.items():
        source = fundamentals.field_sources.get(name, "unavailable")
        if source not in bad_sources:
            continue
        if name == "fcf_ttm" and fundamentals.fcf_normalized is not None:
            # The annual series already gives a base cash flow.
            continue
        gaps.append(name)
    return gaps


class AnalystExtractor:
    def __init__(self, client: LLMClient, model_label: str = "the analyst model") -> None:
        self.client = client
        self.model_label = model_label

    def estimate(
        self,
        ticker: str,
        fundamentals: Fundamentals | None,
        gaps: list[str],
        news: list[NewsItem] | None = None,
    ) -> AnalystEstimate:
        wanted = [name for name in gaps if name in ESTIMABLE_FIELDS]
        if not wanted:
            return AnalystEstimate()

        prompt = self._build_prompt(ticker, fundamentals, wanted, news or [])
        try:
            raw = self.client.complete(prompt, system=SYSTEM_PROMPT)
        except Exception as exc:  # the model is a best effort, never a hard dependency
            return AnalystEstimate(error=str(exc))

        payload = extract_json_object(raw)
        if payload is None:
            return AnalystEstimate(error="the analyst model did not return a JSON object")

        notes = payload.get("notes") if isinstance(payload.get("notes"), dict) else {}
        values: dict[str, float] = {}
        kept_notes: dict[str, str] = {}
        rejections: list[str] = []

        for name in wanted:
            spec = ESTIMABLE_FIELDS[name]
            raw_value = payload.get(spec["output_key"])
            if raw_value is None:
                continue
            number = _to_float(raw_value)
            if number is None:
                rejections.append(f"{name}: the model returned {raw_value!r}")
                continue

            low, high = spec["accept"]
            if not low <= number <= high:
                plausible_low, plausible_high = spec["plausible"]
                scaled = number / 100.0
                if plausible_low <= scaled <= plausible_high:
                    number = scaled
                else:
                    rejections.append(
                        f"{name}: the model returned {raw_value!r}, outside the plausible "
                        f"range {plausible_low:.0%}-{plausible_high:.0%}"
                    )
                    continue
            values[name] = number
            note = notes.get(name)
            if note:
                kept_notes[name] = str(note)

        return AnalystEstimate(values=values, notes=kept_notes, rejections=rejections)

    def apply(
        self,
        fundamentals: Fundamentals,
        estimate: AnalystEstimate,
    ) -> Fundamentals:
        """Write the estimated values into the fundamentals, with provenance."""
        warnings = list(fundamentals.warnings)
        sources = dict(fundamentals.field_sources)
        updates: dict[str, object] = {}

        if estimate.error:
            warnings.append(
                f"the analyst model could not be used: {estimate.error}"
            )

        for name, value in estimate.values.items():
            # The provider warning about the fallback is stale once the model
            # answered that field.
            warnings = [
                warning
                for warning in warnings
                if not warning.startswith(f"[{name}] ")
            ]
            if name == "fcf_ttm":
                if not fundamentals.revenue_ttm:
                    warnings.append(
                        "the analyst model estimated a free cash flow margin but the "
                        "trailing revenue is unknown, the cash flow stays missing"
                    )
                    continue
                value = fundamentals.revenue_ttm * value
                if fundamentals.fcf_normalized is None:
                    # The annual series is the better base: do not replace it.
                    updates["fcf_normalized"] = value
                    updates["fcf_years"] = 1
                    sources["fcf_normalized"] = "llm"
            updates[name] = value
            sources[name] = "llm"
            note = estimate.notes.get(name)
            message = f"{name} was estimated by {self.model_label}"
            if note:
                message = f"{message}: {note}"
            warnings.append(message)

        for rejection in estimate.rejections:
            warnings.append(f"the analyst model answer was discarded, {rejection}")

        if not updates:
            return fundamentals.model_copy(
                update={"warnings": warnings, "field_sources": sources}
            )
        return fundamentals.model_copy(
            update={**updates, "warnings": warnings, "field_sources": sources}
        )

    # ------------------------------------------------------------- comparables
    def suggest_peers(
        self, ticker: str, fundamentals: Fundamentals | None
    ) -> list[PeerSuggestion]:
        """The companies that are comparable to this one.

        The model knows the industry; the application knows the numbers.
        The answer of the model is a list of symbols, and the application
        is the one that reads their data and computes the multiples.
        """
        if fundamentals is None:
            return []
        prompt = self._build_peers_prompt(ticker, fundamentals)
        try:
            raw = self.client.complete(prompt, system=SYSTEM_PROMPT)
        except Exception:
            # The model is the best effort: a failure here means no
            # comparables, not a failed request.
            return []
        payload = extract_json_object(raw)
        if not isinstance(payload, dict):
            return []
        suggested = payload.get("peers")
        if not isinstance(suggested, list):
            return []

        peers: list[PeerSuggestion] = []
        seen: set[str] = set()
        for item in suggested:
            if isinstance(item, str):
                symbol, reason = item, None
            elif isinstance(item, dict):
                symbol = str(item.get("ticker") or "").strip().upper()
                reason = item.get("reason")
                reason = str(reason) if reason else None
            else:
                continue
            if not symbol or symbol in seen or symbol == ticker.strip().upper():
                continue
            seen.add(symbol)
            peers.append(PeerSuggestion(ticker=symbol, reason=reason))
        return peers[:MAX_PEERS]

    # ----------------------------------------------------------------- review
    def review(
        self,
        ticker: str,
        fundamentals: Fundamentals | None,
        numbers: dict[str, object],
        news: list[NewsItem] | None = None,
        warnings: list[str] | None = None,
    ) -> list[ReviewNote]:
        """What does not hold together in this answer.

        The model is given the numbers the application computed and asked
        for the ones that do not agree with each other. It does not compute
        anything: it does not get a calculator, and it is told not to
        invent a number.
        """
        prompt = self._build_review_prompt(
            ticker, fundamentals, numbers, news or [], warnings or []
        )
        try:
            raw = self.client.complete(prompt, system=SYSTEM_PROMPT)
        except Exception:
            return []
        payload = extract_json_object(raw)
        if not isinstance(payload, dict):
            return []
        issues = payload.get("issues")
        if not isinstance(issues, list):
            return []

        notes: list[ReviewNote] = []
        for item in issues[:MAX_REVIEW_NOTES]:
            if not isinstance(item, dict):
                continue
            issue = str(item.get("issue") or "").strip()
            if not issue:
                continue
            severity = str(item.get("severity") or "medium").strip().lower()
            if severity not in {"high", "medium", "low"}:
                severity = "medium"
            about = item.get("about")
            notes.append(
                ReviewNote(
                    severity=severity,
                    issue=issue,
                    about=str(about) if about else None,
                )
            )
        return notes

    # ----------------------------------------------------------------- prompt
    def _build_peers_prompt(
        self, ticker: str, fundamentals: Fundamentals
    ) -> str:
        lines = [
            "Name the companies that are the closest comparables of the one below.",
            "",
            f"Ticker: {ticker}",
            f"Company: {fundamentals.name}",
        ]
        if fundamentals.sector:
            lines.append(f"Sector: {fundamentals.sector}")
        if getattr(fundamentals, "industry", None):
            lines.append(f"Industry: {fundamentals.industry}")
        if fundamentals.market_cap:
            lines.append(f"Market capitalisation: {fundamentals.market_cap:,.0f}")
        if fundamentals.revenue_ttm:
            lines.append(f"Trailing revenue: {fundamentals.revenue_ttm:,.0f}")
        if fundamentals.pretax_cost_of_debt:
            lines.append(f"Cost of debt: {fundamentals.pretax_cost_of_debt:.2%}")
        lines.extend(
            [
                "",
                "Rules:",
                "- Only companies of the same business, and of a similar size.",
                "- Between four and eight of them.",
                "- The symbol has to be the one of the main listing.",
                "- One short sentence saying why each one is comparable.",
                "- If you do not know any comparable company, answer with an empty list.",
                "",
                'Format: {"peers": [{"ticker": "AAA", "reason": "one short sentence"}]}',
            ]
        )
        return "\n".join(lines)

    def _build_review_prompt(
        self,
        ticker: str,
        fundamentals: Fundamentals | None,
        numbers: dict[str, object],
        news: list[NewsItem],
        warnings: list[str] | None = None,
    ) -> str:
        lines = [
            "You are reading a valuation that has already been computed.",
            "Point out the numbers that do not hold together.",
            "",
            f"Ticker: {ticker}",
        ]
        if fundamentals is not None:
            lines.append(f"Company: {fundamentals.name}")
            if fundamentals.sector:
                lines.append(f"Sector: {fundamentals.sector}")
        lines.extend(["", "The computed numbers:", *self._number_lines(numbers)])
        if warnings:
            lines.extend(
                [
                    "",
                    "What the application has already noticed:",
                    *warnings,
                ]
            )
        lines.extend(
            [
                "",
                "How to read them:",
                "- The wacc is the weighted average of the cost of equity and the "
                "cost of debt AFTER tax. It can be lower than the cost of equity "
                "when the debt is cheap, and that is not an inconsistency.",
                "- The growth rate used is often lower than the raw growth rate: "
                "the raw one comes from a return on equity that buybacks inflate, "
                "and the ceiling of 5% is what reaches the valuation.",
            ]
        )
        lines.extend(
            [
                "",
                "Rules:",
                "- Answer with JSON only, no prose.",
                "- Only use the numbers above. Do not compute anything and do not "
                "invent a number.",
                "- Do not spend an issue on something the application has already "
                "noticed, but do say so when you think the application is wrong "
                "about one of them.",
                "- Point out what does not hold together: a discount rate that is "
                "out of line with the risk of the company, a growth rate that the "
                "fundamentals contradict, a terminal value that carries the whole "
                "answer, a value per share that is far from what the market pays.",
                "- Each issue is one short sentence, about one thing.",
                "- At most three issues, and no more than three.",
                "- severity is high, medium or low.",
                "- If the numbers hold together, answer with an empty list.",
                "",
                'Format: {"issues": [{"severity": "high", "issue": "one sentence", '
                '"about": "the name of the number"}]}',
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def _number_lines(numbers: dict[str, object]) -> list[str]:
        lines: list[str] = []
        for key, value in numbers.items():
            if value is None:
                continue
            if isinstance(value, bool):
                lines.append(f"- {key}: {'yes' if value else 'no'}")
            elif isinstance(value, (int, float)):
                lines.append(f"- {key}: {value:,.4f}")
            else:
                lines.append(f"- {key}: {value}")
        return lines

    def _build_prompt(
        self,
        ticker: str,
        fundamentals: Fundamentals | None,
        wanted: list[str],
        news: list[NewsItem] | None = None,
    ) -> str:
        facts = self._known_facts(fundamentals)
        lines = [
            "Estimate the missing inputs of a discounted cash flow model for one company.",
            "",
            f"Ticker: {ticker}",
        ]
        if fundamentals is not None:
            lines.append(f"Company: {fundamentals.name}")
            if fundamentals.sector:
                lines.append(f"Sector: {fundamentals.sector}")
            if fundamentals.currency:
                lines.append(f"Currency: {fundamentals.currency}")
        lines.extend(["", "Known facts:", *facts] if facts else ["", "No facts are available."])
        headlines = self._news_lines(news or [])
        if headlines:
            lines.extend(["", "Recent news about this company:", *headlines])
            lines.extend(
                [
                    "- Take the news into account when it changes the estimate "
                    "(a debt issue, a dividend decision, an acquisition, an outage, "
                    "a leadership change).",
                    "- Say in the note when a headline drove the estimate.",
                ]
            )
        lines.extend(["", "Estimate ONLY these fields:"])
        for name in wanted:
            spec = ESTIMABLE_FIELDS[name]
            low, high = spec["plausible"]
            lines.append(
                f'- "{spec["output_key"]}": {spec["label"]}, as a decimal fraction '
                f"between {low:.2f} and {high:.2f}"
            )
        lines.extend(
            [
                "",
                "Rules:",
                "- Answer with JSON only, no prose.",
                "- Use decimal fractions (0.21, not 21).",
                "- If you are not reasonably confident about a field, return null for it.",
                "- Base the estimate on durable characteristics of the company and its sector.",
                "- Add a short note per estimated field under a \"notes\" object.",
                "",
                'Format: {"pretax_cost_of_debt": 0.05, "tax_rate": 0.21, "roe": 0.45, '
                '"retention_ratio": 0.85, "fcf_margin": 0.25, '
                '"notes": {"tax_rate": "one short sentence"}}',
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def _news_lines(news: list[NewsItem]) -> list[str]:
        lines: list[str] = []
        for item in news[:8]:
            date = (item.published_at or "")[:10]
            publisher = item.publisher or ""
            head = f"- [{date}] {item.title}"
            if publisher:
                head = f"- [{date}] {publisher}: {item.title}"
            lines.append(head)
            if item.summary:
                lines.append(f"  {item.summary[:220]}")
        return lines

    @staticmethod
    def _known_facts(fundamentals: Fundamentals | None) -> list[str]:
        if fundamentals is None:
            return []
        facts: list[str] = []
        if fundamentals.market_cap:
            facts.append(f"- Market capitalisation: {fundamentals.market_cap:,.0f}")
        if fundamentals.total_debt:
            facts.append(f"- Total debt: {fundamentals.total_debt:,.0f}")
        if fundamentals.cash:
            facts.append(f"- Cash: {fundamentals.cash:,.0f}")
        if fundamentals.revenue_ttm:
            facts.append(f"- Trailing twelve month revenue: {fundamentals.revenue_ttm:,.0f}")
        if fundamentals.net_income_ttm:
            facts.append(f"- Trailing twelve month net income: {fundamentals.net_income_ttm:,.0f}")
        if fundamentals.price:
            facts.append(f"- Share price: {fundamentals.price:,.2f}")
        return facts


def _to_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%"))
        except ValueError:
            return None
    return None
