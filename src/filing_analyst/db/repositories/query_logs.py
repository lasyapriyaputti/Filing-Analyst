"""Repository for query_logs persistence and lookup."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.db.models import QueryLog


class QueryLogRepository:
    """Data access helpers for ``query_logs``."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create(self, query_log: QueryLog) -> QueryLog:
        """Persist a query trace row."""
        self._session.add(query_log)
        self._session.flush()
        return query_log

    def log_query(
        self,
        *,
        question: str,
        answer_status: str,
        source: str = "cli",
        request_id: str | None = None,
        retrieval_trace: dict[str, Any] | None = None,
        refusal_code: str | None = None,
        answer_text: str | None = None,
        citations: list[dict[str, Any]] | None = None,
        latency_ms: dict[str, Any] | None = None,
        token_usage: dict[str, Any] | None = None,
        cost_usd: Decimal | None = None,
        model_ids: dict[str, Any] | None = None,
        prompt_versions: dict[str, Any] | None = None,
        pipeline_config_id: str | None = None,
    ) -> QueryLog:
        """Build and persist a structured ``QueryLog`` execution trace."""
        row = QueryLog(
            id=str(uuid4()),
            request_id=request_id,
            source=source,
            question=question,
            retrieval_trace=retrieval_trace,
            answer_status=answer_status,
            refusal_code=refusal_code,
            answer_text=answer_text,
            citations=citations,
            latency_ms=latency_ms,
            token_usage=token_usage,
            cost_usd=cost_usd,
            model_ids=model_ids,
            prompt_versions=prompt_versions,
            pipeline_config_id=pipeline_config_id,
        )
        return self.create(row)

    def get_by_id(self, query_log_id: str) -> QueryLog | None:
        """Fetch a query log by primary key."""
        return self._session.get(QueryLog, query_log_id)

    def list_recent(self, *, limit: int = 50, user_id: str | None = None) -> list[QueryLog]:
        """Return recent query logs ordered newest-first."""
        stmt = select(QueryLog)
        if user_id is not None:
            stmt = stmt.where(QueryLog.user_id == user_id)
        stmt = stmt.order_by(QueryLog.created_at.desc()).limit(limit)
        return list(self._session.scalars(stmt).all())
