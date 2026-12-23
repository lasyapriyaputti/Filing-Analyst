"""Resumable, bounded-concurrency evaluation runner with test-split guard and error capture."""

from __future__ import annotations

import ctypes
import os
import platform
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalQuestion, EvalResult, EvalRun, QueryLog
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.db.session import session_scope
from filing_analyst.evaluate.datasets import (
    LoadedEvalDataset,
    LoadedEvalQuestion,
    load_eval_dataset_slice,
)
from filing_analyst.evaluate.judge import CorrectnessJudge, grade_answer
from filing_analyst.evaluate.metrics_answer import (
    CitationInput,
    EvidencePassage,
    FaithfulnessEvaluator,
    compute_citation_precision_recall,
    extract_numeric_quantities,
    grade_numeric_answer,
)
from filing_analyst.evaluate.metrics_refusal import RefusalQuestionInput, evaluate_refusals
from filing_analyst.evaluate.metrics_retrieval import (
    RetrievalQuestionInput,
    candidates_from_retrieved_chunks,
    evaluate_retrieval,
)
from filing_analyst.evaluate.stats import (
    mcnemar_test,
    paired_bootstrap,
    percentile,
    wilson_interval,
)
from filing_analyst.logging import get_logger
from filing_analyst.pipeline.config import PipelineConfigSpec, ensure_pipeline_config_record
from filing_analyst.pipeline.pipeline import PipelineResult

logger = get_logger(__name__)

QuestionRunnerFn = Callable[[LoadedEvalQuestion], PipelineResult]


class TestSplitGuardError(RuntimeError):
    """Raised when attempting an unforced rerun on ``split='test'`` for the same config."""


class _WindowsMemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def capture_hardware_info() -> dict[str, Any]:
    """Capture host OS, CPU, Python, and RAM metadata recorded on each ``EvalRun``."""
    ram_gb: float | None = None
    if os.name == "nt":
        try:
            mem = _WindowsMemoryStatus()
            mem.dwLength = ctypes.sizeof(_WindowsMemoryStatus)
            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is not None and kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
                ram_gb = round(mem.ullTotalPhys / (1024**3), 2)
        except OSError:
            ram_gb = None

    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or None,
        "cpu_count": os.cpu_count(),
        "ram_gb": ram_gb,
        "python_version": platform.python_version(),
    }


