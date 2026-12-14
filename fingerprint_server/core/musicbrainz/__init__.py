"""MusicBrainz verification and lookup interfaces."""

from fingerprint_server.core.musicbrainz.client import MusicBrainzClient
from fingerprint_server.core.musicbrainz.errors import (
    EnrichmentError,
    MetadataNotFound,
    MetadataRecordingUnconfirmed,
    MetadataSearchIncompleteRecordings,
    MetadataSearchUnresolved,
    MissingIdentifierVerification,
    MusicBrainzUnavailable,
    RecordingReviewRequired,
    UnresolvableVerification,
    VerificationPending,
)
from fingerprint_server.core.musicbrainz.matching import _normalized_name, recording_matches
from fingerprint_server.core.musicbrainz.service import MusicBrainzService

__all__ = [
    "EnrichmentError",
    "MetadataNotFound",
    "MetadataRecordingUnconfirmed",
    "MetadataSearchIncompleteRecordings",
    "MetadataSearchUnresolved",
    "MissingIdentifierVerification",
    "MusicBrainzClient",
    "MusicBrainzService",
    "MusicBrainzUnavailable",
    "RecordingReviewRequired",
    "UnresolvableVerification",
    "VerificationPending",
    "_normalized_name",
    "recording_matches",
]
