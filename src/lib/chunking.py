"""VAD-based chunking for long audio files.

Files longer than `MAX_CHUNK_SECONDS` (default 30 minutes) are split into chunks
at silence boundaries detected by Silero VAD. This bounds VRAM use during ASR
on long inputs and avoids hallucinations some ASR models exhibit on >30-min
contiguous audio. Each chunk records its timestamp offset into the original
file so the final transcript reconstructs the whole file's timeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List


MAX_CHUNK_SECONDS = 30 * 60  # 30 minutes
TARGET_CHUNK_SECONDS = 20 * 60  # split when total duration exceeds this; aim ~20 min chunks
MIN_SILENCE_GAP_SECONDS = 0.5  # silence shorter than this is not a candidate boundary


@dataclass
class AudioChunk:
    start_seconds: float  # offset into the original file
    end_seconds: float
    sample_rate: int
    # numpy.ndarray once a slice has been materialised, or None when the chunk
    # is a "virtual" pass-through over the whole file (no chunking needed).
    # Typed as object to avoid importing numpy at module load.
    samples: object


def needs_chunking(duration_seconds: float) -> bool:
    return duration_seconds > MAX_CHUNK_SECONDS


def chunk_audio(
    audio_path: str,
    target_chunk_seconds: float = TARGET_CHUNK_SECONDS,
) -> List[AudioChunk]:
    """Split audio into VAD-bounded chunks.

    For files shorter than MAX_CHUNK_SECONDS, returns a single chunk covering
    the whole file (no VAD work).

    Strategy:
    - Read the file (mono, original sample rate).
    - If short, return as a single chunk.
    - Otherwise, run Silero VAD to get speech segments.
    - Pack speech segments into chunks of ~target_chunk_seconds, breaking only
      at silence boundaries (gaps >= MIN_SILENCE_GAP_SECONDS).
    """
    import numpy as np
    import soundfile as sf
    import torch

    samples, sr = sf.read(audio_path, always_2d=False, dtype="float32")
    if samples.ndim > 1:
        samples = samples.mean(axis=1)  # mono

    duration = len(samples) / sr
    if duration <= MAX_CHUNK_SECONDS:
        return [AudioChunk(start_seconds=0.0, end_seconds=duration, sample_rate=sr, samples=samples)]

    # Load Silero VAD (cached after first call via torch.hub)
    model, utils = torch.hub.load(
        repo_or_dir="snakers4/silero-vad",
        model="silero_vad",
        trust_repo=True,
    )
    get_speech_timestamps = utils[0]

    # Silero expects 16k mono float32 tensor
    if sr != 16000:
        # Cheap linear resample; for VAD-only this is fine, we never feed the
        # resampled audio to the ASR model.
        ratio = 16000 / sr
        idx = (np.arange(int(len(samples) * ratio)) / ratio).astype(np.int64)
        idx = np.clip(idx, 0, len(samples) - 1)
        samples16 = samples[idx]
    else:
        samples16 = samples
    speech = get_speech_timestamps(
        torch.from_numpy(samples16),
        model,
        sampling_rate=16000,
        return_seconds=True,
    )
    # `speech` is a list of {"start": seconds, "end": seconds} dicts

    # Group speech segments into chunks, breaking only on silence gaps
    chunks: List[AudioChunk] = []
    chunk_start = 0.0
    chunk_end = 0.0
    for i, seg in enumerate(speech):
        seg_start = seg["start"]
        seg_end = seg["end"]
        if chunk_end == 0.0:
            # first segment of a new chunk
            chunk_start = max(0.0, seg_start - 0.5)
        chunk_end = seg_end + 0.5
        # If chunk has reached target duration and there's a next segment with a
        # silence gap, finalise this chunk.
        if (chunk_end - chunk_start) >= target_chunk_seconds:
            next_seg = speech[i + 1] if i + 1 < len(speech) else None
            if next_seg and (next_seg["start"] - seg_end) >= MIN_SILENCE_GAP_SECONDS:
                chunks.append(_slice(samples, sr, chunk_start, chunk_end))
                chunk_end = 0.0  # reset for next chunk

    # Finalise trailing chunk
    if chunk_end > 0.0:
        chunks.append(_slice(samples, sr, chunk_start, chunk_end))

    return chunks


def _slice(samples, sr: int, start_s: float, end_s: float) -> AudioChunk:
    s = max(0, int(start_s * sr))
    e = min(len(samples), int(end_s * sr))
    return AudioChunk(
        start_seconds=float(start_s),
        end_seconds=float(end_s),
        sample_rate=sr,
        samples=samples[s:e],
    )
