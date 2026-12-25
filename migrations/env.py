"""Alembic environment. Runs with the sync psycopg driver as payflow_migrator."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from payflow import models  # noqa: F401  (registers the tables)
from payflow.core.config import get_settings
from payflow.models.base import Base

config = context.config
# Only configure logging for the alembic command line, not when tests call it.
if config.cmd_opts is not None and config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or get_settings().migrator_database_url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
