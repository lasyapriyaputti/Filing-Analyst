"""Deterministic numeric answer extraction and tolerance-based correctness grading."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from filing_analyst.evaluate.metrics_retrieval import GoldEvidencePage
from filing_analyst.llm.client import LLMClient, LLMMessage

DEFAULT_RELATIVE_TOLERANCE = Decimal("0.005")

_SCALE_MULTIPLIERS: dict[str, Decimal] = {
    "k": Decimal("1000"),
    "thousand": Decimal("1000"),
    "thousands": Decimal("1000"),
    "m": Decimal("1000000"),
    "mn": Decimal("1000000"),
    "mm": Decimal("1000000"),
    "million": Decimal("1000000"),
    "millions": Decimal("1000000"),
    "b": Decimal("1000000000"),
    "bn": Decimal("1000000000"),
    "billion": Decimal("1000000000"),
    "billions": Decimal("1000000000"),
    "t": Decimal("1000000000000"),
    "tn": Decimal("1000000000000"),
    "trillion": Decimal("1000000000000"),
    "trillions": Decimal("1000000000000"),
}

_CURRENCY_TOKENS = {"$", "usd", "dollar", "dollars", "us$"}
_PERCENT_TOKENS = {"%", "percent", "percentage", "pct"}

# Strip inline citations like [3M_2022_10K, p. 45] or (p. 12) and fiscal year tags FY2022.
_CITATION_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_PAGE_REF_RE = re.compile(r"\bpp?\.\s*\d+(?:\s*[-–—]\s*\d+)?", re.IGNORECASE)
_FY_TAG_RE = re.compile(r"\bFY\s*\d{2,4}(?:\s*Q[1-4])?\b|\bQ[1-4]\s*\d{4}\b", re.IGNORECASE)
_APPROX_WORDS_RE = re.compile(
    r"\b(?:approximately|approx\.?|about|roughly|around)\b",
    re.IGNORECASE,
)

_QUANTITY_RE = re.compile(
    r"""
    (?P<open_paren>\()?
    \s*
    (?P<sign>[-+])?
    \s*
    (?P<prefix_currency>US\$|\$|USD)?
    \s*
    (?P<number>\d{1,3}(?:,\d{3})+|\d+)(?P<frac>\.\d+)?
    \s*
    (?P<suffix_unit>%|percent|percentage|pct|bps|basis\s+points|USD|dollars?)?
    \s*
    (?P<scale>
        trillions?|billions?|millions?|thousands?|
        tn\b|bn\b|mn\b|mm\b|k\b|m\b|b\b|t\b
    )?
    \s*
    (?P<post_unit>%|percent|percentage|pct|bps|basis\s+points|USD|dollars?)?
    \s*
    (?P<close_paren>\))?
    """,
    re.IGNORECASE | re.VERBOSE,
)

_REFUSAL_MARKERS = (
    "insufficient evidence",
    "do not contain enough information",
    "does not contain enough information",
    "not disclosed in the provided",
    "cannot be determined from the provided",
    "unable to answer",
)


@dataclass(frozen=True, slots=True)
class ParsedQuantity:
    """Normalized financial numeric quantity parsed from text."""

    raw_text: str
    raw_number: Decimal
    scale_multiplier: Decimal
    normalized_value: Decimal
    decimal_places: int
    unit: str | None  # "USD" | "%" | None
    is_negative: bool


@dataclass(frozen=True, slots=True)
class NumericGradeResult:
    """Outcome of deterministic numeric correctness comparison."""

    verdict: Literal["correct", "incorrect"]
    reason: str
    gold_quantity: ParsedQuantity | None
    matched_quantity: ParsedQuantity | None
    relative_error: Decimal | None


def _clean_text_for_numeric_extraction(text: str) -> str:
    cleaned = _CITATION_BRACKET_RE.sub(" ", text)
    cleaned = _PAGE_REF_RE.sub(" ", cleaned)
    cleaned = _FY_TAG_RE.sub(" ", cleaned)
    cleaned = _APPROX_WORDS_RE.sub(" ", cleaned)
    return cleaned


def _detect_unit(
    prefix_curr: str | None,
    u1: str | None,
    u2: str | None,
) -> tuple[str | None, bool]:
    tokens = [tok.strip().lower() for tok in (prefix_curr, u1, u2) if tok and tok.strip()]
    is_bps = False
    unit: str | None = None
    for tok in tokens:
        if tok in ("bps", "basis points", "basis  points"):
            is_bps = True
            unit = "%"
        elif tok in _PERCENT_TOKENS:
            unit = "%"
        elif tok in _CURRENCY_TOKENS:
            unit = "USD"
    return unit, is_bps


def extract_numeric_quantities(
    text: str,
    *,
    default_unit: str | None = None,
    default_scale: Decimal = Decimal("1"),
) -> list[ParsedQuantity]:
    """Extract formatted financial numeric quantities with sign, scale, unit, and precision."""
    if not text or not text.strip():
        return []

    cleaned = _clean_text_for_numeric_extraction(text)
    quantities: list[ParsedQuantity] = []

    for match in _QUANTITY_RE.finditer(cleaned):
        int_part = match.group("number").replace(",", "")
        frac_part = match.group("frac") or ""
        try:
            coeff = Decimal(f"{int_part}{frac_part}")
        except InvalidOperation:
            continue

        open_paren = bool(match.group("open_paren"))
        close_paren = bool(match.group("close_paren"))
        is_paren_negative = open_paren and close_paren
        sign = match.group("sign")

        signed_coeff = -coeff if sign == "-" or is_paren_negative else coeff

        scale_tok = (match.group("scale") or "").strip().lower()
        unit, is_bps = _detect_unit(
            match.group("prefix_currency"),
            match.group("suffix_unit"),
            match.group("post_unit"),
        )

        # Reject dangling single-letter scale match glued to non-financial context (handled by regex
        # boundaries, except bps conversion below).
        scale_multiplier = _SCALE_MULTIPLIERS.get(scale_tok, Decimal("1"))
        if is_bps:
            # 100 bps = 1% -> convert bps to percentage points to compare uniformly against %.
            scale_multiplier = scale_multiplier * Decimal("0.01")
        elif scale_tok == "" and unit == default_unit and default_scale != Decimal("1"):
            scale_multiplier = default_scale

        if unit is None and default_unit is not None and scale_tok:
            unit = default_unit

        decimal_places = len(frac_part) - 1 if frac_part.startswith(".") else 0
        normalized = signed_coeff * scale_multiplier
        quantities.append(
            ParsedQuantity(
                raw_text=match.group(0).strip(),
                raw_number=signed_coeff,
                scale_multiplier=scale_multiplier,
                normalized_value=normalized,
                decimal_places=decimal_places,
                unit=unit,
                is_negative=normalized < Decimal("0"),
            )
        )

    return quantities


def _signs_compatible(a: Decimal, b: Decimal) -> bool:
    if a == Decimal("0") and b == Decimal("0"):
        return True
    if a == Decimal("0") or b == Decimal("0"):
        # Opposite non-zero vs zero handled cleanly by precision/tolerance checks.
        return True
    return (a > Decimal("0") and b > Decimal("0")) or (a < Decimal("0") and b < Decimal("0"))


def _units_compatible(gold_unit: str | None, cand_unit: str | None) -> bool:
    if gold_unit is None:
        return True
    if gold_unit == "%":
        return cand_unit == "%"
    if gold_unit == "USD":
        return cand_unit in ("USD", None)
    return cand_unit in (gold_unit, None)


def _matches_gold_precision(gold: ParsedQuantity, cand: ParsedQuantity) -> bool:
    if gold.decimal_places < 0:
        return False
    coeff_quantum = Decimal("1").scaleb(-gold.decimal_places)
    scaled_quantum = coeff_quantum * gold.scale_multiplier
    rounded_cand = cand.normalized_value.quantize(scaled_quantum, rounding=ROUND_HALF_UP)
    return rounded_cand == gold.normalized_value


def grade_numeric_answer(
    *,
    gold_answer: str,
    system_answer: str,
    gold_numeric: Decimal | None = None,
    gold_unit: str | None = None,
    tolerance_rel: Decimal = DEFAULT_RELATIVE_TOLERANCE,
    expected_scale: Decimal = Decimal("1"),
    answer_status: str | None = None,
) -> NumericGradeResult:
    """Grade a system answer against a numeric gold value in deterministic code."""
    if answer_status == "refused":
        return NumericGradeResult(
            verdict="incorrect",
            reason="System refused to answer a numeric benchmark question.",
            gold_quantity=None,
            matched_quantity=None,
            relative_error=None,
        )

    lowered_sys = system_answer.strip().lower()
    if not lowered_sys or any(marker in lowered_sys for marker in _REFUSAL_MARKERS):
        return NumericGradeResult(
            verdict="incorrect",
            reason="System response is empty or indicates refusal.",
            gold_quantity=None,
            matched_quantity=None,
            relative_error=None,
        )

    gold_quantities = extract_numeric_quantities(
        gold_answer,
        default_unit=gold_unit,
        default_scale=expected_scale,
    )
    if gold_quantities:
        gold_qty = gold_quantities[0]
        if (
            gold_numeric is not None
            and gold_qty.raw_number == gold_numeric
            and gold_unit is not None
        ):
            gold_qty = ParsedQuantity(
                raw_text=gold_qty.raw_text,
                raw_number=gold_qty.raw_number,
                scale_multiplier=gold_qty.scale_multiplier,
                normalized_value=gold_qty.normalized_value,
                decimal_places=gold_qty.decimal_places,
                unit=gold_unit,
                is_negative=gold_qty.is_negative,
            )
    elif gold_numeric is not None:
        tuple_exp = gold_numeric.as_tuple().exponent
        dec_places = -int(tuple_exp) if isinstance(tuple_exp, int) and tuple_exp < 0 else 0
        scaled_val = gold_numeric * expected_scale
        gold_qty = ParsedQuantity(
            raw_text=str(gold_numeric),
            raw_number=gold_numeric,
            scale_multiplier=expected_scale,
            normalized_value=scaled_val,
            decimal_places=dec_places,
            unit=gold_unit,
            is_negative=scaled_val < Decimal("0"),
        )
    else:
        return NumericGradeResult(
            verdict="incorrect",
            reason=f"Could not extract gold numeric quantity from {gold_answer!r}.",
            gold_quantity=None,
            matched_quantity=None,
            relative_error=None,
        )

    sys_quantities = extract_numeric_quantities(system_answer)
    if not sys_quantities:
        return NumericGradeResult(
            verdict="incorrect",
            reason="No numeric quantity found in system answer.",
            gold_quantity=gold_qty,
            matched_quantity=None,
            relative_error=None,
        )

    best_rel_error: Decimal | None = None
    failure_reasons: list[str] = []

    for cand in sys_quantities:
        if not _units_compatible(gold_qty.unit, cand.unit):
            failure_reasons.append(f"unit mismatch ({cand.unit!r} vs {gold_qty.unit!r})")
            continue
        if not _signs_compatible(gold_qty.normalized_value, cand.normalized_value):
            failure_reasons.append(f"sign mismatch ({cand.raw_text!r} vs {gold_qty.raw_text!r})")
            continue

        if gold_qty.normalized_value == Decimal("0"):
            if _matches_gold_precision(gold_qty, cand):
                return NumericGradeResult(
                    verdict="correct",
                    reason="Matched zero gold value within gold precision.",
                    gold_quantity=gold_qty,
                    matched_quantity=cand,
                    relative_error=Decimal("0"),
                )
            failure_reasons.append(f"non-zero mismatch against 0 ({cand.raw_text!r})")
            continue

        rel_err = abs(cand.normalized_value - gold_qty.normalized_value) / abs(
            gold_qty.normalized_value
        )
        if best_rel_error is None or rel_err < best_rel_error:
            best_rel_error = rel_err

        if rel_err <= tolerance_rel:
            return NumericGradeResult(
                verdict="correct",
                reason=f"Matched within relative tolerance ({rel_err:.6f} <= {tolerance_rel}).",
                gold_quantity=gold_qty,
                matched_quantity=cand,
                relative_error=rel_err,
            )

        if _matches_gold_precision(gold_qty, cand):
            return NumericGradeResult(
                verdict="correct",
                reason=(
                    f"Matched at gold rounding precision "
                    f"({gold_qty.decimal_places} decimal places)."
                ),
                gold_quantity=gold_qty,
                matched_quantity=cand,
                relative_error=rel_err,
            )

        failure_reasons.append(
            f"value mismatch ({cand.normalized_value} vs {gold_qty.normalized_value}, "
            f"rel_err={rel_err:.6f})"
        )

    reason_summary = (
        "; ".join(failure_reasons) if failure_reasons else "No matching numeric quantity."
    )
    return NumericGradeResult(
        verdict="incorrect",
        reason=reason_summary,
        gold_quantity=gold_qty,
        matched_quantity=None,
        relative_error=best_rel_error,
    )


DEFAULT_FAITHFULNESS_PROMPT_PATH = Path("prompts/judge/faithfulness_v1.md")

ClaimVerdict = Literal["supported", "unsupported", "contradicted"]
_DASH_TRANSLATION = str.maketrans(
    {
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


@dataclass(frozen=True, slots=True)
class EvidencePassage:
    """Single source passage available for citation resolution and entailment checks."""

    chunk_id: str
    doc_name: str
    text: str
    page_start: int | None = None
    page_end: int | None = None

    def covers_page_range(
        self,
        doc_name: str,
        page_start: int | None,
        page_end: int | None,
    ) -> bool:
        """Return whether this passage matches ``doc_name`` and overlaps the cited page range."""
        if self.doc_name != doc_name:
            return False
        if page_start is None or self.page_start is None:
            return True
        c_end = page_end if page_end is not None else page_start
        p_end = self.page_end if self.page_end is not None else self.page_start
        return self.page_start <= c_end and page_start <= p_end


@dataclass(frozen=True, slots=True)
class CitationInput:
    """Citation attached to a generated answer."""

    chunk_id: str | None
    doc_name: str
    page_start: int | None = None
    page_end: int | None = None
    quote: str | None = None


@dataclass(frozen=True, slots=True)
class CalculationTrace:
    """Recorded Decimal calculation referenced by a derived claim (Appendix A.7)."""

    calc_id: str
    operation: Literal["add", "sub", "mul", "div", "pct_change", "ratio", "margin", "sum"]
    operands: tuple[Decimal, ...]
    reported_result: Decimal
    input_evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class QuoteCheckItem:
    """Verification outcome for one non-empty citation quote."""

    chunk_id: str | None
    doc_name: str
    quote: str
    valid: bool
    reason: str


@dataclass(frozen=True, slots=True)
class QuoteCheckResult:
    """Aggregate quote validity check across an answer's citations."""

    total_quotes: int
    valid_quotes: int
    invalid_quotes: tuple[QuoteCheckItem, ...]
    validity_rate: float


