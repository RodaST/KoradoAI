"""Text-to-Speech module for Korado AI.

Priority:
1. ElevenLabs (voice cloning — sounds like Korado) if ELEVENLABS_API_KEY is set
2. gTTS (Google TTS, free, Croatian support) as fallback

Returns audio bytes (MP3) ready to stream to the browser.
"""
import os
import io
import logging

logger = logging.getLogger("korado.tts")

ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "")
GTTS_LANG = os.getenv("TTS_LANGUAGE", "hr")  # Croatian by default


def synthesize(text: str) -> bytes:
    """Convert text to speech. Returns MP3 bytes.

    Tries ElevenLabs first (if configured), falls back to gTTS.
    Raises RuntimeError if both fail.
    """
    if ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID:
        try:
            return _elevenlabs(text)
        except Exception as e:
            logger.warning("ElevenLabs TTS failed, falling back to gTTS: %s", e)

    return _gtts(text)


def _elevenlabs(text: str) -> bytes:
    from elevenlabs import ElevenLabs, VoiceSettings

    client = ElevenLabs(api_key=ELEVENLABS_API_KEY)
    audio = client.text_to_speech.convert(
        voice_id=ELEVENLABS_VOICE_ID,
        text=text,
        model_id=os.getenv("ELEVENLABS_MODEL", "eleven_multilingual_v2"),
        voice_settings=VoiceSettings(
            stability=float(os.getenv("ELEVENLABS_STABILITY", "0.5")),
            similarity_boost=float(os.getenv("ELEVENLABS_SIMILARITY", "0.75")),
        ),
    )
    # elevenlabs SDK returns a generator of bytes chunks
    buf = io.BytesIO()
    for chunk in audio:
        buf.write(chunk)
    buf.seek(0)
    return buf.read()


def _gtts(text: str) -> bytes:
    from gtts import gTTS

    tts = gTTS(text=text, lang=GTTS_LANG, slow=False)
    buf = io.BytesIO()
    tts.write_to_fp(buf)
    buf.seek(0)
    return buf.read()
