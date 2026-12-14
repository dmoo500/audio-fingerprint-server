"""Coordinate independent metadata checkers without hiding conflicts or outages."""

import logging
from typing import Any

import httpx

from fingerprint_server.core.audiodb import AudioDBUnavailable
from fingerprint_server.core.discogs import DiscogsUnavailable
from fingerprint_server.core.metadata.base import MetadataChecker
from fingerprint_server.core.musicbrainz.errors import (
    EnrichmentError,
    MusicBrainzUnavailable,
    UnresolvableVerification,
    VerificationPending,
)

LOGGER = logging.getLogger(__name__)


async def check_metadata(
    checkers: list[MetadataChecker], metadata: dict[str, Any]
) -> MetadataChecker:
    """Return the first independent confirmation or preserve a meaningful failure."""
    unresolved: VerificationPending | None = None
    unavailable: Exception | None = None
    for checker in checkers:
        try:
            confirmed = await checker.check(metadata)
        except VerificationPending as err:
            if unresolved is None:
                unresolved = err
        except UnresolvableVerification as err:
            if unresolved is None:
                unresolved = VerificationPending(str(err))
        except (MusicBrainzUnavailable, DiscogsUnavailable, AudioDBUnavailable) as err:
            LOGGER.warning("%s metadata checker unavailable: %s", checker.name, err)
            if unavailable is None:
                unavailable = err
        except (EnrichmentError, httpx.HTTPError, TimeoutError) as err:
            LOGGER.warning("%s metadata checker failed: %s", checker.name, type(err).__name__)
            if unavailable is None:
                unavailable = err
        else:
            if confirmed:
                return checker
    if unavailable is not None:
        raise unavailable
    if unresolved is not None:
        raise unresolved
    raise VerificationPending("Metadata could not be verified")