@dataclass(frozen=True, slots=True)
class CitationPrecisionRecallResult:
    """Citation precision and recall measured against gold evidence pages."""

    total_citations: int
    matching_citations: int
    gold_evidence_count: int
    matched_gold_count: int
    precision: float
    recall: float


class JudgedClaimSchema(BaseModel):
    """Single atomic claim emitted by the Appendix A.7 faithfulness prompt."""

    text: str
    verdict: ClaimVerdict
    evidence_ids: list[str] = Field(default_factory=list)
    calculation_id: str | None = None
    reason: str = ""


class FaithfulnessJudgeSchema(BaseModel):
    """Structured output returned by the Appendix A.7 faithfulness judge."""

    claims: list[JudgedClaimSchema] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class EvaluatedClaim:
    """Post-checked claim verdict with strict citation and calculation guards."""

    text: str
    verdict: ClaimVerdict
    evidence_ids: tuple[str, ...]
    is_cited: bool
    calculation_id: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class FaithfulnessEvalResult:
    """Complete faithfulness and citation evaluation for one system response."""

    claims: tuple[EvaluatedClaim, ...]
    total_claims: int
    supported_claims: int
    unsupported_claims: int
    contradicted_claims: int
    uncited_claims: int
    faithfulness_score: float
    uncited_claim_rate: float
    quote_check: QuoteCheckResult
    citation_precision: float
    citation_recall: float
    cited_evidence_ids: tuple[str, ...]


