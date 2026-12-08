# Phase 3A: Google Meet Integration Preflight Audit Report (READ-ONLY)

**Date & Time:** 2026-11-21T11:27:00+05:30  
**Overall Readiness Verdict:** **READY WITH WARNINGS**

---

## 1. Executive Summary
This read-only audit inspected the end-to-end architecture, source code, database models, configuration settings, and test coverage to determine readiness for the first controlled live Google Meet AI voice interview.

The core pipeline components—NVIDIA Nemotron dialogue generation, NVIDIA Chatterbox TTS synthesis, WAV-to-PCM16 48 kHz resampling, 250 ms chunk streaming, MeetStream WebSocket control bridge, and native live transcription webhook parsing—are fully implemented, unit-tested, and verified.

However, **two operational readiness gaps** must be addressed before dispatching a live bot to Google Meet:
1. **Public Tunnel / Webhook Ingress (WARNING):** MeetStream requires publicly accessible HTTPS endpoints for the live transcription webhook (`live_transcription_required.webhook_url`) and external control WebSocket (`socket_connection_url.websocket_url`). Currently running on `localhost`, a secure ingress tunnel (e.g. ngrok/Cloudflare Tunnel) must be active during live tests.
2. **Bot Dispatch Invocation Path (WARNING):** While `MeetStreamClient.create_bot_with_live_transcription()` is fully implemented and tested, the recruiter API (`InterviewViewSet.start()`) currently connects via the legacy `InterviewOrchestrationService` with a mock phone/voice provider. An explicit trigger or endpoint to dispatch the MeetStream bot for a provided Google Meet link must be activated.

---

## 2. Architecture & File Traceability

```
[Google Meet Candidate Speech]
         │
         ▼
[MeetStream Streaming STT]
         │ HTTPS POST Webhook
         ▼
[MeetStreamLiveTranscriptWebhookView] (backend/interviews/webhook_views.py)
         │ Idempotent Ingest & Turn Locking
         ▼
[TranscriptProcessingService] (backend/interviews/services/meetstream_service.py)
         │ Celery Task: process_live_transcript_turn
         ▼
[NemotronDialogueService] (backend/interviews/services/dialogue_service.py)
         │ JSON Dialogue Turn Formulated
         ▼
[SpeechProviderFactory -> NVIDIAChatterboxTTSProvider] (backend/integrations/speech/tts/chatterbox.py)
         │ 22,050 Hz Mono WAV Synthesized
         ▼
[wav_to_pcm16le_48k & chunk_pcm16_audio] (backend/interviews/services/audio_converter.py)
         │ Resampled to 48 kHz PCM16 LE, 250 ms Chunks (24,000 bytes)
         ▼
[MeetStreamControlConsumer.send_audio_chunk] (backend/interviews/consumers.py)
         │ WebSocket command: "sendaudio"
         ▼
[Google Meet (Candidate Hears AI Interviewer)]
```

### Key Source Files & Functions
- **Bot Client:** `backend/integrations/meetstream/client.py` (`MeetStreamClient.create_bot_with_live_transcription`)
- **Webhook Ingress:** `backend/interviews/webhook_views.py` (`MeetStreamLiveTranscriptWebhookView.post`)
- **Turn Orchestration:** `backend/interviews/services/meetstream_service.py` (`TranscriptProcessingService.process_candidate_turn`, `stream_tts_audio_to_meet`, `handle_candidate_interruption`)
- **WebSocket Control Bridge:** `backend/interviews/consumers.py` (`MeetStreamControlConsumer`, `MeetStreamBridgeManager`)
- **Dialogue Engine:** `backend/interviews/services/dialogue_service.py` (`NemotronDialogueService.generate_dialogue_turn`)
- **Speech Synthesis:** `backend/integrations/speech/tts/chatterbox.py` (`NVIDIAChatterboxTTSProvider.synthesize`)
- **Audio Processing:** `backend/interviews/services/audio_converter.py` (`wav_to_pcm16le_48k`, `chunk_pcm16_audio`)

---

## 3. Component Verification Audit

