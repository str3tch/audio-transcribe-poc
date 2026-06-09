# Security Review

## Methodology

Manual adversarial code review of the `audio-transcribe-poc` Databricks Asset Bundle, conducted against the file set shipped in `customer-handover/audio-transcribe-poc/`. The review assumes a hostile internal user who has legitimate access to the Databricks App (i.e., can upload audio and trigger Job runs) and is looking for privilege escalation, data exfiltration, or arbitrary code execution. It also considers the supply-chain trust boundary around the UC Volume that holds Python wheels and model weights.

The review was driven by the categories in the task brief (SQL injection, XSS, path traversal, identity/privilege, secret handling, data egress, input validation, error message leakage, notebook execution context, third-party CDN, pickle deserialisation, pip-install from a writable Volume). Every finding cites a specific file and line. Where a category was reviewed and no issue was found, it is listed at the end under "Categories examined and found clean".

The POC is being delivered for evaluation in a sandbox workspace. Findings are framed as "what would a sandbox-to-production hardening pass need to address", plus anything that is genuinely broken at the POC tier.

## Scope

In scope:
- `src/app/app.py` (Streamlit App)
- `src/notebooks/transcribe.py` (Job notebook)
- `src/notebooks/stage_wheels.py`, `stage_models.py`, `setup_schema.py` (one-off setup)
- `src/lib/` (chunking, diarisation, stitching, schema, provenance)
- `resources/*.yml` (bundle resource definitions)
- `schemas/transcript.schema.json`

Out of scope:
- Underlying Databricks platform security (Apps runtime, Jobs scheduler, Unity Catalog enforcement)
- The trustworthiness of the upstream model weights themselves
- Operational concerns (audit log retention, key rotation cadence) not visible in code

## Summary

| # | Severity | Finding | Category |
|---|---|---|---|
| 1 | 🔴 Critical | Job notebook installs Python packages from a UC Volume on every run; anyone with `WRITE VOLUME` on `models` achieves RCE | Supply chain / pip --target |
| 2 | 🔴 Critical | Transcribe Job accepts arbitrary `file_path` parameter with no inbox-Volume containment check | Input validation |
| 3 | 🟡 High | App's transcript lookup races across users; one user can see another user's latest transcript | Identity / multi-tenancy |
| 4 | 🟡 High | Transcript segment text is rendered with `unsafe_allow_html=True`; XSS via crafted audio is plausible | XSS |
| 5 | 🟡 High | `torch.load` is monkey-patched globally to `weights_only=False`; widens pickle-deserialisation trust beyond the diariser | Pickled checkpoint |
| 6 | 🟢 Medium | `stage_wheels.py` resolves dependencies from PyPI without hash pinning (`--require-hashes`) | Supply chain |
| 7 | 🟢 Medium | `torch.hub.load("snakers4/silero-vad")` in `chunking.py` reaches out to GitHub at runtime; contradicts the "self-contained, no network" claim | Data egress |
| 8 | 🟢 Medium | Job failure stack traces are surfaced to the App user and written to the `runs` Delta table | Error message leakage |
| 9 | 🟢 Low | No upload rate-limiting in the App; a user can spam Job runs up to `max_concurrent_runs` plus queue depth | Abuse |
| 10 | 🟢 Low | Source audio MIME / magic-number not validated, only file extension | Input validation |
| 11 | 🟢 Low | `processed_by` from `ctx.userName()` is recorded in the transcript but is the Job's run-as identity, not the App user | Provenance accuracy |

---

## Critical findings (must fix before any production use)

### 1. 🔴 RCE via writable wheels Volume

**Category:** Supply chain / pip install --target from a writable UC Volume
**Location:** `src/notebooks/transcribe.py:82-98`, `src/notebooks/stage_wheels.py:50-64`

**What the bug is.** On every Job run, `transcribe.py` runs:

```python
subprocess.run([
    sys.executable, "-m", "pip", "install",
    "--no-cache-dir", "--no-index",
    "--find-links", wheels_dir,   # /Volumes/<catalog>/<schema>/models/wheels
    "--target", ISOLATED_ENV,
    "pyannote.audio==4.0.0", "torchvision", "transformers", ...
], check=True)
```

`wheels_dir` is `/Volumes/<catalog>/<schema>/models/wheels` (`transcribe.py:159`). `pip install --no-index --find-links=...` will install whatever wheels it finds in that directory and let pip pick the "best" wheel by version/compatibility heuristics. There are no hashes pinned, no signature checks, no allowlist of wheel filenames.