def normalize_for_quote_match(text: str) -> str:
    """Normalize text for verbatim quote checks (NFKC, dashes, quotes, pipes, whitespace)."""
    normalized = unicodedata.normalize("NFKC", text).translate(_DASH_TRANSLATION)
    normalized = normalized.replace("|", " ").casefold()
    return re.sub(r"\s+", " ", normalized).strip()


def select_cited_evidence(
    citations: Sequence[CitationInput],
    evidence_pool: Sequence[EvidencePassage],
) -> dict[str, EvidencePassage]:
    """Extract ONLY passages explicitly referenced by ``citations`` (never uncited docs)."""
    by_id = {ev.chunk_id: ev for ev in evidence_pool}
    selected: dict[str, EvidencePassage] = {}
    for cit in citations:
        if cit.chunk_id:
            passage = by_id.get(cit.chunk_id)
            if passage is not None:
                selected[passage.chunk_id] = passage
            continue
        for ev in evidence_pool:
            if ev.covers_page_range(cit.doc_name, cit.page_start, cit.page_end):
                selected[ev.chunk_id] = ev
    return selected


def check_quote_validity(
    citations: Sequence[CitationInput],
    cited_evidence_by_id: Mapping[str, EvidencePassage],
) -> QuoteCheckResult:
    """Verify each citation's quote against ONLY its referenced cited passage."""
    items: list[QuoteCheckItem] = []
    valid_count = 0

    for cit in citations:
        if cit.quote is None or not cit.quote.strip():
            continue
        norm_quote = normalize_for_quote_match(cit.quote)
        if not norm_quote:
            continue

        passage: EvidencePassage | None = None
        if cit.chunk_id:
            passage = cited_evidence_by_id.get(cit.chunk_id)
        if passage is None:
            items.append(
                QuoteCheckItem(
                    chunk_id=cit.chunk_id,
                    doc_name=cit.doc_name,
                    quote=cit.quote,
                    valid=False,
                    reason="Cited chunk is missing from cited evidence.",
                )
            )
            continue

        if norm_quote in normalize_for_quote_match(passage.text):
            valid_count += 1
            items.append(
                QuoteCheckItem(
                    chunk_id=cit.chunk_id,
                    doc_name=cit.doc_name,
                    quote=cit.quote,
                    valid=True,
                    reason="Exact normalized quote match in cited passage.",
                )
            )
        else:
            items.append(
                QuoteCheckItem(
                    chunk_id=cit.chunk_id,
                    doc_name=cit.doc_name,
                    quote=cit.quote,
                    valid=False,
                    reason="Quote text not found in cited passage.",
                )
            )

    invalid_items = tuple(item for item in items if not item.valid)
    total = len(items)
    validity_rate = (valid_count / total) if total > 0 else 1.0
    return QuoteCheckResult(
        total_quotes=total,
        valid_quotes=valid_count,
        invalid_quotes=invalid_items,
        validity_rate=validity_rate,
    )