@dataclass(frozen=True, slots=True)
class EvalRunOutput:
    """Completed evaluation run identifier, persisted summary, and results."""

    run_id: str
    status: str
    dataset_name: str
    dataset_version: str
    split: str
    config_name: str
    config_hash: str
    resumed: bool
    summary: dict[str, Any]
    results: tuple[EvalResult, ...]


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _evaluate_one_question(
    q: LoadedEvalQuestion,
    *,
    run_id: str,
    question_runner: QuestionRunnerFn,
    correctness_judge: CorrectnessJudge | None,
    faithfulness_evaluator: FaithfulnessEvaluator | None,
) -> EvalResult:
    started = perf_counter()
    try:
        pipe_res = question_runner(q)
        elapsed_int = int(
            round(pipe_res.latency_ms.get("total_ms", (perf_counter() - started) * 1000.0))
        )

        # 1. Retrieval evaluation (at k=5, 10).
        cands = candidates_from_retrieved_chunks(pipe_res.retrieval.chunks)
        ret_summary = evaluate_retrieval(
            [
                RetrievalQuestionInput(
                    question_id=q.question_id,
                    gold_evidence=q.gold_evidence,
                    candidates=cands,
                    excluded=q.excluded,
                    excluded_reason=q.excluded_reason,
                )
            ],
            k_values=(5, 10),
        )
        q_ret = ret_summary.per_question[0]
        retrieval_json: dict[str, Any] = {
            "status": q_ret.status,
            "doc_recall_at_5": q_ret.doc_recall_at_k.get(5),
            "doc_recall_at_10": q_ret.doc_recall_at_k.get(10),
            "page_hit_at_5": q_ret.page_hit_at_k.get(5),
            "page_hit_at_10": q_ret.page_hit_at_k.get(10),
            "page_recall_at_5": q_ret.page_recall_at_k.get(5),
            "page_recall_at_10": q_ret.page_recall_at_k.get(10),
            "reciprocal_rank": q_ret.reciprocal_rank,
            "first_hit_rank": q_ret.first_hit_rank,
            "retrieved_count": len(cands),
        }

        # 2. Refusal outcome classification.
        refusal_summary = evaluate_refusals(
            [
                RefusalQuestionInput(
                    question_id=q.question_id,
                    answerable=q.answerable,
                    answer_status=pipe_res.answer_status,
                    expected_refusal_code=q.expected_refusal_code,
                    actual_refusal_code=pipe_res.refusal_code,
                )
            ]
        )
        refusal_outcome = refusal_summary.per_question[0].outcome

        # 3. Correctness grading (numeric first in code; non-numeric via judge only if enabled).
        correctness = "n/a"
        correctness_method: str | None = None
        judge_raw: dict[str, Any] = {
            "actual_refusal_code": pipe_res.refusal_code,
            "expected_refusal_code": q.expected_refusal_code,
        }

        if q.answerable and pipe_res.answer_status != "error":
            is_numeric = q.answer_type == "numeric" and (
                q.gold_numeric is not None
                or (q.gold_answer is not None and bool(extract_numeric_quantities(q.gold_answer)))
            )
            if is_numeric and q.gold_answer is not None:
                num_grade = grade_numeric_answer(
                    gold_answer=q.gold_answer,
                    system_answer=pipe_res.answer_text,
                    gold_numeric=q.gold_numeric,
                    gold_unit=q.gold_unit,
                    tolerance_rel=(
                        Decimal(str(q.tolerance_rel))
                        if q.tolerance_rel is not None
                        else Decimal("0.005")
                    ),
                    answer_status=pipe_res.answer_status,
                )
                correctness = num_grade.verdict
                correctness_method = "numeric"
                judge_raw["numeric_reason"] = num_grade.reason
            elif correctness_judge is not None and q.gold_answer is not None:
                j_grade = grade_answer(
                    gold_answer=q.gold_answer,
                    system_answer=pipe_res.answer_text,
                    answer_type=q.answer_type,
                    answer_status=pipe_res.answer_status,
                    judge=correctness_judge,
                )
                correctness = j_grade.verdict
                correctness_method = "judge"
                judge_raw["judge_reason"] = j_grade.reason
                judge_raw["judge_confidence"] = j_grade.confidence
            elif pipe_res.answer_status == "refused":
                correctness = "incorrect"
                correctness_method = "numeric" if is_numeric else None
                judge_raw["note"] = "over_refusal_on_answerable_question"
            else:
                judge_raw["note"] = "non_numeric_judge_skipped_uncalibrated_or_offline"

        # 4. Citation precision / recall and optional faithfulness.
        cit_prec_dec: Decimal | None = None
        cit_rec_dec: Decimal | None = None
        if q.answerable and pipe_res.answer_status != "error":
            cit_inputs = [
                CitationInput(
                    chunk_id=cit.chunk_id,
                    doc_name=cit.doc_name,
                    page_start=cit.page_start,
                    page_end=cit.page_end,
                    quote=cit.quote,
                )
                for cit in pipe_res.citations
            ]
            cit_pr = compute_citation_precision_recall(cit_inputs, q.gold_evidence)
            cit_prec_dec = Decimal(str(round(cit_pr.precision, 3)))
            cit_rec_dec = Decimal(str(round(cit_pr.recall, 3)))
        else:
            cit_inputs = []

        faith_dec: Decimal | None = None
        if faithfulness_evaluator is not None and pipe_res.answer_status not in (
            "refused",
            "error",
        ):
            pool = [
                EvidencePassage(
                    chunk_id=ch.chunk_id,
                    doc_name=ch.doc_name,
                    page_start=ch.page_start,
                    page_end=ch.page_end,
                    text=ch.text,
                )
                for ch in pipe_res.retrieval.chunks
            ]
            f_res = faithfulness_evaluator.evaluate(
                answer_text=pipe_res.answer_text,
                citations=cit_inputs,
                evidence_pool=pool,
                gold_evidence=q.gold_evidence,
            )
            faith_dec = Decimal(str(round(f_res.faithfulness_score, 3)))
            judge_raw["faithfulness_claims"] = f_res.total_claims
            judge_raw["uncited_claim_rate"] = f_res.uncited_claim_rate
            judge_raw["quote_validity_rate"] = f_res.quote_check.validity_rate

        cost_val = pipe_res.generation.cost_usd
        return EvalResult(
            id=str(uuid4()),
            run_id=run_id,
            question_id=q.question_id,
            query_log_id=pipe_res.query_log_id,
            predicted_answer=pipe_res.answer_text,
            answer_status=pipe_res.answer_status,
            correctness=correctness,
            correctness_method=correctness_method,
            retrieval=retrieval_json,
            faithfulness_score=faith_dec,
            citation_precision=cit_prec_dec,
            citation_recall=cit_rec_dec,
            refusal_outcome=refusal_outcome,
            latency_ms=elapsed_int,
            cost_usd=cost_val,
            failure_category=None,
            judge_raw=judge_raw,
        )
    except Exception as exc:
        elapsed_int = int(round((perf_counter() - started) * 1000.0))
        logger.warning(
            "eval_question_error",
            run_id=run_id,
            question_id=q.question_id,
            external_id=q.external_id,
            error=str(exc),
        )
        return EvalResult(
            id=str(uuid4()),
            run_id=run_id,
            question_id=q.question_id,
            query_log_id=None,
            predicted_answer=f"ERROR: {exc}",
            answer_status="error",
            correctness="n/a",
            correctness_method=None,
            retrieval=None,
            faithfulness_score=None,
            citation_precision=None,
            citation_recall=None,
            refusal_outcome="n/a",
            latency_ms=elapsed_int,
            cost_usd=None,
            failure_category=None,
            judge_raw={"error": str(exc), "error_type": type(exc).__name__},
        )


