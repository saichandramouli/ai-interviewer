# NVIDIA Chatterbox Multilingual TTS — Live API Verification Report

## Test Metadata
- **Date & Time:** `2026-11-21T05:35:46.639019+00:00 (UTC) / 2026-11-21 11:05:46 IST`
- **Python Environment:** `chatterbox_verification/.venv` (Python 3.14.7, AMD64)
- **Target Server:** `grpc.nvcf.nvidia.com:443`
- **NVCF Function ID:** `ddacc747-1269-4fab-bfd9-8f593dead106`
- **Model:** Chatterbox Multilingual TTS
- **Voice Identifier:** `Chatterbox-Multilingual.en-US.Male`
- **Language Code:** `en-US`
- **Synthesized Text:** `"Hello, welcome to your AI interview. Let's begin."`

---

## Package Versions (Isolated Environment)
- `nvidia-riva-client`: `2.28.0`
- `grpcio`: `1.85.3`
- `grpcio-tools`: `1.85.3`
- `protobuf`: `7.36.2`
- `websockets`: `15.0.1`

---

## Request & Execution Metrics
- **Synthesis Requests Executed:** `1`
- **Retries Occurred:** `NO` (Exactly 1 request made, completed on first attempt)
- **Parallel Requests:** `NO`
- **Streaming Requests:** `NO`
- **API Result:** **SUCCESS**
- **Sanitized Errors:** `None`

---

## Generated Audio Verification
- **Audio File Location:** `chatterbox_verification/output/test_audio.wav`
- **File Exists & Non-Empty:** **YES**
- **File Size:** `129,258 bytes` (~126.2 KB)
- **Audio Format:** `WAV (16-bit linear PCM, 22050 Hz, Mono)`
- **Audio Duration:** `2.93 seconds`

---

## Security & Safety Audit
- **NVIDIA API Key Loaded Securely:** **YES** (Read directly from `backend/.env` in-memory)
- **Secrets Exposed / Logged:** **NO** (Key never printed, logged, or saved to reports/scripts)
- **Authorization Metadata Exposed:** **NO**
- **Main Application Environment (`backend/.venv`):** **UNTOUCHED**
- **Application Source Code:** **UNTOUCHED**
- **`backend/.env` & `requirements.txt`:** **UNTOUCHED**
- **NVIDIA API Credits:** **Potentially consumed (1 successful short synthesis)**

---

## Final Verdict

**`ACCESS VERIFIED — SYNTHESIS SUCCESSFUL`**
