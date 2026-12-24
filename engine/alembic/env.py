"""Alembic environment. The target is ``DATABASE_URL`` unless a caller passes one in code."""

from __future__ import annotations

from logging.config import fileConfig
from typing import Any

from alembic import context
from plia_engine.db.models import Base
from plia_engine.db.session import create_db_engine, get_database_url

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def include_object(
    _object: Any, _name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Ignore tables that no model defines, such as those PostGIS and its TIGER geocoder add.

    Autogenerate would otherwise propose dropping them. Dropping one of our own tables therefore
    needs a hand-written ``op.drop_table``.
    """
    return not (type_ == "table" and reflected and compare_to is None)


def run_migrations() -> None:
    # An attribute rather than an ini option: ini values treat % in passwords as interpolation.
    url = config.attributes.get("database_url") or get_database_url()
    options: dict[str, Any] = {
        "target_metadata": Base.metadata,
        "include_object": include_object,
        "compare_type": True,
    }
    if context.is_offline_mode():
        context.configure(
            url=url, literal_binds=True, dialect_opts={"paramstyle": "named"}, **options
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = create_db_engine(url)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, **options)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