**What the impact is.** Any principal with `WRITE VOLUME` on the `models` Volume can place a malicious wheel (e.g. `transformers-9999.0.0-py3-none-any.whl` with a malicious `setup.py` or top-level import side-effect) into the wheels directory. The next Job run picks up the higher version, installs it under `--target`, and imports it. The import executes attacker-controlled Python as the Job's service principal. From there the attacker has whatever Unity Catalog grants the SP has: at minimum read on `inbox` (uploaded audio of real interview subjects), write on `outbox` (can replace transcripts), write on the `runs` table, and potentially much more depending on group memberships.

This is the standard `pip install --find-links <writable-dir>` foot-gun and it is exploitable even by a curious internal user, not just a sophisticated attacker.

**Recommended fix.**

Pick one (in increasing strength):

1. (Minimum) Tighten Unity Catalog grants on the `models` Volume to `WRITE VOLUME` for exactly one identity, the SP that runs `stage_wheels_job`. No human users, no other SPs. Document the boundary in `docs/IDENTITY.md`.

2. (Better) Move from `pip install --find-links` to `pip install --require-hashes` with a checked-in `requirements.txt` listing every wheel and its SHA-256. Re-running `stage_wheels.py` would refresh the file and require a PR review.

3. (Best) Replace the wheels-Volume bootstrap with a custom container image built in CI, signed, and referenced by digest. This is the textbook fix and the team has already noted it as a follow-up in `DEPENDENCY_NOTES.md`.

For the POC handoff, option 1 is the minimum bar and should be applied before any production rollout.

**Status as shipped:** Mitigation documented in `docs/IDENTITY.md`. Permission grants must be set by the deploying admin before production rollout; the code change is not required for the POC tier.

---

### 2. 🔴 Job accepts arbitrary `file_path` with no containment check

**Category:** Input validation / authorisation
**Location:** `src/notebooks/transcribe.py:142, 150-151`

**What the bug is.** The transcribe Job notebook reads `file_path` straight from the widget:

```python
file_path = dbutils.widgets.get("file_path")
...
assert file_path, "file_path parameter is required"
assert os.path.isfile(file_path), f"audio file not found: {file_path}"
```

No check that `file_path` actually sits inside the inbox Volume. A caller can pass anything readable by the Job's identity (e.g. `/Volumes/some-other-volume/credentials.txt`, `/Workspace/Users/.../private.py`, `/etc/hostname`).

The App is one caller but it isn't the only possible caller. Anyone with `CAN_MANAGE_RUN` on the Job (or who triggers it via the bundle CLI) can supply an arbitrary path.

**What the impact is.** Given the Job's service principal identity (run-as in prod), an attacker can:

- Compute and exfiltrate SHA-256 of any file the SP can read. The hash is written to the `runs` Delta table (`source_sha256`) and surfaced in the transcript JSON (`source.sha256`).
- Have Whisper attempt to "transcribe" the file. Most non-audio files cause `sf.info()` to throw, but the exception is written to `runs.error_message` (truncated to 2000 chars) and printed in driver logs, leaking file existence and partial content for files the SP can read.
- Pollute the `outbox` with attacker-named JSON entries.
- For paths that happen to look like audio (e.g. a `.wav` from a different sensitive Volume), full transcription is attempted, and the resulting transcript JSON is written to the outbox where the App reads it back. Data exfiltration of audio from any Volume the SP can read.

Impact is bounded by what the Job SP can read. In a tightly-scoped POC where the SP only has READ on the inbox Volume this is contained. In any environment where the SP has broader UC read grants, this is a real exfil path.

**Recommended fix.** Add an explicit containment check at the top of the notebook:

```python
expected_prefix = f"/Volumes/{catalog}/{schema_name}/{volume_inbox}/"
assert file_path.startswith(expected_prefix), (
    f"file_path must be inside the inbox Volume; got {file_path!r}"
)
# Also reject path traversal in the suffix
assert ".." not in file_path
```

And add `volume_inbox` to the Job's `base_parameters` in `resources/jobs.yml` so the assertion knows the expected prefix.

**Status as shipped: Fixed.** `src/notebooks/transcribe.py` now normalises the path with `os.path.normpath`, raises `ValueError` if it does not start with `/Volumes/{catalog}/{schema}/{volume_inbox}/`, and raises `FileNotFoundError` if the file is missing. `resources/jobs.yml` passes `volume_inbox` to the notebook so the prefix is known at runtime.

