import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const vadMocks = vi.hoisted(() => ({
  lastOptions: null,
  startMock: vi.fn().mockResolvedValue(undefined),
  pauseMock: vi.fn().mockResolvedValue(undefined),
  state: { listening: false, errored: false, loading: false, userSpeaking: false },
}));

vi.mock('@ricky0123/vad-react', () => ({
  useMicVAD: vi.fn((options) => {
    vadMocks.lastOptions = options;
    return {
      listening: vadMocks.state.listening,
      errored: vadMocks.state.errored,
      loading: vadMocks.state.loading,
      userSpeaking: vadMocks.state.userSpeaking,
      start: vadMocks.startMock,
      pause: vadMocks.pauseMock,
      toggle: vi.fn(),
    };
  }),
  utils: {
    encodeWAV: vi.fn((samples) => {
      const buf = new ArrayBuffer(44 + samples.length * 2);
      const view = new DataView(buf);
      view.setUint32(0, 0x52494646, false); // RIFF
      return buf;
    }),
  },
}));

import CandidateInterviewPage from '../CandidateInterviewPage';

describe('CandidateInterviewPage consent-only mode', () => {
  const originalFetch = global.fetch;
  const originalMediaDevices = navigator.mediaDevices;

  beforeEach(() => {
    sessionStorage.clear();
    vi.restoreAllMocks();
    vadMocks.lastOptions = null;
    vadMocks.startMock.mockClear();
    vadMocks.pauseMock.mockClear();
    vadMocks.state = { listening: false, errored: false, loading: false, userSpeaking: false };
  });

  afterEach(() => {
    global.fetch = originalFetch;
    Object.defineProperty(navigator, 'mediaDevices', {
      value: originalMediaDevices,
      configurable: true,
    });
  });

  it('MeetStream interview records consent without requesting microphone or calling /start/', async () => {
    const getUserMediaMock = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia: getUserMediaMock },
      configurable: true,
    });

    const fetchMock = vi.fn((url) => {
      if (url === '/api/v1/candidate/session/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            interview_id: 'iv-1',
            status: 'scheduled',
            interview_mode: 'meetstream',
            consent_only: true,
            candidate: { name: 'Mahesh', consent_status: 'pending', consent_recorded_at: null },
            job: { title: 'Python Backend Developer' },
            disclosure: { duration_limit_minutes: 10 },
            transcripts: [],
          }),
        });
      }
      if (url === '/api/v1/candidate/consent/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            status: 'granted',
            consent_recorded_at: '2026-12-03T06:30:00Z',
            consent_method: 'Candidate Web Portal Consent Form (MeetStream)',
          }),
        });
      }
      return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
    });
    global.fetch = fetchMock;

    render(
      <MemoryRouter initialEntries={['/interview/session?token=tok_test_123']}>
        <CandidateInterviewPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Interview Overview & Consent Disclosure/i)).toBeInTheDocument();
    });

    expect(screen.queryByText(/Deepgram/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/immediately discarded/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: /^Grant Consent$/i }));

    await waitFor(() => {
      expect(screen.getByText(/Consent Recorded/i)).toBeInTheDocument();
    });

    expect(getUserMediaMock).not.toHaveBeenCalled();
    const calledUrls = fetchMock.mock.calls.map((c) => c[0]);
    expect(calledUrls).toContain('/api/v1/candidate/consent/');
    expect(calledUrls).not.toContain('/api/v1/candidate/start/');
  });

  it('Browser-portal interview preserves microphone request and /start/ call', async () => {
    const stopMock = vi.fn();
    const getUserMediaMock = vi.fn().mockResolvedValue({
      getTracks: () => [{ stop: stopMock }],
    });
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia: getUserMediaMock },
      configurable: true,
    });

    const fetchMock = vi.fn((url) => {
      if (url === '/api/v1/candidate/session/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            interview_id: 'iv-2',
            status: 'scheduled',
            interview_mode: 'browser_portal',
            consent_only: false,
            candidate: { name: 'Portal Candidate', consent_status: 'pending', consent_recorded_at: null },
            job: { title: 'Python Backend Developer' },
            disclosure: { duration_limit_minutes: 10 },
            transcripts: [],
          }),
        });
      }
      if (url === '/api/v1/candidate/consent/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            status: 'granted',
            consent_recorded_at: '2026-12-03T06:30:00Z',
            consent_method: 'Candidate Web Portal Form',
          }),
        });
      }
      if (url === '/api/v1/candidate/start/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            current_message: 'Welcome to your interview.',
          }),
        });
      }
      if (url === '/api/v1/candidate/synthesize-speech/') {
        return Promise.resolve({ ok: false });
      }
      return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
    });
    global.fetch = fetchMock;

    render(
      <MemoryRouter initialEntries={['/interview/session?token=tok_portal_123']}>
        <CandidateInterviewPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Grant Consent & Enter Interview/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: /Grant Consent & Enter Interview/i }));

    await waitFor(() => {
      expect(screen.getByText(/Welcome to your interview/i)).toBeInTheDocument();
    });

    expect(getUserMediaMock).toHaveBeenCalledTimes(1);
    const calledUrls = fetchMock.mock.calls.map((c) => c[0]);
    expect(calledUrls).toContain('/api/v1/candidate/consent/');
    expect(calledUrls).toContain('/api/v1/candidate/start/');
  });
});

