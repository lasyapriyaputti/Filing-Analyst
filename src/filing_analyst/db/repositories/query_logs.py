"""Repository for query_logs persistence and lookup."""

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
