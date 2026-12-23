"""Repository for evaluation datasets and questions."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalDataset, EvalQuestion, EvalResult, EvalRun


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class EvalRepository:
    """Data access helpers for ``eval_datasets`` and ``eval_questions``."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_dataset(self, name: str, version: str) -> EvalDataset | None:
        """Fetch an evaluation dataset by unique (name, version)."""
        stmt = select(EvalDataset).where(
            EvalDataset.name == name,
            EvalDataset.version == version,
        )
        return self._session.scalar(stmt)

    def upsert_dataset(self, dataset: EvalDataset) -> EvalDataset:
        """Insert or update an evaluation dataset row by (name, version)."""
        stmt = mysql_insert(EvalDataset).values(
            id=dataset.id,
            name=dataset.name,
            version=dataset.version,
            source=dataset.source,
            license=dataset.license,
            description=dataset.description,
            n_questions=dataset.n_questions,
        )
        upsert_stmt = stmt.on_duplicate_key_update(
            source=stmt.inserted.source,
            license=stmt.inserted.license,
            description=stmt.inserted.description,
            n_questions=stmt.inserted.n_questions,
        )
        self._session.execute(upsert_stmt)
        self._session.flush()
        stored = self.get_dataset(dataset.name, dataset.version)
        if stored is None:
            raise RuntimeError(f"Failed to reload eval_dataset {dataset.name}@{dataset.version}")
        return stored

    def upsert_questions(self, dataset_id: str, questions: Sequence[EvalQuestion]) -> int:
        """Idempotently upsert evaluation questions keyed by (dataset_id, external_id)."""
        if not questions:
            return 0
        for q in questions:
            stmt = mysql_insert(EvalQuestion).values(
                id=q.id,
                dataset_id=dataset_id,
                external_id=q.external_id,
                split=q.split,
                question=q.question,
                gold_answer=q.gold_answer,
                answer_type=q.answer_type,
                gold_numeric=q.gold_numeric,
                gold_unit=q.gold_unit,
                tolerance_rel=q.tolerance_rel,
                answerable=q.answerable,
                expected_refusal_code=q.expected_refusal_code,
                question_type=q.question_type,
                reasoning_type=q.reasoning_type,
                gold_evidence=q.gold_evidence,
                company_id=q.company_id,
                tags=q.tags,
            )
            upsert_stmt = stmt.on_duplicate_key_update(
                split=stmt.inserted.split,
                question=stmt.inserted.question,
                gold_answer=stmt.inserted.gold_answer,
                answer_type=stmt.inserted.answer_type,
                gold_numeric=stmt.inserted.gold_numeric,
                gold_unit=stmt.inserted.gold_unit,
                tolerance_rel=stmt.inserted.tolerance_rel,
                answerable=stmt.inserted.answerable,
                expected_refusal_code=stmt.inserted.expected_refusal_code,
                question_type=stmt.inserted.question_type,
                reasoning_type=stmt.inserted.reasoning_type,
                gold_evidence=stmt.inserted.gold_evidence,
                company_id=stmt.inserted.company_id,
                tags=stmt.inserted.tags,
            )
            self._session.execute(upsert_stmt)
        self._session.flush()
        return len(questions)

    def count_questions(self, dataset_id: str) -> int:
        """Count questions belonging to a dataset."""
        stmt = (
            select(func.count())
            .select_from(EvalQuestion)
            .where(EvalQuestion.dataset_id == dataset_id)
        )
        return int(self._session.scalar(stmt) or 0)

    def list_questions(self, dataset_id: str, *, split: str | None = None) -> list[EvalQuestion]:
        """List questions for a dataset, optionally filtered by split."""
        stmt = select(EvalQuestion).where(EvalQuestion.dataset_id == dataset_id)
        if split is not None:
            stmt = stmt.where(EvalQuestion.split == split)
        stmt = stmt.order_by(EvalQuestion.external_id.asc())
        return list(self._session.scalars(stmt).all())

    def create_run(self, run: EvalRun) -> EvalRun:
        """Persist a new evaluation run record."""
        self._session.add(run)
        self._session.flush()
        return run

    def get_run(self, run_id: str) -> EvalRun | None:
        """Fetch an evaluation run by ID."""
        return self._session.get(EvalRun, run_id)

    def list_runs(
        self,
        *,
        dataset_id: str | None = None,
        split: str | None = None,
        limit: int = 50,
    ) -> list[EvalRun]:
        """List evaluation runs ordered newest-first."""
        stmt = select(EvalRun)
        if dataset_id is not None:
            stmt = stmt.where(EvalRun.dataset_id == dataset_id)
        if split is not None:
            stmt = stmt.where(EvalRun.split == split)
        stmt = stmt.order_by(EvalRun.started_at.desc()).limit(limit)
        return list(self._session.scalars(stmt).all())

    def find_existing_test_run(
        self,
        *,
        dataset_id: str,
        pipeline_config_id: str,
    ) -> EvalRun | None:
        """Return an existing active or completed test-split run for a config hash."""
        stmt = (
            select(EvalRun)
            .where(
                EvalRun.dataset_id == dataset_id,
                EvalRun.pipeline_config_id == pipeline_config_id,
                EvalRun.split == "test",
                EvalRun.status.in_(("running", "succeeded")),
            )
            .order_by(EvalRun.started_at.desc())
        )
        return self._session.scalars(stmt).first()

    def update_run_status(
        self,
        run_id: str,
        *,
        status: str,
        summary: dict[str, Any] | None = None,
        finished_at: datetime | None = None,
        notes: str | None = None,
    ) -> EvalRun | None:
        """Update status, summary metrics, notes, and completion timestamp on an ``EvalRun``."""
        run = self.get_run(run_id)
        if run is None:
            return None
        run.status = status
        if summary is not None:
            run.summary = summary
        if finished_at is not None:
            run.finished_at = finished_at
        elif status in ("succeeded", "failed", "cancelled"):
            run.finished_at = _utc_now()
        if notes is not None:
            run.notes = notes
        self._session.flush()
        return run

    def upsert_result(self, result: EvalResult) -> EvalResult:
        """Idempotently persist one question's ``EvalResult`` keyed by ``(run_id, question_id)``."""
        stmt = mysql_insert(EvalResult).values(
            id=result.id,
            run_id=result.run_id,
            question_id=result.question_id,
            query_log_id=result.query_log_id,
            predicted_answer=result.predicted_answer,
            answer_status=result.answer_status,
            correctness=result.correctness,
            correctness_method=result.correctness_method,
            retrieval=result.retrieval,
            faithfulness_score=result.faithfulness_score,
            citation_precision=result.citation_precision,
            citation_recall=result.citation_recall,
            refusal_outcome=result.refusal_outcome,
            latency_ms=result.latency_ms,
            cost_usd=result.cost_usd,
            failure_category=result.failure_category,
            judge_raw=result.judge_raw,
            human_label=result.human_label,
        )
        upsert_stmt = stmt.on_duplicate_key_update(
            query_log_id=stmt.inserted.query_log_id,
            predicted_answer=stmt.inserted.predicted_answer,
            answer_status=stmt.inserted.answer_status,
            correctness=stmt.inserted.correctness,
            correctness_method=stmt.inserted.correctness_method,
            retrieval=stmt.inserted.retrieval,
            faithfulness_score=stmt.inserted.faithfulness_score,
            citation_precision=stmt.inserted.citation_precision,
            citation_recall=stmt.inserted.citation_recall,
            refusal_outcome=stmt.inserted.refusal_outcome,
            latency_ms=stmt.inserted.latency_ms,
            cost_usd=stmt.inserted.cost_usd,
            failure_category=stmt.inserted.failure_category,
            judge_raw=stmt.inserted.judge_raw,
            human_label=stmt.inserted.human_label,
        )
        self._session.execute(upsert_stmt)
        self._session.flush()
        stored = self._session.scalar(
            select(EvalResult).where(
                EvalResult.run_id == result.run_id,
                EvalResult.question_id == result.question_id,
            )
        )
        if stored is None:
            raise RuntimeError(
                f"Failed to reload eval_result run={result.run_id} q={result.question_id}"
            )
        return stored

    def list_results(self, run_id: str) -> list[EvalResult]:
        """List all ``EvalResult`` rows for a run ordered deterministically."""
        stmt = (
            select(EvalResult)
            .where(EvalResult.run_id == run_id)
            .order_by(EvalResult.created_at.asc(), EvalResult.question_id.asc())
        )
        return list(self._session.scalars(stmt).all())

    def list_completed_question_ids(
        self,
        run_id: str,
        *,
        include_errors: bool = False,
    ) -> set[str]:
        """Return question IDs completed for ``run_id`` (excluding ``error`` rows by default)."""
        stmt = select(EvalResult.question_id).where(EvalResult.run_id == run_id)
        if not include_errors:
            stmt = stmt.where(
                EvalResult.answer_status.is_not(None),
                EvalResult.answer_status != "error",
            )
        return {str(qid) for qid in self._session.scalars(stmt).all()}

    def update_failure_category(
        self,
        result_id: str,
        *,
        failure_category: str | None,
    ) -> EvalResult | None:
        """Assign or clear a failure taxonomy code (``FC-1``..``FC-11``) on an ``EvalResult``."""
        row = self._session.get(EvalResult, result_id)
        if row is None:
            return None
        row.failure_category = failure_category
        self._session.flush()
        return row
