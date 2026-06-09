# Audio Transcribe POC

Async transcription and speaker diarisation for interview audio, packaged as a Databricks Asset Bundle. A Databricks App handles file upload; a triggered Job runs the transcription; results land in a UC Volume and a Delta table.

> **Deploying for the first time?** See [`INSTALL.md`](INSTALL.md) for a step-by-step walkthrough with prerequisites and troubleshooting. The deploy section below is a quick reference for people already familiar with Databricks Asset Bundles. Architecture, identity model, security review, and warm-cluster setup are in [`docs/`](docs/).

## Context

A proof-of-concept for the workflow of transcribing interview-style recordings (30 to 60 minute multi-speaker audio) on Databricks, with proper provenance (source file hashes, model weights hashes, run IDs) so the output can be referenced in downstream review or audit. Users upload one file at a time and wait for the result.

## Architecture

```
+------------------+    1. upload     +------------------------+
|  Databricks App  | ---------------> | /Volumes/.../inbox/    |
+--------+---------+                  +------------------------+
         | 2. POST Jobs API
         v
+------------------+                  +--------------------------------+
| Transcription    | ----- 3. read -->| Models in UC Volume            |
| Job (1x T4)      |                  | - faster-whisper-large-v3      |
|                  |                  | - pyannote community-1         |
| - bootstrap deps |                  | Wheels in UC Volume            |
| - VAD chunk      |                  | - pyannote + matched torch     |
| - lang detect    |                  +--------------------------------+
| - ASR + diar     |
| - stitch + write |
+--------+---------+
         | 4. write
         v
+----------------------+    +----------------------------------+
| /Volumes/.../outbox/ |    | <catalog>.<schema>.runs (Delta)  |
| <job_run_id>.json    |    | run metadata + audit log         |
+----------------------+    +----------------------------------+
         ^
         | 5. poll + render
+--------+---------+
|  Databricks App  |
+------------------+
```

The workload is upload-and-wait, not real-time. A Job pays only for runtime, a 24/7 Model Serving endpoint would pay for uptime regardless of utilisation.

## What ships

