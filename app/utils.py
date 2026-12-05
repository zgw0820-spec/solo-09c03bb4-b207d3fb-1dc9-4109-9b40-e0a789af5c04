"""Small SHA-256 / filesystem helpers."""
from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_file(path: str | Path, chunk_size: int = 1 << 20) -> str:
    """Return the lowercase hex SHA-256 of a file's full byte stream."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def human_bytes(num: int | float) -> str:
    """Format a byte count as ``1,234,567 B (1.18 MiB)``."""
    num = float(num)
    if num < 1024:
        return f"{int(num):,} B"
    units = ["KiB", "MiB", "GiB", "TiB"]
    value = num / 1024.0
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{num:,.0f} B ({value:.2f} {unit})"
        value /= 1024.0
    return f"{num:,.0f} B"
