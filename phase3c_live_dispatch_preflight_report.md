# Phase 3C: First Controlled Live Interview Preflight Audit Report (STRICT READ-ONLY)

**Date & Time:** 2026-11-21T11:54:00+05:30  
**Overall Verdict:** **READY WITH WARNINGS**

---

## 1. Executive Summary
A comprehensive, read-only audit of the local AI Interviewer application was conducted to assess readiness for a single, controlled live MeetStream bot dispatch to a private Google Meet session.

All underlying architectural pipelines (NVIDIA Nemotron AI dialogue generation, NVIDIA Chatterbox TTS synthesis, audio resampling/chunking, MeetStream WebSocket control bridge, and native live transcription webhook parsing) are fully implemented, verified, and backed by passing automated test suites. 

However, two prerequisites must be fulfilled before executing the live test:
1. **Public Ingress Tunnel Required:** An HTTPS/WSS ingress tunnel (such as ngrok or Cloudflare Tunnel on port 8000) must be running so MeetStream can deliver webhook transcripts and connect the control WebSocket. (Currently, no local ngrok process is running).
2. **Interview Plan Generation:** All existing non-terminal interviews in the database are currently lacking generated questions (`questions.count() == 0`). A target interview must have its structured questions generated (or questions added) before dispatch can proceed.

---

## 2. Dispatch Script Verification (`backend/scripts/meetstream_test_dispatch.py`)
- **Default Mode:** Verified. Dry-run is the default behavior; running without `--live` performs validation, prints a sanitized plan, and terminates without making network calls or database modifications.
- **Explicit Live Dispatch:** Verified. Live dispatch strictly requires `--live` and an interactive confirmation (`[yes/no]`).
- **Validation Controls:** Verified. Validates interview ID existence, terminal/in-progress status, presence of candidate/job, presence of interview plan, and HTTPS Google Meet URL syntax (`meet.google.com/xxx-xxxx-xxx`).
- **Concurrency & Idempotency:** Verified. Implements database row-level locking (`select_for_update`) to prevent duplicate bot dispatch if triggered concurrently.
- **Retry Suppression:** Verified. Catches API exceptions, logs errors, marks `bot_status='failed'`, and never auto-retries.
- **Runtime TTS Provider Isolation:** Verified. Supports `--tts-provider nvidia_chatterbox` at runtime without altering the global `backend/.env` (which safely defaults to `TTS_PROVIDER=mock`).
- **Secret Sanitization:** Verified. Tokens and credentials are automatically redacted from console displays.

---

## 3. Configuration Verification

| Configuration Parameter | Status | Validity / Format |
| :--- | :--- | :--- |
| **Django Settings** | Configured: YES | Validated |
| **PostgreSQL Database** | Configured: YES | Valid connection (`ai_interviewer_db`) |
| **Redis / Celery Broker** | Configured: YES | Local Redis (`redis://localhost:6379/0`) |
| **MeetStream API Key** | Configured: YES | Valid string in `backend/.env` |
| **MeetStream Base URL** | Configured: YES | `https://api.meetstream.ai` |
| **MeetStream Webhook Endpoint** | Configured: YES | `/api/v1/interviews/meetstream/transcript/{id}/{token}/` |
| **MeetStream Control WebSocket** | Configured: YES | `/meetstream/control/{id}/{token}/` |
| **NVIDIA API Key** | Configured: YES | Valid `nvapi-...` format |
| **Nemotron Model** | Configured: YES | `nvidia/nemotron-3.5-lightning-30b-a3b` |
| **Chatterbox Server** | Configured: YES | `grpc.nvcf.nvidia.com:443` |
| **Chatterbox Function ID** | Configured: YES | `ddacc747-1269-4fab-bfd9-8f593dead106` |
| **TTS Provider Global Default**| Configured: YES | Default: `mock` (Isolated override: `nvidia_chatterbox`) |

*(All secrets verified in-memory; zero secret values printed or exposed).*

---

## 4. Public Ingress & Runtime Reachability
- **Configured Endpoint Paths:**
  - Live Transcription Webhook: `/api/v1/interviews/meetstream/transcript/{interview_id}/{token}/`
  - MeetStream Control WebSocket: `/meetstream/control/{interview_id}/{token}/`
- **Routing & Authentication:**
  - HTTP routing verified in `backend/config/urls.py` and `backend/interviews/webhook_views.py`.
  - ASGI/WebSocket routing verified in `backend/config/asgi.py`, `backend/interviews/routing.py`, and `backend/interviews/consumers.py`.
  - Token authentication verified against `Interview.meetstream_webhook_token`.
- **Runtime Ingress Tunnel Status:**
  - Ingress process check (`ngrok`): **Not currently running on host.**
- **Runtime Reachability:**
  **`NOT VERIFIED — NO NETWORK REQUESTS PERMITTED`** *(per strict safety rules).*

---

## 5. Test Interview Audit