- Async transcription Job, triggered by a Databricks App via the Jobs API
- ASR: `faster-whisper-large-v3` (covers ~99 languages via Whisper's training)
- Diarisation: `pyannote/speaker-diarization-community-1` (latest pyannote.audio, no fixed speaker cap)
- VAD-based chunking for files longer than 30 minutes (silero-vad)
- Word-to-speaker alignment ("stitching") by timestamp
- Structured JSON output validated against `schemas/transcript.schema.json`, including SHA-256 hashes of source file and model weights for evidentiary provenance
- Run metadata persisted to a Delta table for audit
- Deployable via `databricks bundle deploy` to dev / prod / sandbox targets

## Out of scope (initial release)

- Real-time / streaming transcription
- In-app transcript editing or speaker re-labelling
- Cross-file search over historical transcripts
- Authentication and authorisation beyond default workspace identity
- Multi-tenant isolation

## Repo layout

```
audio-transcribe-poc/
+- README.md                  (this file)
+- DEPENDENCY_NOTES.md        background on the wheels-in-Volume design
+- databricks.yml             bundle manifest
+- resources/
|  +- storage.yml             schema, Volumes
|  +- jobs.yml                transcription Job + setup jobs + cluster spec
|  +- app.yml                 Databricks App definition
+- schemas/
|  +- transcript.schema.json  output contract
+- src/
|  +- notebooks/
|  |  +- stage_wheels.py      one-off: pip download into Volume
|  |  +- stage_models.py      one-off: HF model download into Volume
|  |  +- setup_schema.py      one-off: create runs Delta table
|  |  +- transcribe.py        the Job (triggered per upload)
|  +- app/                    Streamlit Databricks App
|  +- lib/                    chunking, diarisation, stitching, schema, provenance
+- tests/
   +- fixtures/               public sample audio references
```

## How to deploy

### Prerequisites

- Databricks CLI v0.230+ installed
- Authenticated CLI profile for the target workspace
- Hugging Face account with access to the gated pyannote model
- Hugging Face read token

### HF gate acceptance (one-time per HF account)

`pyannote/speaker-diarization-community-1` is gated:

1. Sign in to https://huggingface.co
2. Visit https://huggingface.co/pyannote/speaker-diarization-community-1
3. Fill in the form and click **Agree and access repository**
4. Generate a read-only token at https://huggingface.co/settings/tokens

### Store the HF token as a Databricks secret

```bash
databricks secrets create-scope audio_transcribe -p <profile>
databricks secrets put-secret audio_transcribe hf_token --string-value "hf_xxx" -p <profile>
```

The secret is referenced from `resources/jobs.yml` for `stage_models_job`.

### Deploy and run first-time setup

```bash
# Deploy the bundle
databricks bundle deploy -t dev

# 1. Create the runs Delta table
databricks bundle run setup_schema_job -t dev

# 2. Download Python wheels into the UC Volume (one-off; the transcribe Job
#    installs from these wheels on every cluster start)
databricks bundle run stage_wheels_job -t dev

# 3. Download model weights into the UC Volume (one-off)
databricks bundle run stage_models_job -t dev

# 4. Open the App URL printed by `bundle deploy` and upload a file
```

### Smoke-test the Job directly (without the App)

```bash
databricks bundle run transcribe_job -t dev \
  -- --file_path=/Volumes/<catalog>/<schema>/inbox/test.wav --language=auto
```

### SSL-restricted environments

If the workspace cannot reach `huggingface.co` or `pypi.org`, the `stage_*_job` notebooks fail. Workaround:

1. Run the equivalent downloads on a machine with internet access
2. Use `databricks fs cp -r` to upload each directory to the corresponding Volume path
3. Skip the `stage_*_job` runs and only run `setup_schema_job`

The downloaded artefacts are: model directories under `/Volumes/<catalog>/<schema>/models/` and Python wheels under `/Volumes/<catalog>/<schema>/models/wheels/`.

## Performance

Measured on a 32-minute interview sample (mono 16kHz wav, pyannote.audio 4.0.0 + community-1 diarisation + faster-whisper-large-v3 + stitching):

| GPU (AWS / Azure)                       | Processing | RTF  | Notes                                              |
|-----------------------------------------|------------|------|----------------------------------------------------|
| T4 (g4dn.xlarge / NC4as_T4_v3)          | ~5.7 min   | 0.18 | Recommended baseline                               |
| A10G (g5.xlarge / NV36ads_A10_v5)       | ~5.1 min   | 0.16 | ~12% faster, ~2x hourly cost; same $/file          |
| A100 (NC24ads_A100_v4)                  | not measured | n/a  | AWS p4d capacity unavailable during benchmarking   |

End-to-end latency on a cold-start cluster includes ~8 min cluster startup + ~4 min wheels bootstrap install. Using a Job Compute Pool to keep the cluster warm cuts a 32-min file from ~20 min total down to ~6 min (just the processing).

The pipeline is not GPU-compute-bound; CPU/audio I/O time on the diarisation side limits speedup from larger GPUs. T4 is the recommended baseline; A10G adds little; A100 is unlikely to be worth the cost increase.

## Compute model: ephemeral vs warm vs container

This bundle ships with **ephemeral Job Clusters**: every transcribe Job run creates a fresh cluster, runs, and terminates. That has implications worth thinking through before deciding on production sizing.

### What ephemeral gets you

- **Pay only for what you use.** No idle compute cost between uploads.
- **Clean state every run.** No cross-run contamination of `/local_disk0`.
- **Zero ops overhead.** Databricks creates and tears down the cluster automatically.

### What ephemeral costs you

- **~8 min cluster startup per file.** Databricks has to provision the VM, install the runtime, attach storage.
- **~4 min wheels bootstrap per file.** `pip install --target` from the staged wheel cache into a fresh `/local_disk0/audio_env`. Necessary because `/local_disk0` is wiped when the cluster terminates.

That's **~12 min of fixed overhead per cold file** before transcription even starts. For a 30-min audio file with ~6 min of actual processing, the user waits ~18 min total, of which ~67% is startup. Galling at low volume.

### The three ways to reduce it

| Approach | Cold-start overhead | Idle cost | Ops overhead |
|---|---|---|---|
| **Ephemeral (current)** | ~12 min/file | $0 | None |
| **Job Compute Pool** | ~30 sec/file after first | ~$0.50/hr for warm pool | Pool config |
| **Long-lived all-purpose cluster** | ~30 sec/file | ~$0.50/hr 24/7 | Cluster management |
| **Custom container image** | ~4 min/file (still cold-start, but no bootstrap install) | $0 | Container build + registry + push |

### How to decide

The right answer depends on usage shape. Rough mental model:

- **< 5 files/day**, sporadic: stay ephemeral. Cold-start waste is real but small in absolute terms (~$0.20/day). Users wait, that's the deal.
- **5 to 50 files/day**, working-hours bursts: **Job Compute Pool** with a warm cluster during business hours. After the first cold-start, subsequent files reuse the warm cluster and skip both the 8-min provision and 4-min bootstrap. The pool's idle cost is offset by avoiding cold-starts on every file.
- **> 50 files/day**, steady throughput: same as above, OR build a **custom container** so even the first cold-start each day skips the bootstrap install. Container is operationally heavier (registry, build pipeline, version management) but the install cost goes to zero. See `DEPENDENCY_NOTES.md`.
- **Latency-sensitive at any volume**: container OR warm pool. The 8-min cluster provision dominates either way and is the hardest to eliminate (it's intrinsic to provisioning a fresh VM with NVIDIA drivers).

The wheels-in-Volume approach in this bundle is deliberately container-free so it can be adopted without setting up registry plumbing first. Containerise later if the operational economics justify it.

## Open decisions

- **App framework**: Streamlit currently. AppKit (TS/React) could substitute since the App is a thin orchestrator (upload, trigger Job, poll, render JSON).
- **Test audio**: this repo ships pointers to public test audio in `tests/fixtures/SAMPLES.md`. Real production audio (phone-quality, accented, with cross-talk) may shift the model choice. Recommend a small WER/DER eval on representative samples before locking in production.
