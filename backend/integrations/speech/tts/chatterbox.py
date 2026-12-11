import os
import re
import io
import time
import wave
import struct
import logging
from typing import Optional, Dict, Any, List

import grpc

from integrations.speech.tts.base import BaseTTSProvider
from integrations.speech.base import (
    TTSResult,
    TTSError,
    ProviderTimeoutError,
    ProviderRateLimitError,
    AudioValidationError,
)

logger = logging.getLogger(__name__)


def split_text_into_sentences(text: str, max_chars: int = 450) -> List[str]:
    """
    Safely splits text at natural sentence boundaries (. ! ? ; :) and comma/clause
    boundaries to strictly honor the Chatterbox max request length (<= 500 characters).
    Never cuts words arbitrarily.
    """
    if not text or not text.strip():
        return []

    text = text.strip()
    if len(text) <= max_chars:
        return [text]

    # Split using sentence boundary regex while preserving delimiters
    raw_sentences = re.split(r'([.!?]+[\s\n]+)', text)
    segments = []
    current_segment = ""

    # Recombine split sentence chunks and delimiters
    reconstructed = []
    i = 0
    while i < len(raw_sentences):
        sentence_part = raw_sentences[i]
        delimiter = raw_sentences[i + 1] if i + 1 < len(raw_sentences) else ""
        full_sentence = (sentence_part + delimiter).strip()
        if full_sentence:
            reconstructed.append(full_sentence)
        i += 2

    for sentence in reconstructed:
        if len(sentence) <= max_chars:
            if current_segment and len(current_segment) + len(sentence) + 1 > max_chars:
                segments.append(current_segment.strip())
                current_segment = sentence
            else:
                current_segment = f"{current_segment} {sentence}".strip() if current_segment else sentence
        else:
            # If a single sentence exceeds max_chars, split on commas or spaces
            sub_clauses = re.split(r'([,;:—]+[\s\n]+)', sentence)
            sub_rec = []
            j = 0
            while j < len(sub_clauses):
                clause_part = sub_clauses[j]
                delm = sub_clauses[j + 1] if j + 1 < len(sub_clauses) else ""
                full_clause = (clause_part + delm).strip()
                if full_clause:
                    sub_rec.append(full_clause)
                j += 2

            for clause in sub_rec:
                if len(clause) <= max_chars:
                    if current_segment and len(current_segment) + len(clause) + 1 > max_chars:
                        segments.append(current_segment.strip())
                        current_segment = clause
                    else:
                        current_segment = f"{current_segment} {clause}".strip() if current_segment else clause
                else:
                    # Final fallback: split on whitespace words
                    words = clause.split()
                    for word in words:
                        if current_segment and len(current_segment) + len(word) + 1 > max_chars:
                            segments.append(current_segment.strip())
                            current_segment = word
                        else:
                            current_segment = f"{current_segment} {word}".strip() if current_segment else word

    if current_segment and current_segment.strip():
        segments.append(current_segment.strip())

    return segments


def _extract_pcm_and_format(
    buf: bytes,
    default_channels: int = 1,
    default_sample_width: int = 2,
    default_framerate: int = 48000,
):
    """
    Validates a single audio buffer (either RIFF/WAV or raw PCM16LE) and returns
    (pcm_bytes, channels, sample_width, framerate, is_wav).
    """
    if not buf:
        raise AudioValidationError(
            "Empty audio segment encountered during WAV packaging.",
            error_code="TTS_EMPTY_AUDIO",
        )

    if buf[:4] == b"RIFF":
        try:
            with wave.open(io.BytesIO(buf), "rb") as wf:
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                if nframes <= 0 or sample_width != 2 or channels != 1 or framerate <= 0:
                    raise AudioValidationError(
                        "Invalid WAV audio parameters from NVIDIA Chatterbox.",
                        error_code="TTS_MALFORMED_AUDIO",
                    )
                pcm = wf.readframes(nframes)
        except AudioValidationError:
            raise
        except (wave.Error, EOFError) as wav_err:
            raise AudioValidationError(
                f"Malformed WAV audio from NVIDIA Chatterbox: {wav_err}",
                error_code="TTS_MALFORMED_AUDIO",
            ) from wav_err
        if not pcm:
            raise AudioValidationError(
                "WAV segment contains zero PCM frames.",
                error_code="TTS_EMPTY_AUDIO",
            )
        return pcm, channels, sample_width, framerate, True

    frame_bytes = default_channels * default_sample_width
    if len(buf) % frame_bytes != 0:
        raise AudioValidationError(
            "Unaligned 16-bit PCM audio from NVIDIA Chatterbox.",
            error_code="TTS_MALFORMED_AUDIO",
        )
    return buf, default_channels, default_sample_width, default_framerate, False


