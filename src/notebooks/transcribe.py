# Databricks notebook source
# MAGIC %md
# MAGIC # Transcribe (Job notebook)
# MAGIC
# MAGIC Triggered per uploaded file by the Databricks App via the Jobs API.
# MAGIC Loads pre-staged models from a UC Volume, runs ASR + diarisation + stitching,
# MAGIC writes a transcript JSON to the outbox Volume and a row to the runs table.
# MAGIC
# MAGIC Required parameters:
# MAGIC - `file_path`     — UC Volume path to the input audio file
# MAGIC - `language`      — `auto` or an ISO 639-1 code (e.g. `en`, `fr`)
# MAGIC - `catalog`, `schema`, `volume_outbox`, `volume_models`, `runs_table` — populated from DAB variables
# MAGIC
# MAGIC See `stage_wheels.py` and `stage_models.py` for the one-off setup that
# MAGIC populates the wheels and model directories.

# COMMAND ----------

# MAGIC %md
# MAGIC ## Bootstrap: install isolated audio ML stack
# MAGIC
# MAGIC We install pyannote + a matched torch/torchvision/lightning set into
# MAGIC `/local_disk0/audio_env` with `pip install --target`. This keeps the
# MAGIC isolated stack separate from the runtime's torch (which has different
# MAGIC ABI assumptions). We then prepend `/local_disk0/audio_env` to `sys.path`,
# MAGIC drop the runtime's site-packages from `sys.path`, and purge any
# MAGIC pre-imported runtime modules — so subsequent imports resolve from the
# MAGIC isolated env.
# MAGIC
# MAGIC This is the alternative to a custom container image and works on stock
# MAGIC Databricks ML GPU runtimes.

# COMMAND ----------

import os
import sys
import subprocess
import time

ISOLATED_ENV = "/local_disk0/audio_env"

def _isolated_top_level_packages(env_dir: str) -> set[str]:
    """Discover top-level importable names in our isolated env directory.

    Anything ending in .py is a top-level module (e.g. `attr.py`). Any directory
    that contains `__init__.py` or is otherwise a package counts.

    This is dynamic rather than a hand-maintained list — pip pulls in a long
    transitive dep tree (~80+ packages) and we'd otherwise drift if we tried to
    track them by hand.
    """
    names: set[str] = set()
    try:
        for entry in os.listdir(env_dir):
            if entry.startswith(("_", ".")):
                continue
            full = os.path.join(env_dir, entry)
            if os.path.isfile(full) and entry.endswith(".py"):
                names.add(entry[:-3])
            elif os.path.isdir(full):
                # Treat any non-hidden top-level dir as a package candidate.
                names.add(entry)
    except FileNotFoundError:
        pass
    return names


def _bootstrap_isolated_env(wheels_dir: str) -> None:
    """Install our audio ML stack into ISOLATED_ENV from the wheels Volume.

    Idempotent — skips the install if ISOLATED_ENV already contains pyannote.
    Re-runs on a fresh cluster because /local_disk0 is ephemeral.
    """
    if os.path.isdir(os.path.join(ISOLATED_ENV, "pyannote")):
        print(f"isolated env already present at {ISOLATED_ENV}")
        return
    assert os.path.isdir(wheels_dir), (
        f"Wheels directory missing: {wheels_dir}. Run stage_wheels first."
    )
    print(f"bootstrapping {ISOLATED_ENV} from {wheels_dir}")
    t0 = time.time()
    subprocess.run(
        [
            sys.executable, "-m", "pip", "install",
            "--no-cache-dir", "--no-index",
            "--find-links", wheels_dir,
            "--target", ISOLATED_ENV,
            "pyannote.audio==4.0.0",
            "torchvision",
            "transformers",
            "faster-whisper",
            "silero-vad",
            "soundfile",
            "huggingface_hub",
            "jsonschema",
        ],
        check=True,
    )
    print(f"bootstrap installed in {time.time() - t0:.1f}s")