| Component | Status | Evidence / Implemented Behavior | Risk Level |
| :--- | :--- | :--- | :--- |
| **A. Interview Initiation** | **PASS WITH WARNING** | Recruiter initiates via `POST /api/v1/interviews/{id}/start/`. Models track `meeting_url`, `meetstream_bot_id`, `meetstream_webhook_token`. However, the view invokes `orchestrator.start_interview()` which defaults to `MockVoiceProvider`. Needs direct link to `MeetStreamClient.create_bot_with_live_transcription()`. | Medium |
| **B. MeetStream Bot Creation** | **PASS** | `MeetStreamClient.create_bot_with_live_transcription()` correctly formats payload: `meeting_link`, `bot_name`, `audio_required=True`, `meetstream_streaming`, `live_transcription_required.webhook_url`, `socket_connection_url.websocket_url`, and auto-leave timeouts (waiting room: 600s, no one joined: 300s, everyone left: 60s). | Low |
| **C. Bot Lifecycle** | **PASS** | Tracks states: `idle` → `calling` → `in_call` / `in_progress` → `completed` / `failed`. Handles `ready` handshake over WebSocket. Auto-leave rules handle abandoned meetings. | Low |
| **D. Live Transcription** | **PASS** | Webhook at `/api/v1/interviews/meetstream/transcript/{id}/{token}/` securely parses candidate utterances. Differentiates candidate vs AI speaker. Guards against duplicates via atomic DB constraints and `is_processed` flags. | Low |
| **E. AI Dialogue Generation** | **PASS** | `NemotronDialogueService` builds strict contextual prompts containing candidate resume, job description, target questions, and recent conversation turns. Restricts turns to 1–3 spoken sentences. Discards reasoning tokens. Falls back safely if API is unavailable. | Low |
| **F. Chatterbox TTS** | **PASS** | gRPC client targeting NVCF function `ddacc747-1269-4fab-bfd9-8f593dead106`. Real live test generated 2.93s clean WAV audio (`129,258 bytes`). Sentence-boundary text chunker prevents hitting 500-character limits. | Low |
| **G. Audio Bridge Delivery** | **PASS** | Converts audio to 48 kHz 16-bit mono PCM. Splits into 250 ms chunks (24,000 bytes) with exact partial chunk preservation (tested with 17,282-byte tail). Delivers Base64 `sendaudio` commands over WebSocket. Candidate barge-in sends `interrupt` ("clear_audio_queue"). | Low |
| **H. Webhook Security** | **PASS** | Protected by per-interview secret tokens (`meetstream_webhook_token`) in URL path. Rejects unauthorized tokens with HTTP 401. Validates bot ID against registered interview to block spoofing. | Low |
| **I. Interview Completion** | **PASS** | Next-action `"complete"` or `"closing"` transitions interview status to `completed`. WebSocket consumer unregisters cleanly upon disconnect. Auto-triggers post-interview evaluation task. | Low |

---

## 4. Webhook & Bridge Security Assessment

- **Authentication:** **PASS.** Webhook URLs use cryptographically random per-interview secret tokens. Requests without matching tokens return `401 Unauthorized`.
- **Bot ID Binding:** **PASS.** Once a bot is associated with an interview, incoming webhook payloads with mismatched `bot_id` are rejected with `400 Bad Request`.
- **Candidate Barge-in & DoS Mitigation:** **PASS.** Turn lock (`is_ai_speaking=True` with `select_for_update`) prevents race conditions and duplicate AI generation when rapid speech pings occur.
- **Replay Attack / Deduplication:** **PASS.** Idempotency checks on transcript ingestion and candidate turn processing (`is_processed=True`) prevent duplicate turns.
- **Payload Validation:** **PASS.** Empty strings and non-candidate speaker echoes are filtered out immediately.

---

## 5. Configuration Readiness Audit

