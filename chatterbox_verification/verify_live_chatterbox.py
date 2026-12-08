"""
Controlled, one-time live verification script for NVIDIA Chatterbox Multilingual TTS.
Strict constraints:
- Exactly 1 synthesis request.
- No retries.
- No streaming.
- No key printing/logging.
- Saves result to chatterbox_verification/output/test_audio.wav
"""
import os
import sys
import json
import wave
from pathlib import Path
from datetime import datetime, timezone
def load_env_manually(filepath):
    vals = {}
    if not os.path.exists(filepath):
        return vals
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip("'\"")
    return vals

# Target constants
SERVER = "grpc.nvcf.nvidia.com:443"
FUNCTION_ID = "ddacc747-1269-4fab-bfd9-8f593dead106"
VOICE = "Chatterbox-Multilingual.en-US.Male"
LANGUAGE = "en-US"
TEXT = "Hello, welcome to your AI interview. Let's begin."

OUTPUT_DIR = Path("chatterbox_verification/output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_FILE = OUTPUT_DIR / "test_audio.wav"
RESULT_FILE = Path("chatterbox_verification/run_result.json")

# Load environment variable securely
env_path = Path("backend/.env")
if not env_path.exists():
    result = {
        "success": False,
        "error": "backend/.env file not found",
        "requests_made": 0,
        "credits_consumed": False
    }
    RESULT_FILE.write_text(json.dumps(result, indent=2))
    sys.exit(1)

env_vars = load_env_manually(env_path)
api_key = env_vars.get("NVIDIA_API_KEY", "").strip()
if not api_key:
    result = {
        "success": False,
        "error": "NVIDIA_API_KEY is missing or empty in backend/.env",
        "requests_made": 0,
        "credits_consumed": False
    }
    RESULT_FILE.write_text(json.dumps(result, indent=2))
    sys.exit(1)

print("Secure credential load: SUCCESS (Key loaded in memory, masked).")

import grpc
import riva.client
import riva.client.proto.riva_audio_pb2 as raudio

# Setup Auth metadata
metadata = [
    ["authorization", f"Bearer {api_key}"],
    ["function-id", FUNCTION_ID],
]

start_time = datetime.now(timezone.utc).isoformat()
print(f"Executing single synthesis request at {start_time}...")
requests_made = 1

try:
    auth = riva.client.Auth(
        uri=SERVER,
        use_ssl=True,
        metadata_args=metadata
    )
    tts_service = riva.client.SpeechSynthesisService(auth)

    response = tts_service.synthesize(
        text=TEXT,
        voice_name=VOICE,
        language_code=LANGUAGE,
        encoding=raudio.AudioEncoding.LINEAR_PCM,
        sample_rate_hz=22050
    )

    audio_data = response.audio
    if not audio_data:
        raise ValueError("Received empty audio buffer from NVIDIA Chatterbox")

    # Inspect format & write audio
    # LINEAR_PCM from Riva TTS can either include a WAV header (RIFF) or raw PCM16
    if audio_data.startswith(b"RIFF"):
        AUDIO_FILE.write_bytes(audio_data)
        audio_format = "WAV (RIFF container, PCM)"
    else:
        # Wrap raw PCM in standard WAV container
        with wave.open(str(AUDIO_FILE), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(audio_data)
        audio_format = "WAV (raw PCM wrapped: 22050Hz, 16-bit mono)"

    file_size = AUDIO_FILE.stat().st_size

    # Calculate duration
    duration_sec = None
    try:
        with wave.open(str(AUDIO_FILE), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            duration_sec = round(frames / float(rate), 2)
    except Exception as e:
        pass

    result = {
        "success": True,
        "timestamp": start_time,
        "requests_made": 1,
        "credits_consumed": True,
        "audio_file": str(AUDIO_FILE),
        "file_size_bytes": file_size,
        "audio_format": audio_format,
        "duration_seconds": duration_sec,
        "error": None
    }
    RESULT_FILE.write_text(json.dumps(result, indent=2))
    print(f"Synthesis successful! Audio saved: {file_size} bytes, duration: {duration_sec}s")

except Exception as exc:
    exc_type = type(exc).__name__
    raw_msg = str(exc)
    # Sanitize message to ensure key is never present
    sanitized_msg = raw_msg.replace(api_key, "[REDACTED_API_KEY]")
    # Extract gRPC code if available
    status_code = "UNKNOWN"
    if hasattr(exc, "code") and callable(exc.code):
        status_code = str(exc.code())

    print(f"Synthesis FAILED: {exc_type} (Status: {status_code}): {sanitized_msg}")

    result = {
        "success": False,
        "timestamp": start_time,
        "requests_made": 1,
        "credits_consumed": True if "RESOURCE_EXHAUSTED" not in sanitized_msg and "UNAUTHENTICATED" not in sanitized_msg else False,
        "grpc_status": status_code,
        "error_type": exc_type,
        "error": sanitized_msg,
        "audio_file": None,
        "file_size_bytes": 0,
        "duration_seconds": None
    }
    RESULT_FILE.write_text(json.dumps(result, indent=2))
    sys.exit(1)
