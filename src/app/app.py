"""Audio Transcribe POC. Streamlit Databricks App.

Flow:
1. User uploads an audio file.
2. App writes it to the inbox Volume under a unique job_id.
3. App triggers the transcription Job via the Jobs API with file_path + language.
4. App polls the Job run until terminal.
5. On success, reads the transcript JSON from the outbox Volume and renders it.
6. On failure, surfaces the error message from the run state.

Resources injected by the DAB at deploy time as env vars (see app.yaml):
  TRANSCRIBE_JOB_ID  — the Job ID to trigger
  INBOX_VOLUME       — UC full name (cat.schema.volume) for uploaded files
  OUTBOX_VOLUME      — UC full name (cat.schema.volume) for transcripts
"""

from __future__ import annotations

import html
import json
import os
import time
import uuid

import streamlit as st
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.jobs import RunLifeCycleState, RunResultState


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

JOB_ID = int(os.environ.get("TRANSCRIBE_JOB_ID", "0"))
INBOX_VOLUME = os.environ.get("INBOX_VOLUME", "")
OUTBOX_VOLUME = os.environ.get("OUTBOX_VOLUME", "")

MAX_UPLOAD_MB = 500
ALLOWED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}
POLL_INTERVAL_SECONDS = 5
TERMINAL_STATES = {
    RunLifeCycleState.TERMINATED,
    RunLifeCycleState.INTERNAL_ERROR,
    RunLifeCycleState.SKIPPED,
}

# Stable palette for speaker badges. Speakers are normalised to Speaker_0, _1, ...
# in order of first appearance, so the same speaker always gets the same colour
# within a transcript.
SPEAKER_PALETTE = [
    "#1f77b4",  # blue
    "#d62728",  # red
    "#2ca02c",  # green
    "#9467bd",  # purple
    "#ff7f0e",  # orange
    "#17becf",  # cyan
    "#e377c2",  # pink
    "#8c564b",  # brown
]


# ---------------------------------------------------------------------------
# Page setup
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Audio Transcribe",
    page_icon="🎙️",
    layout="wide",
)

# Compact header
st.title("🎙️ Audio Transcribe")
st.caption(
    "Speaker-attributed transcription for interview audio. "
    "Upload a file, wait for the Job to complete, and a structured transcript "
    "with speaker labels appears below."
)

# Sidebar with info
with st.sidebar:
    st.markdown("### About")
    st.markdown(
        "- **ASR**: faster-whisper-large-v3\n"
        "- **Diarisation**: pyannote/speaker-diarization-community-1\n"
        "- **Output**: JSON with full provenance (model hashes, source SHA-256, run IDs)\n"
        "- **Supported audio**: " + ", ".join(sorted(e.lstrip(".") for e in ALLOWED_EXTENSIONS)) + "\n"
        f"- **Max upload**: {MAX_UPLOAD_MB} MB"
    )
    st.markdown("---")
    st.markdown(
        "Files are processed asynchronously on a GPU cluster. A 30 min "
        "interview typically takes 5 to 20 minutes end-to-end depending on whether "
        "the cluster is cold or warm."
    )


if not JOB_ID or not INBOX_VOLUME or not OUTBOX_VOLUME:
    st.error(
        "App is missing required config (TRANSCRIBE_JOB_ID / INBOX_VOLUME / OUTBOX_VOLUME). "
        "Check the bundle deployment."
    )
    st.stop()


@st.cache_resource
def get_client() -> WorkspaceClient:
    """SDK picks up workspace auth from the App's runtime identity."""
    return WorkspaceClient()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _volume_to_path(volume_fqn: str) -> str:
    """Convert UC full name (cat.schema.volume) to filesystem path."""
    parts = volume_fqn.split(".")
    if len(parts) == 3:
        return f"/Volumes/{parts[0]}/{parts[1]}/{parts[2]}"
    return volume_fqn  # already a filesystem path


