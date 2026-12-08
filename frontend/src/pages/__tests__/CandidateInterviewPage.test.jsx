import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import CandidateInterviewPage from '../CandidateInterviewPage';

describe('CandidateInterviewPage consent-only mode', () => {
  const originalFetch = global.fetch;
  const originalMediaDevices = navigator.mediaDevices;

  beforeEach(() => {
    sessionStorage.clear();
    vi.restoreAllMocks();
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
