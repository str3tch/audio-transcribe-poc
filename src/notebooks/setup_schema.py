# Databricks notebook source
# MAGIC %md
# MAGIC # Setup Schema (one-off)
# MAGIC
# MAGIC Creates the `runs` Delta table inside the schema declared in `resources/storage.yml`.
# MAGIC The schema and Volumes are created by the DAB itself; the table needs SQL.
# MAGIC
# MAGIC Run once per environment after `databricks bundle deploy`.

# COMMAND ----------

dbutils.widgets.text("catalog", "audio_transcribe_dev")
dbutils.widgets.text("schema", "transcription")
dbutils.widgets.text("runs_table", "runs")

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("schema")
runs_table = dbutils.widgets.get("runs_table")
fq_table = f"{catalog}.{schema}.{runs_table}"

# COMMAND ----------

spark.sql(f"""
CREATE TABLE IF NOT EXISTS {fq_table} (
  job_run_id        STRING NOT NULL,
  source_path       STRING NOT NULL,
  source_sha256     STRING,
  duration_seconds  DOUBLE,
  language_requested STRING,
  language_detected  STRING,
  status            STRING NOT NULL,  -- 'running' | 'success' | 'failed'
  error_message     STRING,
  transcript_path   STRING,           -- path to JSON in outbox Volume
  started_at        TIMESTAMP NOT NULL,
  finished_at       TIMESTAMP,
  processing_seconds DOUBLE,
  rtf               DOUBLE,
  pipeline_version  STRING,
  asr_model         STRING,
  diarisation_model STRING
)
USING DELTA
TBLPROPERTIES (
  'delta.enableChangeDataFeed' = 'true'
)
""")

print(f"Created or confirmed table: {fq_table}")