def _wrap_pcm_as_wav(pcm_bytes: bytes, channels: int = 1, sample_width: int = 2, framerate: int = 48000) -> bytes:
    """Wraps validated raw PCM16LE bytes in a standard RIFF/WAV container."""
    out_io = io.BytesIO()
    with wave.open(out_io, "wb") as out_wf:
        out_wf.setnchannels(channels)
        out_wf.setsampwidth(sample_width)
        out_wf.setframerate(framerate)
        out_wf.writeframes(pcm_bytes)
    return out_io.getvalue()


def concatenate_wav_buffers(
    audio_buffers: List[bytes],
    sample_rate: int = 48000,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    """
    Concatenates one or more WAV or raw PCM16LE audio buffers into a single valid
    RIFF/WAV container. Never returns headerless raw PCM and never double-wraps
    an already valid WAV buffer.
    """
    if not audio_buffers:
        return b""

    if len(audio_buffers) == 1:
        pcm, ch, sw, fr, is_wav = _extract_pcm_and_format(
            audio_buffers[0],
            default_channels=channels,
            default_sample_width=sample_width,
            default_framerate=sample_rate,
        )
        return audio_buffers[0] if is_wav else _wrap_pcm_as_wav(pcm, channels=ch, sample_width=sw, framerate=fr)

    pcm_chunks = []
    target_ch = target_sw = target_fr = None

    for buf in audio_buffers:
        pcm, ch, sw, fr, _ = _extract_pcm_and_format(
            buf,
            default_channels=channels,
            default_sample_width=sample_width,
            default_framerate=sample_rate,
        )
        if target_ch is None:
            target_ch, target_sw, target_fr = ch, sw, fr
        elif (ch, sw, fr) != (target_ch, target_sw, target_fr):
            raise AudioValidationError(
                "Inconsistent audio parameters across Chatterbox segments.",
                error_code="TTS_MALFORMED_AUDIO",
            )
        pcm_chunks.append(pcm)

    combined_pcm = b"".join(pcm_chunks)
    if not combined_pcm:
        raise AudioValidationError(
            "Combined Chatterbox audio contains no PCM data.",
            error_code="TTS_EMPTY_AUDIO",
        )
    return _wrap_pcm_as_wav(combined_pcm, channels=target_ch, sample_width=target_sw, framerate=target_fr)


class NVIDIAChatterboxTTSProvider(BaseTTSProvider):
    """
    Production-grade Text-to-Speech provider implementing NVIDIA Chatterbox
    Multilingual TTS via NVIDIA Cloud Functions (NVCF) gRPC gateway.
    Enforces safe text length chunking (<= 500 characters) and audio concatenation.
    """

    DEFAULT_SERVER = "grpc.nvcf.nvidia.com:443"
    DEFAULT_FUNCTION_ID = "ddacc747-1269-4fab-bfd9-8f593dead106"
    DEFAULT_VOICE = "Chatterbox-Multilingual.en-US.Male"
    DEFAULT_LANGUAGE = "en-US"
    DEFAULT_TIMEOUT_SECONDS = 25.0
    MAX_CHUNK_CHARS = 450  # Safe headroom below NVIDIA's 500-char hard ceiling

    def __init__(
        self,
        api_key: Optional[str] = None,
        server: Optional[str] = None,
        function_id: Optional[str] = None,
        voice_id: Optional[str] = None,
        language: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        super().__init__(provider_name="nvidia_chatterbox")
        raw_key = api_key or os.getenv("NVIDIA_API_KEY", "")
        self.api_key = raw_key.strip("\"' \t\r\n") if raw_key else ""
        self.server = server or os.getenv("NVIDIA_TTS_SERVER", self.DEFAULT_SERVER)
        self.function_id = function_id or os.getenv("NVIDIA_TTS_FUNCTION_ID", self.DEFAULT_FUNCTION_ID)
        self.default_voice = voice_id or os.getenv("NVIDIA_TTS_VOICE", self.DEFAULT_VOICE)
        self.default_language = language or os.getenv("NVIDIA_TTS_LANGUAGE", self.DEFAULT_LANGUAGE)
        self.timeout = float(timeout or os.getenv("NVIDIA_TTS_TIMEOUT", self.DEFAULT_TIMEOUT_SECONDS))
        self._cached_rcl = None
        self._cached_client = None

    def _get_grpc_client(self):
        """
        Dynamically imports and configures the NVIDIA Riva gRPC client, reusing
        the SSL channel across segments on the same provider instance to avoid
        redundant TLS handshakes. Raises TTSError if credentials or packages are missing.
        """
        if not self.api_key:
            raise TTSError(
                "NVIDIA API key is not configured.",
                error_code="TTS_AUTH_MISSING"
            )

        if self._cached_rcl is not None and self._cached_client is not None:
            return self._cached_rcl, self._cached_client

        try:
            import grpc
            import riva.client as rcl
        except ImportError as e:
            raise TTSError(
                f"Missing NVIDIA Riva/gRPC dependencies: {e}. Please install nvidia-riva-client and grpcio.",
                error_code="TTS_DEPENDENCY_MISSING"
            )

        auth = rcl.Auth(
            use_ssl=True,
            uri=self.server,
            metadata_args=[
                ["function-id", self.function_id],
                ["authorization", f"Bearer {self.api_key}"],
            ]
        )
        self._cached_rcl = rcl
        self._cached_client = rcl.SpeechSynthesisService(auth)
        return self._cached_rcl, self._cached_client

    def synthesize(
        self,
        text: str,
        voice_id: Optional[str] = None,
        language: Optional[str] = None,
        output_format: str = "audio/wav",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TTSResult:
        """
        Synthesizes text into speech. Splits text into <= 450 character segments,
        synthesizes each segment, and concatenates the resulting audio streams.
        """
        self.validate_text(text)

        target_voice = voice_id or self.default_voice
        target_lang = language or self.default_language

        # Split long prompt into sentence segments to respect Chatterbox 500-char limit
        text_segments = split_text_into_sentences(text, max_chars=self.MAX_CHUNK_CHARS)
        if not text_segments:
            raise AudioValidationError("No valid text segments to synthesize.", error_code="EMPTY_TEXT")

        audio_chunks = []
        total_duration = 0.0
        deadline = time.monotonic() + self.timeout

        for segment in text_segments:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderTimeoutError(
                    "NVIDIA Chatterbox synthesis deadline exceeded before starting next segment.",
                    error_code="TTS_TIMEOUT",
                )
            seg_audio, seg_duration = self._synthesize_segment(
                segment,
                target_voice,
                target_lang,
                timeout_seconds=remaining,
            )
            if not seg_audio:
                raise TTSError("Received empty audio response from NVIDIA Chatterbox.", error_code="TTS_EMPTY_AUDIO")
            audio_chunks.append(seg_audio)
            total_duration += seg_duration

        final_audio = concatenate_wav_buffers(audio_chunks, sample_rate=48000, channels=1, sample_width=2)
        if not final_audio or final_audio[:4] != b"RIFF":
            raise AudioValidationError(
                "NVIDIA Chatterbox did not produce a valid WAV container.",
                error_code="TTS_MALFORMED_AUDIO",
            )
        with wave.open(io.BytesIO(final_audio), "rb") as wf:
            actual_rate = wf.getframerate()
            actual_frames = wf.getnframes()
            if actual_frames <= 0 or wf.getsampwidth() != 2 or wf.getnchannels() != 1 or actual_rate <= 0:
                raise AudioValidationError(
                    "Invalid final WAV container parameters from NVIDIA Chatterbox.",
                    error_code="TTS_MALFORMED_AUDIO",
                )
            computed_duration = max(0.5, actual_frames / float(actual_rate))

        return TTSResult(
            audio_bytes=final_audio,
            audio_format="audio/wav",
            sample_rate=actual_rate,
            duration_seconds=round(max(total_duration, computed_duration), 2),
            provider_name=self.provider_name,
            metadata={
                "voice_id": target_voice,
                "language": target_lang,
                "segments_count": len(text_segments),
                "function_id": self.function_id,
            }
        )

    def _synthesize_segment(
        self,
        segment_text: str,
        voice_name: str,
        language_code: str,
        timeout_seconds: Optional[float] = None,
    ):
        """
        Executes a single asynchronous gRPC synthesis call (future=True) for one
        text segment, enforcing the remaining overall deadline and cancelling timed-out futures.
        """
        effective_timeout = self.timeout if timeout_seconds is None else float(timeout_seconds)
        if effective_timeout <= 0:
            raise ProviderTimeoutError(
                "NVIDIA Chatterbox synthesis deadline exceeded.",
                error_code="TTS_TIMEOUT",
            )

        rcl, client = self._get_grpc_client()

        rpc_future = None
        try:
            rpc_future = client.synthesize(
                text=segment_text,
                voice_name=voice_name,
                language_code=language_code,
                sample_rate_hz=48000,
                encoding=rcl.AudioEncoding.LINEAR_PCM,
                future=True,
            )
            if isinstance(getattr(rpc_future, "audio", None), (bytes, bytearray)):
                resp = rpc_future
            else:
                resp = rpc_future.result(timeout=effective_timeout)
        except (grpc.FutureTimeoutError, TimeoutError) as exc:
            cancelled = False
            if rpc_future is not None and hasattr(rpc_future, "cancel"):
                try:
                    cancelled = bool(rpc_future.cancel())
                except Exception as cancel_err:
                    logger.warning("Failed to cancel timed-out Chatterbox gRPC future: %s", cancel_err)
            logger.warning(
                "NVIDIA Chatterbox gRPC synthesis timed out after %.2fs (cancelled=%s).",
                effective_timeout,
                cancelled,
            )
            raise ProviderTimeoutError(
                "NVIDIA Chatterbox synthesis request timed out.",
                error_code="TTS_TIMEOUT",
            ) from exc
        except Exception as exc:
            self._handle_grpc_error(exc)

        audio_data = getattr(resp, "audio", b"")
        if not audio_data:
            raise TTSError("Received empty audio response from NVIDIA Chatterbox.", error_code="TTS_EMPTY_AUDIO")
        if not isinstance(audio_data, (bytes, bytearray)):
            raise AudioValidationError(
                "Invalid audio payload type returned by NVIDIA Chatterbox.",
                error_code="TTS_MALFORMED_AUDIO",
            )
        audio_bytes = bytes(audio_data)
        if audio_bytes[:4] == b"RIFF":
            try:
                with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                    framerate = wf.getframerate()
                    nframes = wf.getnframes()
                    if nframes <= 0 or wf.getsampwidth() != 2 or wf.getnchannels() != 1 or framerate <= 0:
                        raise AudioValidationError(
                            "Invalid WAV audio parameters from NVIDIA Chatterbox.",
                            error_code="TTS_MALFORMED_AUDIO",
                        )
                    duration = max(0.5, nframes / float(framerate))
            except AudioValidationError:
                raise
            except (wave.Error, EOFError) as wav_err:
                raise AudioValidationError(
                    f"Malformed WAV audio from NVIDIA Chatterbox: {wav_err}",
                    error_code="TTS_MALFORMED_AUDIO",
                ) from wav_err
        else:
            if len(audio_bytes) % 2 != 0:
                raise AudioValidationError(
                    "Unaligned 16-bit PCM audio from NVIDIA Chatterbox.",
                    error_code="TTS_MALFORMED_AUDIO",
                )
            # Calculate duration: 48000 samples/sec * 2 bytes/sample = 96000 bytes/sec
            duration = max(0.5, len(audio_bytes) / 96000.0)
        return audio_bytes, duration

    def _handle_grpc_error(self, exc: Exception):
        """
        Maps gRPC errors into standardized, non-crashing SpeechError exceptions.
        """
        exc_str = str(exc)
        status_code = getattr(exc, "code", lambda: None)()
        code_name = getattr(status_code, "name", "") if status_code else ""

        logger.error("NVIDIA Chatterbox gRPC synthesis error: %s (code=%s)", exc_str, code_name)

        if "UNAUTHENTICATED" in code_name or "401" in exc_str:
            raise TTSError(
                "NVIDIA Chatterbox authentication failed. Verify NVIDIA_API_KEY.",
                error_code="TTS_AUTH_FAILED"
            ) from exc

        if "PERMISSION_DENIED" in code_name or "403" in exc_str:
            raise TTSError(
                "NVIDIA Chatterbox entitlement or permission denied. Verify function-id access.",
                error_code="TTS_ENTITLEMENT_DENIED"
            ) from exc

        if (
            "DEADLINE_EXCEEDED" in code_name
            or "deadline_exceeded" in exc_str.lower()
            or "timeout" in exc_str.lower()
        ):
            raise ProviderTimeoutError(
                "NVIDIA Chatterbox synthesis request timed out.",
                error_code="TTS_TIMEOUT"
            ) from exc

        if "RESOURCE_EXHAUSTED" in code_name or "429" in exc_str:
            raise ProviderRateLimitError(
                "NVIDIA Chatterbox rate limit or quota exceeded.",
                error_code="TTS_RATE_LIMIT"
            ) from exc

        raise TTSError(
            f"NVIDIA Chatterbox synthesis failed: {exc_str}",
            error_code="TTS_PROVIDER_ERROR"
        ) from exc
