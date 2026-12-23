"""Correctness LLM judge (Appendix A.6) and human-calibration agreement/kappa tools."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from filing_analyst.evaluate.metrics_answer import (
    DEFAULT_RELATIVE_TOLERANCE,
    extract_numeric_quantities,
    grade_numeric_answer,
)
from filing_analyst.llm.client import LLMClient, LLMMessage, TokenUsage

DEFAULT_CORRECTNESS_PROMPT_PATH = Path("prompts/judge/correctness_v1.md")
MIN_CALIBRATION_ITEMS = 30
TARGET_CALIBRATION_KAPPA = 0.7

JudgeVerdict = Literal["correct", "partial", "incorrect"]
JUDGE_VERDICTS: tuple[JudgeVerdict, ...] = ("correct", "partial", "incorrect")


class CalibrationError(ValueError):
    """Raised when calibration inputs are missing, malformed, or below minimum count."""


class CorrectnessJudgeOutput(BaseModel):
    """Structured output returned by the Appendix A.6 correctness judge prompt."""

    verdict: JudgeVerdict
    reason: str
    confidence: float = Field(ge=0.0, le=1.0)


@dataclass(frozen=True, slots=True)
class JudgeGradeResult:
    """Result returned by either deterministic numeric grading or the correctness LLM judge."""

    verdict: JudgeVerdict
    reason: str
    confidence: float
    method: Literal["numeric", "judge"]
    model: str | None = None
    usage: TokenUsage = TokenUsage(input_tokens=0, output_tokens=0)
    cost_usd: Decimal | None = Decimal("0")
    cached: bool = False
    cache_key: str | None = None


@dataclass(frozen=True, slots=True)
class CalibrationSampleItem:
    """Single item exported for human annotation or imported for kappa computation."""

    item_id: str
    question: str
    gold_answer: str
    system_answer: str
    judge_verdict: JudgeVerdict
    judge_reason: str
    judge_confidence: float
    human_label: JudgeVerdict | None = None
    disagreement_hint: bool = False
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize sample item to JSON-compatible dictionary."""
        return {
            "item_id": self.item_id,
            "question": self.question,
            "gold_answer": self.gold_answer,
            "system_answer": self.system_answer,
            "judge_verdict": self.judge_verdict,
            "judge_reason": self.judge_reason,
            "judge_confidence": self.judge_confidence,
            "human_label": self.human_label,
            "disagreement_hint": self.disagreement_hint,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Inter-annotator agreement and Cohen's kappa summary for judge calibration."""

    total_items: int
    agreement_count: int
    disagreement_count: int
    percent_agreement: float
    expected_agreement: float
    cohens_kappa: float
    confusion_matrix: dict[str, dict[str, int]]
    passes_min_items: bool
    passes_kappa_target: bool


def load_prompt_text(prompt_path: Path = DEFAULT_CORRECTNESS_PROMPT_PATH) -> str:
    """Load a versioned Markdown prompt file from ``prompts/``."""
    if not prompt_path.is_file():
        raise FileNotFoundError(f"Judge prompt file does not exist: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8").strip()


def build_correctness_judge_messages(
    *,
    gold_answer: str,
    system_answer: str,
    system_prompt: str,
) -> list[LLMMessage]:
    """Construct correctness judge messages using ONLY ``GOLD`` and ``SYSTEM ANSWER``."""
    user_prompt = f"GOLD:\n{gold_answer.strip()}\n\nSYSTEM ANSWER:\n{system_answer.strip()}"
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


class CorrectnessJudge:
    """LLM-as-judge grading ``SYSTEM ANSWER`` against ``GOLD`` per Appendix A.6."""

    def __init__(
        self,
        llm_client: LLMClient,
        *,
        model: str = "openai/gpt-oss-120b",
        prompt_path: Path = DEFAULT_CORRECTNESS_PROMPT_PATH,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> None:
        self._llm_client = llm_client
        self._model = model
        self._prompt_path = prompt_path
        self._system_prompt = load_prompt_text(prompt_path)
        self._temperature = temperature
        self._max_tokens = max_tokens

    def grade(self, *, gold_answer: str, system_answer: str) -> JudgeGradeResult:
        """Compare ``system_answer`` against ``gold_answer`` without reading citations."""
        cleaned_sys = system_answer.strip()
        if not cleaned_sys:
            return JudgeGradeResult(
                verdict="incorrect",
                reason="System answer is empty.",
                confidence=1.0,
                method="judge",
                model=self._model,
            )

        messages = build_correctness_judge_messages(
            gold_answer=gold_answer,
            system_answer=cleaned_sys,
            system_prompt=self._system_prompt,
        )
        response = self._llm_client.complete(
            messages=messages,
            model=self._model,
            schema=CorrectnessJudgeOutput,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
        )
        parsed = response.parsed
        if parsed is None:
            parsed = CorrectnessJudgeOutput.model_validate_json(response.text)

        return JudgeGradeResult(
            verdict=parsed.verdict,
            reason=parsed.reason.strip(),
            confidence=float(parsed.confidence),
            method="judge",
            model=response.model,
            usage=response.usage,
            cost_usd=response.cost_usd,
            cached=response.cached,
            cache_key=response.cache_key,
        )


def grade_answer(
    *,
    gold_answer: str,
    system_answer: str,
    answer_type: str = "text",
    gold_numeric: Decimal | None = None,
    gold_unit: str | None = None,
    tolerance_rel: Decimal = DEFAULT_RELATIVE_TOLERANCE,
    expected_scale: Decimal = Decimal("1"),
    answer_status: str | None = None,
    judge: CorrectnessJudge | None = None,
) -> JudgeGradeResult:
    """Grade numeric answers in code first; delegate non-numeric answers to ``judge``."""
    is_numeric = answer_type == "numeric" and (
        gold_numeric is not None or bool(extract_numeric_quantities(gold_answer))
    )
    if is_numeric:
        numeric_res = grade_numeric_answer(
            gold_answer=gold_answer,
            system_answer=system_answer,
            gold_numeric=gold_numeric,
            gold_unit=gold_unit,
            tolerance_rel=tolerance_rel,
            expected_scale=expected_scale,
            answer_status=answer_status,
        )
        return JudgeGradeResult(
            verdict=numeric_res.verdict,
            reason=numeric_res.reason,
            confidence=1.0,
            method="numeric",
        )

    if answer_status == "refused":
        return JudgeGradeResult(
            verdict="incorrect",
            reason="System refused to answer an answerable evaluation question.",
            confidence=1.0,
            method="judge",
        )

    if judge is None:
        raise ValueError("CorrectnessJudge is required to grade non-numeric answers.")
    return judge.grade(gold_answer=gold_answer, system_answer=system_answer)


def _deterministic_rank(item_id: str, seed: int) -> str:
    return hashlib.sha256(f"{seed}:{item_id}".encode()).hexdigest()


def sample_for_calibration(
    items: Sequence[CalibrationSampleItem],
    *,
    sample_size: int = MIN_CALIBRATION_ITEMS,
    min_disagreement_target: int = 10,
    seed: int = 42,
) -> list[CalibrationSampleItem]:
    """Deterministically select items for human annotation, prioritizing disagreements."""
    if sample_size < 1:
        raise ValueError(f"sample_size must be >= 1, got {sample_size}")
    if not items:
        return []

    disagreements = sorted(
        (it for it in items if it.disagreement_hint or it.judge_verdict == "partial"),
        key=lambda it: _deterministic_rank(it.item_id, seed),
    )
    agreements = sorted(
        (it for it in items if not (it.disagreement_hint or it.judge_verdict == "partial")),
        key=lambda it: _deterministic_rank(it.item_id, seed),
    )

    chosen: list[CalibrationSampleItem] = []
    chosen_ids: set[str] = set()

    for it in disagreements[: min(sample_size, min_disagreement_target)]:
        if it.item_id not in chosen_ids:
            chosen.append(it)
            chosen_ids.add(it.item_id)

    for it in [*agreements, *disagreements]:
        if len(chosen) >= sample_size:
            break
        if it.item_id not in chosen_ids:
            chosen.append(it)
            chosen_ids.add(it.item_id)

    return chosen[:sample_size]


def export_calibration_jsonl(
    samples: Sequence[CalibrationSampleItem],
    output_path: Path,
) -> Path:
    """Write calibration sample items to JSONL ready for human annotation."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(item.to_dict(), ensure_ascii=False) for item in samples]
    output_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    return output_path


def _parse_verdict(raw: object, *, field_name: str, item_id: str) -> JudgeVerdict:
    cleaned = str(raw).strip().lower() if raw is not None else ""
    if cleaned == "correct":
        return "correct"
    if cleaned == "partial":
        return "partial"
    if cleaned == "incorrect":
        return "incorrect"
    raise CalibrationError(
        f"Invalid {field_name}={raw!r} for item {item_id!r}; expected {JUDGE_VERDICTS}."
    )


def import_human_labels_jsonl(
    input_path: Path,
    *,
    require_min_items: bool = True,
) -> list[CalibrationSampleItem]:
    """Load human-annotated calibration JSONL and validate verdicts."""
    if not input_path.is_file():
        raise FileNotFoundError(f"Calibration JSONL file does not exist: {input_path}")

    labelled: list[CalibrationSampleItem] = []
    lines = input_path.read_text(encoding="utf-8").splitlines()
    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CalibrationError(
                f"Invalid JSON on line {line_no} of {input_path}: {exc}"
            ) from exc
        if not isinstance(row, dict):
            raise CalibrationError(f"Expected JSON object on line {line_no} of {input_path}.")

        item_id = str(row.get("item_id") or f"line_{line_no}")
        raw_human = row.get("human_label")
        if raw_human is None or (isinstance(raw_human, str) and not raw_human.strip()):
            continue

        judge_verdict = _parse_verdict(
            row.get("judge_verdict"),
            field_name="judge_verdict",
            item_id=item_id,
        )
        human_label = _parse_verdict(
            raw_human,
            field_name="human_label",
            item_id=item_id,
        )
        labelled.append(
            CalibrationSampleItem(
                item_id=item_id,
                question=str(row.get("question") or ""),
                gold_answer=str(row.get("gold_answer") or ""),
                system_answer=str(row.get("system_answer") or ""),
                judge_verdict=judge_verdict,
                judge_reason=str(row.get("judge_reason") or ""),
                judge_confidence=float(row.get("judge_confidence") or 0.0),
                human_label=human_label,
                disagreement_hint=bool(row.get("disagreement_hint", False)),
                notes=str(row.get("notes") or ""),
            )
        )

    if require_min_items and len(labelled) < MIN_CALIBRATION_ITEMS:
        raise CalibrationError(
            f"Found only {len(labelled)} human-labelled items in {input_path}; "
            f"at least {MIN_CALIBRATION_ITEMS} human-labelled items are required before "
            "reporting calibrated judge metrics."
        )
    return labelled


def compute_calibration_metrics(
    items: Sequence[CalibrationSampleItem],
    *,
    require_min_items: bool = True,
    target_kappa: float = TARGET_CALIBRATION_KAPPA,
) -> CalibrationReport:
    """Compute raw agreement, confusion matrix, and Cohen's kappa between judge and human."""
    labelled = [it for it in items if it.human_label is not None]
    n = len(labelled)
    if n == 0:
        raise CalibrationError("No human-labelled items supplied for calibration.")
    if require_min_items and n < MIN_CALIBRATION_ITEMS:
        raise CalibrationError(
            f"Received {n} human-labelled items; at least {MIN_CALIBRATION_ITEMS} are required "
            "for judge calibration."
        )

    matrix: dict[str, dict[str, int]] = {j: {h: 0 for h in JUDGE_VERDICTS} for j in JUDGE_VERDICTS}
    judge_counts: dict[str, int] = dict.fromkeys(JUDGE_VERDICTS, 0)
    human_counts: dict[str, int] = dict.fromkeys(JUDGE_VERDICTS, 0)
    agreement_count = 0

    for item in labelled:
        h = item.human_label
        if h is None:
            continue
        j = item.judge_verdict
        matrix[j][h] += 1
        judge_counts[j] += 1
        human_counts[h] += 1
        if j == h:
            agreement_count += 1

    percent_agreement = agreement_count / n
    expected_agreement = sum((judge_counts[v] / n) * (human_counts[v] / n) for v in JUDGE_VERDICTS)

    if expected_agreement >= 1.0:
        cohens_kappa = 1.0 if percent_agreement >= 1.0 else 0.0
    else:
        cohens_kappa = (percent_agreement - expected_agreement) / (1.0 - expected_agreement)

    passes_min = n >= MIN_CALIBRATION_ITEMS
    return CalibrationReport(
        total_items=n,
        agreement_count=agreement_count,
        disagreement_count=n - agreement_count,
        percent_agreement=percent_agreement,
        expected_agreement=expected_agreement,
        cohens_kappa=cohens_kappa,
        confusion_matrix=matrix,
        passes_min_items=passes_min,
        passes_kappa_target=passes_min and cohens_kappa >= target_kappa,
    )
