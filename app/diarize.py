"""Speaker diarization using pyannote.audio.

This module identifies different speakers in audio files, which is crucial
for podcast analysis where we want to separate host questions from guest answers.
"""
import os
from pathlib import Path
from typing import List, Dict, Optional
import logging

logger = logging.getLogger(__name__)

def get_diarization_pipeline():
    """
    Initialize pyannote diarization pipeline.
    
    NOTE: Requires HuggingFace token with access to pyannote models.
    Set environment variable: HF_TOKEN=your_token_here
    
    To get access:
    1. Go to https://huggingface.co/pyannote/speaker-diarization-3.1
    2. Accept the user agreement
    3. Create token at https://huggingface.co/settings/tokens
    """
    try:
        from pyannote.audio import Pipeline
        
        hf_token = os.getenv("HF_TOKEN")
        if not hf_token:
            logger.warning("HF_TOKEN not set. Speaker diarization will be disabled.")
            return None
            
        pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            use_auth_token=hf_token
        )
        
        # Use GPU if available
        import torch
        if torch.cuda.is_available():
            pipeline.to(torch.device("cuda"))
            logger.info("Using GPU for diarization")
        else:
            logger.info("Using CPU for diarization")
            
        return pipeline
    except Exception as e:
        logger.error(f"Failed to initialize diarization pipeline: {e}")
        return None


def diarize_audio(audio_path: Path, pipeline=None) -> Optional[List[Dict]]:
    """
    Perform speaker diarization on audio file.
    
    Args:
        audio_path: Path to audio file
        pipeline: Optional pre-initialized pipeline (for reuse)
        
    Returns:
        List of segments with speaker labels:
        [
            {"start": 0.5, "end": 3.2, "speaker": "SPEAKER_00"},
            {"start": 3.5, "end": 7.1, "speaker": "SPEAKER_01"},
            ...
        ]
    """
    if pipeline is None:
        pipeline = get_diarization_pipeline()
        
    if pipeline is None:
        logger.warning(f"Diarization pipeline not available for {audio_path}")
        return None
        
    try:
        logger.info(f"Starting diarization for {audio_path}")
        diarization = pipeline(str(audio_path))
        
        segments = []
        for turn, _, speaker in diarization.itertracks(yield_label=True):
            segments.append({
                "start": turn.start,
                "end": turn.end,
                "speaker": speaker
            })
            
        logger.info(f"Found {len(set(s['speaker'] for s in segments))} speakers in {len(segments)} segments")
        return segments
        
    except Exception as e:
        logger.error(f"Diarization failed for {audio_path}: {e}")
        return None


def identify_guest_speaker(segments: List[Dict]) -> Optional[str]:
    """
    Identify which speaker is the guest (speaks more) vs host (speaks less).
    
    In typical podcast format:
    - Host asks short questions
    - Guest gives longer answers
    
    Returns the speaker label with most speaking time.
    """
    if not segments:
        return None
        
    # Calculate total speaking time per speaker
    speaker_time = {}
    for seg in segments:
        speaker = seg["speaker"]
        duration = seg["end"] - seg["start"]
        speaker_time[speaker] = speaker_time.get(speaker, 0) + duration
        
    # Guest typically speaks more
    guest_speaker = max(speaker_time.items(), key=lambda x: x[1])[0]
    
    logger.info(f"Identified guest speaker: {guest_speaker}")
    for speaker, time in speaker_time.items():
        logger.info(f"  {speaker}: {time:.1f} seconds ({time/60:.1f} minutes)")
        
    return guest_speaker


def filter_segments_by_speaker(
    transcript_segments: List[Dict],
    diarization_segments: List[Dict],
    target_speaker: str
) -> List[Dict]:
    """
    Filter Whisper transcript segments to only include target speaker.
    
    Args:
        transcript_segments: Whisper output with 'start', 'end', 'text'
        diarization_segments: Diarization output with 'start', 'end', 'speaker'
        target_speaker: Speaker label to keep (e.g., "SPEAKER_00")
        
    Returns:
        Filtered transcript segments with speaker labels added
    """
    filtered = []
    
    for trans_seg in transcript_segments:
        trans_start = trans_seg.get("start", 0)
        trans_end = trans_seg.get("end", trans_start + 1)
        trans_mid = (trans_start + trans_end) / 2
        
        # Find which speaker is talking at the midpoint of this segment
        speaker = None
        for diar_seg in diarization_segments:
            if diar_seg["start"] <= trans_mid <= diar_seg["end"]:
                speaker = diar_seg["speaker"]
                break
                
        # Only keep segments from target speaker
        if speaker == target_speaker:
            segment_with_speaker = trans_seg.copy()
            segment_with_speaker["speaker"] = speaker
            filtered.append(segment_with_speaker)
            
    logger.info(f"Filtered {len(filtered)}/{len(transcript_segments)} segments for {target_speaker}")
    return filtered


def save_diarization(segments: List[Dict], output_path: Path):
    """Save diarization results to JSON file for later use."""
    import json
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(segments, f, indent=2, ensure_ascii=False)
    logger.info(f"Saved diarization to {output_path}")


def load_diarization(diarization_path: Path) -> Optional[List[Dict]]:
    """Load previously saved diarization results."""
    if not diarization_path.exists():
        return None
    import json
    with open(diarization_path, "r", encoding="utf-8") as f:
        return json.load(f)