def _activate_isolated_env() -> None:
    """Make the isolated env the source of truth for the packages it contains.

    Three steps:
    (a) prepend ISOLATED_ENV to sys.path
    (b) drop runtime site-packages from sys.path so they can't shadow our copies
    (c) purge any modules already imported by the runtime whose top-level name
        is also present in our isolated env. The set is computed dynamically
        from the env's contents so we don't have to track ~80 transitive deps
        by hand.
    """
    if ISOLATED_ENV not in sys.path:
        sys.path.insert(0, ISOLATED_ENV)
    runtime_prefixes = ("/databricks/python", "/databricks/spark")
    sys.path[:] = [
        p for p in sys.path
        if p == ISOLATED_ENV or not any(p.startswith(r) for r in runtime_prefixes)
    ]
    isolated_names = _isolated_top_level_packages(ISOLATED_ENV)
    for mod_name in list(sys.modules.keys()):
        if mod_name.split(".")[0] in isolated_names:
            del sys.modules[mod_name]
    print(f"isolated env contains {len(isolated_names)} top-level names")


# COMMAND ----------

# MAGIC %md
# MAGIC ## Read parameters and resolve paths

# COMMAND ----------

dbutils.widgets.text("file_path", "")
dbutils.widgets.text("language", "auto")
dbutils.widgets.text("catalog", "audio_transcribe_dev")
dbutils.widgets.text("schema", "transcription")
dbutils.widgets.text("volume_inbox", "inbox")
dbutils.widgets.text("volume_outbox", "outbox")
dbutils.widgets.text("volume_models", "models")
dbutils.widgets.text("runs_table", "runs")

file_path = dbutils.widgets.get("file_path")
language = dbutils.widgets.get("language")
catalog = dbutils.widgets.get("catalog")
schema_name = dbutils.widgets.get("schema")
volume_inbox = dbutils.widgets.get("volume_inbox")
volume_outbox = dbutils.widgets.get("volume_outbox")
volume_models = dbutils.widgets.get("volume_models")
runs_table = dbutils.widgets.get("runs_table")

# Resolved paths. Table name is built from internal config (not user input), so
# f-string substitution is safe; user values (file_path, language, etc) go via
# parameter binding when running SQL.
fq_runs_table = f"{catalog}.{schema_name}.{runs_table}"
models_root = f"/Volumes/{catalog}/{schema_name}/{volume_models}"
outbox_root = f"/Volumes/{catalog}/{schema_name}/{volume_outbox}"
wheels_root = f"/Volumes/{catalog}/{schema_name}/{volume_models}/wheels"
inbox_prefix = f"/Volumes/{catalog}/{schema_name}/{volume_inbox}/"

# Containment check: file_path must live inside the inbox Volume. Without this,
# a caller with CAN_MANAGE_RUN on the Job could pass any path the Job's run-as
# identity can read, turning the Job into a hash-and-transcribe oracle for
# arbitrary files. normpath collapses ./, ../ etc.
if not file_path:
    raise ValueError("file_path parameter is required")
normalised_path = os.path.normpath(file_path)
if not normalised_path.startswith(inbox_prefix):
    raise ValueError(
        f"file_path must be inside the inbox Volume ({inbox_prefix}); "
        f"got a path outside that prefix"
    )
if not os.path.isfile(normalised_path):
    raise FileNotFoundError(f"audio file not found in inbox: {os.path.basename(normalised_path)}")
file_path = normalised_path

# Tell HF clients to refuse network during this run. All models must be on disk.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"

# COMMAND ----------

# MAGIC %md
# MAGIC ## Install audio ML stack

# COMMAND ----------