---

## High findings (should fix before broad rollout)

### 3. 🟡 Transcript-lookup race across users (multi-tenancy leak)

**Category:** Identity / multi-tenancy
**Location:** `src/app/app.py:178-193, 343-348`

**What the bug is.** When a Job run finishes, the App calls `find_latest_transcript()` which lists the entire `outbox` Volume directory and returns the newest JSON:

```python
entries = list(client.files.list_directory_contents(outbox_path))
json_entries = [e for e in entries if (e.name or "").endswith(".json") ...]
latest = max(json_entries, key=_entry_mtime)
```

There is no correlation between the run the user just polled and the file returned. The comment at `app.py:340-342` calls this out explicitly: "Just find the most-recently-written JSON in the outbox."

**What the impact is.** If user A and user B trigger transcriptions, and user B's Job happens to finish first while user A is still polling, then when A's Job finishes A will be shown B's transcript (because B's transcript was the newest at the moment A queried). A then sees:

- The full transcript text of B's audio (potentially a confidential interview)
- The path of B's source file in the inbox Volume
- The `processed_by` identity that ran B's Job

This is a real cross-user data leak in any environment where multiple users share the App. The App has `READ VOLUME` on the outbox (correctly scoped) but does not partition by user, run_id, or session.

**Recommended fix.** Have the App track the `run_id` it just submitted and look up the matching transcript by name. The Job already names the output file `{job_run_id}.json` (with hyphens normalised to underscores) at `transcribe.py:220`, so the App can deterministically reconstruct the path:

```python
expected_name = f"{run_id}.json"   # or _ for - if the Job uses Databricks run_id
outbox_path = _volume_to_path(OUTBOX_VOLUME)
target = f"{outbox_path}/{expected_name}"
resp = client.files.download(target)
```

A short retry loop accommodates the gap between "Job marked success" and "file fully flushed". This is a small change with no breaking impact on the rest of the App.

**Status as shipped: Fixed.** `find_latest_transcript()` has been replaced by `fetch_transcript_for_run(client, run_id)` in `src/app/app.py`. The Job names its output file by Databricks run_id; the Jobs API run_id and the Databricks run_id are the same integer so the App reconstructs the target filename deterministically. A 6-attempt retry covers the brief window between "Job success" and "file flushed".

---

### 4. 🟡 XSS via `unsafe_allow_html=True` on transcript segments

**Category:** XSS in rendered output
**Location:** `src/app/app.py:236-243, 267-276`

**What the bug is.** The App renders speaker badges and transcript segments via `st.markdown(..., unsafe_allow_html=True)`:

```python
st.markdown(
    f"<div style='margin-bottom: 14px;'>"
    f"<span style='background-color:{colour}; ...'>{speaker}</span> "
    f"<span style='color: #666; ...'>{ts}</span>"
    f"<div style='margin-top: 4px; ...'>{seg['text']}</div>"
    f"</div>",
    unsafe_allow_html=True,
)
```

`seg['text']` is ASR output for audio uploaded by the user. None of the interpolated fields are HTML-escaped. `speaker` is normalised to `Speaker_N` and `ts` is a numeric timestamp (both safe), but `seg['text']` is fully user-influenced.

**What the impact is.** Two scenarios:

1. **Crafted-audio XSS.** A determined attacker uploads audio that says something like "less than script greater than alert one less than slash script greater than". Whisper transcribes natural speech and is biased toward natural language tokens, so this is unlikely to produce literal `<script>` in the output, but it is not impossible: prompt-leakage tricks and certain hallucination modes have been shown to emit punctuation including angle brackets. If the model emits `<img src=x onerror=...>` the App will render it as live HTML inside the user's browser session against the App's domain.

2. **Compromised model / future model swap.** If the transcript JSON is ever sourced from somewhere other than this specific Whisper model (e.g. a translation post-process, a model swap, a manual edit step), the assumption that "model output is benign" stops holding.

Impact is bounded by what the App allows in the user's session. The App's runtime identity has `WRITE VOLUME` on inbox and `READ VOLUME` on outbox, plus `CAN_MANAGE_RUN` on the Job. An XSS payload could trigger arbitrary Job runs, exfiltrate the outbox listing, or upload further files into the inbox.

**Recommended fix.** Escape `seg['text']` (and any other model-derived string) before substituting into HTML:

```python
import html
...
f"<div ...>{html.escape(seg['text'])}</div>"
```