def build_run_summary(
    *,
    dataset: LoadedEvalDataset,
    results: Sequence[EvalResult],
    config: PipelineConfigSpec,
    llm_mode: str,
    judge_calibrated: bool,
    judge_model: str | None,
) -> dict[str, Any]:
    """Aggregate retrieval, correctness, citations, refusals, latency, and cost with 95% CIs."""
    q_by_id = {q.question_id: q for q in dataset.questions}
    error_count = sum(1 for r in results if r.answer_status == "error")

    # Retrieval metrics across evaluated answerable questions with gold evidence.
    doc_rec_5_vals: list[float] = []
    page_hit_5_flags: list[bool] = []
    page_hit_10_flags: list[bool] = []
    page_rec_5_vals: list[float] = []
    page_rec_10_vals: list[float] = []
    rr_vals: list[float] = []

    numeric_correct_flags: list[bool] = []
    judge_correct_flags: list[bool] = []
    judge_partial_count = 0
    judge_incorrect_count = 0

    cit_prec_vals: list[float] = []
    cit_rec_vals: list[float] = []
    faith_vals: list[float] = []
    latencies: list[int] = []
    total_cost = Decimal("0")

    refusal_inputs: list[RefusalQuestionInput] = []

    for r in results:
        q = q_by_id.get(r.question_id)
        if r.latency_ms is not None:
            latencies.append(int(r.latency_ms))
        if r.cost_usd is not None:
            total_cost += Decimal(str(r.cost_usd))

        if q is not None:
            raw_meta = r.judge_raw or {}
            refusal_inputs.append(
                RefusalQuestionInput(
                    question_id=q.question_id,
                    answerable=q.answerable,
                    answer_status=r.answer_status or "error",
                    expected_refusal_code=q.expected_refusal_code,
                    actual_refusal_code=(
                        str(raw_meta.get("actual_refusal_code"))
                        if raw_meta.get("actual_refusal_code") is not None
                        else None
                    ),
                )
            )

        if r.retrieval and r.retrieval.get("status") == "evaluated":
            if r.retrieval.get("doc_recall_at_5") is not None:
                doc_rec_5_vals.append(float(r.retrieval["doc_recall_at_5"]))
            if r.retrieval.get("page_hit_at_5") is not None:
                page_hit_5_flags.append(float(r.retrieval["page_hit_at_5"]) >= 0.5)
            if r.retrieval.get("page_hit_at_10") is not None:
                page_hit_10_flags.append(float(r.retrieval["page_hit_at_10"]) >= 0.5)
            if r.retrieval.get("page_recall_at_5") is not None:
                page_rec_5_vals.append(float(r.retrieval["page_recall_at_5"]))
            if r.retrieval.get("page_recall_at_10") is not None:
                page_rec_10_vals.append(float(r.retrieval["page_recall_at_10"]))
            if r.retrieval.get("reciprocal_rank") is not None:
                rr_vals.append(float(r.retrieval["reciprocal_rank"]))

        if r.correctness_method == "numeric" and r.correctness in ("correct", "incorrect"):
            numeric_correct_flags.append(r.correctness == "correct")
        elif r.correctness_method == "judge" and r.correctness in (
            "correct",
            "partial",
            "incorrect",
        ):
            judge_correct_flags.append(r.correctness == "correct")
            if r.correctness == "partial":
                judge_partial_count += 1
            elif r.correctness == "incorrect":
                judge_incorrect_count += 1

        if r.citation_precision is not None:
            cit_prec_vals.append(float(r.citation_precision))
        if r.citation_recall is not None:
            cit_rec_vals.append(float(r.citation_recall))
        if r.faithfulness_score is not None:
            faith_vals.append(float(r.faithfulness_score))

    ref_summary = evaluate_refusals(refusal_inputs)
    page_hit_5_ci = wilson_interval(sum(1 for f in page_hit_5_flags if f), len(page_hit_5_flags))
    page_hit_10_ci = wilson_interval(sum(1 for f in page_hit_10_flags if f), len(page_hit_10_flags))
    numeric_ci = wilson_interval(
        sum(1 for f in numeric_correct_flags if f), len(numeric_correct_flags)
    )
    judge_ci = wilson_interval(sum(1 for f in judge_correct_flags if f), len(judge_correct_flags))
    over_ref_ci = wilson_interval(ref_summary.over_refusal_count, ref_summary.answerable_total)
    corr_ref_ci = wilson_interval(ref_summary.correct_refusal_count, ref_summary.unanswerable_total)
    halluc_ci = wilson_interval(
        ref_summary.hallucinated_answer_count, ref_summary.unanswerable_total
    )
    code_acc_ci = wilson_interval(
        ref_summary.code_exact_match_count, ref_summary.expected_code_total
    )

    p50_ms = percentile(latencies, 50.0)
    p95_ms = percentile(latencies, 95.0)
    mean_ms = (sum(latencies) / len(latencies)) if latencies else 0.0

    # Continuous mean + bootstrap CIs where applicable.
    def _mean_ci(vals: Sequence[float]) -> dict[str, float | int]:
        if not vals:
            return {"point": 0.0, "ci_lower": 0.0, "ci_upper": 0.0, "count": 0}
        boot = paired_bootstrap([0.0] * len(vals), list(vals), n_resamples=2000, seed=42)
        return {
            "point": boot.delta_mean,
            "ci_lower": boot.ci_lower,
            "ci_upper": boot.ci_upper,
            "count": len(vals),
        }

    total_correct_known = sum(1 for f in numeric_correct_flags if f) + (
        sum(1 for f in judge_correct_flags if f) if judge_calibrated else 0
    )
    cost_per_correct = (
        float(total_cost / Decimal(total_correct_known)) if total_correct_known > 0 else None
    )

    return {
        "dataset": f"{dataset.name}@{dataset.version}",
        "split": dataset.split,
        "pipeline_name": config.name,
        "config_hash": config.config_hash,
        "llm_mode": llm_mode,
        "judge_model": judge_model,
        "judge_calibrated": judge_calibrated,
        "uncalibrated_judge_notice": (
            None
            if judge_calibrated
            else "Judge-based correctness is uncalibrated (pending >= 30 human labels / U-04); "
            "do not treat uncalibrated judge numbers as verified."
        ),
        "counts": {
            "dataset_questions": len(dataset.questions),
            "completed": len(results),
            "errors": error_count,
        },
        "retrieval": {
            "doc_recall_at_5": _mean_ci(doc_rec_5_vals),
            "page_hit_at_5": page_hit_5_ci.to_dict(),
            "page_hit_at_10": page_hit_10_ci.to_dict(),
            "page_recall_at_5": _mean_ci(page_rec_5_vals),
            "page_recall_at_10": _mean_ci(page_rec_10_vals),
            "mrr": _mean_ci(rr_vals),
        },
        "correctness": {
            "numeric": numeric_ci.to_dict(),
            "judge": {
                **judge_ci.to_dict(),
                "partial": judge_partial_count,
                "incorrect": judge_incorrect_count,
                "calibrated": judge_calibrated,
            },
        },
        "citations": {
            "precision": _mean_ci(cit_prec_vals),
            "recall": _mean_ci(cit_rec_vals),
            "faithfulness": _mean_ci(faith_vals),
        },
        "refusals": {
            "answerable_total": ref_summary.answerable_total,
            "unanswerable_total": ref_summary.unanswerable_total,
            "true_answer": ref_summary.true_answer_count,
            "over_refusal": ref_summary.over_refusal_count,
            "correct_refusal": ref_summary.correct_refusal_count,
            "hallucinated_answer": ref_summary.hallucinated_answer_count,
            "over_refusal_rate": over_ref_ci.to_dict(),
            "correct_refusal_rate": corr_ref_ci.to_dict(),
            "hallucinated_answer_rate": halluc_ci.to_dict(),
            "code_accuracy": code_acc_ci.to_dict(),
        },
        "latency_ms": {
            "p50": p50_ms,
            "p95": p95_ms,
            "mean": mean_ms,
            "count": len(latencies),
        },
        "cost": {
            "total_usd": float(total_cost),
            "cost_per_correct_usd": cost_per_correct,
        },
    }


