# Architecture

A detailed walk-through of every component in this POC, how data flows between them, and the trade-offs baked into the design.

## High-level flow

![Architecture diagram](architecture.png)

1. A user uploads an audio file via the **Databricks App** (Streamlit).
2. The App writes the file to a Unity Catalog **inbox Volume** using the Databricks Files API.
3. The App calls the Jobs API to trigger the **transcribe Job** with the inbox path as a parameter.
4. The Job bootstraps its isolated Python environment, reads the audio plus models from UC Volumes, runs ASR and diarisation, and writes two outputs: a transcript JSON file to the **outbox Volume**, and one row of run metadata to the **runs Delta table**.
5. The App polls the runs table until the row appears, then fetches and renders the JSON.

## Components

### Databricks App (Streamlit)

Lives in `audio-transcribe-poc/src/app/`. A thin orchestrator: upload, trigger, poll, render. No transcription work happens here. The App resource bindings declared in `resources/app.yml` give the App's service principal the minimum permissions it needs (`WRITE VOLUME` on inbox, `READ VOLUME` on outbox, `CAN MANAGE RUN` on the transcribe Job).

The App uses the Databricks SDK's Files API (`client.files.upload`, `client.files.download`, `client.files.list_directory_contents`) rather than a FUSE-mounted Volume path. **Databricks Apps do not have a FUSE mount to UC Volumes**, so the Files API is the only way for an App to read or write Volume contents.

### Transcribe Job

Defined in `audio-transcribe-poc/resources/jobs.yml`, code in `audio-transcribe-poc/src/notebooks/transcribe.py`. A single-task Job that runs on a fresh single-node GPU cluster (Standard_NC4as_T4_v3 by default).

Job lifecycle per file:

1. **Bootstrap isolated env.** `_bootstrap_isolated_env()` runs `pip install --no-index --find-links=/Volumes/.../wheels --target=/local_disk0/audio_env <packages>`. This installs into a directory the runtime does not know about. Takes about 4 minutes on a cold cluster.
2. **Activate isolated env.** `_activate_isolated_env()` prepends `/local_disk0/audio_env` to `sys.path`, removes the runtime's `/databricks/python/...` paths, and purges already-imported modules whose origins match the runtime install (mlflow, opentelemetry, and so on). The next `import pyannote` resolves from the isolated env.
3. **Read audio.** From the inbox Volume path passed in as a Job parameter.
4. **VAD chunk.** If the file is longer than 30 minutes, `silero-vad` finds silence boundaries and splits into ~20 minute chunks. Files under 30 min are processed whole.
5. **Diarise per chunk.** `pyannote/speaker-diarization-community-1` produces speaker turn segments.
6. **Transcribe per chunk.** `faster-whisper-large-v3` produces word-level timestamps and text.
7. **Stitch.** Word-to-speaker alignment by timestamp midpoint (modelled on WhisperX), then speaker normalisation to `Speaker_0`, `Speaker_1`, etc. across chunk boundaries.
8. **Validate.** The output JSON is checked against `schemas/transcript.schema.json`.
9. **Write.** Transcript JSON to outbox Volume; one row to runs Delta table with `started_at`, `ended_at`, `status`, `source_sha256`, model weight hashes, schema version.

### Setup jobs

Three one-off jobs that populate the workspace before the transcribe Job can run:

- `setup_schema_job`: creates the runs Delta table.
- `stage_wheels_job`: `pip download` of pyannote.audio plus its transitive deps into the wheels Volume.
- `stage_models_job`: `huggingface_hub.snapshot_download` of faster-whisper and pyannote model weights into the models Volume.

These are run once per environment (or whenever you need to update dependencies / models).

### Storage

Defined in `audio-transcribe-poc/resources/storage.yml`. The bundle creates one UC schema and three UC Volumes:

| Object   | Purpose                              | Lifecycle                                  |
|----------|--------------------------------------|--------------------------------------------|
| `inbox`  | User uploads land here               | Per-file. App could delete after success.  |
| `outbox` | Transcript JSON files               | Permanent. Acts as the durable transcript store. |
| `models` | Pre-staged model weights and wheels  | Updated by `stage_*_job` only.             |

The runs Delta table holds run metadata: `run_id`, `source_path`, `source_sha256`, `model_weights_sha256`, `started_at`, `ended_at`, `status`, `error_message`, `schema_version`.

## Data flow contract

Every transcript JSON file conforms to `schemas/transcript.schema.json`. Key fields:

- `transcript`: array of `{ start, end, speaker, text, words: [{ start, end, text }] }` turns
- `speakers`: array of `{ id, talk_time_seconds, turn_count }` summaries
- `provenance`:
  - `source_file`: `{ path, sha256, size_bytes }`
  - `models`: `[{ name, version, weights_sha256 }]` for each model used
  - `pipeline_version`: bundle version
  - `run_id`, `job_run_id`, `started_at`, `ended_at`

The SHA-256 of the source audio file and of each model's primary weight file are recorded so that, given the JSON output alone, a reviewer can verify that the transcript was produced from a specific audio file using specific model weights. This is the basis of the evidentiary chain of custody.

## Compute model: ephemeral vs warm vs container

The bundle ships with **ephemeral Job Clusters**: every transcribe Job run creates a fresh cluster, runs, and terminates. This is the right default for low-volume sporadic usage, but for higher volumes there are alternatives.

