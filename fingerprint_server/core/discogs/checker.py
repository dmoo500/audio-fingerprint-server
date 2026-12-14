"""Independent verification using the local Discogs index."""

import sqlite3
from pathlib import Path
from typing import Any

from fingerprint_server.core.discogs.index import matches
from fingerprint_server.core.metadata.base import MetadataChecker
from fingerprint_server.shared.async_utils import run_sync


class DiscogsUnavailable(Exception):
    """A local Discogs lookup must be retried later."""


class DiscogsChecker(MetadataChecker):
    """Verify complete metadata against a local Discogs index."""

    name = "Discogs"

    def __init__(self, index: Path) -> None:
        self.index = index

    async def check_fields(self, metadata: dict[str, Any]) -> bool:
        """Confirm the submitted fields against the index."""
        try:
            found = await run_sync(matches, self.index, metadata)
        except (OSError, sqlite3.Error, ValueError) as err:
            raise DiscogsUnavailable("Discogs index unavailable") from err
        return found