def run_evaluation(
    *,
    dataset_name: str,
    dataset_version: str = "v1",
    split: str = "dev",
    config: PipelineConfigSpec,
    question_runner: QuestionRunnerFn,
    llm_mode: str = "replay",
    max_concurrency: int = 1,
    resume_run_id: str | None = None,
    force_test: bool = False,
    correctness_judge: CorrectnessJudge | None = None,
    faithfulness_evaluator: FaithfulnessEvaluator | None = None,
    judge_calibrated: bool = False,
    judge_model: str | None = None,
    notes: str | None = None,
    max_questions: int | None = None,
    session: Session | None = None,
    corpus_manifest_path: Path | None = None,
) -> EvalRunOutput:
    """Execute or resume a bounded-concurrency evaluation run persisted in MySQL."""
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")

    def _init_run(db_session: Session) -> tuple[LoadedEvalDataset, EvalRun, set[str], bool]:
        dataset = load_eval_dataset_slice(
            db_session,
            dataset_name=dataset_name,
            dataset_version=dataset_version,
            split=split,
            include_excluded=False,
            corpus_manifest_path=corpus_manifest_path,
        )
        cfg_row = ensure_pipeline_config_record(db_session, config)
        repo = EvalRepository(db_session)

        if resume_run_id is not None:
            existing_run = repo.get_run(resume_run_id)
            if existing_run is None:
                raise ValueError(f"Cannot resume unknown eval run_id={resume_run_id!r}")
            if existing_run.dataset_id != dataset.dataset_id or existing_run.split != split:
                raise ValueError(
                    f"Run {resume_run_id} belongs to dataset={existing_run.dataset_id} "
                    f"split={existing_run.split}, expected {dataset.dataset_id}/{split}."
                )
            if existing_run.pipeline_config_id != cfg_row.id:
                raise ValueError(
                    f"Run {resume_run_id} uses a different pipeline_config_id; refusing mismatch."
                )
            repo.update_run_status(existing_run.id, status="running")
            completed = repo.list_completed_question_ids(existing_run.id)
            return dataset, existing_run, completed, True

        if split == "test" and not force_test:
            prior = repo.find_existing_test_run(
                dataset_id=dataset.dataset_id,
                pipeline_config_id=cfg_row.id,
            )
            if prior is not None:
                raise TestSplitGuardError(
                    f"Test-split guard: config {config.name!r} ({config.config_hash[:12]}) "
                    f"already has test run {prior.id} (status={prior.status}). "
                    "Do not silently rerun test split; pass --force only for audited reruns."
                )

        run_row = repo.create_run(
            EvalRun(
                id=str(uuid4()),
                dataset_id=dataset.dataset_id,
                split=split,
                pipeline_config_id=cfg_row.id,
                judge_model=judge_model,
                status="running",
                hardware=capture_hardware_info(),
                notes=notes,
            )
        )
        return dataset, run_row, set(), False

    if session is not None:
        dataset, run_row, completed_ids, resumed = _init_run(session)
    else:
        with session_scope() as init_sess:
            dataset, run_row, completed_ids, resumed = _init_run(init_sess)

    run_id = run_row.id
    pending = [q for q in dataset.questions if q.question_id not in completed_ids]
    if max_questions is not None:
        pending = pending[:max_questions]

    logger.info(
        "eval_run_started",
        run_id=run_id,
        dataset=f"{dataset.name}@{dataset.version}",
        split=split,
        resumed=resumed,
        total_questions=len(dataset.questions),
        already_completed=len(completed_ids),
        pending=len(pending),
        max_concurrency=max_concurrency,
        llm_mode=llm_mode,
    )

    if session is not None or max_concurrency == 1:
        for q in pending:
            res_row = _evaluate_one_question(
                q,
                run_id=run_id,
                question_runner=question_runner,
                correctness_judge=correctness_judge,
                faithfulness_evaluator=faithfulness_evaluator,
            )
            if session is not None:
                EvalRepository(session).upsert_result(res_row)
            else:
                with session_scope() as w_sess:
                    EvalRepository(w_sess).upsert_result(res_row)
    else:
        with ThreadPoolExecutor(max_workers=max_concurrency) as pool:
            futures = [
                pool.submit(
                    _evaluate_one_question,
                    q,
                    run_id=run_id,
                    question_runner=question_runner,
                    correctness_judge=correctness_judge,
                    faithfulness_evaluator=faithfulness_evaluator,
                )
                for q in pending
            ]
            for fut in as_completed(futures):
                res_row = fut.result()
                with session_scope() as w_sess:
                    EvalRepository(w_sess).upsert_result(res_row)

    def _compute_final_status(all_results: Sequence[EvalResult]) -> str:
        error_count = sum(1 for r in all_results if r.answer_status == "error")
        if error_count > 0:
            return "failed"
        if len(all_results) < len(dataset.questions):
            # Partial batch (e.g., --max-questions) stays running until remaining items execute.
            return "running"
        return "succeeded"

    def _finalize(db_session: Session) -> tuple[list[EvalResult], dict[str, Any], str]:
        repo = EvalRepository(db_session)
        all_results = repo.list_results(run_id)
        summary = build_run_summary(
            dataset=dataset,
            results=all_results,
            config=config,
            llm_mode=llm_mode,
            judge_calibrated=judge_calibrated,
            judge_model=judge_model,
        )
        final_status = _compute_final_status(all_results)
        repo.update_run_status(
            run_id,
            status=final_status,
            summary=summary,
            finished_at=_utc_now() if final_status in ("succeeded", "failed") else None,
        )
        return all_results, summary, final_status

    if session is not None:
        all_results, summary, final_status = _finalize(session)
    else:
        with session_scope() as fin_sess:
            all_results, summary, final_status = _finalize(fin_sess)

    logger.info(
        "eval_run_complete",
        run_id=run_id,
        status=final_status,
        completed=len(all_results),
        errors=summary["counts"]["errors"],
    )
    return EvalRunOutput(
        run_id=run_id,
        status=final_status,
        dataset_name=dataset.name,
        dataset_version=dataset.version,
        split=dataset.split,
        config_name=config.name,
        config_hash=config.config_hash,
        resumed=resumed,
        summary=summary,
        results=tuple(all_results),
    )


