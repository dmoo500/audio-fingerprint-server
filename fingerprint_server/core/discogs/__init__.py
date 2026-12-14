"""Discogs metadata verification and indexing."""

from fingerprint_server.core.discogs.checker import DiscogsChecker, DiscogsUnavailable
from fingerprint_server.core.discogs.index import _validate_index, build_index, matches

__all__ = [
    "DiscogsChecker",
    "DiscogsUnavailable",
    "_validate_index",
    "build_index",
    "matches",
]
