# Reducing end-to-end transcription time: warm-cluster guide

A guide for the Audio Transcribe POC on how to skip the cold-start cost when running back-to-back transcriptions, all declared in the Databricks Asset Bundle so the setup is reproducible.

## Why "warm pool" alone does not solve it

The ~12 minutes of cold-start per file is two distinct phases, reduced by two different Databricks features:

| Phase                            | Time     | What skips it                          |
|----------------------------------|----------|----------------------------------------|
| VM provisioning + runtime + GPU driver | ~8 min   | A pool of warm VMs (an **Instance Pool**) |
| Wheels bootstrap (`pip install --target /local_disk0/audio_env`) | ~4 min   | The cluster itself staying alive (a **long-lived cluster**) |

An Instance Pool keeps VMs warm but gives every Job a fresh cluster on top. Fresh clusters have empty `/local_disk0`, so the bootstrap re-runs. To skip the bootstrap as well, the actual cluster has to persist across runs. That means a long-lived all-purpose cluster pointed at by the Job via `existing_cluster_id`, not a Pool.

## The DAB setup

Two edits to the bundle. After deploy, files that arrive while the cluster is warm take ~6 min total instead of ~18.

### 1. Add a cluster resource

Create `resources/warm_compute.yml` with the long-lived cluster definition:

```yaml
resources:
  clusters:
    transcribe_warm_cluster:
      cluster_name: "[${bundle.target}] Audio Transcribe (warm)"
      spark_version: 15.4.x-gpu-ml-scala2.12
      node_type_id: ${var.transcribe_node_type}
      num_workers: 0
      autotermination_minutes: 60
      data_security_mode: SINGLE_USER
      single_user_name: ${var.service_principal}
      custom_tags:
        ResourceClass: SingleNode
        Project: audio-transcribe-poc
      spark_conf:
        spark.databricks.cluster.profile: singleNode
        spark.master: "local[*]"
      spark_env_vars:
        HF_HUB_OFFLINE: "1"
        TRANSFORMERS_OFFLINE: "1"
```

The cluster is created by `databricks bundle deploy` and lives in your workspace until you delete it. `autotermination_minutes: 60` means it shuts down 60 minutes after the last run (adjust to your cost tolerance). The two env vars are the same ones the ephemeral cluster sets; they tell the HuggingFace clients not to reach the network at runtime.

In `dev` (where the Job runs as a user), set `single_user_name` to your user email instead of `${var.service_principal}`. In `prod` (where the Job runs as a service principal), leave it as the variable so the cluster and the Job run as the same identity.

### 2. Point the transcribe job at the cluster

Edit `resources/jobs.yml`: under the `transcribe_job` task, delete the entire `new_cluster:` block and replace it with `existing_cluster_id`:

```yaml
tasks:
  - task_key: transcribe
    notebook_task:
      notebook_path: ../src/notebooks/transcribe.py
      base_parameters:
        file_path: "{{job.parameters.file_path}}"
        language: "{{job.parameters.language}}"
        catalog: ${var.catalog}
        schema: ${resources.schemas.transcription_schema.name}
        volume_inbox: ${var.volume_inbox}
        volume_outbox: ${var.volume_outbox}
        volume_models: ${var.volume_models}
        runs_table: ${var.runs_table}
    existing_cluster_id: ${resources.clusters.transcribe_warm_cluster.id}
```

`databricks bundle deploy -t prod`. The cluster is created, the Job is updated, and subsequent triggers run on the warm cluster.

The bootstrap function in `transcribe.py` is already idempotent (`if os.path.isdir(...): return`), so the first Job run warms `/local_disk0/audio_env` and every subsequent run on the same warm cluster skips it.

## Hiding the cold-start from the first user of the day

The first file after auto-termination still pays the ~12 min cold-start. To shield users from that, add a scheduled warmup Job that runs the pipeline on a tiny test audio file before the work day begins. It boots the cluster, runs the bootstrap, and processes the synthetic file end-to-end (doubling as a daily smoke test).

Upload a short clip (5 to 10 seconds, anything intelligible) to `inbox/_warmup.wav` once. Then add to `resources/warm_compute.yml` below the cluster block:

```yaml
  jobs:
    warmup_job:
      name: "[${bundle.target}] Daily warmup"
      max_concurrent_runs: 1
      timeout_seconds: 1800

      schedule:
        quartz_cron_expression: "0 30 7 ? * MON-FRI"
        timezone_id: "Australia/Perth"
        pause_status: UNPAUSED

      email_notifications:
        on_failure:
          - ops-team@example.com

      tasks:
        - task_key: warmup
          notebook_task:
            notebook_path: ../src/notebooks/transcribe.py
            base_parameters:
              file_path: "/Volumes/${var.catalog}/${resources.schemas.transcription_schema.name}/${var.volume_inbox}/_warmup.wav"
              language: "en"
              catalog: ${var.catalog}
              schema: ${resources.schemas.transcription_schema.name}
              volume_inbox: ${var.volume_inbox}
              volume_outbox: ${var.volume_outbox}
              volume_models: ${var.volume_models}
              runs_table: ${var.runs_table}
          existing_cluster_id: ${resources.clusters.transcribe_warm_cluster.id}
```

Schedule it for ~15 min before users arrive (cold-start ~12 min, plus 1 to 2 min processing the tiny file). At T4 list pricing the warmup costs about $0.15 per day, roughly $4 per month.

## The cost trade-off

While the cluster is up you pay roughly **$0.50 to $0.70 per hour** (T4 VM plus DBU), regardless of whether files are running. Auto-termination at 60 min idle drops that to $0 between bursts. Break-even versus ephemeral is around **4 to 5 files per hour**: above that, warm cluster pays for itself; below that, ephemeral is cheaper. For evaluation and working-hours-only use, the warm cluster is the right starting point. For steady-state high volume, the next move is a custom container image (see `DEPENDENCY_NOTES.md` in the bundle).