def _citation_covers_gold(cit: CitationInput, gold: GoldEvidencePage) -> bool:
    if cit.doc_name != gold.doc_name:
        return False
    if gold.page is None:
        return True
    if cit.page_start is None:
        return False
    end_page = cit.page_end if cit.page_end is not None else cit.page_start
    if end_page < cit.page_start:
        return False
    return cit.page_start <= gold.page <= end_page


def compute_citation_precision_recall(
    citations: Sequence[CitationInput],
    gold_evidence: Sequence[GoldEvidencePage],
) -> CitationPrecisionRecallResult:
    """Compute citation precision and recall against gold evidence pages."""
    deduped: list[CitationInput] = []
    seen_cits: set[tuple[str | None, str, int | None, int | None]] = set()
    for cit in citations:
        key = (cit.chunk_id, cit.doc_name, cit.page_start, cit.page_end)
        if key not in seen_cits:
            seen_cits.add(key)
            deduped.append(cit)

    unique_gold: list[GoldEvidencePage] = []
    seen_gold: set[tuple[str, int | None]] = set()
    for ev in gold_evidence:
        g_key = (ev.doc_name, ev.page)
        if ev.doc_name and g_key not in seen_gold:
            seen_gold.add(g_key)
            unique_gold.append(ev)

    if not unique_gold:
        precision = 1.0 if not deduped else 0.0
        return CitationPrecisionRecallResult(
            total_citations=len(deduped),
            matching_citations=0,
            gold_evidence_count=0,
            matched_gold_count=0,
            precision=precision,
            recall=1.0,
        )

    if not deduped:
        return CitationPrecisionRecallResult(
            total_citations=0,
            matching_citations=0,
            gold_evidence_count=len(unique_gold),
            matched_gold_count=0,
            precision=0.0,
            recall=0.0,
        )

    matching_citations = sum(
        1 for cit in deduped if any(_citation_covers_gold(cit, g) for g in unique_gold)
    )
    matched_gold = sum(
        1 for g in unique_gold if any(_citation_covers_gold(cit, g) for cit in deduped)
    )

    return CitationPrecisionRecallResult(
        total_citations=len(deduped),
        matching_citations=matching_citations,
        gold_evidence_count=len(unique_gold),
        matched_gold_count=matched_gold,
        precision=matching_citations / len(deduped),
        recall=matched_gold / len(unique_gold),
    )


