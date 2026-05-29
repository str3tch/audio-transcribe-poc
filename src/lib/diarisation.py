"""Speaker diarisation via pyannote.audio.

Loads a pre-staged pyannote diarisation model from a UC Volume and produces a
list of `stitching.DiarSegment` from an audio file.

Configuration:
- `DIARISATION_MODEL` env var picks which model dir to use under `models_root`.
  Defaults to `pyannote-community-1`. Set to `pyannote-diarization-3-1` to use
  the previous-generation model instead.
"""

from __future__ import annotations

import os
from typing import List

from . import stitching


# Map env-var values to (sub-directory name, fully-qualified model name).
_MODEL_REGISTRY = {
    "pyannote-community-1": ("pyannote-community-1", "pyannote/speaker-diarization-community-1"),
    "pyannote-diarization-3-1": ("pyannote-diarization-3-1", "pyannote/speaker-diarization-3.1"),
}
_DEFAULT_MODEL = "pyannote-community-1"


class Diariser:
    """Loads a pyannote pipeline lazily on first use, then re-uses across calls."""

    def __init__(self, models_root: str, model_key: str | None = None):
        key = model_key or os.environ.get("DIARISATION_MODEL", _DEFAULT_MODEL)
        if key not in _MODEL_REGISTRY:
            raise ValueError(
                f"Unknown DIARISATION_MODEL: {key!r}. "
                f"Valid options: {sorted(_MODEL_REGISTRY.keys())}"
            )
        subdir, fq_name = _MODEL_REGISTRY[key]
        self.model_dir = os.path.join(models_root, subdir)
        self.model_name = fq_name
        self._pipeline = None

    def _load(self):
        if self._pipeline is not None:
            return self._pipeline

        import torch

        # PyTorch 2.6 changed torch.load's default to weights_only=True. Pyannote's
        # model checkpoints contain pickled Python classes (e.g. Specifications)
        # which the safer loader refuses. Override locally — safe because the
        # checkpoint comes from our own pre-staged UC Volume, not the network.
        _orig_load = torch.load
        def _load_full(*args, **kwargs):
            kwargs["weights_only"] = False
            return _orig_load(*args, **kwargs)
        torch.load = _load_full

        from pyannote.audio import Pipeline

        self._pipeline = Pipeline.from_pretrained(self.model_dir)
        if torch.cuda.is_available():
            self._pipeline.to(torch.device("cuda"))
        return self._pipeline

    def diarise(self, audio_path: str) -> List[stitching.DiarSegment]:
        pipeline = self._load()
        output = pipeline(audio_path)

        # pyannote 4.x returns a DiarizeOutput with `.speaker_diarization` (the
        # Annotation). 3.x returns the Annotation directly. Support both.
        annotation = getattr(output, "speaker_diarization", output)
        if not hasattr(annotation, "itertracks"):
            raise RuntimeError(
                f"Could not extract speaker turns from {type(output).__name__}. "
                f"Public attrs: {[a for a in dir(output) if not a.startswith('_')]}"
            )
        return [
            stitching.DiarSegment(
                start=float(turn.start),
                end=float(turn.end),
                speaker=str(speaker),
            )
            for turn, _, speaker in annotation.itertracks(yield_label=True)
        ]