_bootstrap_isolated_env(wheels_root)
_activate_isolated_env()
print(f"sys.path[0]={sys.path[0]}, entries={len(sys.path)}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Imports (after bootstrap so they resolve from the isolated env)

# COMMAND ----------

import json
import tempfile
import traceback
import uuid
from datetime import datetime, timezone

import soundfile as sf
import torch
from faster_whisper import WhisperModel

# Make src/lib importable from the deployed workspace path. The notebook lives
# at /Workspace/.../files/src/notebooks/transcribe and lib at .../files/src/lib.
notebook_path = (
    dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
)
src_dir_workspace = f"/Workspace{os.path.dirname(os.path.dirname(notebook_path))}"
if src_dir_workspace not in sys.path:
    sys.path.insert(0, src_dir_workspace)

from lib import chunking, diarisation, provenance, schema, stitching  # noqa: E402

assert torch.cuda.is_available(), "Job must run on a GPU cluster"
print(f"torch {torch.__version__}, gpu={torch.cuda.get_device_name(0)}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Job-run identity

# COMMAND ----------

PIPELINE_VERSION = "0.1.0"

# Prefer the Databricks job run ID if available, fall back to a UUID. Use spark.conf
# rather than the context-object methods because the latter vary across runtimes.
databricks_run_id = spark.conf.get("spark.databricks.job.runId", None)
job_run_id = databricks_run_id or f"manual-{uuid.uuid4().hex[:12]}"
outbox_json_path = os.path.join(outbox_root, f"{job_run_id.replace('-', '_')}.json")

ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
try:
    processed_by = str(ctx.userName().get())
except Exception:
    processed_by = "unknown"

print(f"job_run_id:   {job_run_id}")
print(f"file_path:    {file_path}")
print(f"language:     {language}")
print(f"outbox JSON:  {outbox_json_path}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Insert a "running" row into the runs table

# COMMAND ----------

started_at = datetime.now(timezone.utc)
spark.sql(
    f"""
    INSERT INTO {fq_runs_table}
      (job_run_id, source_path, status, started_at, language_requested)
    VALUES (:job_run_id, :source_path, 'running', :started_at, :language_requested)
    """,
    args={
        "job_run_id": job_run_id,
        "source_path": file_path,
        "started_at": started_at.isoformat(),
        "language_requested": language,
    },
)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Run pipeline
# MAGIC
# MAGIC The pipeline runs inside `run_pipeline()`. On success it returns the
# MAGIC output transcript dict; on exception the wrapper updates the runs row
# MAGIC with status=failed before re-raising.

# COMMAND ----------

def run_pipeline() -> dict:
    # ---- source file metadata
    src_sha = provenance.sha256_file(file_path)
    info = sf.info(file_path)
    duration = float(info.duration)
    print(f"source: {duration:.1f}s, {info.samplerate} Hz, {info.channels} ch, sha256={src_sha[:12]}...")

    # ---- chunk if needed (no-op for files <= MAX_CHUNK_SECONDS)
    if chunking.needs_chunking(duration):
        print(f"file is {duration:.0f}s, chunking at silence boundaries")
        chunks = chunking.chunk_audio(file_path)
    else:
        chunks = [chunking.AudioChunk(
            start_seconds=0.0, end_seconds=duration,
            sample_rate=info.samplerate, samples=None,
        )]
    print(f"chunks: {len(chunks)}")

    # ---- ASR model (faster-whisper). We load once, reuse across chunks and
    # for language detection.
    whisper_dir = os.path.join(models_root, "faster-whisper-large-v3")
    asr = WhisperModel(whisper_dir, device="cuda", compute_type="float16")
    asr_model_name = "Systran/faster-whisper-large-v3"

    # ---- language detection (only when requested)
    if language == "auto":
        _, info_w = asr.transcribe(file_path, language=None, beam_size=1, max_new_tokens=1)
        detected_lang = info_w.language
        print(f"detected language: {detected_lang} (prob: {info_w.language_probability:.2f})")
    else:
        detected_lang = language

    # ---- diarisation model
    diariser = diarisation.Diariser(models_root)
    print(f"diariser: {diariser.model_name}")

    diar_t0 = time.time()
    diar_segments = diariser.diarise(file_path)
    diar_elapsed = time.time() - diar_t0
    print(f"diarisation: {diar_elapsed:.1f}s, {len(diar_segments)} segments")

    # ---- ASR per chunk
    all_words: list[stitching.Word] = []
    asr_t0 = time.time()
    for ch in chunks:
        if ch.samples is None:
            # Virtual chunk over the whole file — pass the path through unchanged.
            src_for_asr = file_path
            offset = 0.0
        else:
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            sf.write(tmp.name, ch.samples, ch.sample_rate)
            src_for_asr = tmp.name
            offset = ch.start_seconds
        segments, _ = asr.transcribe(
            src_for_asr,
            language=detected_lang,
            word_timestamps=True,
            beam_size=1,
        )
        for seg in segments:
            for w in (seg.words or []):
                all_words.append(stitching.Word(
                    start=float(w.start) + offset,
                    end=float(w.end) + offset,
                    text=w.word.strip(),
                    confidence=getattr(w, "probability", None),
                ))
    asr_elapsed = time.time() - asr_t0
    print(f"ASR: {asr_elapsed:.1f}s, {len(all_words)} words")

    # ---- stitch words to speakers, normalise speaker labels
    turns = stitching.stitch(all_words, diar_segments, include_word_level=False)
    turns = stitching.normalise_speakers(turns)
    print(f"stitched into {len(turns)} turns across {len(set(t.speaker for t in turns))} speakers")

    # ---- build, validate, write transcript
    processing_seconds = diar_elapsed + asr_elapsed
    transcript = {
        "schema_version": "1.0.0",
        "job_run_id": job_run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "processed_by": processed_by,
        "source": {
            "path": file_path,
            "sha256": src_sha,
            "duration_seconds": duration,
            "format": os.path.splitext(file_path)[1].lstrip("."),
            "sample_rate_hz": int(info.samplerate),
        },
        "language": {"requested": language, "detected": detected_lang},
        "provenance": {
            "pipeline_version": PIPELINE_VERSION,
            "asr": provenance.model_provenance(asr_model_name, whisper_dir),
            "diarisation": provenance.model_provenance(
                diariser.model_name, diariser.model_dir
            ),
        },
        "segments": [t.to_dict() for t in turns],
        "speakers": stitching.speakers_summary(turns),
        "stats": {
            "processing_seconds": processing_seconds,
            "rtf": processing_seconds / duration if duration > 0 else 0.0,
            "chunks_processed": len(chunks),
        },
    }
    schema.validate(transcript)
    with open(outbox_json_path, "w") as f:
        json.dump(transcript, f, indent=2)
    print(f"wrote: {outbox_json_path}")

    # ---- update runs row to success
    spark.sql(
        f"""
        UPDATE {fq_runs_table}
        SET status = 'success',
            finished_at = :finished_at,
            processing_seconds = :processing_seconds,
            rtf = :rtf,
            language_detected = :language_detected,
            transcript_path = :transcript_path,
            duration_seconds = :duration_seconds,
            source_sha256 = :source_sha256,
            pipeline_version = :pipeline_version,
            asr_model = :asr_model,
            diarisation_model = :diarisation_model
        WHERE job_run_id = :job_run_id
        """,
        args={
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "processing_seconds": processing_seconds,
            "rtf": transcript["stats"]["rtf"],
            "language_detected": detected_lang,
            "transcript_path": outbox_json_path,
            "duration_seconds": duration,
            "source_sha256": src_sha,
            "pipeline_version": PIPELINE_VERSION,
            "asr_model": asr_model_name,
            "diarisation_model": diariser.model_name,
            "job_run_id": job_run_id,
        },
    )
    return transcript


try:
    result = run_pipeline()
except Exception as e:
    err = f"{type(e).__name__}: {e}"
    print(f"FAILED: {err}")
    traceback.print_exc()
    # Best-effort: update runs row before re-raising. If THIS fails the original
    # exception still propagates and the Job is correctly marked failed.
    try:
        spark.sql(
            f"""
            UPDATE {fq_runs_table}
            SET status = 'failed',
                finished_at = :finished_at,
                error_message = :error_message
            WHERE job_run_id = :job_run_id
            """,
            args={
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error_message": err[:2000],
                "job_run_id": job_run_id,
            },
        )
    except Exception as inner:
        print(f"could not update runs row: {inner}")
    raise

# Success exit. Placed OUTSIDE the try block so dbutils.notebook.exit's
# control-flow exception isn't accidentally caught and re-marked as failure.
dbutils.notebook.exit(json.dumps({"status": "success", "path": outbox_json_path}))