def verify_calculation_reproduces(
    calc: CalculationTrace,
    cited_evidence_ids: set[str],
) -> tuple[bool, bool, Decimal | None, str]:
    """Verify calculation input grounding and exact ``Decimal`` reproduction.

    Returns ``(inputs_grounded, arithmetic_matches, computed_value, reason)``.
    """
    if not calc.input_evidence_ids or any(
        eid not in cited_evidence_ids for eid in calc.input_evidence_ids
    ):
        return (
            False,
            False,
            None,
            "Calculation inputs are missing or not anchored in cited evidence.",
        )

    ops = calc.operands
    try:
        if calc.operation in ("add", "sum"):
            if len(ops) < 1:
                return True, False, None, "Sum requires at least 1 operand."
            computed = sum(ops, Decimal("0"))
        elif calc.operation == "sub":
            if len(ops) != 2:
                return True, False, None, "Subtraction requires 2 operands."
            computed = ops[0] - ops[1]
        elif calc.operation == "mul":
            if len(ops) < 2:
                return True, False, None, "Multiplication requires at least 2 operands."
            computed = Decimal("1")
            for val in ops:
                computed *= val
        elif calc.operation == "div":
            if len(ops) != 2 or ops[1] == Decimal("0"):
                return True, False, None, "Division requires 2 operands with non-zero divisor."
            computed = ops[0] / ops[1]
        elif calc.operation == "pct_change":
            if len(ops) != 2 or ops[0] == Decimal("0"):
                return True, False, None, "pct_change requires (base, current) with base != 0."
            computed = (ops[1] - ops[0]) / abs(ops[0])
        elif calc.operation == "ratio":
            if len(ops) != 2 or ops[1] == Decimal("0"):
                return True, False, None, "ratio requires (numerator, denominator) with denom != 0."
            computed = ops[0] / ops[1]
        elif calc.operation == "margin":
            if len(ops) != 2 or ops[1] == Decimal("0"):
                return True, False, None, "margin requires (profit, revenue) with revenue != 0."
            computed = ops[0] / ops[1]
        else:
            return True, False, None, f"Unsupported calculation operation: {calc.operation!r}"
    except (InvalidOperation, ArithmeticError) as exc:
        return True, False, None, f"Decimal calculation error: {exc}"

    exp = calc.reported_result.as_tuple().exponent
    dec_places = -int(exp) if isinstance(exp, int) and exp < 0 else 0
    quantum = Decimal("1").scaleb(-dec_places)
    if computed.quantize(quantum, rounding=ROUND_HALF_UP) == calc.reported_result:
        return True, True, computed, "Decimal calculation reproduces reported result."
    if calc.reported_result != Decimal("0"):
        rel_diff = abs(computed - calc.reported_result) / abs(calc.reported_result)
        if rel_diff <= DEFAULT_RELATIVE_TOLERANCE:
            return True, True, computed, "Decimal calculation matches within 0.5% tolerance."

    return (
        True,
        False,
        computed,
        f"Calculation mismatch: computed {computed} vs reported {calc.reported_result}.",
    )


