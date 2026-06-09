# INSTALL: deploy Audio Transcribe POC into a Databricks workspace

A step-by-step guide. Written for Windows 10/11 with PowerShell, but the commands work the same in macOS Terminal or Linux bash unless noted.

If you hit something unexpected, jump to [Troubleshooting](#troubleshooting) at the bottom.

## Prerequisites

You'll need:

1. A Databricks workspace with Unity Catalog enabled.
2. Workspace admin permissions, OR a workspace admin who can grant you the permissions listed in `docs/IDENTITY.md`.
3. The Databricks CLI v0.230 or newer installed locally.
4. A Hugging Face account.
5. Roughly 30 minutes for the first deploy.

### Verify CLI version

Open a fresh PowerShell window (or terminal on macOS/Linux) and run:

```
databricks --version
```

You should see:

```
Databricks CLI v0.230.0
```

(any v0.230 or later is fine.)

If the command is not found, install from https://docs.databricks.com/aws/en/dev-tools/cli/install. On Windows the easiest is `winget install Databricks.DatabricksCLI`. On macOS, `brew tap databricks/tap && brew install databricks`.

## Step 1: Authenticate the CLI

You authenticate the CLI once per workspace. The bundle expects a profile named `dev` (for non-production deploys) or `prod`.

```
databricks auth login --profile dev --host https://<your-workspace>.cloud.databricks.com
```

A browser window opens, you sign in, and the CLI receives a token. To check it worked:

```
databricks current-user me -p dev
```

You should see your username and email printed back.

## Step 2: Accept the pyannote model licence

The diarisation model is gated. You must accept its licence under your own Hugging Face account before the bundle can download it.

1. Sign in to https://huggingface.co
2. Visit https://huggingface.co/pyannote/speaker-diarization-community-1
3. Fill in the short form and click **Agree and access repository**

This is a one-time step per Hugging Face account. The licence is permissive: it's mostly an acknowledgement that the model exists and was trained on public data.

## Step 3: Create a Hugging Face read token

The Databricks Job downloads the model weights using a Hugging Face token. Create a read-only token now:

1. Visit https://huggingface.co/settings/tokens
2. Click **New token**, choose **Read** type
3. Name it something like `databricks-audio-transcribe`
4. Copy the token (starts with `hf_...`). Store it somewhere safe; you'll paste it once in the next step and won't need it again.

## Step 4: Store the token as a Databricks secret

The bundle reads the HF token from a secret named `audio_transcribe/hf_token`. Create the scope and the secret:

```
databricks secrets create-scope audio_transcribe -p dev
databricks secrets put-secret audio_transcribe hf_token --string-value "hf_paste_here" -p dev
```

What you'll see in the terminal: no output if the commands succeed (Databricks CLI is quiet on success). To verify the secret exists:

```
databricks secrets list-secrets audio_transcribe -p dev
```

You should see one entry named `hf_token` with a `last_updated_timestamp`.

## Step 5: Ensure the target catalog exists

The bundle creates a Unity Catalog **schema** plus three **volumes**, inside an existing **catalog**. It does not create the catalog itself, because catalog creation needs `CREATE CATALOG` on the metastore (which is a separate permission from workspace admin and is typically held only by metastore admins at the account level).

You have three options for the catalog:

**Option A: use an existing catalog you own or have `CREATE SCHEMA` on.** This is the most common path. Check what catalogs are available:

```
databricks catalogs list -p dev
```

Pick one (e.g. a personal sandbox catalog), then either edit `databricks.yml` to set its name as the default, or override at deploy time with `--var "catalog=<your-catalog-name>"` (see Step 6 below).

**Option B: ask a metastore admin to create a new catalog for this POC.** The command they would run is:

```
databricks catalogs create audio_transcribe_dev \
  --storage-root <s3-or-abfss-managed-location> \
  -p dev
```

After they do this and grant you `USE CATALOG` plus `CREATE SCHEMA` on it, you can deploy with the default catalog name.

**Option C: you are the metastore admin.** Run the command above yourself. Confirm with `databricks current-metastore-assignments me` whether your principal has the role.

If `databricks bundle deploy` fails with `cannot create schema: Catalog '<name>' does not exist`, you are in this situation and need to resolve it before proceeding.

## Step 6: Deploy the bundle

Navigate into the bundle's root directory (the one containing `databricks.yml`). If you unzipped the handover package, that's `customer-handover/audio-transcribe-poc/`. If you cloned the GitHub repo, that's the repo root itself.

```
databricks bundle deploy -t dev
```

If you are using an existing catalog with a different name (Option A above), pass it as a variable:

```
databricks bundle deploy -t dev --var "catalog=<your-catalog-name>"
```

This step uploads the bundle definition to the workspace, creates the schema and volumes under your chosen catalog, and registers all four jobs plus the Databricks App.

What you'll see: a series of `Uploading bundle files...`, `Deploying resources...`, then `Deployment complete!` and a URL to the bundle's overview page in the workspace UI.

## Step 7: Run the three one-off setup jobs

The bundle includes three one-off jobs that populate the workspace with what the transcribe Job needs at runtime. Run them in order.

### 7a. Create the runs Delta table

```
databricks bundle run setup_schema_job -t dev
```

Takes about 30 seconds. Creates the `runs` Delta table where every transcribe Job execution writes a row of run metadata.

### 7b. Stage Python wheels into the UC Volume

```
databricks bundle run stage_wheels_job -t dev
```

Takes 5 to 10 minutes. Downloads about 3 GB of Python wheels (pyannote.audio plus its transitive deps) into `/Volumes/<catalog>/<schema>/models/wheels/`. This staging Volume is what every transcribe Job's bootstrap step installs from.

If your workspace is in an SSL-restricted environment without outbound access to PyPI, this job will fail. See [Troubleshooting / Offline workspace](#offline-workspace).

### 7c. Stage model weights into the UC Volume

```
databricks bundle run stage_models_job -t dev
```

Takes 5 to 10 minutes. Downloads about 3 GB of model weights (faster-whisper-large-v3 plus pyannote/speaker-diarization-community-1) into `/Volumes/<catalog>/<schema>/models/`.

If your workspace cannot reach `huggingface.co`, this job will fail. See [Troubleshooting / Offline workspace](#offline-workspace).

## Step 8: Open the App

After the bundle deploy, the App URL is printed at the bottom of the deploy output. It looks like:

```
https://audio-transcribe-dev-<workspace-id>.<region>.databricksapps.com
```

You can also find it under **Compute > Apps** in the workspace UI.

The App may take a minute or two to start the first time. Once it's running, open it in a browser. Upload a short audio file (a 30 to 60 second wav or mp3 is fine for first test). The App writes the file to the inbox Volume, triggers the transcribe Job, and polls for the result. The first run on a fresh cluster takes about 20 minutes total (8 min cluster startup, 4 min wheels bootstrap, ~6 min processing).

## Step 9: Verify the transcript

When the App reports "Transcription complete", the JSON output is in `/Volumes/<catalog>/<schema>/outbox/<job_run_id>.json`. The App renders it inline; you can also download the raw JSON via the **Download JSON** button.

A row also lands in the `runs` Delta table. Query it from a SQL warehouse or notebook:

```
SELECT * FROM audio_transcribe_dev.transcription.runs ORDER BY started_at DESC LIMIT 10;
```

## You're done

The pipeline is now deployable. Read `docs/ARCHITECTURE.md` next to understand the compute model trade-offs, and `docs/SECURITY-REVIEW.md` for the things you should harden before production use.

---

## Troubleshooting

### "databricks: command not found"

The Databricks CLI is not installed or not on your PATH. Reinstall per https://docs.databricks.com/aws/en/dev-tools/cli/install and start a new terminal window.

### `databricks bundle deploy` fails with "permission denied"

Your authenticated identity does not have permission to create Unity Catalog objects, jobs, or apps in the target workspace. A workspace admin needs to grant your principal: `CREATE SCHEMA` on the target catalog, plus workspace-level permission to create jobs and apps. See `docs/IDENTITY.md`.

### `databricks bundle deploy` fails with "Catalog '...' does not exist"

The bundle expects a pre-existing catalog. See [Step 5](#step-5-ensure-the-target-catalog-exists). Either create the catalog first (needs `CREATE CATALOG` on the metastore, which is a separate permission from workspace admin and is usually held by metastore admins only), or override the catalog name to one that already exists by passing `--var "catalog=<your-existing-catalog>"` to `bundle deploy`.

### `stage_wheels_job` or `stage_models_job` fails with SSL or DNS errors

Your workspace's cluster network cannot reach PyPI or Hugging Face. Two options:

- **Allow-list the outbound destinations.** Talk to your network team about adding `pypi.org`, `files.pythonhosted.org`, and `huggingface.co` (plus their CDN hosts) to the workspace's egress allow-list.
- **Pre-stage offline.** See [Offline workspace](#offline-workspace) below.

### Offline workspace

If outbound internet access from the cluster is not possible, you can pre-stage the wheels and models manually.

1. On a machine with internet access, replicate the downloads:
   - `pip download pyannote.audio==4.0.0 faster-whisper silero-vad soundfile huggingface_hub jsonschema transformers torchvision -d ./wheels`
   - `huggingface-cli download Systran/faster-whisper-large-v3 --local-dir ./models/Systran-faster-whisper-large-v3`
   - `huggingface-cli download pyannote/speaker-diarization-community-1 --local-dir ./models/pyannote-speaker-diarization-community-1 --token <your-hf-token>`
2. Upload to the corresponding Volume paths:
   - `databricks fs cp -r ./wheels dbfs:/Volumes/<catalog>/<schema>/models/wheels/ -p dev`
   - `databricks fs cp -r ./models dbfs:/Volumes/<catalog>/<schema>/models/ -p dev`
3. Skip the `stage_wheels_job` and `stage_models_job` runs; only run `setup_schema_job`.

### App says "Upload failed: Permission denied"

The App's service principal does not have `WRITE VOLUME` on the inbox Volume. The bundle's `resources/app.yml` declares this binding, but on some workspaces the App's identity needs to be granted explicitly. From a notebook:

```sql
GRANT WRITE VOLUME ON VOLUME audio_transcribe_dev.transcription.inbox
  TO `<app-service-principal-name>`;
```

### Transcribe Job fails on cluster startup

The most common cause is GPU SKU unavailability in the workspace's region. Try a different SKU by overriding `transcribe_node_type` in `databricks.yml` (e.g. switch from `Standard_NC4as_T4_v3` to `Standard_NC8as_T4_v3`). For AWS workspaces, equivalent SKUs are `g4dn.xlarge` (T4), `g5.xlarge` (A10G).

### "AttributeError: module 'torchvision' has no attribute 'extension'"

This means the runtime's torchvision was imported before the isolated env was activated. The bundle handles this; if you see it after modifying `src/notebooks/transcribe.py`, ensure the `_activate_isolated_env()` call still runs before any non-stdlib imports.

### The App is stuck on "Triggering Job..."

The App's service principal does not have permission to start the transcribe Job. Grant it `CAN MANAGE RUN` on `transcribe_job`. From the workspace UI: **Workflows > Jobs > transcribe_job > Permissions**.
