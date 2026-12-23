"""SQLAlchemy engine and session lifecycle helpers."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from filing_analyst.settings import get_settings


@lru_cache(maxsize=8)
def _cached_engine(
    dsn: str,
    isolation_level: str | None,
    echo: bool,
) -> Engine:
    kwargs: dict[str, object] = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
        "pool_size": 10,
        "max_overflow": 20,
        "echo": echo,
    }
    if isolation_level is not None:
        kwargs["isolation_level"] = isolation_level
    return create_engine(dsn, **kwargs)


def create_db_engine(
    database_url: str | None = None,
    *,
    isolation_level: str | None = None,
    echo: bool = False,
) -> Engine:
    """Create or reuse a pooled SQLAlchemy engine for MySQL 8.4 (PyMySQL)."""
    dsn = database_url
    if dsn is None:
        settings = get_settings()
        if settings.database_url is None:
            raise RuntimeError(
                "FA_DATABASE_URL is not configured; set it in .env or pass database_url."
            )
        dsn = settings.database_url.get_secret_value()

    return _cached_engine(dsn, isolation_level, echo)


def create_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    """Build a sessionmaker bound to the provided or default engine."""
    bound_engine = engine if engine is not None else create_db_engine()
    return sessionmaker(bind=bound_engine, expire_on_commit=False, autoflush=False)


@contextmanager
def session_scope(factory: sessionmaker[Session] | None = None) -> Iterator[Session]:
    """Provide a transactional SQLAlchemy Session scope."""
    session_factory = factory if factory is not None else create_session_factory()
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