A read-only inspection of the local database was conducted across all stored interviews:
- **Total Interviews in Database:** 5
- **Record Breakdown (Sanitized):**
  1. `Interview 2d46...7246` | Status: `scheduled` | Candidate: RECORD EXISTS | Job: RECORD EXISTS | Plan: MISSING (0 qs) | Meet URL: MISSING | Active Bot: NO | Eligible: NO
  2. `Interview 191b...08b4` | Status: `scheduled` | Candidate: RECORD EXISTS | Job: RECORD EXISTS | Plan: MISSING (0 qs) | Meet URL: MISSING | Active Bot: NO | Eligible: NO
  3. `Interview f56d...7aea` | Status: `draft` | Candidate: RECORD EXISTS | Job: RECORD EXISTS | Plan: MISSING (0 qs) | Meet URL: MISSING | Active Bot: NO | Eligible: NO
  4. `Interview 7972...d1a2` | Status: `draft` | Candidate: RECORD EXISTS | Job: RECORD EXISTS | Plan: MISSING (0 qs) | Meet URL: MISSING | Active Bot: NO | Eligible: NO
  5. `Interview ce34...bdec` | Status: `completed` | Candidate: RECORD EXISTS | Job: RECORD EXISTS | Plan: PRESENT (1 q) | Meet URL: MISSING | Active Bot: NO | Eligible: NO (Terminal)

**Audit Finding:** Currently, 0 out of 5 interviews meet all criteria because interviews 1–4 are missing generated question plans, and interview 5 is already `completed`.
- **Recommended Action:** Prior to live dispatch, generate the interview plan for either `2d46...7246` (scheduled) or `f56d...7aea` (draft) so question context is present.

---

## 6. Audio Pipeline Verification
- **Speech Synthesis:** `NVIDIAChatterboxTTSProvider` connects via gRPC with sentence-boundary chunking (tested with 2.93s live audio).
- **Format Normalization:** `wav_to_pcm16le_48k` resamples 22,050 Hz to 48,000 Hz 16-bit mono PCM LE.
- **Audio Chunking:** `chunk_pcm16_audio` divides PCM into 250 ms chunks (24,000 bytes) with exact partial tail handling.
- **Delivery Protocol:** Base64 ASCII payload sent via WebSocket action `"sendaudio"`.
- **Interruption Support:** Handshake `ready` registers bot; candidate barge-in during AI turn immediately sends `"interrupt"` with action `"clear_audio_queue"`.

---

## 7. AI Dialogue Pipeline Verification
- **Dialogue Formulation:** `NemotronDialogueService` builds strict prompts combining job title, candidate resume, interview questions, and the last 6 transcript utterances.
- **Turn Guarding:** Atomic turn lock (`is_ai_speaking=True` with `select_for_update`) prevents duplicate simultaneous AI turns.
- **Reasoning Sanitization:** Discards model reasoning tokens; forces valid JSON matching `DialogueTurnResponse`.
- **Response Constraints:** Constrained to 1–3 natural spoken sentences.

---

## 8. Failure Handling Audit
- **Dispatch Failure:** Script catches exception, updates `bot_status='failed'`, and exits with status 1. Zero automatic retries.
- **Bot Join / Abandoned Meeting:** Handled by MeetStream `automatic_leave` timeouts (waiting room: 600s, no one joined: 300s, everyone left: 60s).
- **Webhook Authentication:** Invalid tokens immediately return `401 Unauthorized`.
- **Candidate Barge-in:** Immediately triggers `handle_candidate_interruption()`, clearing MeetStream audio queue.
- **API Exceptions:** TTS or dialogue failures release the turn lock (`is_ai_speaking=False`) and fall back cleanly without locking the interview.

---

## 9. Automated Test Execution History
Regression suites executed locally in the active virtual environment:
- `backend/interviews/test_meetstream_dispatch.py`: **10 passed**
- `backend/interviews/test_chatterbox_pipeline.py`: **2 passed**
- `backend/interviews/test_chatterbox_tts.py`: **12 passed**

**Total Test Count:** **24 passed, 0 failed in 5.34s**. Zero external calls were made.

---

## 10. Exact Requirements Before Live Dispatch
- [ ] Active public tunnel (e.g. ngrok on port 8000) providing an HTTPS ingress URL.
- [ ] Valid, active Google Meet URL created for the test.
- [ ] Generate question plan for candidate interview `2d46662d...` (or create a fresh test interview with questions).
- [ ] User present in Google Meet session acting as the candidate.
- [ ] Explicit user authorization to execute `--live`.

---

## 11. Proposed First Live Test Plan
1. **Scope:** Exactly **1 bot**, **1 private Google Meet session**.
2. **Participant:** User acting as the candidate.
3. **Turn Cap:** **2 to 3 conversation turns** (e.g. AI introduces and asks Q1, candidate answers, AI asks follow-up or Q2, candidate answers, interview ends).
4. **Execution Command:**
   ```powershell
   python scripts/meetstream_test_dispatch.py `
     --interview-id <RECOMMENDED_ID> `
     --meet-url https://meet.google.com/xxx-xxxx-xxx `
     --public-base-url https://<YOUR_TUNNEL>.ngrok-free.app `
     --tts-provider nvidia_chatterbox `
     --live
   ```
5. **No Recruiter Workflow Disruption:** Executed entirely via the isolated dispatch script without altering UI or scheduled tasks.

---

## 12. Strict Compliance Confirmation
- **External API requests:** **0**
- **MeetStream bots created:** **0**
- **Google Meet sessions joined:** **0**
- **NVIDIA requests:** **0**
- **Credits consumed:** **0**
- **Database modifications:** **0**
- **Source code modifications:** **0**
- **.env modifications:** **0**
- **Recruiter workflow modifications:** **0**
- **Secrets exposed:** **0**
