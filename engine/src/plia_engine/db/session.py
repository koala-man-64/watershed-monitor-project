"""Engine and session construction for PostgreSQL/PostGIS and, in tests, SQLite."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import URL, Engine, create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Export DATABASE_URL pointing at your local "
            "docker-compose PostGIS service (localhost port 55432, database nmwc)."
        )
    return url


def create_db_engine(url: str | URL | None = None, **options: Any) -> Engine:
    """Create an engine for ``url``, defaulting to ``DATABASE_URL``."""
    raw = url if url is not None else get_database_url()
    if isinstance(raw, str) and raw.startswith("postgres://"):
        raw = "postgresql://" + raw.removeprefix("postgres://")
    parsed = make_url(raw)
    if parsed.drivername == "postgresql":
        # The bare scheme would select psycopg2; the installed driver is psycopg 3.
        parsed = parsed.set(drivername="postgresql+psycopg")
    engine = create_engine(parsed, **options)
    if engine.dialect.name == "sqlite":
        # SQLite ignores foreign keys unless each connection opts in.
        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(connection: Any, _record: Any) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Commit when the block succeeds; roll back when it raises."""
    with factory() as session, session.begin():
        yield session