def build_faithfulness_messages(
    *,
    answer_text: str,
    cited_evidence: Sequence[EvidencePassage],
    calculations: Sequence[CalculationTrace] = (),
    system_prompt: str,
) -> list[LLMMessage]:
    """Build Appendix A.7 faithfulness judge messages using ONLY cited evidence."""
    if cited_evidence:
        evidence_blocks = "\n\n".join(
            f'<evidence evidence_id="{ev.chunk_id}" doc_name="{ev.doc_name}" '
            f'page_start="{ev.page_start or ""}" page_end="{ev.page_end or ""}">'
            f"\n{ev.text}\n</evidence>"
            for ev in cited_evidence
        )
    else:
        evidence_blocks = "(no cited evidence provided)"

    if calculations:
        calc_lines = [
            f"- {c.calc_id}: {c.operation}({', '.join(str(x) for x in c.operands)}) = "
            f"{c.reported_result} [inputs={list(c.input_evidence_ids)}]"
            for c in calculations
        ]
        calc_block = "\n".join(calc_lines)
    else:
        calc_block = "(none)"

    user_content = (
        f"CITED EVIDENCE:\n{evidence_blocks}\n\n"
        f"CALCULATIONS:\n{calc_block}\n\n"
        f"ANSWER:\n{answer_text.strip()}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]


class FaithfulnessEvaluator:
    """Evaluates claim faithfulness, calculation reproduction, quotes, and citations."""

    def __init__(
        self,
        llm_client: LLMClient,
        *,
        model: str = "openai/gpt-oss-120b",
        prompt_path: Path = DEFAULT_FAITHFULNESS_PROMPT_PATH,
        temperature: float = 0.0,
        max_tokens: int = 1024,
    ) -> None:
        if not prompt_path.is_file():
            raise FileNotFoundError(f"Faithfulness prompt file does not exist: {prompt_path}")
        self._llm_client = llm_client
        self._model = model
        self._system_prompt = prompt_path.read_text(encoding="utf-8").strip()
        self._temperature = temperature
        self._max_tokens = max_tokens

    def evaluate(
        self,
        *,
        answer_text: str,
        citations: Sequence[CitationInput],
        evidence_pool: Sequence[EvidencePassage],
        gold_evidence: Sequence[GoldEvidencePage] = (),
        calculations: Sequence[CalculationTrace] = (),
    ) -> FaithfulnessEvalResult:
        """Decompose ``answer_text`` and grade claims strictly against cited passages."""
        cited_map = select_cited_evidence(citations, evidence_pool)
        cited_ids = set(cited_map)
        cited_passages = list(cited_map.values())

        quote_result = check_quote_validity(citations, cited_map)
        cit_pr = compute_citation_precision_recall(citations, gold_evidence)

        cleaned_answer = answer_text.strip()
        if not cleaned_answer:
            return FaithfulnessEvalResult(
                claims=(),
                total_claims=0,
                supported_claims=0,
                unsupported_claims=0,
                contradicted_claims=0,
                uncited_claims=0,
                faithfulness_score=1.0,
                uncited_claim_rate=0.0,
                quote_check=quote_result,
                citation_precision=cit_pr.precision,
                citation_recall=cit_pr.recall,
                cited_evidence_ids=tuple(sorted(cited_ids)),
            )

        messages = build_faithfulness_messages(
            answer_text=cleaned_answer,
            cited_evidence=cited_passages,
            calculations=calculations,
            system_prompt=self._system_prompt,
        )
        response = self._llm_client.complete(
            messages=messages,
            model=self._model,
            schema=FaithfulnessJudgeSchema,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
        )
        parsed = response.parsed
        if parsed is None:
            parsed = FaithfulnessJudgeSchema.model_validate_json(response.text)

        calcs_by_id = {c.calc_id: c for c in calculations}
        evaluated_claims: list[EvaluatedClaim] = []

        for raw_claim in parsed.claims:
            valid_ev_ids = tuple(eid for eid in raw_claim.evidence_ids if eid in cited_ids)
            is_cited = len(valid_ev_ids) > 0
            verdict: ClaimVerdict = raw_claim.verdict
            reason = raw_claim.reason.strip()

            calc_trace = (
                calcs_by_id.get(raw_claim.calculation_id) if raw_claim.calculation_id else None
            )
            if calc_trace is not None:
                inputs_ok, arith_ok, _, calc_reason = verify_calculation_reproduces(
                    calc_trace,
                    cited_ids,
                )
                is_cited = is_cited or inputs_ok
                if not inputs_ok:
                    verdict = "unsupported"
                    reason = calc_reason
                elif not arith_ok:
                    verdict = "contradicted"
                    reason = calc_reason
            elif verdict == "supported" and not is_cited:
                # Never treat an ungrounded or missing citation as supported proof.
                verdict = "unsupported"
                reason = "Claim has no valid citation in cited evidence."

            evaluated_claims.append(
                EvaluatedClaim(
                    text=raw_claim.text.strip(),
                    verdict=verdict,
                    evidence_ids=valid_ev_ids,
                    is_cited=is_cited,
                    calculation_id=raw_claim.calculation_id,
                    reason=reason,
                )
            )

        total = len(evaluated_claims)
        supported = sum(1 for c in evaluated_claims if c.verdict == "supported")
        unsupported = sum(1 for c in evaluated_claims if c.verdict == "unsupported")
        contradicted = sum(1 for c in evaluated_claims if c.verdict == "contradicted")
        uncited = sum(1 for c in evaluated_claims if not c.is_cited)

        faithfulness_score = (supported / total) if total > 0 else 1.0
        uncited_rate = (uncited / total) if total > 0 else 0.0

        return FaithfulnessEvalResult(
            claims=tuple(evaluated_claims),
            total_claims=total,
            supported_claims=supported,
            unsupported_claims=unsupported,
            contradicted_claims=contradicted,
            uncited_claims=uncited,
            faithfulness_score=faithfulness_score,
            uncited_claim_rate=uncited_rate,
            quote_check=quote_result,
            citation_precision=cit_pr.precision,
            citation_recall=cit_pr.recall,
            cited_evidence_ids=tuple(sorted(cited_ids)),
        )
