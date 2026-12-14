"""MusicBrainz verification and lookup interfaces."""

from fingerprint_server.musicbrainz.client import MusicBrainzClient
from fingerprint_server.musicbrainz.errors import (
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
from fingerprint_server.musicbrainz.matching import _normalized_name, recording_matches
from fingerprint_server.musicbrainz.service import MusicBrainzService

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
