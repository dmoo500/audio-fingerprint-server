"""Build a local Discogs matching index from a release XML dump."""

import argparse
import logging
from pathlib import Path

from fingerprint_server.core.discogs import build_index


def main() -> None:
    """Build the index and report the number of distinct indexed tracks."""
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump", type=Path, help="Discogs releases.xml.gz dump")
    parser.add_argument("index", type=Path, help="Destination SQLite index")
    arguments = parser.parse_args()
    print(f"Indexed {build_index(arguments.dump, arguments.index)} distinct track matches")


if __name__ == "__main__":
    main()
