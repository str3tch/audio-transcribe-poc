# Test audio fixtures

For development and validation, use public multi-speaker audio samples.

## Sources to try

- **CALLHOME American English Speech (LDC)**: 2-speaker phone calls, closest match for phone-quality interview audio. License-restricted but freely available for research; some samples available on HF datasets.
- **AMI Meeting Corpus**: 4-speaker meeting audio. Useful for >4 speaker scenarios.
- **VoxConverse**: YouTube-sourced conversational audio, multi-speaker. Permissive licence.
- **NIST SRE-2000 / DIHARD III**: diarisation benchmark audio.
- **Wikimedia Commons interview category** (https://commons.wikimedia.org/wiki/Category:Audio_files_of_interviews): freely-licensed real interview recordings ranging from a few minutes to over an hour, with varied speaker counts and audio quality.

## What to commit

Do not commit audio files into the repo. The `.gitignore` excludes audio extensions. Instead, document the URL or dataset reference and provide a small script to fetch on demand into a local `tests/fixtures/local/` directory.