def compare_eval_runs(
    session: Session,
    run_a_id: str,
    run_b_id: str,
    *,
    n_resamples: int = 10_000,
    seed: int = 42,
) -> dict[str, Any]:
    """Compare two runs on the same ``(dataset, split)`` with CIs, McNemar, and flips."""
    repo = EvalRepository(session)
    run_a = repo.get_run(run_a_id)
    run_b = repo.get_run(run_b_id)
    if run_a is None:
        raise ValueError(f"Run A not found: {run_a_id}")
    if run_b is None:
        raise ValueError(f"Run B not found: {run_b_id}")
    if run_a.dataset_id != run_b.dataset_id or run_a.split != run_b.split:
        raise ValueError(
            f"Runs must match dataset and split to compare: "
            f"A=({run_a.dataset_id}, {run_a.split}) vs B=({run_b.dataset_id}, {run_b.split})"
        )

    res_a = {r.question_id: r for r in repo.list_results(run_a_id)}
    res_b = {r.question_id: r for r in repo.list_results(run_b_id)}
    common_ids = sorted(set(res_a) & set(res_b))

    # Build external_id map for readable flip reporting.
    q_map: dict[str, EvalQuestion] = {}
    if common_ids:
        from sqlalchemy import select

        rows = session.scalars(select(EvalQuestion).where(EvalQuestion.id.in_(common_ids))).all()
        q_map = {q.id: q for q in rows}

    metrics_deltas: dict[str, dict[str, Any]] = {}

    # 1. Page Hit@5 and Page Hit@10 paired comparison.
    for key in ("page_hit_at_5", "page_hit_at_10", "doc_recall_at_5", "reciprocal_rank"):
        vals_a: list[float] = []
        vals_b: list[float] = []
        bin_pairs: list[tuple[bool, bool]] = []
        flips_regressed: list[str] = []
        flips_improved: list[str] = []

        for qid in common_ids:
            ra = res_a[qid].retrieval or {}
            rb = res_b[qid].retrieval or {}
            va = ra.get(key)
            vb = rb.get(key)
            if va is None or vb is None:
                continue
            fa, fb = float(va), float(vb)
            vals_a.append(fa)
            vals_b.append(fb)
            if key.startswith("page_hit"):
                ba, bb = fa >= 0.5, fb >= 0.5
                bin_pairs.append((ba, bb))
                ext = q_map[qid].external_id if qid in q_map else qid
                if ba and not bb:
                    flips_regressed.append(ext)
                elif not ba and bb:
                    flips_improved.append(ext)

        boot = paired_bootstrap(vals_a, vals_b, n_resamples=n_resamples, seed=seed)
        entry: dict[str, Any] = boot.to_dict()
        if bin_pairs:
            entry["mcnemar"] = mcnemar_test(bin_pairs).to_dict()
            entry["flipped_improved"] = flips_improved
            entry["flipped_regressed"] = flips_regressed
        metrics_deltas[key] = entry

    # 2. Numeric correctness paired comparison.
    num_a: list[float] = []
    num_b: list[float] = []
    num_pairs: list[tuple[bool, bool]] = []
    num_improved: list[str] = []
    num_regressed: list[str] = []
    for qid in common_ids:
        ra_row, rb_row = res_a[qid], res_b[qid]
        if (
            ra_row.correctness_method == "numeric"
            and rb_row.correctness_method == "numeric"
            and ra_row.correctness in ("correct", "incorrect")
            and rb_row.correctness in ("correct", "incorrect")
        ):
            ba = ra_row.correctness == "correct"
            bb = rb_row.correctness == "correct"
            num_a.append(1.0 if ba else 0.0)
            num_b.append(1.0 if bb else 0.0)
            num_pairs.append((ba, bb))
            ext = q_map[qid].external_id if qid in q_map else qid
            if ba and not bb:
                num_regressed.append(ext)
            elif not ba and bb:
                num_improved.append(ext)

    metrics_deltas["numeric_correctness"] = {
        **paired_bootstrap(num_a, num_b, n_resamples=n_resamples, seed=seed).to_dict(),
        "mcnemar": mcnemar_test(num_pairs).to_dict(),
        "flipped_improved": num_improved,
        "flipped_regressed": num_regressed,
    }

    # 3. Latency comparison (paired bootstrap on delta ms + p95 delta).
    lat_pairs = [
        (float(la), float(lb))
        for qid in common_ids
        if (la := res_a[qid].latency_ms) is not None and (lb := res_b[qid].latency_ms) is not None
    ]
    lat_a = [pair[0] for pair in lat_pairs]
    lat_b = [pair[1] for pair in lat_pairs]
    metrics_deltas["latency_ms"] = {
        **paired_bootstrap(lat_a, lat_b, n_resamples=n_resamples, seed=seed).to_dict(),
        "p95_a": percentile(lat_a, 95.0),
        "p95_b": percentile(lat_b, 95.0),
    }

    # 4. Exact per-question output parity (answer_text, answer_status, citations, refusal_outcome).
    qlog_ids = {
        qlog_id
        for r in (*res_a.values(), *res_b.values())
        if (qlog_id := r.query_log_id) is not None
    }
    citations_by_qlog: dict[str, list[dict[str, Any]]] = {}
    if qlog_ids:
        from sqlalchemy import select as sa_select

        qlog_rows = session.execute(
            sa_select(QueryLog.id, QueryLog.citations).where(QueryLog.id.in_(qlog_ids))
        ).all()
        citations_by_qlog = {str(row[0]): list(row[1] or []) for row in qlog_rows}

    exact_matches = 0
    mismatches: list[dict[str, Any]] = []
    for qid in common_ids:
        ra_row, rb_row = res_a[qid], res_b[qid]
        cits_a = citations_by_qlog.get(ra_row.query_log_id or "", [])
        cits_b = citations_by_qlog.get(rb_row.query_log_id or "", [])
        diff_fields: list[str] = []
        if ra_row.answer_status != rb_row.answer_status:
            diff_fields.append("answer_status")
        if ra_row.predicted_answer != rb_row.predicted_answer:
            diff_fields.append("predicted_answer")
        if cits_a != cits_b:
            diff_fields.append("citations")
        if ra_row.refusal_outcome != rb_row.refusal_outcome:
            diff_fields.append("refusal_outcome")
        if diff_fields:
            ext = q_map[qid].external_id if qid in q_map else qid
            mismatches.append({"external_id": ext, "fields": diff_fields})
        else:
            exact_matches += 1

    return {
        "run_a_id": run_a_id,
        "run_b_id": run_b_id,
        "dataset_id": run_a.dataset_id,
        "split": run_a.split,
        "common_questions": len(common_ids),
        "metrics": metrics_deltas,
        "mcnemar": {
            "page_hit_at_10": metrics_deltas["page_hit_at_10"].get("mcnemar"),
            "numeric_correctness": metrics_deltas["numeric_correctness"].get("mcnemar"),
        },
        "output_parity": {
            "compared_questions": len(common_ids),
            "exact_matches": exact_matches,
            "mismatch_count": len(mismatches),
            "mismatches": mismatches,
        },
        "summary_a": run_a.summary or {},
        "summary_b": run_b.summary or {},
    }


__all__ = [
    "EvalRunOutput",
    "QuestionRunnerFn",
    "TestSplitGuardError",
    "build_run_summary",
    "capture_hardware_info",
    "compare_eval_runs",
    "mcnemar_test",
    "paired_bootstrap",
    "run_evaluation",
    "wilson_interval",
]
