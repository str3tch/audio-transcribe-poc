"""Transcript schema loader and validator.

Schema source-of-truth lives at `schemas/transcript.schema.json` in the repo.
At runtime in the Job we resolve it relative to the notebook location.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

import jsonschema


SCHEMA_FILENAME = "transcript.schema.json"


def find_schema_path() -> str:
    """Find transcript.schema.json relative to this module.

    Layout:
      src/lib/schema.py        <- this file
      schemas/transcript.schema.json
    """
    here = Path(__file__).resolve()
    # walk up looking for schemas/transcript.schema.json
    for parent in [here.parent, *here.parents]:
        candidate = parent / "schemas" / SCHEMA_FILENAME
        if candidate.is_file():
            return str(candidate)
    # Fall back to env var
    env_path = os.environ.get("TRANSCRIPT_SCHEMA_PATH")
    if env_path and os.path.isfile(env_path):
        return env_path
    raise FileNotFoundError(
        f"Could not locate {SCHEMA_FILENAME} relative to {here} or via TRANSCRIPT_SCHEMA_PATH env var"
    )


@lru_cache(maxsize=1)
def load_schema() -> dict:
    with open(find_schema_path()) as f:
        return json.load(f)


def validate(transcript: dict) -> None:
    """Raise jsonschema.ValidationError if the transcript does not conform."""
    jsonschema.validate(transcript, load_schema())
