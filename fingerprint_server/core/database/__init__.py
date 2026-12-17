"""SQLite/PostgreSQL storage selection without silent backend fallback."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.settings import Settings

if TYPE_CHECKING:
    from fingerprint_server.core.database.postgres import PostgresStore

type Storage = Store | PostgresStore


def create_store(settings: Settings) -> Storage:
    """Create the configured backend without opening or migrating storage."""
    if settings.database_backend == "postgres":
        try:
            from fingerprint_server.core.database.postgres import PostgresStore
        except ModuleNotFoundError as err:
            if err.name != "psycopg":
                raise
            raise RuntimeError(
                "PostgreSQL requires installation with the [postgres] extra"
            ) from err

        return PostgresStore(settings)
    return Store(
        settings.database,
        settings.metadata_verification_enabled,
        settings.housekeeping_enabled,
        settings.pending_max_rechecks,
        settings.pending_recheck_days,
        settings.background_recheck_queue_window,
        document_cache_mib=settings.sqlite_document_cache_mib,
    )
