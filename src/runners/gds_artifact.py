"""Helpers for preserving generated GDSII artifacts without overwriting them."""

from __future__ import annotations

import hashlib
from pathlib import Path


def archive_gds(source: Path, destination_dir: Path, stem: str) -> dict[str, str | int] | None:
    """Copy a non-empty GDS file to a unique path and return its manifest.

    Existing artifacts are never modified. A numeric suffix is selected when
    the preferred name already exists, and exclusive creation handles races.
    """
    source = Path(source)
    destination_dir = Path(destination_dir)
    try:
        if not source.is_file() or source.stat().st_size <= 0:
            return None
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    index = 1
    while True:
        suffix = "" if index == 1 else f"_{index}"
        destination = destination_dir / f"{stem}{suffix}.gds"
        try:
            output = destination.open("xb")
        except FileExistsError:
            index += 1
            continue
        except OSError:
            return None

        digest = hashlib.sha256()
        size = 0
        try:
            with source.open("rb") as input_file, output:
                while chunk := input_file.read(1024 * 1024):
                    output.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                output.flush()
            if size == 0:
                destination.unlink(missing_ok=True)
                return None
            return {
                "path": str(destination.resolve()),
                "size_bytes": size,
                "sha256": digest.hexdigest(),
            }
        except OSError:
            if not output.closed:
                output.close()
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                pass
            return None