Or, simpler, render the transcript as a plain Streamlit element. Only the speaker badge needs HTML for the coloured pill; the body text can be `st.write(seg['text'])`.

**Status as shipped: Fixed.** `src/app/app.py` now `html.escape()`s both `seg['text']` and `speaker` before substituting into the rendered markup. Layout and colour palette are unchanged.

---

### 5. 🟡 `torch.load` monkey-patched globally to `weights_only=False`

**Category:** Pickled checkpoint deserialisation
**Location:** `src/lib/diarisation.py:43-57`

**What the bug is.** To load pyannote checkpoints under PyTorch 2.6+, the diariser replaces `torch.load` with a wrapper that forces `weights_only=False`:

```python
_orig_load = torch.load
def _load_full(*args, **kwargs):
    kwargs["weights_only"] = False
    return _orig_load(*args, **kwargs)
torch.load = _load_full
```

The patch is never restored. After this runs (once at first `Diariser._load`), every subsequent `torch.load` call anywhere in the process (faster-whisper, silero-vad, transformers, anything that imports torch) runs in pickle-deserialisation mode.

**What the impact is.** Combined with finding #1 (writable wheels Volume) or any future scenario where an attacker can influence a checkpoint file the Job loads, arbitrary code execution becomes more reachable. On its own this is not exploitable, but it widens the trust boundary: every file ever passed to `torch.load` is now an RCE vector, not just the pyannote checkpoint.

**Recommended fix.** Scope the patch to the single call that needs it, using a context manager:

```python
import contextlib

@contextlib.contextmanager
def _allow_full_load():
    _orig = torch.load
    def _patched(*args, **kwargs):
        kwargs["weights_only"] = False
        return _orig(*args, **kwargs)
    torch.load = _patched
    try:
        yield
    finally:
        torch.load = _orig

# in _load:
with _allow_full_load():
    self._pipeline = Pipeline.from_pretrained(self.model_dir)
```

This keeps the strict default everywhere else.

**Status as shipped: Fixed.** `src/lib/diarisation.py` defines `_allow_full_torch_load()` as a `contextlib.contextmanager` and wraps only the `Pipeline.from_pretrained()` call. The `torch.load` original is restored in the `finally` block, so every other `torch.load` call in the process (faster-whisper, etc.) keeps the safer `weights_only=True` default.

---

## Medium findings

### 6. 🟢 Wheel resolution without hash pinning

**Category:** Supply chain
**Location:** `src/notebooks/stage_wheels.py:50-64`