describe('CandidateInterviewPage Browser Silero VAD integration', () => {
  const originalFetch = global.fetch;
  const originalAudio = global.Audio;
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  beforeEach(() => {
    sessionStorage.clear();
    vi.restoreAllMocks();
    vadMocks.lastOptions = null;
    vadMocks.startMock.mockClear();
    vadMocks.pauseMock.mockClear();
    vadMocks.state = { listening: false, errored: false, loading: false, userSpeaking: false };
    URL.createObjectURL = vi.fn(() => 'blob:mock-audio');
    URL.revokeObjectURL = vi.fn();
  });

  afterEach(() => {
    global.fetch = originalFetch;
    global.Audio = originalAudio;
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  });

  function makeLoudSpeechSamples(length = 3200) {
    const arr = new Float32Array(length);
    for (let i = 0; i < length; i += 1) {
      arr[i] = 0.25 * Math.sin((2 * Math.PI * 440 * i) / 16000);
    }
    return arr;
  }

  it('auto-submits completed speech, rejects empty/silent segments, prevents duplicates, and pauses during AI playback', async () => {
    let latestAudioInstance = null;
    global.Audio = vi.fn(() => {
      latestAudioInstance = {
        play: vi.fn().mockResolvedValue(undefined),
        pause: vi.fn(),
        onended: null,
        onerror: null,
      };
      return latestAudioInstance;
    });

    let resolveSubmit;
    const submitPromise = new Promise((resolve) => {
      resolveSubmit = resolve;
    });

    let submitCount = 0;
    global.fetch = vi.fn((url) => {
      if (url === '/api/v1/candidate/session/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            interview_id: 'iv-vad-1',
            status: 'in_progress',
            interview_mode: 'browser_portal',
            consent_only: false,
            candidate: { name: 'VAD Candidate', consent_status: 'granted' },
            job: { title: 'Python Dev' },
            disclosure: { duration_limit_minutes: 10 },
            transcripts: [{ speaker: 'ai', text: 'Tell me about Python.' }],
          }),
        });
      }
      if (url === '/api/v1/candidate/submit-turn/') {
        submitCount += 1;
        return submitPromise;
      }
      if (url === '/api/v1/candidate/synthesize-speech/') {
        return Promise.resolve({
          ok: true,
          blob: async () => new Blob([new Uint8Array([1, 2, 3, 4])], { type: 'audio/wav' }),
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    render(
      <MemoryRouter initialEntries={['/interview/session?token=tok_vad_1']}>
        <CandidateInterviewPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Tell me about Python\./i)).toBeInTheDocument();
      expect(vadMocks.lastOptions).not.toBeNull();
    });

    expect(vadMocks.startMock).toHaveBeenCalled();

    // 1. Silence / empty speech must be ignored
    await act(async () => {
      vadMocks.lastOptions.onSpeechEnd(new Float32Array(3200)); // all zeros
      vadMocks.lastOptions.onSpeechEnd(new Float32Array(200)); // too short
    });
    expect(submitCount).toBe(0);

    // 2. Valid speech triggers exactly one submission even if onSpeechEnd fires twice concurrently
    const speech = makeLoudSpeechSamples(3200);
    await act(async () => {
      vadMocks.lastOptions.onSpeechEnd(speech);
      vadMocks.lastOptions.onSpeechEnd(speech);
    });
    expect(submitCount).toBe(1);
    expect(vadMocks.pauseMock).toHaveBeenCalled();

    // Resolve submit-turn -> triggers AI TTS playback
    await act(async () => {
      resolveSubmit({
        ok: true,
        json: async () => ({
          candidate_transcript: 'Python uses a GIL.',
          interviewer_message: 'How does asyncio help?',
          is_completed: false,
        }),
      });
    });

    await waitFor(() => {
      expect(screen.getByText(/How does asyncio help\?/i)).toBeInTheDocument();
      expect(latestAudioInstance).not.toBeNull();
    });

    // 3. While AI audio is playing, finish playback and verify mic resumes
    const startsBeforeEnd = vadMocks.startMock.mock.calls.length;
    await act(async () => {
      latestAudioInstance.onended();
    });
    await waitFor(() => {
      expect(vadMocks.startMock.mock.calls.length).toBeGreaterThan(startsBeforeEnd);
    });
  });

  it('falls back to manual recording controls when VAD reports mic/init error', async () => {
    vadMocks.state.errored = 'Permission denied';

    global.fetch = vi.fn((url) => {
      if (url === '/api/v1/candidate/session/') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            interview_id: 'iv-vad-err',
            status: 'in_progress',
            interview_mode: 'browser_portal',
            consent_only: false,
            candidate: { name: 'Fallback Candidate', consent_status: 'granted' },
            job: { title: 'Python Dev' },
            disclosure: { duration_limit_minutes: 10 },
            transcripts: [{ speaker: 'ai', text: 'First question.' }],
          }),
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    render(
      <MemoryRouter initialEntries={['/interview/session?token=tok_vad_err']}>
        <CandidateInterviewPage />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Manual recording controls remain available below/i)).toBeInTheDocument();
    });
    expect(screen.getByRole('button', { name: /Start Speaking/i })).toBeInTheDocument();
  });
});
