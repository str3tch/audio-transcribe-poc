"""Align ASR word timestamps to diarisation speaker segments.

The output of ASR is a list of words with start/end timestamps. The output of
diarisation is a list of (start, end, speaker_label) segments. We need to
attribute each word to a speaker and merge consecutive same-speaker words into
turns.

The stitching strategy:
- For each ASR word, find the diarisation segment whose interval covers the
  word's midpoint. If no segment covers it (silence gap in diarisation), fall
  back to the nearest segment by midpoint distance.
- Group consecutive words sharing the same speaker into a Turn.
- Normalise speaker labels to "Speaker_0", "Speaker_1", ... in order of first
  appearance, so the output is stable and PII-free.

Pattern inspired by WhisperX (BSD-licensed), simplified for our use case.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Iterable


@dataclass
class Word:
    start: float
    end: float
    text: str
    confidence: float | None = None


@dataclass
class DiarSegment:
    start: float
    end: float
    speaker: str


@dataclass
class Turn:
    start_seconds: float
    end_seconds: float
    speaker: str
    text: str
    words: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "start_seconds": self.start_seconds,
            "end_seconds": self.end_seconds,
            "speaker": self.speaker,
            "text": self.text,
        }
        if self.words:
            d["words"] = self.words
        return d


def _find_speaker(midpoint: float, diar_starts: list[float], diar_segs: list[DiarSegment]) -> str:
    """Binary-search into diar_segs for the segment covering midpoint.

    Falls back to nearest segment if midpoint sits in a silence gap.
    """
    if not diar_segs:
        return "Speaker_0"
    # bisect on start times. The candidate segment is the one starting at or
    # before midpoint.
    idx = bisect.bisect_right(diar_starts, midpoint) - 1
    if idx >= 0 and diar_segs[idx].start <= midpoint <= diar_segs[idx].end:
        return diar_segs[idx].speaker
    # Not inside any segment: pick nearest by edge distance
    nearest = min(
        diar_segs,
        key=lambda seg: min(abs(midpoint - seg.start), abs(midpoint - seg.end)),
    )
    return nearest.speaker


def stitch(
    words: Iterable[Word],
    diar_segments: list[DiarSegment],
    include_word_level: bool = False,
    min_turn_gap_seconds: float = 0.5,
) -> list[Turn]:
    """Produce a list of Turns from ASR words and diarisation segments.

    Args:
        words: ASR words in chronological order.
        diar_segments: Diarisation output. Speaker labels can be anything; will
            be normalised to "Speaker_N" by `normalise_speakers` after.
        include_word_level: If True, embed per-word data in each Turn.
        min_turn_gap_seconds: If two consecutive same-speaker words are
            separated by more than this gap, start a new turn (avoids merging
            distant utterances that just happen to be the same speaker).
    """
    # Pre-sort segments and cache start times for binary search
    diar_segments = sorted(diar_segments, key=lambda s: s.start)
    diar_starts = [s.start for s in diar_segments]

    turns: list[Turn] = []
    current: Turn | None = None

    for w in words:
        mid = (w.start + w.end) / 2.0
        spk = _find_speaker(mid, diar_starts, diar_segments)
        if (
            current is not None
            and current.speaker == spk
            and (w.start - current.end_seconds) <= min_turn_gap_seconds
        ):
            current.text += " " + w.text
            current.end_seconds = w.end
            if include_word_level:
                current.words.append(_word_dict(w, spk))
        else:
            if current is not None:
                turns.append(current)
            current = Turn(
                start_seconds=w.start,
                end_seconds=w.end,
                speaker=spk,
                text=w.text,
                words=[_word_dict(w, spk)] if include_word_level else [],
            )

    if current is not None:
        turns.append(current)

    return turns


def _word_dict(w: Word, speaker: str) -> dict:
    d = {
        "start_seconds": w.start,
        "end_seconds": w.end,
        "text": w.text,
        "speaker": speaker,
    }
    if w.confidence is not None:
        d["confidence"] = w.confidence
    return d


def normalise_speakers(turns: list[Turn]) -> list[Turn]:
    """Rewrite speaker labels to Speaker_0, Speaker_1, ... in order of first appearance.

    Mutates and returns the list. Also normalises any embedded word.speaker fields.
    """
    mapping: dict[str, str] = {}
    for t in turns:
        if t.speaker not in mapping:
            mapping[t.speaker] = f"Speaker_{len(mapping)}"
    for t in turns:
        t.speaker = mapping[t.speaker]
        for w in t.words:
            if "speaker" in w:
                w["speaker"] = mapping.get(w["speaker"], w["speaker"])
    return turns


def speakers_summary(turns: list[Turn]) -> list[dict]:
    """Build the `speakers` block of the schema."""
    by_speaker: dict[str, list[Turn]] = {}
    for t in turns:
        by_speaker.setdefault(t.speaker, []).append(t)
    return [
        {
            "id": spk,
            "total_speech_seconds": sum(t.end_seconds - t.start_seconds for t in ts),
            "turn_count": len(ts),
        }
        for spk, ts in sorted(by_speaker.items())
    ]