def write_upload_to_volume(client: WorkspaceClient, uploaded_file, job_id: str) -> str:
    """Upload the file to the inbox Volume via the Files API; return the path.

    Databricks Apps don't get a FUSE mount of UC Volumes — direct filesystem
    open() against `/Volumes/...` fails with ENOENT. The Files API on the
    Workspace SDK is the supported way for App code to write to Volumes.
    """
    ext = os.path.splitext(uploaded_file.name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file extension: {ext}")
    inbox_path = _volume_to_path(INBOX_VOLUME)
    target = f"{inbox_path}/{job_id}{ext}"
    # The SDK accepts a file-like; Streamlit's UploadedFile already supports read().
    client.files.upload(target, uploaded_file, overwrite=True)
    return target


def trigger_job(client: WorkspaceClient, file_path: str, language: str) -> int:
    """Trigger the transcription Job; return the run_id."""
    run = client.jobs.run_now(
        job_id=JOB_ID,
        job_parameters={"file_path": file_path, "language": language},
    )
    return run.run_id


def poll_run(client: WorkspaceClient, run_id: int, progress_placeholder):
    """Poll until the run reaches a terminal state. Returns the final run object."""
    started = time.time()
    while True:
        run = client.jobs.get_run(run_id=run_id)
        state = run.state
        lcs = state.life_cycle_state if state else None
        elapsed = int(time.time() - started)
        msg = (state.state_message or "") if state else ""
        progress_placeholder.info(
            f"⏱️  {lcs.value if lcs else '?'} — elapsed {elapsed//60:d}m {elapsed%60:02d}s  {msg}"
        )
        if lcs in TERMINAL_STATES:
            return run
        time.sleep(POLL_INTERVAL_SECONDS)


def _entry_mtime(entry) -> int:
    """Return the modification time of a Files API DirectoryEntry.

    SDK versions differ on the attribute name. Tries both before giving up.
    """
    return (
        getattr(entry, "last_modified", None)
        or getattr(entry, "modification_time", None)
        or 0
    )


def fetch_transcript_for_run(client: WorkspaceClient, run_id: int) -> dict | None:
    """Fetch the transcript JSON produced by a specific Jobs API run.

    The transcribe Job names its output file `{databricks_run_id}.json` (with
    any hyphens normalised to underscores). The Databricks run_id and the
    Jobs API run_id are the same integer, so the App can reconstruct the
    target filename deterministically. This avoids the "list outbox and pick
    newest" anti-pattern, which under realistic timing can return another
    user's transcript when two runs complete close together.

    Uses the Files API (no FUSE mount available in the App runtime).
    A short retry loop accommodates the brief window between "Job marked
    success" and "file flushed to the Volume".
    """
    outbox_path = _volume_to_path(OUTBOX_VOLUME)
    target = f"{outbox_path}/{str(run_id).replace('-', '_')}.json"
    last_err: Exception | None = None
    for _ in range(6):
        try:
            resp = client.files.download(target)
            return json.loads(resp.contents.read())
        except Exception as exc:
            last_err = exc
            time.sleep(1)
    raise FileNotFoundError(
        f"transcript file for run {run_id} not found in outbox after retries"
    ) from last_err


def _format_timestamp(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _speaker_colour(speaker_id: str) -> str:
    # Speaker_N → index N
    try:
        idx = int(speaker_id.split("_")[-1])
    except (ValueError, IndexError):
        idx = abs(hash(speaker_id)) % len(SPEAKER_PALETTE)
    return SPEAKER_PALETTE[idx % len(SPEAKER_PALETTE)]


def render_transcript(transcript: dict, source_audio_path: str | None = None) -> None:
    src = transcript["source"]
    lang = transcript["language"]
    stats = transcript["stats"]
    speakers = transcript["speakers"]

    duration = src["duration_seconds"]
    proc = stats["processing_seconds"]

    # Metric row
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Audio duration", _format_timestamp(duration))
    col2.metric("Language", lang["detected"].upper())
    col3.metric("Speakers", len(speakers))
    col4.metric("Processing time", f"{proc:.0f} s", help=f"Real-time factor: {stats['rtf']:.2f}")

    # Speaker breakdown
    with st.expander("Speaker breakdown", expanded=True):
        speaker_cols = st.columns(max(len(speakers), 1))
        for col, sp in zip(speaker_cols, speakers):
            with col:
                colour = _speaker_colour(sp["id"])
                pct = (sp["total_speech_seconds"] / duration * 100) if duration > 0 else 0
                st.markdown(
                    f"<div style='border-left: 4px solid {colour}; padding-left: 12px;'>"
                    f"<b style='color:{colour}'>{sp['id']}</b><br>"
                    f"<span style='font-size: 1.4em;'>{_format_timestamp(sp['total_speech_seconds'])}</span><br>"
                    f"<small>{pct:.0f}% of audio • {sp['turn_count']} turns</small>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

    # Audio playback (if the source file is still reachable)
    if source_audio_path and os.path.isfile(source_audio_path):
        with st.expander("🔊 Source audio"):
            st.audio(source_audio_path)

    # Run details (collapsed by default)
    with st.expander("Run details (provenance, model hashes, run ID)"):
        st.json({
            "job_run_id": transcript["job_run_id"],
            "created_at": transcript["created_at"],
            "source": src,
            "provenance": transcript["provenance"],
            "stats": stats,
        })

    # Transcript
    st.divider()
    st.subheader("Transcript")
    for seg in transcript["segments"]:
        # speaker is normalised to Speaker_N upstream and ts is numeric, both
        # safe. seg['text'] is model output (user-influenced audio in, text out)
        # so it must be HTML-escaped before inlining into the rendered markup.
        speaker = seg["speaker"]
        colour = _speaker_colour(speaker)
        ts = _format_timestamp(seg["start_seconds"])
        safe_text = html.escape(seg["text"])
        st.markdown(
            f"<div style='margin-bottom: 14px;'>"
            f"<span style='background-color:{colour}; color:white; padding: 2px 10px; "
            f"border-radius: 12px; font-size: 0.85em; font-weight: 600;'>"
            f"{html.escape(speaker)}</span> "
            f"<span style='color: #666; font-size: 0.85em; margin-left: 6px;'>{ts}</span>"
            f"<div style='margin-top: 4px; padding-left: 4px;'>{safe_text}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )

    st.download_button(
        label="⬇️ Download transcript JSON",
        data=json.dumps(transcript, indent=2),
        file_name=f"{transcript['job_run_id']}.json",
        mime="application/json",
        type="primary",
    )


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------

with st.form("upload"):
    uploaded = st.file_uploader(
        f"Audio file (max {MAX_UPLOAD_MB} MB)",
        type=[ext.lstrip(".") for ext in ALLOWED_EXTENSIONS],
        accept_multiple_files=False,
    )
    cols = st.columns([3, 1])
    with cols[0]:
        language = st.selectbox(
            "Language",
            options=["auto", "en", "fr", "es", "de", "it", "pt", "zh", "ja", "ar"],
            index=0,
            help="'auto' uses Whisper to detect the language from the first 30 seconds.",
        )
    with cols[1]:
        st.write("")  # vertical alignment hack
        st.write("")
        submitted = st.form_submit_button("Transcribe", type="primary", use_container_width=True)

if submitted:
    if uploaded is None:
        st.error("Please choose a file first.")
        st.stop()
    size_mb = uploaded.size / 1024 / 1024
    if size_mb > MAX_UPLOAD_MB:
        st.error(f"File is {size_mb:.0f} MB; max is {MAX_UPLOAD_MB} MB.")
        st.stop()

    client = get_client()
    job_id = uuid.uuid4().hex[:12]

    with st.spinner(f"Uploading {uploaded.name} ({size_mb:.1f} MB)..."):
        try:
            file_path = write_upload_to_volume(client, uploaded, job_id)
        except Exception as e:
            st.error(f"Upload failed: {e}")
            st.stop()
    st.success(f"📤 Uploaded {uploaded.name} ({size_mb:.1f} MB)")

    with st.spinner("Triggering transcription Job..."):
        run_id = trigger_job(client, file_path, language)
    st.info(f"🚀 Job run started: `{run_id}`")

    progress = st.empty()
    run = poll_run(client, run_id, progress)
    result_state = run.state.result_state if run.state else None

    if result_state == RunResultState.SUCCESS:
        progress.success("✅ Transcription complete")
        try:
            transcript = fetch_transcript_for_run(client, run_id)
        except Exception:
            transcript = None
        if transcript:
            # Source audio playback would require fetching the file back from
            # the Volume too; skipping for simplicity since the original file
            # is already known to the user (they uploaded it).
            render_transcript(transcript, source_audio_path=None)
        else:
            st.error(
                f"Job {run_id} succeeded but no matching transcript was found in the outbox."
            )
    else:
        progress.error(
            f"❌ Job {run_id} failed ({result_state.value if result_state else '?'}). "
            "Contact your Databricks admin with the run ID for diagnostics."
        )
