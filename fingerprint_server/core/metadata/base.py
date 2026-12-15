"""Interface shared by metadata verification sources."""

from abc import ABC, abstractmethod
from copy import deepcopy
from typing import Any, Literal
from uuid import UUID

from fingerprint_server.core.schemas import has_metadata_value

type MetadataField = Literal[
    "title",
    "artists",
    "album",
    "duration",
    "isrc",
    "recording_mbid",
    "release_mbid",
    "release_group_mbid",
    "album_barcode",
    "disc_number",
    "track_number",
]


class MissingRequiredMetadata(Exception):
    """The submitted document cannot satisfy the common checker requirements."""


class MetadataChecker(ABC):
    """Verify metadata against one source."""

    name: str
    required_fields: tuple[MetadataField, ...] = ("title", "artists", "album", "duration")
    optional_fields: frozenset[MetadataField] = frozenset()
    confirms_recording_mbid = False

    @classmethod
    def missing_required_fields(cls, metadata: dict[str, Any]) -> tuple[MetadataField, ...]:
        """Return the common required fields missing from the submitted metadata."""
        return tuple(
            field for field in cls.required_fields if not has_metadata_value(metadata.get(field))
        )

    async def check(self, metadata: dict[str, Any]) -> bool:
        """Return whether this source confirms the submitted metadata."""
        if self.missing_required_fields(metadata):
            return False
        allowed = set(self.required_fields) | self.optional_fields
        source_metadata: dict[str, Any] = deepcopy(
            {field: value for field, value in metadata.items() if field in allowed}
        )
        return await self.check_fields(source_metadata)

    def optional_fields_match(self, metadata: dict[str, Any], candidate: dict[str, Any]) -> bool:
        """Compare supported optional identifiers when both sides provide them."""
        for field in self.optional_fields:
            submitted, found = metadata.get(field), candidate.get(field)
            if not has_metadata_value(submitted) or not has_metadata_value(found):
                continue
            if not isinstance(submitted, str) or not isinstance(found, str):
                return False
            if field.endswith("_mbid"):
                try:
                    if UUID(submitted) != UUID(found):
                        return False
                except ValueError:
                    return False
            elif submitted.casefold() != found.casefold():
                return False
        return True

    @abstractmethod
    async def check_fields(self, metadata: dict[str, Any]) -> bool:
        """Check all required fields and supported optional fields against this source."""
