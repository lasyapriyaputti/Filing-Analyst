"""Repository for evaluation datasets and questions."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalDataset, EvalQuestion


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
