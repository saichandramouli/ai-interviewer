import wave
import io
import struct
import os
import sys
from pathlib import Path

# Add backend directory to sys.path
backend_dir = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(backend_dir))

from interviews.services.audio_converter import wav_to_pcm16le_48k, chunk_pcm16_audio

wav_path = Path(__file__).resolve().parent / "output" / "test_audio.wav"
print("WAV Exists:", wav_path.exists())

with wave.open(str(wav_path), "rb") as wf:
    nchannels = wf.getnchannels()
    sampwidth = wf.getsampwidth()
    framerate = wf.getframerate()
    nframes = wf.getnframes()
    duration = nframes / float(framerate)
    raw_frames = wf.readframes(nframes)

print(f"Source Properties:")
print(f"  Channels: {nchannels}")
print(f"  Sample Width: {sampwidth} bytes ({sampwidth * 8}-bit)")
print(f"  Frame Rate: {framerate} Hz")
print(f"  Total Frames: {nframes}")
print(f"  Duration: {duration:.3f} s")
print(f"  Raw frames byte length: {len(raw_frames)}")

# Run through converter
converted_pcm = wav_to_pcm16le_48k(wav_path.read_bytes())
print(f"\nConversion Properties:")
print(f"  Converted PCM length: {len(converted_pcm)} bytes")

# Calculate expected samples at 48000 Hz
expected_samples = int(nframes * (48000.0 / framerate))
actual_samples = len(converted_pcm) // 2
print(f"  Expected samples at 48k: {expected_samples}")
print(f"  Actual samples at 48k: {actual_samples}")
print(f"  Output duration: {actual_samples / 48000.0:.3f} s")

# Test chunking
chunks = chunk_pcm16_audio(converted_pcm, chunk_duration_ms=250)
print(f"\nChunking Properties:")
print(f"  Number of chunks: {len(chunks)}")
chunk_sizes = [len(c) for c in chunks]
print(f"  Chunk sizes: {chunk_sizes}")
print(f"  Standard chunk size (24000 bytes): {all(s == 24000 for s in chunk_sizes[:-1])}")
print(f"  Final chunk size: {chunk_sizes[-1]} bytes ({chunk_sizes[-1] / 96:.1f} ms)")
print(f"  Total chunked bytes reconstructed == converted PCM: {sum(chunk_sizes) == len(converted_pcm)}")
