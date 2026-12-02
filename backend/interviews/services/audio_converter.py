import io
import wave
import struct
import math
from typing import List, Generator

def pcm_to_pcm16le_48k(
    raw_bytes: bytes,
    source_rate: int = 48000,
    source_channels: int = 1,
    source_width: int = 2
) -> bytes:
    """
    Ensures raw PCM bytes are 16-bit little-endian, 48 kHz, Mono.
    If already in that format, returns the raw bytes directly.
    Handles channel reduction and linear interpolation resampling if needed.
    """
    if not raw_bytes:
        return b""

    # If it's already 48kHz mono 16-bit (standard ElevenLabs pcm_48000), return as-is
    if source_rate == 48000 and source_channels == 1 and source_width == 2:
        return raw_bytes

    # Handle stereo to mono conversion
    num_samples = len(raw_bytes) // (source_channels * source_width)
    fmt = f"<{num_samples * source_channels}h" if source_width == 2 else f"<{num_samples * source_channels}b"
    unpacked = struct.unpack(fmt, raw_bytes)

    if source_channels == 2:
        # Average left and right channels
        mono_samples = [
            (unpacked[i * 2] + unpacked[i * 2 + 1]) // 2
            for i in range(num_samples)
        ]
    else:
        mono_samples = list(unpacked)

    # Resample to 48000 Hz if different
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
            # Clamp to 16-bit signed int range
            val = max(-32768, min(32767, val))
            resampled.append(val)
        mono_samples = resampled

    return struct.pack(f"<{len(mono_samples)}h", *mono_samples)


def wav_to_pcm16le_48k(wav_bytes: bytes) -> bytes:
    """
    Converts a WAV byte buffer into raw 48 kHz 16-bit Mono Little-Endian PCM.
    """
    try:
        with wave.open(io.BytesIO(wav_bytes), 'rb') as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
            return pcm_to_pcm16le_48k(frames, source_rate=rate, source_channels=channels, source_width=width)
    except wave.Error:
        # Fallback: treat as raw PCM
        return pcm_to_pcm16le_48k(wav_bytes)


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
