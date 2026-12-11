import io
import wave
import struct
import logging
from typing import List, Optional

import av

logger = logging.getLogger(__name__)


class AudioConversionError(ValueError):
    """Raised when audio bytes are empty, corrupted, or in an unsupported format."""


def pcm_to_pcm16le_48k(
    raw_bytes: bytes,
    source_rate: int = 48000,
    source_channels: int = 1,
    source_width: int = 2,
) -> bytes:
    """
    Ensures raw PCM bytes are 16-bit little-endian, 48 kHz, Mono.
    If already in that format, returns the raw bytes directly.
    Handles channel reduction and linear interpolation resampling if needed.
    """
    if not raw_bytes:
        return b""

    if source_channels not in (1, 2):
        raise AudioConversionError(f"Unsupported channel count: {source_channels}")
    if source_width not in (1, 2):
        raise AudioConversionError(f"Unsupported sample width: {source_width}")
    if source_rate <= 0:
        raise AudioConversionError(f"Invalid sample rate: {source_rate}")

    if source_rate == 48000 and source_channels == 1 and source_width == 2:
        return raw_bytes

    frame_size = source_channels * source_width
    usable_len = (len(raw_bytes) // frame_size) * frame_size
    if usable_len == 0:
        raise AudioConversionError("PCM payload is shorter than a single audio frame.")
    raw_bytes = raw_bytes[:usable_len]

    num_samples = usable_len // frame_size
    fmt = f"<{num_samples * source_channels}h" if source_width == 2 else f"<{num_samples * source_channels}b"
    unpacked = struct.unpack(fmt, raw_bytes)

    if source_channels == 2:
        mono_samples = [
            (unpacked[i * 2] + unpacked[i * 2 + 1]) // 2
            for i in range(num_samples)
        ]
    else:
        mono_samples = list(unpacked)

    if source_rate != 48000 and len(mono_samples) > 1:
        ratio = 48000.0 / source_rate
        target_len = int(len(mono_samples) * ratio)
        resampled = []
        for i in range(target_len):
            src_idx = i / ratio
            idx0 = int(src_idx)
            idx1 = min(idx0 + 1, len(mono_samples) - 1)
            frac = src_idx - idx0
            val = int(mono_samples[idx0] * (1.0 - frac) + mono_samples[idx1] * frac)
            val = max(-32768, min(32767, val))
            resampled.append(val)
        mono_samples = resampled

    return struct.pack(f"<{len(mono_samples)}h", *mono_samples)


def decode_to_pcm16le_48k(audio_bytes: bytes, content_type: Optional[str] = None) -> bytes:
    """
    Decodes an encoded audio container (WAV, MP3, WebM/Opus, Ogg/Opus) using PyAV
    and resamples it to 48 kHz mono 16-bit little-endian PCM.
    Never guesses or treats invalid/compressed payloads as raw PCM.
    """
    if not audio_bytes:
        raise AudioConversionError("Audio payload is empty.")

    fmt_hint = None
    if content_type:
        ct = content_type.lower().split(";")[0].strip()
        fmt_map = {
            "audio/wav": "wav",
            "audio/wave": "wav",
            "audio/x-wav": "wav",
            "audio/mpeg": "mp3",
            "audio/mp3": "mp3",
            "audio/webm": "webm",
            "audio/ogg": "ogg",
            "audio/opus": "ogg",
        }
        fmt_hint = fmt_map.get(ct)

    buf = io.BytesIO(audio_bytes)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
    pcm_parts: List[bytes] = []

    try:
        with av.open(buf, mode="r", format=fmt_hint) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                raise AudioConversionError("Container has no audio stream.")
            stream = audio_streams[0]
            for frame in container.decode(stream):
                resampled_frames = resampler.resample(frame)
                for rf in resampled_frames:
                    pcm_parts.append(bytes(rf.planes[0]))
            # Flush resampler
            for rf in resampler.resample(None):
                pcm_parts.append(bytes(rf.planes[0]))
    except AudioConversionError:
        raise
    except Exception as exc:
        raise AudioConversionError(f"Failed to decode audio container ({fmt_hint or 'auto'}): {exc}") from exc

    out = b"".join(pcm_parts)
    if not out:
        raise AudioConversionError("Decoded audio produced zero PCM samples.")
    return out


def wav_to_pcm16le_48k(wav_bytes: bytes, content_type: Optional[str] = None) -> bytes:
    """
    Converts a WAV (or PyAV-supported audio container when content_type is provided)
    into raw 48 kHz 16-bit Mono Little-Endian PCM.
    Raises AudioConversionError on invalid or non-audio payloads instead of
    silently treating compressed/corrupted bytes as raw PCM.
    """
    if not wav_bytes:
        raise AudioConversionError("Audio payload is empty.")

    if content_type and content_type.lower().split(";")[0].strip() not in ("audio/wav", "audio/wave", "audio/x-wav"):
        return decode_to_pcm16le_48k(wav_bytes, content_type=content_type)

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
            if not frames:
                raise AudioConversionError("WAV container contains zero audio frames.")
            return pcm_to_pcm16le_48k(frames, source_rate=rate, source_channels=channels, source_width=width)
    except wave.Error:
        # Support encoded containers (e.g. MP3/WebM/Ogg or non-standard WAV) only via PyAV decoding
        return decode_to_pcm16le_48k(wav_bytes, content_type=content_type)


def chunk_pcm16_audio(pcm_bytes: bytes, chunk_duration_ms: int = 250) -> List[bytes]:
    """
    Divides 48 kHz 16-bit mono PCM bytes into chunks suitable for MeetStream streaming.
    48,000 samples/sec * 2 bytes/sample = 96,000 bytes/sec = 96 bytes/ms.
    For 250ms chunks: 250 * 96 = 24,000 bytes per chunk.
    """
    bytes_per_ms = (48000 * 2) // 1000  # 96 bytes/ms
    chunk_size = bytes_per_ms * chunk_duration_ms

    chunks = []
    for i in range(0, len(pcm_bytes), chunk_size):
        chunk = pcm_bytes[i:i + chunk_size]
        if chunk:
            chunks.append(chunk)
    return chunks
