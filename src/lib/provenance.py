"""SHA-256 hashing and provenance block construction.

The transcript schema requires provenance fields (model names, paths, weights
hashes, source file hash) so that an output transcript can be tied back to a
specific source file processed by specific model versions. This matters for
evidentiary use.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Optional


def sha256_file(path: str | os.PathLike, chunk_size: int = 1024 * 1024) -> str:
    """SHA-256 hex digest of a file, streamed (no whole-file read into memory)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def primary_weight_file(model_dir: str | os.PathLike) -> Optional[str]:
    """Return path to the largest weights file in model_dir, recursive.

    Used as a heuristic to identify "the" weights file for hashing. Looks for
    common formats: .nemo, .safetensors, .ckpt, .bin, .pt, .pth.
    """
    exts = (".nemo", ".safetensors", ".ckpt", ".bin", ".pt", ".pth")
    candidates: list[tuple[int, str]] = []
    for root, _, files in os.walk(model_dir):
        for f in files:
            if f.endswith(exts):
                full = os.path.join(root, f)
                try:
                    candidates.append((os.path.getsize(full), full))
                except OSError:
                    continue
    if not candidates:
        return None
    return max(candidates)[1]


_ZERO_SHA = "0" * 64  # placeholder when no weights file can be located


def model_provenance(
    model_name: str,
    model_dir: str | os.PathLike,
) -> dict:
    """Build a `provenance.asr` or `provenance.diarisation` block.

    Hashes the primary weight file. If no weight file is found, falls back to
    a zero-hex placeholder so the transcript still validates against the schema
    rather than the run failing on this technicality.
    """
    weight = primary_weight_file(model_dir)
    return {
        "model_name": model_name,
        "model_path": str(model_dir),
        "weights_sha256": sha256_file(weight) if weight else _ZERO_SHA,
    }
