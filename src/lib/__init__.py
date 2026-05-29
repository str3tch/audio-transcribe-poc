# Shared utilities for the transcription pipeline.
# Modules to add (one per concern):
#   chunking.py    — VAD-based chunking of long audio files
#   stitching.py   — align ASR word timestamps to diarisation speaker segments
#   schema.py      — load and validate transcripts against transcript.schema.json
#   volumes.py     — read/write helpers for UC Volume paths
#   provenance.py  — compute file hashes, build the provenance block
