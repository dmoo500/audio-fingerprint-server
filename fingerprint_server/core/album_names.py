"""Conservative album-name variants for metadata lookups."""

import re

_EDITION = (
    r"single|ep|deluxe(?:\s+edition)?|expanded\s+edition|"
    r"bonus\s+tracks?\s+(?:edition|version)|"
    r"(?:\d+(?:st|nd|rd|th)\s+)?anniversary\s+edition|"
    r"(?:\d{4}\s+)?remastered(?:\s+\d{4})?"
)
_SUFFIX = re.compile(
    rf"(?:\s+-\s+(?P<dash>{_EDITION})|"
    rf"\s*\(\s*(?P<round>{_EDITION})\s*\)|"
    rf"\s*\[\s*(?P<square>{_EDITION})\s*\])\s*$",
    re.IGNORECASE,
)


def album_lookup_names(album: str) -> tuple[str, ...]:
    """Return the original album name and, where applicable, its unadorned lookup name."""
    base = album.strip()
    format_removed = False
    while match := _SUFFIX.search(base):
        suffix = match.group("dash") or match.group("round") or match.group("square")
        assert suffix is not None
        if suffix.casefold() in {"single", "ep"}:
            if format_removed:
                break
            format_removed = True
        stripped = base[: match.start()].rstrip()
        if not any(char.isalnum() for char in stripped):
            break
        base = stripped
    return (album,) if base == album.strip() else (album, base)