`pip download pyannote.audio==4.0.0 torchvision transformers ...` resolves the full transitive tree from PyPI without `--require-hashes`. A typosquat, a compromised upstream maintainer account, or a transient mirror compromise during the one-off `stage_wheels_job` run lands a malicious wheel in the Volume, where it then gets installed on every subsequent Job (see finding #1).

Lower severity than #1 because it is a one-shot setup job that runs at deploy time under the deploying user's identity, not on every transcription. But it is the upstream source for the wheels Volume so it sets the supply-chain trust floor.

**Recommended fix.** Generate a `requirements.lock` with hashes (e.g. via `pip-compile --generate-hashes`) and feed it to `pip download --require-hashes -r requirements.lock`. Commit the lock file to the repo. Re-running `stage_wheels_job` then becomes a deterministic, reviewable change.

---

### 7. 🟢 Runtime network egress to GitHub via `torch.hub.load`

**Category:** Data egress
**Location:** `src/lib/chunking.py:65-69`

The chunking module loads the Silero VAD model with:

```python
model, utils = torch.hub.load(
    repo_or_dir="snakers4/silero-vad",
    model="silero_vad",
    trust_repo=True,
)
```

`torch.hub.load` reaches out to GitHub to clone the repo (cached in `~/.cache/torch/hub`) and runs Python code from it (`trust_repo=True` suppresses the prompt). This contradicts the bundle's stated "self-contained, no network at runtime" posture (`transcribe.py:162-163` sets `HF_HUB_OFFLINE=1` for HuggingFace; `torch.hub` is not affected).

It only fires when an audio file is longer than `MAX_CHUNK_SECONDS` (30 min), so most POC traffic won't hit it, but a 60-min interview triggers an outbound request to github.com from inside the Job cluster.

**Impact.** Two angles:

1. **Reliability.** In an SSL-restricted environment (the README mentions this is a real consideration), the first long file fails because GitHub is unreachable. The failure is silent until that file arrives.
2. **Supply chain.** `trust_repo=True` runs whatever Python the snakers4/silero-vad repo's `hubconf.py` ships. A repo compromise (account takeover) lands arbitrary code in the Job.

**Recommended fix.** Stage the silero-vad model into the models Volume alongside the other model weights, and load it with `torch.hub.load(..., source='local')` or by directly loading the bundled `.jit` file from disk. Add `silero-vad` to `stage_models.py` so it is pre-cached and never pulled at runtime.

---

### 8. 🟢 Stack traces surfaced to App user and persisted to Delta

**Category:** Error message leakage
**Location:** `src/app/app.py:352-354`; `src/notebooks/transcribe.py:413-433`

The App displays the Job's `state_message` verbatim:

```python
msg = run.state.state_message if run.state else "(no message)"
progress.error(f"❌ Job failed ({result_state.value if result_state else '?'})")
st.code(msg)
```

`state_message` for a failed notebook contains the unhandled Python exception and often the Databricks-side wrapper traceback. This can reveal:

- Internal Volume paths (e.g. `/Volumes/audio_transcribe/transcription/inbox/...`)
- Service principal identity (in some error contexts)
- Versions and stack frames of the audio ML libraries (useful recon for an attacker)

Separately, `transcribe.py:413-433` catches the exception, formats `err = f"{type(e).__name__}: {e}"`, and writes the first 2000 chars to `runs.error_message`. Anyone with read on the `runs` table sees the same traceback. Driver logs (via `print()` and `traceback.print_exc()`) hold the full trace.

**Impact.** Low on a single-tenant POC. Medium when the App is shared by users who shouldn't see each other's audit data. The `runs` table is the official audit trail; populating it with raw stack traces means the audit trail itself carries sensitive operational detail.

**Recommended fix.**

- App side: show a generic "Job failed; run ID: <id>" message to the user; log the full trace only to the App's server logs.
- Job side: keep the exception type/message in `runs.error_message`, but strip the traceback. Or store the traceback in a separate column with tighter grants.

**Status as shipped: App side fixed.** `src/app/app.py` now shows only the run ID and a generic "Contact your admin" message on failure, not the `state_message`. The `runs` table still receives `f"{type(e).__name__}: {e}"` truncated to 2000 chars (no traceback). Restricting `SELECT` on `runs` to an operations group is recommended before production.

---

## Low / informational

### 9. 🟢 No App-side rate limiting

**Category:** Abuse
**Location:** `src/app/app.py:291-335`; `resources/jobs.yml:10`

A user can submit uploads back-to-back. `max_concurrent_runs: 4` caps in-flight Job runs but does not stop a user queueing dozens of requests. Each run costs GPU compute. No per-user cap, no token bucket.

**Recommended fix.** For the POC tier this is acceptable since user count is small. For production: track per-user submissions in `runs` and refuse if more than N in the last hour. Also worth setting a workspace-level budget alert.

### 10. 🟢 File-extension allowlist, not magic-number check

**Category:** Input validation
**Location:** `src/app/app.py:130-132`

```python
ext = os.path.splitext(uploaded_file.name)[1].lower()
if ext not in ALLOWED_EXTENSIONS:
    raise ValueError(f"Unsupported file extension: {ext}")
```

Only the extension is checked; the file contents are not. A `.wav` file can contain arbitrary bytes. Impact is bounded because the Job feeds it to `soundfile.info()` which throws on non-audio. The user just sees a Job failure. The bigger risk would be a malformed audio file that crashes `libsndfile` or `pyannote` ungracefully, but this is denial-of-self, not escalation.

**Recommended fix.** Optional. A magic-number sniff (first few bytes) before upload tightens the contract. Not required for POC.

### 11. 🟢 `processed_by` records the Job SP, not the App user

**Category:** Provenance accuracy (not a security bug, but worth documenting)
**Location:** `src/notebooks/transcribe.py:222-226`; `schemas/transcript.schema.json:33-36`

```python
ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
try:
    processed_by = str(ctx.userName().get())
except Exception:
    processed_by = "unknown"
```

In dev (run_as is the deploying user), `processed_by` is that user. In prod (run_as is the service principal in `databricks.yml:75-77`), `processed_by` is the SP name. The schema describes the field as "Workspace identity (service principal or user) that ran the Job" so this is internally consistent, but it does NOT identify the App user who triggered the upload. If the customer expects evidentiary chain of custody to identify the human caller, the App needs to pass its caller identity through as a Job parameter and the Job must record it separately from `processed_by`.

**Recommended fix.** Add a `submitted_by` field. The App's Streamlit context exposes the calling user via the `X-Forwarded-Email` header in Databricks Apps. Pass it as a Job parameter, store it in `runs` and in the transcript JSON. Also add `submitted_by` to `transcript.schema.json`.

---

## Categories examined and found clean

- **SQL injection.** All three `spark.sql` calls in `transcribe.py` (lines 241, 378, 420) use parameter binding via `args={...}`. The only f-string substitution into SQL is the fully-qualified table name (`{fq_runs_table}`), which is built from bundle variables, not user input. `setup_schema.py:23` interpolates the table name into a `CREATE TABLE IF NOT EXISTS`; same story, bundle-variable origin, not user-controlled. Safe.
- **Path traversal on upload.** `app.py:130-137` strips the user-supplied filename and rebuilds the target as `<inbox>/<uuid>.<ext>` where `ext` is validated against an allowlist. A filename of `../../../etc/passwd.wav` cannot escape the inbox.
- **Secrets in code.** No hard-coded tokens. `HF_TOKEN` is wired from `secrets/audio_transcribe/hf_token` in `jobs.yml:123`. The secret is not printed by `stage_models.py` (only checked for presence at line 55-59).
- **Notebook code injection via parameters.** `dbutils.widgets.get` returns the string verbatim; no `exec`, `eval`, or `subprocess` shell=True on user input. Job parameters reach `spark.sql` only via parameter binding (see above).
- **External CDN dependencies in the App.** App imports only Streamlit and the Databricks SDK. No `<script src="https://...">` tags, no `st.components.v1.html` calls. Streamlit's own static assets ship with the Databricks Apps runtime.
- **Token logging.** Grepped for `print(token)`, `logger.info(...token...)`, etc. `HF_TOKEN` is passed as a function argument to `snapshot_download` (`stage_models.py:81`) and never echoed.
- **Spot / preemption.** `aws_attributes.availability: ON_DEMAND` is set, preventing reclaim of in-flight runs.
- **`assert` in production.** Two asserts in `transcribe.py` (`file_path required`, `cuda available`). These vanish under `python -O` but notebooks are not run with `-O` on Databricks, so functionally safe. Worth replacing with explicit `if not X: raise` if anyone ever moves the code out of notebooks.
- **Schema permissiveness.** `transcript.schema.json` sets `additionalProperties: false` and enforces patterns on speaker labels and SHA-256 hex digests. Output cannot smuggle extra fields.

---

## Trust boundaries (informational, not findings)

These are the assumptions the security posture rests on. Findings #1 and #2 are findings only because of these assumptions; if the assumptions are tightened, the findings reduce in severity.

1. **`WRITE VOLUME` on `models` is restricted to the staging service principal.** Anyone else with this grant can compromise every future Job run via finding #1. Recommend: explicitly list grants in a `grants.yml` or equivalent and review at deploy time.

2. **The Job's run-as service principal (`databricks.yml:75-77`) has UC grants scoped to the catalog this bundle owns.** If the SP has broader read grants, finding #2 (arbitrary `file_path`) becomes an exfil channel.

3. **`READ VOLUME` on `outbox` is granted to the App's runtime identity.** The App lists the entire outbox to find the latest transcript (finding #3). If the outbox is ever shared across bundles or used as a generic transcript dump, the App should be scoped to read only its own outputs.

4. **The HF token is the only secret in the bundle.** It is stored in a Databricks secret scope (`audio_transcribe/hf_token`). Anyone with read on the secret scope can read it. Recommend ACLing the scope to the deploying SP only.

5. **No row-level security on `runs` table.** Anyone with `SELECT` on the table sees every run from every user. The schema does not include the App-user identity (see finding #11), so RLS is not currently possible without schema changes. Acceptable for POC; revisit if multi-tenant.

6. **Models in `/Volumes/.../models/` are trusted.** The pyannote checkpoint is loaded with `weights_only=False` (i.e. arbitrary pickle deserialisation). If anyone other than the staging SP can write to the models Volume, they can compromise the Job (same boundary as finding #1).

7. **Databricks Apps run as the workspace SP that owns the App, not as the calling user.** The App's identity grants (`WRITE VOLUME` on inbox, `READ VOLUME` on outbox, `CAN_MANAGE_RUN` on the Job) apply to every App call regardless of which user clicked Transcribe. There is no per-user authorisation layer in the App today; it relies on the workspace's authentication to gate App access. Acceptable for a single-team POC; production rollout needs an explicit auth model.
