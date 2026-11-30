import json, re, subprocess, os, logging
from pathlib import Path
from typing import Dict, List, Tuple
import librosa

from faster_whisper import WhisperModel
from openai import OpenAI
from .status import IngestStatus
from .database import (
    create_or_get_podcast,
    create_episode,
    update_episode_status,
    insert_segments_batch,
    insert_qa_pairs_batch,
    delete_episode_data,
    transaction,
    get_db_cursor
)
from .text_utils import to_latin
from difflib import SequenceMatcher

# logger setup (only configure basic logging if no handler configured by the app)
logger = logging.getLogger("korado.ingest")
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

status = IngestStatus()

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
AUDIO_DIR = DATA_DIR / "audio"
SUBS_DIR = DATA_DIR / "subs"

USE_OPENAI_WHISPER = os.getenv("USE_OPENAI_WHISPER","false").lower()=="true"
USE_GROQ_WHISPER = os.getenv("USE_GROQ_WHISPER","false").lower()=="true"

def _norm_text(t: str) -> str:
    t = (t or "").strip()
    t = re.sub(r"\s+", " ", t)
    return t

def _sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()

def dedupe_and_merge_segments(segments, sim_thresh=0.96, max_repeat_keep=1, min_seg_dur=0.35):
    logger.debug("Deduping/merging %d segments (sim_thresh=%s)", len(segments or []), sim_thresh)
    cleaned, repeat_count = [], 0
    for seg in segments:
        s = float(seg.get("start", 0.0)); e = float(seg.get("end", 0.0))
        txt = _norm_text(seg.get("text", ""))
        if not txt:
            continue
        if cleaned:
            prev = cleaned[-1]
            if (e - s) < min_seg_dur and _sim(txt, prev["text"]) >= sim_thresh:
                prev["end"] = max(prev["end"], e)
                continue
            if _sim(txt, prev["text"]) >= sim_thresh:
                repeat_count += 1
                if repeat_count <= max_repeat_keep:
                    prev["end"] = max(prev["end"], e)
                continue
            else:
                repeat_count = 0
            if txt == prev["text"] and (s - prev["end"]) <= 0.6:
                prev["end"] = max(prev["end"], e)
                continue
        cleaned.append({"start": s, "end": e, "text": txt})
    # final pass to fuse immediate duplicates
    merged = []
    for seg in cleaned:
        if merged and seg["text"] == merged[-1]["text"] and (seg["start"] - merged[-1]["end"]) <= 0.6:
            merged[-1]["end"] = max(merged[-1]["end"], seg["end"])
        else:
            merged.append(seg)
    logger.debug("After merge: %d segments", len(merged))
    return merged

def merge_short_segments(segments, min_length=300, max_length=1000):
    """
    Merge segments to create longer, more coherent chunks (300-1000 chars).
    This improves QA extraction quality by providing complete context.
    """
    if not segments:
        return []
    
    logger.info(f"Merging {len(segments)} segments (target: {min_length}-{max_length} chars)")
    merged = []
    buffer = ""
    buffer_start = None
    buffer_end = None
    buffer_speaker = None
    
    for seg in segments:
        text = seg.get("text", "").strip()
        if not text:
            continue
            
        # Initialize buffer
        if buffer_start is None:
            buffer_start = seg["start"]
            buffer_speaker = seg.get("speaker_id")
        
        # Add to buffer with space
        if buffer:
            buffer += " " + text
        else:
            buffer = text
        buffer_end = seg["end"]
        
        # Check if we should flush buffer
        should_flush = False
        
        # Flush if we hit a natural sentence boundary AND meet min length
        if len(buffer) >= min_length:
            if text.endswith('.') or text.endswith('?') or text.endswith('!'):
                should_flush = True
        
        # Force flush if we exceed max length
        if len(buffer) >= max_length:
            should_flush = True
        
        # Flush the buffer
        if should_flush:
            merged.append({
                'start': buffer_start,
                'end': buffer_end,
                'text': buffer,
                'speaker_id': buffer_speaker
            })
            buffer = ""
            buffer_start = None
            buffer_end = None
            buffer_speaker = None
    
    # Add remaining buffer
    if buffer and len(buffer) >= 30:  # Don't save very short fragments
        merged.append({
            'start': buffer_start,
            'end': buffer_end,
            'text': buffer,
            'speaker_id': buffer_speaker
        })
    
    avg_len = sum(len(s['text']) for s in merged) / len(merged) if merged else 0
    logger.info(f"Merged into {len(merged)} segments (avg length: {avg_len:.0f} chars)")
    return merged

