# Databricks notebook source
# MAGIC %md
# MAGIC # Stage Models (one-off)
# MAGIC
# MAGIC Downloads model weights into the `models` UC Volume so the transcription
# MAGIC Job can load them at runtime without HuggingFace access.
# MAGIC
# MAGIC Models staged:
# MAGIC - `Systran/faster-whisper-large-v3` (ASR, public, no token needed)
# MAGIC - `pyannote/speaker-diarization-community-1` (diarisation, **gated**; requires `HF_TOKEN`)
# MAGIC
# MAGIC ## HF gate acceptance (one-time per HF account)
# MAGIC Before running this notebook the first time:
# MAGIC 1. Visit https://huggingface.co/pyannote/speaker-diarization-community-1
# MAGIC 2. Sign in, click "Agree and access repository"
# MAGIC 3. Create a read-only token at https://huggingface.co/settings/tokens
# MAGIC 4. Store the token as a Databricks secret and reference it from the Job
# MAGIC    cluster's `HF_TOKEN` env var (see resources/jobs.yml)
# MAGIC
# MAGIC ## SSL-restricted environments
# MAGIC If the cluster cannot reach huggingface.co, run the equivalent download on
# MAGIC a machine with HF access and upload via `databricks fs cp -r`:
# MAGIC
# MAGIC ```bash
# MAGIC export HF_TOKEN=hf_xxx
# MAGIC huggingface-cli download Systran/faster-whisper-large-v3 --local-dir ./faster-whisper-large-v3
# MAGIC databricks fs cp -r ./faster-whisper-large-v3 \
# MAGIC   dbfs:/Volumes/<catalog>/<schema>/models/faster-whisper-large-v3
# MAGIC ```

# COMMAND ----------

# MAGIC %pip install --quiet huggingface_hub

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

import os
import time

dbutils.widgets.text("catalog", "audio_transcribe_dev")
dbutils.widgets.text("schema", "transcription")
dbutils.widgets.text("volume_models", "models")

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("schema")
volume_models = dbutils.widgets.get("volume_models")
volume_root = f"/Volumes/{catalog}/{schema}/{volume_models}"
os.makedirs(volume_root, exist_ok=True)
print(f"Staging into: {volume_root}")

if not os.environ.get("HF_TOKEN"):
    raise RuntimeError(
        "HF_TOKEN env var is not set. Pyannote community-1 is gated and needs a token. "
        "Set it via a Databricks secret on the cluster (see resources/jobs.yml)."
    )

# COMMAND ----------

from huggingface_hub import snapshot_download


def stage(repo_id: str, local_subdir: str, requires_token: bool = False) -> None:
    local_dir = os.path.join(volume_root, local_subdir)
    if os.path.isdir(local_dir) and os.listdir(local_dir):
        size_mb = sum(
            os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(local_dir)
            for f in fs
        ) / 1024 / 1024
        print(f"[skip] {repo_id} -> {local_dir} ({size_mb:.0f} MB already present)")
        return
    print(f"[download] {repo_id} -> {local_dir}")
    t0 = time.time()
    snapshot_download(
        repo_id=repo_id,
        local_dir=local_dir,
        token=os.environ.get("HF_TOKEN") if requires_token else None,
    )
    elapsed = time.time() - t0
    size_mb = sum(
        os.path.getsize(os.path.join(r, f))
        for r, _, fs in os.walk(local_dir)
        for f in fs
    ) / 1024 / 1024
    print(f"  done in {elapsed:.0f}s, {size_mb:.0f} MB")


# COMMAND ----------

stage("Systran/faster-whisper-large-v3", "faster-whisper-large-v3")

# COMMAND ----------

stage("pyannote/speaker-diarization-community-1", "pyannote-community-1", requires_token=True)

# COMMAND ----------

print("\nStaged contents:")
for d in sorted(os.listdir(volume_root)):
    full = os.path.join(volume_root, d)
    if os.path.isdir(full):
        size_mb = sum(
            os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(full)
            for f in fs
        ) / 1024 / 1024
        print(f"  {d:40s} {size_mb:8.0f} MB")
