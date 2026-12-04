"""Inflection and emotion for one personality-interview recording.

SenseVoice Small weights are FunAudioLLM/SenseVoiceSmall. Those weights are
under the FunASR Model License: commercial use is allowed when the product
keeps the model name and attribution.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

EMOTION_MODEL = "FunAudioLLM/SenseVoiceSmall"
EMOTION_TAGS = (
    "HAPPY",
    "SAD",
    "ANGRY",
    "NEUTRAL",
    "FEARFUL",
    "DISGUSTED",
    "SURPRISED",
    "EMO_UNKNOWN",
)
_SENSEVOICE_MODEL_ID = "iic/SenseVoiceSmall"
_sensevoice_model = None
_sensevoice_unavailable = False
_sensevoice_load_lock = threading.Lock()


def empty_voice() -> dict:
    return {
        "pitchHzMean": None,
        "pitchHzRange": None,
        "voicedFraction": None,
        "loudnessRmsMean": None,
        "loudnessRmsStd": None,
        "wordsPerMinute": None,
        "emotion": None,
        "emotionModel": None,
    }


def measure_voice(
    audio_bytes: bytes,
    filename: str,
    transcript: str,
    duration_seconds: Optional[float],
) -> dict:
    """Measure one answer. Decode or model failures leave those fields null."""
    voice = measure_inflection_voice(
        audio_bytes,
        filename,
        transcript,
        duration_seconds,
    )
    emotion = measure_emotion_audio(audio_bytes, filename)
    if emotion:
        voice["emotion"] = emotion
        voice["emotionModel"] = EMOTION_MODEL
    return voice


def measure_inflection_voice(
    audio_bytes: bytes,
    filename: str,
    transcript: str,
    duration_seconds: Optional[float],
) -> dict:
    """Measure fast acoustic metrics without loading the emotion model."""
    voice = empty_voice()
    voice["wordsPerMinute"] = words_per_minute(transcript, duration_seconds)
    if not audio_bytes:
        return voice
    with _decoded_audio(audio_bytes, filename) as analysis_path:
        try:
            voice.update(measure_inflection(analysis_path))
        except Exception as exc:
            logger.warning("Voice inflection measurement failed: %s", exc)
    return voice


def measure_emotion_audio(audio_bytes: bytes, filename: str) -> Optional[str]:
    """Recognize emotion separately because model loading can be slow."""
    if (settings.PERSONALITY_TRAINER_EMOTION_MODEL or "1").strip() == "0":
        return None
    if not audio_bytes:
        return None
    with _decoded_audio(audio_bytes, filename) as analysis_path:
        try:
            return measure_emotion(analysis_path)
        except Exception as exc:
            logger.warning("Voice emotion measurement failed: %s", exc)
            return None


@contextmanager
def _decoded_audio(audio_bytes: bytes, filename: str):
    path = _write_temp(audio_bytes, filename)
    analysis_path = path
    converted = None
    try:
        if not path.lower().endswith(".wav"):
            converted = _ffmpeg_to_wav(path)
            if converted:
                analysis_path = converted
        yield analysis_path
    finally:
        for temp_path in (path, converted):
            if not temp_path:
                continue
            try:
                os.remove(temp_path)
            except OSError:
                pass


def measure_inflection(path: str) -> dict:
    """Pitch and loudness for a mono recording. Raises if the file cannot be read."""
    import librosa
    import numpy as np

    samples, sample_rate = librosa.load(path, sr=16000, mono=True)
    if samples.size == 0:
        raise ValueError("Audio file has no samples")
    f0, _, _ = librosa.pyin(
        samples,
        fmin=librosa.note_to_hz("C2"),
        fmax=librosa.note_to_hz("C7"),
        sr=sample_rate,
    )
    voiced = f0[np.isfinite(f0)] if f0 is not None else np.array([])
    rms = librosa.feature.rms(y=samples)[0]
    pitch_mean = None
    pitch_range = None
    voiced_fraction = None
    if voiced.size:
        pitch_mean = _number(float(np.mean(voiced)), 1)
        pitch_range = _number(float(np.percentile(voiced, 95) - np.percentile(voiced, 5)), 1)
        voiced_fraction = _number(float(voiced.size / max(f0.size, 1)), 3)
    return {
        "pitchHzMean": pitch_mean,
        "pitchHzRange": pitch_range,
        "voicedFraction": voiced_fraction,
        "loudnessRmsMean": _number(float(np.mean(rms)), 4) if rms.size else None,
        "loudnessRmsStd": _number(float(np.std(rms)), 4) if rms.size else None,
    }


def measure_emotion(path: str) -> Optional[str]:
    model = _load_sensevoice()
    if model is None:
        return None
    result = model.generate(
        input=path,
        cache={},
        language="auto",
        use_itn=False,
        batch_size_s=60,
    )
    return parse_emotion_tag(_result_text(result))


def parse_emotion_tag(text: str) -> Optional[str]:
    if not text:
        return None
    for tag in EMOTION_TAGS:
        if re.search(rf"<\|\s*{tag}\s*\|>", text, flags=re.IGNORECASE):
            return tag
    return None


def words_per_minute(transcript: str, duration_seconds: Optional[float]) -> Optional[float]:
    words = len((transcript or "").split())
    try:
        duration = float(duration_seconds)
    except (TypeError, ValueError):
        return None
    if words <= 0 or duration <= 0:
        return None
    return _number(words / (duration / 60.0), 1)


def _load_sensevoice():
    global _sensevoice_model, _sensevoice_unavailable
    if _sensevoice_unavailable:
        return None
    if _sensevoice_model is not None:
        return _sensevoice_model
    with _sensevoice_load_lock:
        if _sensevoice_unavailable:
            return None
        if _sensevoice_model is not None:
            return _sensevoice_model
        try:
            import torch
            from funasr import AutoModel

            # One thread keeps the model from racing the request handlers for
            # CPU and inflating peak memory on small instances.
            torch.set_num_threads(1)
            torch.set_num_interop_threads(1)
            logger.info("Loading SenseVoice emotion model")
            _sensevoice_model = AutoModel(
                model=_SENSEVOICE_MODEL_ID,
                trust_remote_code=True,
                device="cpu",
                disable_update=True,
            )
            logger.info("SenseVoice emotion model loaded")
        except ImportError:
            logger.warning("SenseVoice is not installed")
            _sensevoice_unavailable = True
            return None
        except Exception:
            logger.warning("SenseVoice could not be loaded", exc_info=True)
            _sensevoice_unavailable = True
            return None
        return _sensevoice_model


def _result_text(result) -> str:
    if isinstance(result, list) and result:
        result = result[0]
    if isinstance(result, dict):
        text = result.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(result, str):
        return result
    return ""


def _ffmpeg_to_wav(path: str) -> Optional[str]:
    """Decode m4a and other browser/native uploads to 16 kHz mono WAV."""
    wav_path = path + ".wav"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                path,
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                wav_path,
            ],
            check=True,
            capture_output=True,
        )
    except Exception as exc:
        logger.warning("Could not decode audio with ffmpeg: %s", exc)
        try:
            os.remove(wav_path)
        except OSError:
            pass
        return None
    return wav_path


def _write_temp(audio_bytes: bytes, filename: str) -> str:
    suffix = os.path.splitext(filename or "")[1].lower()
    if suffix not in {".wav", ".m4a", ".mp4", ".webm", ".mp3", ".mpeg"}:
        suffix = ".wav"
    handle = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        handle.write(audio_bytes)
    finally:
        handle.close()
    return handle.name


def _number(value: float, places: int) -> Optional[float]:
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return round(float(value), places)
