# Databricks notebook source
# MAGIC %md
# MAGIC # Stage Wheels (one-off)
# MAGIC
# MAGIC Downloads the Python wheels needed by the transcription Job into a UC Volume,
# MAGIC including a self-consistent torch / torchvision / lightning set that pyannote
# MAGIC requires. The transcribe Job installs from this Volume cache via
# MAGIC `pip install --target` so the runtime's pre-installed torch is left alone.
# MAGIC
# MAGIC Run once per environment after `bundle deploy`, then re-run only when
# MAGIC upgrading dependencies.
# MAGIC
# MAGIC ## SSL-restricted environments
# MAGIC If the cluster cannot reach `pypi.org` (e.g. corporate proxy blocks PyPI),
# MAGIC run the equivalent `pip download` on a machine with internet access and
# MAGIC upload the wheel directory via `databricks fs cp -r`.

# COMMAND ----------

dbutils.widgets.text("catalog", "audio_transcribe_dev")
dbutils.widgets.text("schema", "transcription")
dbutils.widgets.text("volume_models", "models")

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("schema")
volume_models = dbutils.widgets.get("volume_models")
wheels_dir = f"/Volumes/{catalog}/{schema}/{volume_models}/wheels"

import os
os.makedirs(wheels_dir, exist_ok=True)
print(f"Staging wheels into: {wheels_dir}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Download wheels
# MAGIC
# MAGIC We let pip resolve transitive deps freely so all packages match each other.
# MAGIC The top-level pins are pyannote.audio (the model loader) plus explicit
# MAGIC listings for `torchvision` and `transformers` — these MUST be in the
# MAGIC isolated env to shadow the runtime's older copies, otherwise Python falls
# MAGIC back to the runtime versions and they don't satisfy the newer torch /
# MAGIC tokenizers our isolated env brings in. See DEPENDENCY_NOTES.md.

# COMMAND ----------

import subprocess
import sys

cmd = [
    sys.executable, "-m", "pip", "download",
    "--no-cache-dir",
    "--dest", wheels_dir,
    "pyannote.audio==4.0.0",
    "torchvision",
    "transformers",
    "faster-whisper",
    "silero-vad",
    "soundfile",
    "huggingface_hub>=0.28.1",
    "jsonschema",
]
print("Running:", " ".join(cmd))
result = subprocess.run(cmd, capture_output=True, text=True)

# Write the full pip log to the Volume so it's inspectable after the run.
log_path = os.path.join(wheels_dir, "_pip_download.log")
with open(log_path, "w") as f:
    f.write("=== STDOUT ===\n")
    f.write(result.stdout)
    f.write("\n=== STDERR ===\n")
    f.write(result.stderr)
    f.write(f"\n=== EXIT CODE: {result.returncode} ===\n")
print(f"Wrote pip log to {log_path}")

print("STDOUT (last 30 lines):")
for line in result.stdout.splitlines()[-30:]:
    print(f"  {line}")
print("STDERR (last 30 lines):")
for line in result.stderr.splitlines()[-30:]:
    print(f"  {line}")

if result.returncode != 0:
    raise RuntimeError(f"pip download failed with exit code {result.returncode}")

# COMMAND ----------

# Summary
files = sorted(os.listdir(wheels_dir))
total_bytes = sum(os.path.getsize(os.path.join(wheels_dir, f)) for f in files)
print(f"Staged {len(files)} wheels, total {total_bytes / 1024 / 1024:.0f} MB at {wheels_dir}")
for f in files[:10]:
    print(f"  {f}")
if len(files) > 10:
    print(f"  ... and {len(files) - 10} more")
