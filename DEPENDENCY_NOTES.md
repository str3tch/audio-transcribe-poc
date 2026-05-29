# Dependency design notes

Background on the wheels-in-Volume approach used by `transcribe.py` and why this bundle does not use a custom container image. Read this before changing the dependency strategy.

## The problem this avoids

`pyannote.audio` 4.x (and modern NeMo) require a recent torch + matched torchvision/torchaudio/lightning set. Databricks ML GPU runtimes pin an older self-consistent torch family. Running `%pip install pyannote.audio==4.0.0` at notebook startup partially upgrades the runtime's torch and leaves it in an ABI-inconsistent state, producing failures like:

- `AttributeError: partially initialized module 'torchvision' has no attribute 'extension'` (torch upgraded, torchvision didn't)
- `RuntimeError: operator torchvision::nms does not exist` (binary symbols moved)
- `ImportError: cannot import name '_ExtendedAttributes' from 'opentelemetry.util.types'` (runtime's opentelemetry shadows our newer one)
- `numpy 1.x vs 2.x` kernel crash on startup

## How the wheels-in-Volume approach works

1. `stage_wheels.py` runs once per environment. It uses the cluster's pip to `pip download` pyannote.audio plus the entire transitive dep tree (~3 GB of wheels) into `/Volumes/<catalog>/<schema>/models/wheels/`. Because the cluster has network access (unlike many client laptops), this happens cleanly through whatever pip mirror the workspace is configured to use.

2. `transcribe.py` bootstraps at job start: `pip install --no-index --find-links=/Volumes/.../wheels --target=/local_disk0/audio_env <packages>`. The `--target` flag puts the install in a separate directory; the runtime's torch and friends are not touched.

3. `transcribe.py` then prepends `/local_disk0/audio_env` to `sys.path`, removes the runtime's `/databricks/python/...` paths from `sys.path`, and purges any pre-imported runtime modules (Databricks loads `opentelemetry`, `mlflow`, and others at notebook startup). Subsequent imports resolve from the isolated env.

This achieves the same isolation a custom container image would, without registry plumbing.

## Why not a custom container?

A Databricks Container Services image with pre-baked deps would be the textbook solution, and would skip the ~4-min bootstrap install per cold cluster start. The wheels-in-Volume approach was chosen for v1 because:

- No container registry to set up, push to, or hand off
- Dependencies can be updated by re-running `stage_wheels_job`, no rebuild or push step
- Works under SSL-restricted environments (pre-staged wheels can be uploaded manually if the cluster can't reach PyPI)
- Cold-start overhead is amortised by Job Compute Pools or long-lived clusters; not a hard ceiling

If transcription volume becomes high enough that the ~4 min bootstrap dominates per-file latency, a container becomes worth the operational overhead. The bundle's `transcribe.py` is structured so swapping in a container is a delete (remove the bootstrap function) rather than a rewrite.

## Required wheels

`stage_wheels.py` pins:
- `pyannote.audio==4.0.0`
- `torchvision` (must be installed explicitly so the isolated env shadows the runtime's torchvision; if absent, Python falls back to the runtime's incompatible version)
- `transformers` (same reason; faster-whisper imports it indirectly)
- `faster-whisper`, `silero-vad`, `soundfile`, `huggingface_hub`, `jsonschema`

All other deps are pulled transitively. The full set runs to ~80 wheels.

## Required model files

`stage_models.py` downloads from Hugging Face into `/Volumes/<catalog>/<schema>/models/`:
- `Systran/faster-whisper-large-v3` (~3 GB, public)
- `pyannote/speaker-diarization-community-1` (~30 MB, **gated**: requires HF token and one-time gate acceptance, see README)

If you swap to a different ASR or diarisation model, update both `stage_models.py` and the `Diariser` registry in `src/lib/diarisation.py`.

## Pitfalls if you change deps

- Any new dep that pyannote, transformers, or faster-whisper might `import` needs to be in the wheels Volume AND will be auto-detected by the isolated-env discovery in `transcribe.py`. The discovery scans `/local_disk0/audio_env` at runtime so manual maintenance of an "isolated package list" is not required.
- Pyannote 4.x's checkpoints contain pickled Python classes. PyTorch 2.6+ defaults to `weights_only=True` which refuses to unpickle them. `lib/diarisation.py` patches `torch.load` to override this for the diarisation pipeline only. If you change pyannote to a version that uses `safetensors` end-to-end, the patch can be removed.
- The bootstrap install is ~4 min on a fresh cluster. Use a Job Compute Pool or long-lived cluster for steady throughput. The first file on a cold cluster pays this once; subsequent files on the same warm cluster do not.

## What to revisit later

- For steady-state throughput, switch to a Job Compute Pool so the wheels stay installed across runs.
- If pyannote.audio gets distributed as `safetensors`-only checkpoints, drop the `torch.load` patch.
- If the workspace's pip proxy reliably mirrors all required versions, the wheels staging step can be moved to a build pipeline rather than a notebook job.