| Parameter | Configuration Status | Value Classification |
| :--- | :--- | :--- |
| `NVIDIA_API_KEY` | **Configured: YES** | Validated `nvapi-...` format |
| `NVIDIA_BASE_URL` | **Configured: YES** | `https://integrate.api.nvidia.com/v1` |
| `NVIDIA_TEXT_MODEL` | **Configured: YES** | `nvidia/nemotron-3.5-lightning-30b-a3b` |
| `NVIDIA_TTS_SERVER` | **Defaulted in Settings** | `grpc.nvcf.nvidia.com:443` |
| `NVIDIA_TTS_FUNCTION_ID` | **Defaulted in Settings** | `ddacc747-1269-4fab-bfd9-8f593dead106` |
| `NVIDIA_TTS_VOICE` | **Defaulted in Settings** | `Chatterbox-Multilingual.en-US.Male` |
| `NVIDIA_TTS_LANGUAGE` | **Defaulted in Settings** | `en-US` |
| `TTS_PROVIDER` | **Defaulted in Settings** | Set to `mock` in settings; must set `TTS_PROVIDER=nvidia_chatterbox` for real synthesis |
| `MEETSTREAM_API_KEY` | **Configured: YES** | Read securely from `backend/.env` |
| `MEETSTREAM_BASE_URL` | **Defaulted in Settings** | `https://api.meetstream.ai` |
| `DATABASE_URL` | **Configured: YES** | PostgreSQL localhost (`ai_interviewer_db`) |
| `ALLOWED_HOSTS` | **Configured: YES** | Configured in `backend/.env` |
| `PUBLIC_BASE_URL` (Tunnel) | **Configured: NO** | Required for external MeetStream webhooks/WebSockets to reach local server |

---

## 6. Risks and Gaps

### Critical
- **None.** All foundational algorithms, models, audio converters, and network payloads are implemented and verified.

### High
1. **Public Webhook & WebSocket Reachability:** MeetStream cloud servers cannot reach `http://localhost:8000`. A public ingress URL (such as ngrok or Cloudflare Tunnel) must be provided in the MeetStream bot creation payload for both `live_transcription_required.webhook_url` and `socket_connection_url.websocket_url`.
2. **TTS Provider Toggle:** Currently, `TTS_PROVIDER` defaults to `'mock'` in `config/settings.py` to prevent unintended credit consumption. For the live test, `TTS_PROVIDER=nvidia_chatterbox` must be set in the active environment.

### Medium
1. **Recruiter Start Endpoint Bridge:** `InterviewViewSet.start` currently triggers the legacy orchestration path. An explicit service or task call (e.g. `meetstream_client.create_bot_with_live_transcription()`) is needed to dispatch the bot when a Google Meet link is supplied.

### Low
1. **Database Teardown Lock Warning in Tests:** During automated pytest runs on Windows, PostgreSQL occasionally reports active background connections during test database teardown. This does not affect runtime application operation.

---

## 7. First Live Test Readiness Checklist

- [x] NVIDIA Nemotron LLM dialogue generation verified
- [x] NVIDIA Chatterbox TTS entitlement confirmed
- [x] Real Chatterbox WAV audio generated and inspected
- [x] 22,050 Hz to 48,000 Hz PCM16 conversion verified
- [x] 250 ms audio chunking and Base64 `sendaudio` delivery verified
- [x] Native live transcription webhook parsing verified
- [x] Candidate interruption handling (`interrupt` / `clear_audio_queue`) verified
- [x] Database migrations up to date (PostgreSQL schema current)
- [ ] Ingress tunnel (e.g. ngrok) active and public URL configured
- [ ] `TTS_PROVIDER=nvidia_chatterbox` enabled in environment
- [ ] Real Google Meet meeting URL prepared

---

## 8. Recommended Next Step
**Configure a public tunnel (e.g. ngrok on port 8000) and perform a controlled end-to-end dry run script that creates a MeetStream bot targeting a test Google Meet URL with `TTS_PROVIDER=nvidia_chatterbox`.**

---

## 9. Final Restrictions Compliance Confirmation
- **Application source files modified:** **0**
- **.env files modified:** **0**
- **Database modifications:** **0**
- **External API requests:** **0**
- **MeetStream bots created:** **0**
- **Google Meet sessions joined:** **0**
- **NVIDIA credits consumed:** **0**
- **Secrets exposed:** **0**