def ensure_dirs():
    logger.debug("Ensuring data directories exist: %s, %s", DATA_DIR, SUBS_DIR)
    for p in [DATA_DIR, SUBS_DIR, AUDIO_DIR]:
        p.mkdir(parents=True, exist_ok=True)

def run(cmd: List[str], check=True) -> subprocess.CompletedProcess:
    logger.debug("Running command: %s", " ".join(cmd))
    try:
        cp = subprocess.run(cmd, check=check, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        logger.debug("Command finished: returncode=%s stdout_len=%d stderr_len=%d", cp.returncode, len(cp.stdout or ""), len(cp.stderr or ""))
        return cp
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        logger.error("Command failed: %s (code=%s). stderr: %s", " ".join(cmd), e.returncode, stderr)
        msg = f"Command '{' '.join(cmd)}' failed with exit code {e.returncode}."
        if stderr:
            msg += f" stderr: {stderr}"
        raise RuntimeError(msg) from e

def safe_slug(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("/", "-").replace("\\", "-")
    s = re.sub(r"[^0-9A-Za-zÀ-ž _\-\.\(\)]", "", s)
    return re.sub(r"\s", "_", s)[:180]

def list_mp3_files():
    """Return all mp3 files in AUDIO_DIR."""
    ensure_dirs()
    return sorted(AUDIO_DIR.glob("*.mp3"))

def extract_mp3_metadata(mp3_path: Path) -> dict:
    """Extract metadata from mp3 file (filename, duration, etc)."""
    try:
        duration = librosa.get_duration(path=str(mp3_path))
    except Exception:
        duration = None
    return {
        "id": mp3_path.stem,
        "title": mp3_path.stem,
        "url": str(mp3_path),
        "description": None,
        "channel": None,
        "published_at": None,
        "duration": duration,
        "audio_path": str(mp3_path),
        "srt_path": None,
        "vtt_path": None
    }

def _store_audio_url(episode_db_id: int, mp3_name: str) -> None:
    """Public HRT mp3 URL for this file, from the map scripts/fetch_episodes.py
    writes (data/audio_urls.json). Source links play from it after the local
    file is deleted. Best effort: a missing map or entry changes nothing."""
    try:
        urls = json.loads((DATA_DIR / "audio_urls.json").read_text(encoding="utf-8"))
        url = urls.get(mp3_name)
        if url and url.startswith("https://"):
            with get_db_cursor() as cur:
                cur.execute("UPDATE episodes SET audio_url = %s WHERE id = %s", (url, episode_db_id))
    except Exception as e:
        logger.debug("audio_url not stored for %s: %s", mp3_name, e)


def ingest_single_mp3(
    mp3_path: Path, 
    whisper_model: str, 
    device: str, 
    compute_type: str,
    enable_diarization: bool = True,
    guest_speaker: str = None
) -> dict:
    """Ingest a single MP3 file: transcribe, optionally filter by speaker, store in PostgreSQL."""
    ensure_dirs()
    from .qa_extract import extract_qa_for_episode

    meta = extract_mp3_metadata(mp3_path)
    episode_id = meta["id"]
    title = meta["title"]
    audio_path_str = str(mp3_path)
    
    status.start(episode_id, title, audio_path_str)
    status.set_phase("starting", percent=5)
    duration = meta["duration"]
    
    # Create podcast and episode records
    try:
        podcast_id = create_or_get_podcast("Local Podcasts")
        episode_db_id = create_episode(
            podcast_id=podcast_id,
            audio_path=audio_path_str,
            title=title,
            duration_seconds=duration
        )
        update_episode_status(episode_db_id, "processing")
        _store_audio_url(episode_db_id, mp3_path.name)
    except Exception as e:
        logger.error(f"Failed to create episode record: {e}")
        status.set_phase("error", percent=0, message=f"Database error: {e}")
        raise
    
    # Step 1: Speaker Diarization (if enabled)
    diarization_segments = None
    identified_guest = guest_speaker
    
    if enable_diarization and os.getenv("HF_TOKEN"):
        status.set_phase("diarization", percent=7)
        logger.info("Performing speaker diarization for %s", title)
        try:
            from .diarize import diarize_audio, identify_guest_speaker, save_diarization, load_diarization
            
            # Check if diarization already exists
            diar_path = SUBS_DIR / safe_slug(f"{episode_id}_{title}_diarization.json")
            diarization_segments = load_diarization(diar_path)
            
            if not diarization_segments:
                diarization_segments = diarize_audio(mp3_path)
                if diarization_segments:
                    save_diarization(diarization_segments, diar_path)
            
            # Identify guest if not specified
            if diarization_segments and not identified_guest:
                identified_guest = identify_guest_speaker(diarization_segments)
                logger.info(f"Auto-identified guest speaker: {identified_guest}")
                
        except Exception as e:
            logger.warning(f"Diarization failed: {e}. Proceeding without speaker filtering.")
            diarization_segments = None
    
    # Step 2: Transcription
    status.set_phase("transcribing", percent=10, segments_done=0, duration_sec=duration or 0)
    logger.info("Transcribing MP3: %s (%s)", title, episode_id)
    
    try:
        if USE_GROQ_WHISPER:
            segments = transcribe_groq(mp3_path)
        elif USE_OPENAI_WHISPER:
            segments = transcribe_openai(mp3_path)
        else:
            segments = transcribe_local(mp3_path, whisper_model, device, compute_type, duration or 0)
    except Exception as e:
        logger.error(f"Transcription failed: {e}")
        update_episode_status(episode_db_id, "failed", str(e))
        status.done(ok=False, message=f"Transcription failed: {e}")
        raise

    # Step 3: Filter by speaker (if diarization succeeded)
    # diarization_applied is the HONEST record of whether host speech was actually
    # removed — it stays False unless pyannote ran AND filtering succeeded.
    original_segment_count = len(segments)
    diarization_applied = False
    if diarization_segments and identified_guest:
        status.set_phase("filtering_speaker", percent=88)
        logger.info(f"Filtering segments for guest speaker: {identified_guest}")
        try:
            from .diarize import filter_segments_by_speaker
            segments = filter_segments_by_speaker(segments, diarization_segments, identified_guest)
            logger.info(f"Kept {len(segments)}/{original_segment_count} segments from guest")
            diarization_applied = True
        except Exception as e:
            logger.warning(f"Speaker filtering failed: {e}. Using all segments.")

    # Step 4: Clean and merge segments
    segments = dedupe_and_merge_segments(segments)
    
    # Step 4b: Merge short segments into longer chunks (300-1000 chars)
    # This dramatically improves QA extraction quality
    segments = merge_short_segments(segments, min_length=300, max_length=1000)
    
    if segments:
        last_end = max(s["end"] for s in segments)
        if duration and last_end < 0.75 * float(duration):
            logger.warning("Transcription ended early at %.1fs of ~%ss; cleaned %d segments", 
                         last_end, duration, len(segments))

    # Step 5: Write subtitle files
    base = SUBS_DIR / safe_slug(f"{episode_id}_{title}")
    srt_path = base.with_suffix(".srt")
    vtt_path = base.with_suffix(".vtt")
    status.set_phase("writing_files", percent=92)
    
    write_srt(segments, srt_path)
    write_vtt(segments, vtt_path)

    # Step 6: Store in PostgreSQL
    status.set_phase("writing_db", percent=93)
    try:
        # Single real transaction (shared cursor): delete + insert + status
        # commit or roll back together, so a crash mid-write can no longer
        # leave the episode stripped of its old data with nothing inserted.
        with transaction() as cur:
            # Delete old data for idempotent reprocessing
            delete_episode_data(episode_db_id, cur=cur)

            # Insert segments
            if segments:
                insert_segments_batch(episode_db_id, segments, cur=cur)

            # Mark as processing — full "completed" status set at end of pipeline.
            # speaker_filtered is an *eligibility* flag ("ingested / available for
            # korado_only retrieval"), set True for every ingested episode so
            # retrieval works regardless of diarization availability.
            # diarization_applied is the *honest* flag: True only when host speech
            # was actually removed (Step 3 succeeded). See migration 0006.
            update_episode_status(
                episode_db_id,
                "processing",
                guest_speaker_id=identified_guest,
                speaker_filtered=True,
                diarization_applied=diarization_applied,
                cur=cur
            )
        logger.info("Stored %d segments in database for episode %s", len(segments), episode_id)
    except Exception as e:
        logger.error(f"Database storage failed: {e}")
        update_episode_status(episode_db_id, "failed", str(e))
        status.done(ok=False, message=f"Database error: {e}")
        raise

    # Step 7: Extract Q&A pairs
    try:
        status.set_phase("qa_extract", percent=94)
        logger.info("Extracting Q/A for episode %s", episode_id)
        _n = extract_qa_for_episode(episode_db_id)
        status.set_phase("qa_done", percent=96)
        logger.info("QA extraction complete for %s (%d pairs)", episode_id, _n)
    except Exception as _e:
        logger.exception("QA extraction failed for %s: %s", episode_id, _e)
        # Don't fail the whole ingestion if QA extraction fails

    # Step 8: Extract structured knowledge facts
    try:
        status.set_phase("knowledge_extract", percent=96)
        logger.info("Extracting knowledge facts for episode %s", episode_id)
        from .knowledge_extract import extract_knowledge_for_episode
        _k = extract_knowledge_for_episode(episode_db_id)
        logger.info("Knowledge extraction complete for %s (%d facts)", episode_id, _k)
    except Exception as _e:
        logger.exception("Knowledge extraction failed for %s: %s", episode_id, _e)

    # Step 9: Extract entities and build knowledge graph
    try:
        status.set_phase("kg_extract", percent=97)
        logger.info("Extracting entities for knowledge graph: %s", episode_id)
        from .knowledge_graph import extract_entities_for_episode
        kg_stats = extract_entities_for_episode(episode_db_id, identified_guest)
        logger.info("KG extraction complete for %s: %s", episode_id, kg_stats)
    except Exception as _e:
        logger.exception("Knowledge graph extraction failed for %s: %s", episode_id, _e)
        # Don't fail the whole ingestion if KG extraction fails

    # Step 10: Pre-compute episode summary (stored for fast retrieval)
    try:
        status.set_phase("summary_generate", percent=99)
        generate_episode_summary(episode_db_id, title)
        logger.info("Episode summary generated for %s", episode_id)
    except Exception as _e:
        logger.exception("Episode summary generation failed for %s: %s", episode_id, _e)
        # Non-blocking: ingestion still completes without a pre-computed summary

    # All steps done — now mark episode as completed.
    # speaker_filtered = eligibility (always True for ingested episodes);
    # diarization_applied = honest "host speech was actually removed" (see Step 3).
    update_episode_status(
        episode_db_id,
        "completed",
        guest_speaker_id=identified_guest,
        speaker_filtered=True,
        diarization_applied=diarization_applied
    )
    status.set_phase("complete", percent=100)
    logger.info("Ingest complete: %s", episode_id)

    result = {
        "episode_id": episode_id,
        "episode_db_id": episode_db_id,
        "title": title,
        "audio_path": audio_path_str,
        "segments": len(segments)
    }
    if identified_guest:
        result["guest_speaker"] = identified_guest
        result["segments_filtered"] = f"{len(segments)}/{original_segment_count}"
    return result

def _tag(text: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return m.group(1).strip() if m else ""


def generate_episode_summary(episode_db_id: int, episode_title: str, force: bool = False) -> bool:
    """Write the episode's reading page: short + long summary, topics, quotes.

    Reads the WHOLE transcript (an episode is ~35k chars / ~10k tokens). The old
    version read the first 4000 chars only — the opening minutes — and wrote in
    Korado's first person; summaries are now neutral, because they are shown on
    the public Explora page and feed the knowledge mode.
    """
    from . import llm
    if not os.getenv("ANTHROPIC_API_KEY"):
        logger.info("Skipping summary generation: ANTHROPIC_API_KEY not set")
        return False

    if not force:
        try:
            with get_db_cursor() as cur:
                cur.execute("SELECT 1 FROM episode_summaries WHERE episode_id = %s", (episode_db_id,))
                if cur.fetchone():
                    return True
        except Exception as e:
            logger.warning("Summary existence check failed: %s", e)

    try:
        with get_db_cursor() as cur:
            # Air date from the title ("Explora 16-09-2025-"); orders themes in time.
            # Best effort: never block the summary on it.
            cur.execute("SAVEPOINT air_date")
            try:
                cur.execute(
                    r"""UPDATE episodes SET air_date = to_date(
                            substring(title from '(\d{1,2}-\d{1,2}-\d{4})'), 'DD-MM-YYYY')
                        WHERE id = %s AND air_date IS NULL AND title ~ '\d{1,2}-\d{1,2}-\d{4}'""",
                    (episode_db_id,),
                )
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT air_date")
                logger.warning("air_date not set for episode %d: %s", episode_db_id, e)
            cur.execute(
                "SELECT text, start_time FROM segments WHERE episode_id = %s ORDER BY start_time ASC",
                (episode_db_id,),
            )
            rows = cur.fetchall()
    except Exception as e:
        logger.error("Failed to fetch segments for summary: %s", e)
        return False

    lines = []
    for r in rows:
        t = (r["text"] or "").strip()
        if t:
            m = int(r["start_time"] or 0) // 60
            lines.append(f"[{m:02d} min] {t}")
    if not lines:
        logger.warning("No segments found for episode %d, skipping summary", episode_db_id)
        return False
    transcript = to_latin("\n".join(lines))

    guest_name = os.getenv("GUEST_NAME", "Korado")
    system_prompt = (
        f"Pišeš sažetke emisija podcasta Explora u kojima govori {guest_name}. "
        "Pišeš u trećem licu, neutralno i točno, samo ono što je u transkriptu. "
        "Hrvatski jezik, latinica."
    )
    user_prompt = (
        f"Emisija: {episode_title}\n\nCijeli transkript (oznake minuta u zagradama):\n{transcript}\n\n"
        "Vrati točno ove dijelove:\n"
        "<kratko>2 rečenice: o čemu je emisija</kratko>\n"
        "<teme>5-10 glavnih tema, svaka u svom retku, 1-4 riječi</teme>\n"
        f"<sazetak>Markdown, 300-600 riječi: po temama (## naslov teme), što je {guest_name} "
        "tvrdio i kojim argumentima, s minutom gdje je to rečeno, npr. (12. min). Na kraju "
        "## Glavna poruka u 2-3 rečenice.</sazetak>\n"
        f"<citati>3-5 doslovnih kratkih citata {guest_name} iz transkripta, svaki u svom retku</citati>"
    )
    try:
        raw = llm.complete(user_prompt, system_prompt, max_tokens=6000, effort="low")
    except Exception as e:
        logger.error("Summary generation failed: %s", e)
        return False

    summary_long = to_latin(_tag(raw, "sazetak"))
    if len(summary_long) < 200:
        logger.error("Summary for episode %d came back empty/malformed", episode_db_id)
        return False
    summary_short = to_latin(_tag(raw, "kratko"))[:600]
    topics = [to_latin(t.strip("-•* ").strip()) for t in _tag(raw, "teme").splitlines() if t.strip()][:12]
    quotes = [to_latin(q.strip("-•* ").strip()) for q in _tag(raw, "citati").splitlines() if q.strip()][:6]

    try:
        with get_db_cursor() as cur:
            cur.execute("""
                INSERT INTO episode_summaries
                    (episode_id, summary_short, summary_long, topics, key_quotes, model_used, token_count)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (episode_id) DO UPDATE SET
                    summary_short = EXCLUDED.summary_short,
                    summary_long  = EXCLUDED.summary_long,
                    topics        = EXCLUDED.topics,
                    key_quotes    = EXCLUDED.key_quotes,
                    model_used    = EXCLUDED.model_used,
                    token_count   = EXCLUDED.token_count,
                    generated_at  = NOW()
            """, (episode_db_id, summary_short, summary_long, topics, quotes,
                  llm.model_name(), len(transcript) // 4))
        logger.info("Stored episode summary for episode %d", episode_db_id)
        return True
    except Exception as e:
        logger.error("Failed to store episode summary: %s", e)
        return False


def ingest_all_mp3s() -> dict:
    """Ingest all mp3 files in AUDIO_DIR."""
    ensure_dirs()
    mp3s = list_mp3_files()
    processed = []
    
    for mp3_path in mp3s:
        try:
            item = ingest_single_mp3(
                mp3_path,
                whisper_model=os.getenv("WHISPER_MODEL","large-v3"),
                device=os.getenv("WHISPER_DEVICE","auto"),
                compute_type=os.getenv("WHISPER_COMPUTE_TYPE","float16"),
                enable_diarization=True
            )
            processed.append(item)
        except Exception as e:
            logger.error(f"Failed to ingest {mp3_path.name}: {e}")
            processed.append({
                "episode_id": mp3_path.stem,
                "title": mp3_path.stem,
                "audio_path": str(mp3_path),
                "error": str(e)
            })
    
    logger.info("Ingested %d mp3 files (%d successful)", len(processed), 
               sum(1 for p in processed if "error" not in p))
    return {"count": len(processed), "items": processed}

def write_srt(segments, srt_path: Path):
    logger.info("Writing SRT to %s (%d segments)", srt_path, len(segments or []))
    def srt_time(t):
        ms = int((t - int(t)) * 1000)
        h = int(t // 3600); m = int((t % 3600) // 60); s = int(t % 60)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    with srt_path.open("w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, start=1):
            f.write(f"{i}\n{srt_time(seg['start'])} --> {srt_time(seg['end'])}\n{seg['text'].strip()}\n\n")

def write_vtt(segments, vtt_path: Path):
    logger.info("Writing VTT to %s (%d segments)", vtt_path, len(segments or []))
    def vtt_time(t):
        ms = int((t - int(t)) * 1000)
        h = int(t // 3600); m = int((t % 3600) // 60); s = int(t % 60)
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    with vtt_path.open("w", encoding="utf-8") as f:
        f.write("WEBVTT\n\n")
        for seg in segments:
            f.write(f"{vtt_time(seg['start'])} --> {vtt_time(seg['end'])}\n{seg['text'].strip()}\n\n")

def _split_audio_tail(src_path: Path, start_sec: float) -> Path:
    """Create a temp file with audio from start_sec to end (for rescue)."""
    tmp = src_path.with_suffix(f".tail_{int(start_sec)}.m4a")
    # overwrite if exists
    if tmp.exists():
        tmp.unlink()
    logger.debug("Splitting audio tail from %s at %s -> %s", src_path, start_sec, tmp)
    # Use ffmpeg to cut the tail
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", str(max(0.0, start_sec)),
        "-i", str(src_path),
        "-c", "copy",
        str(tmp)
    ]
    subprocess.run(cmd, check=True)
    logger.debug("Created tail file %s", tmp)
    return tmp

def transcribe_local(
    audio_path: Path,
    whisper_model: str,
    device: str,
    compute_type: str,
    duration_hint: float | int = 0
):
    """
    Faster-Whisper with:
      - safer params (avoid loops),
      - progress updates,
      - watchdog for stalls,
      - auto-rescue on the remaining tail (second pass; final fallback: hosted Whisper).
    """
    logger.info("Starting local transcription: audio=%s model=%s device=%s compute_type=%s", audio_path, whisper_model, device, compute_type)
    model = WhisperModel(whisper_model, device=device, compute_type=compute_type)

    # NOTE: If your version of faster-whisper doesn't support some kwargs,
    # drop them from the call below (e.g., temperature_increment_on_fallback).
    seg_iter, _info = model.transcribe(
        str(audio_path),
        language="hr",
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 600},
        beam_size=5,
        temperature=0.0,
        compression_ratio_threshold=2.4,
        no_speech_threshold=0.6,
        condition_on_previous_text=False,
        suppress_blank=True
    )

    segments = []
    last_end = 0.0
    last_text = ""
    stall_count = 0

    # watchdog thresholds
    STALL_END_EPS = 0.15    # how little end can advance and still count as progress
    STALL_MAX = 12          # tolerate ~12 repeats/micro-advances before rescue
    SIM_THRESH = 0.985      # near-identical

    for i, s in enumerate(seg_iter, start=1):
        cur = {"start": float(s.start), "end": float(s.end), "text": (s.text or "").strip()}

        # watchdog: (a) timestamp advance, (b) near-identical text
        adv = cur["end"] - last_end
        near_same = _sim(_norm_text(cur["text"]), _norm_text(last_text)) >= SIM_THRESH if last_text else False
        if adv <= STALL_END_EPS or near_same:
            stall_count += 1
        else:
            stall_count = 0

        segments.append(cur)
        last_end = max(last_end, cur["end"])
        last_text = cur["text"]

        # live progress (if you have status.py wired)
        try:
            from .status import status as _status
            if duration_hint and float(duration_hint) > 0:
                pct = 10 + 80 * min(1.0, last_end / float(duration_hint))
            else:
                pct = 10 + 80 * min(1.0, i / 300.0)  # fallback estimate
            _status.set_phase("transcribing", percent=pct, segments_done=i)
        except Exception:
            pass

        # RESCUE: loop or stall detected → transcribe the remainder from a fresh decoder state
        if stall_count >= STALL_MAX:
            tail_start = last_end + 0.5
            logger.warning("Detected transcription stall (count=%d). Attempting rescue at %s", stall_count, tail_start)
            try:
                tail = _split_audio_tail(audio_path, tail_start)
                seg_iter2, _info2 = model.transcribe(
                    str(tail),
                    language="hr",
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 600},
                    beam_size=5,
                    temperature=0.2,
                    temperature_increment_on_fallback=0.2,  # remove if unsupported
                    compression_ratio_threshold=2.4,
                    no_speech_threshold=0.6,
                    condition_on_previous_text=False,
                    suppress_blank=True
                )
                for j, s2 in enumerate(seg_iter2, start=1):
                    seg2 = {
                        "start": tail_start + float(s2.start),
                        "end":   tail_start + float(s2.end),
                        "text":  (s2.text or "").strip()
                    }
                    segments.append(seg2)
                    last_end = max(last_end, seg2["end"])
                tail.unlink(missing_ok=True)
                logger.info("Rescue transcription added %d segments", j if 'j' in locals() else 0)
            except Exception as exc:
                logger.exception("Rescue via local model failed: %s", exc)
                # Final fallback: hosted Whisper for the remaining tail (single segment; no per-line timestamps)
                if os.getenv("OPENAI_API_KEY"):
                    try:
                        tail = _split_audio_tail(audio_path, tail_start)
                        from openai import OpenAI
                        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
                        with open(tail, "rb") as f:
                            resp = client.audio.transcriptions.create(model="whisper-1", file=f)
                        txt_tail = (resp.text or "").strip()
                        if txt_tail:
                            segments.append({"start": tail_start, "end": tail_start, "text": txt_tail})
                            logger.info("Fallback hosted Whisper produced tail text (len=%d)", len(txt_tail))
                        tail.unlink(missing_ok=True)
                    except Exception as exc2:
                        logger.exception("Fallback hosted Whisper failed: %s", exc2)
            break  # stop primary loop after rescue

    last_end = max((s["end"] for s in segments), default=0.0)
    logger.info("Local transcription finished: segments=%d last_end=%.2f", len(segments), last_end)
    return segments

def transcribe_openai(audio_path: Path):
    """
    Hosted Whisper (no timestamps provided in this simple path).
    Returns a single segment spanning the whole audio.
    """
    logger.info("Transcribing via OpenAI hosted Whisper: %s", audio_path)
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    with open(audio_path, "rb") as f:
        resp = client.audio.transcriptions.create(model="whisper-1", file=f)
    txt = (resp.text or "").strip()
    logger.info("OpenAI transcription length: %d", len(txt or ""))
    return [{"start": 0.0, "end": 0.0, "text": txt}] if txt else []


def _clean_transcript_text(text: str) -> str:
    """Remove non-Latin script characters (CJK, Arabic, etc.) that Whisper occasionally hallucinates.

    Serbian/Russian Cyrillic is transliterated to Latin first (to_latin) — it is
    real speech content, not a hallucination; dropping it lost transcript text.
    Whatever Cyrillic survives transliteration is then stripped as noise.
    """
    import unicodedata
    text = to_latin(text)
    cleaned = []
    for char in text:
        cat = unicodedata.category(char)
        name = unicodedata.name(char, "")
        # Keep: Latin letters (with diacritics), punctuation, digits, whitespace
        # Drop: CJK, Arabic, Cyrillic, etc.
        if (cat.startswith("L") and not any(block in name for block in (
            "CJK", "ARABIC", "HEBREW", "THAI", "DEVANAGARI", "HANGUL",
            "HIRAGANA", "KATAKANA", "CYRILLIC", "GEORGIAN", "ARMENIAN"
        ))) or cat in ("Nd", "Po", "Pd", "Ps", "Pe", "Zs", "Cc"):
            cleaned.append(char)
        else:
            cleaned.append(" ")
    result = " ".join("".join(cleaned).split())  # normalize whitespace
    return result


def transcribe_groq(audio_path: Path):
    """
    Groq-hosted Whisper large-v3-turbo via OpenAI-compatible API.
    Groq has a 25MB file limit — splits audio if needed.
    Returns segments with timestamps.
    """
    import math
    logger.info("Transcribing via Groq Whisper: %s", audio_path)
    client = OpenAI(
        api_key=os.getenv("GROQ_API_KEY"),
        base_url="https://api.groq.com/openai/v1",
    )
    groq_model = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")

    # Groq limit: 25MB per request
    max_bytes = 25 * 1024 * 1024
    file_size = audio_path.stat().st_size

    def _transcribe_chunk(chunk_path: Path, offset_sec: float = 0.0):
        with open(chunk_path, "rb") as f:
            resp = client.audio.transcriptions.create(
                model=groq_model,
                file=f,
                language="hr",
                response_format="verbose_json",
                timestamp_granularities=["segment"],
            )
        segs = []
        for s in (resp.segments or []):
            # Groq may return dicts or objects depending on SDK version
            if isinstance(s, dict):
                text = _clean_transcript_text(s["text"].strip())
                segs.append({"start": s["start"] + offset_sec, "end": s["end"] + offset_sec, "text": text})
            else:
                text = _clean_transcript_text(s.text.strip())
                segs.append({"start": s.start + offset_sec, "end": s.end + offset_sec, "text": text})
        return [s for s in segs if s["text"]]  # drop empty segments

    # Always split into fixed-duration chunks (10 min each) re-encoded at 64kbps
    # to guarantee chunks stay well under 25MB regardless of source bitrate.
    duration = librosa.get_duration(path=str(audio_path))
    chunk_dur = 600  # 10 minutes per chunk
    n_chunks = math.ceil(duration / chunk_dur)
    logger.info("Splitting audio into %d chunks of %ds for Groq (source: %dMB)", n_chunks, chunk_dur, file_size // (1024 * 1024))
    segments = []
    if n_chunks == 1:
        segments = _transcribe_chunk(audio_path)
    else:
        for i in range(n_chunks):
            start = i * chunk_dur
            chunk_path = audio_path.parent / f"_groq_chunk_{i}_{audio_path.stem}.mp3"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", str(start), "-t", str(chunk_dur),
                     "-i", str(audio_path), "-ar", "16000", "-ac", "1", "-b:a", "64k", str(chunk_path)],
                    check=True, capture_output=True
                )
                segments.extend(_transcribe_chunk(chunk_path, offset_sec=start))
            finally:
                chunk_path.unlink(missing_ok=True)

    logger.info("Groq transcription finished: segments=%d", len(segments))
    return segments