### What ephemeral gets you

- Pay only for what you use. No idle compute cost between uploads.
- Clean state every run. No cross-run contamination of `/local_disk0`.
- Zero ops overhead. Databricks creates and tears down the cluster automatically.

### What ephemeral costs you

- About 8 minutes of cluster startup per file (VM provisioning, runtime install, NVIDIA driver init).
- About 4 minutes of wheels bootstrap per file (`pip install --target` from the staged wheel cache).

That is about 12 minutes of fixed overhead per cold file before transcription even starts. For a 30 minute audio file with about 6 minutes of actual processing, the user waits about 18 minutes total, of which two thirds is startup.

### The four ways to reduce it

| Approach                       | Cold-start overhead   | Idle cost          | Ops overhead             |
|--------------------------------|-----------------------|--------------------|--------------------------|
| **Ephemeral (current)**        | ~12 min per file      | $0                 | None                     |
| **Job Compute Pool**           | ~30 sec per file after first | ~$0.50/hr while pool is warm | Pool configuration   |
| **Long-lived all-purpose cluster** | ~30 sec per file  | ~$0.50/hr 24/7     | Cluster management       |
| **Custom container image**     | ~4 min per file (no bootstrap) | $0           | Container build + registry + push |

### How to decide

Rough mental model:

- **Fewer than 5 files per day, sporadic**: stay ephemeral. Cold-start waste is real but small in absolute terms (~$0.20 per day). Users wait; that's the trade for the lowest infrastructure overhead.
- **5 to 50 files per day, working-hours bursts**: Job Compute Pool with a warm cluster during business hours. After the first cold-start, subsequent files reuse the warm cluster and skip both the 8 minute provision and the 4 minute bootstrap. The pool's idle cost is offset by avoiding cold-starts on every file.
- **More than 50 files per day, steady throughput**: same as above, or build a custom container so even the first cold-start each day skips the bootstrap install. Container is operationally heavier (registry, build pipeline, version management) but the install cost goes to zero. See `audio-transcribe-poc/DEPENDENCY_NOTES.md`.
- **Latency-sensitive at any volume**: container or warm pool. The 8 minute cluster provision dominates either way and is the hardest to eliminate (it's intrinsic to provisioning a fresh VM with NVIDIA drivers).

The wheels-in-Volume approach in this bundle is deliberately container-free so it can be adopted without setting up a container registry first. Containerise later if the operational economics justify it.

## Dependency strategy: wheels in a Volume, not a custom container

Background and rationale: `audio-transcribe-poc/DEPENDENCY_NOTES.md`.

The short version: `pyannote.audio` 4.x requires a recent torch family that diverges from the Databricks ML GPU runtime's pinned torch. Running `pip install pyannote.audio` at notebook startup leaves the runtime's torch in an ABI-inconsistent state. The bundle works around this by installing pyannote and its deps into `/local_disk0/audio_env` with `pip install --target`, then prepending that path to `sys.path` and removing the runtime's Python paths.

This achieves the same isolation a custom container image would, without requiring a container registry. Trade-off: about 4 minutes of bootstrap install on every cold cluster start.

## Region and data residency

The bundle's `prod` target binds to a CLI profile named `prod`. Configure that profile to point at the workspace in your required region. The pipeline does not pull data from any non-workspace source at runtime (models and wheels are pre-staged in UC Volumes, so no internet egress is required during transcription).

Note: the bundle's `dev` target may run in a different region (e.g. for development against a sandbox workspace). For production, configure the `prod` profile to point at the production workspace in the production region and use `databricks bundle deploy -t prod`.

## Region availability of dependencies

| Component                              | Availability                              |
|----------------------------------------|-------------------------------------------|
| Databricks Apps                        | GA in most public regions. Verify for your specific region. |
| Unity Catalog Volumes                  | GA in all UC-enabled regions.             |
| Jobs with GPU clusters (T4, A10, A100) | T4 and A10 widely available; A100 SKU availability varies by cloud and region. |
| Job Compute Pools                      | GA.                                       |

For region-specific feature availability, check the Databricks documentation feature matrix for your cloud provider.

## What is intentionally not in this design

- **No Model Serving endpoint.** A serving endpoint pays for uptime 24/7 even when no requests arrive. For sporadic transcription work, an asynchronous Job is materially cheaper.
- **No Streaming.** This is upload-and-wait. Streaming would require a different architecture (continuous Kafka consumer or Structured Streaming reading from a queue).
- **No Lakehouse Federation.** Source audio is uploaded directly to UC Volumes. No federation to an external object store.
- **No Mosaic AI / Vector Search.** No semantic search over historical transcripts. Adding this is a separate downstream project.
- **No custom container.** See the trade-off section above.

## Future-work signposts

These are deliberately out of scope for v1, but each is a small additive change:

- Switch to a Job Compute Pool to remove 8 to 12 minutes of cold-start per file.
- Add a custom container image to remove the 4 minute wheels bootstrap (worthwhile only at higher volume).
- Add real-time progress in the App by writing intermediate status to the runs Delta table from inside the Job.
- Add a fixed-speaker variant of diarisation by passing `num_speakers` to the pyannote pipeline.
- Persist transcripts to a searchable Delta table (rather than just JSON in a Volume) so they can be queried later.
- Add a row-level access policy on the runs table if multi-tenant separation matters.
