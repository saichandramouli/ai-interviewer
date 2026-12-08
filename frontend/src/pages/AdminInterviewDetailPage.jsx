import React, { useState, useEffect } from 'react';
import { useParams, Link } from 'react-router-dom';
import { api } from '../api/client';
import {
  ArrowLeft,
  User,
  Briefcase,
  AlertTriangle,
  CheckCircle,
  HelpCircle,
  MessageSquare,
  FileText,
  Calendar,
  Clock,
  ExternalLink,
  ShieldAlert,
  Bot,
  Hash,
} from 'lucide-react';
import InterviewTranscriptViewer from '../components/InterviewTranscriptViewer';

export default function AdminInterviewDetailPage() {
  const { id } = useParams();
  const [interview, setInterview] = useState(null);
  const [questions, setQuestions] = useState([]);
  const [transcripts, setTranscripts] = useState([]);
  const [evaluation, setEvaluation] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [activeTab, setActiveTab] = useState('overview');

  const fetchInterviewDetails = async () => {
    setLoading(true);
    setError('');
    try {
      const [intResp, qResp, tResp, evalResp] = await Promise.all([
        api.get(`/admin/interviews/${id}/`),
        api.get(`/admin/interviews/${id}/questions/`),
        api.get(`/admin/interviews/${id}/transcript/`),
        api.get(`/admin/interviews/${id}/evaluation/`).catch((err) => {
          if (err.response?.status === 404) {
            return { data: null };
          }
          throw err;
        }),
      ]);

      setInterview(intResp.data);
      setQuestions(qResp.data || []);
      setTranscripts(tResp.data || []);
      setEvaluation(evalResp.data);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load interview details.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchInterviewDetails();
  }, [id]);

  if (loading) {
    return (
      <div style={{ padding: '32px', textAlign: 'center', color: '#64748b' }}>
        Loading comprehensive interview session details...
      </div>
    );
  }

  if (error || !interview) {
    return (
      <div style={{ padding: '32px' }}>
        <Link
          to="/admin/dashboard"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: '8px',
            color: '#4f46e5',
            textDecoration: 'none',
            fontWeight: 600,
            marginBottom: '16px',
          }}
        >
          <ArrowLeft size={16} /> Back to Admin Dashboard
        </Link>
        <div
          style={{
            background: '#fef2f2',
            border: '1px solid #fecaca',
            color: '#b91c1c',
            padding: '16px 20px',
            borderRadius: '8px',
          }}
        >
          {error || 'Interview not found.'}
        </div>
      </div>
    );
  }

  const candidate = interview.candidate_profile || {};
  const job = interview.job_profile || {};
  const evalData = evaluation || interview.evaluation_summary || {};
  const planData = interview.plan_data || {};
  const isPremature = planData.premature_termination;
  const terminationReason = planData.termination_reason || planData.reconciliation_note;

  return (
    <div style={{ maxWidth: '1200px', margin: '0 auto', padding: '24px' }}>
      {/* Top Breadcrumb */}
      <div style={{ marginBottom: '20px' }}>
        <Link
          to="/admin/dashboard"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: '8px',
            color: '#4f46e5',
            textDecoration: 'none',
            fontSize: '0.875rem',
            fontWeight: 600,
          }}
        >
          <ArrowLeft size={16} /> Back to Admin Dashboard
        </Link>
      </div>

      {/* Header Banner */}
      <div
        style={{
          background: '#ffffff',
          borderRadius: '12px',
          padding: '24px 28px',
          border: '1px solid #e2e8f0',
          boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
          marginBottom: '24px',
        }}
      >
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '16px' }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '8px' }}>
              <h1 style={{ fontSize: '1.5rem', fontWeight: 700, color: '#0f172a', margin: 0 }}>
                Interview: {candidate.full_name || interview.candidate_name || 'Candidate'}
              </h1>
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  padding: '4px 10px',
                  borderRadius: '9999px',
                  fontSize: '0.75rem',
                  fontWeight: 700,
                  textTransform: 'uppercase',
                  background:
                    interview.status === 'completed'
                      ? '#dcfce7'
                      : interview.status === 'failed'
                      ? '#fee2e2'
                      : '#f1f5f9',
                  color:
                    interview.status === 'completed'
                      ? '#15803d'
                      : interview.status === 'failed'
                      ? '#b91c1c'
                      : '#475569',
                }}
              >
                Status: {interview.status}
              </span>
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  padding: '4px 10px',
                  borderRadius: '9999px',
                  fontSize: '0.75rem',
                  fontWeight: 700,
                  background: interview.bot_status === 'done' ? '#e0e7ff' : '#fef3c7',
                  color: interview.bot_status === 'done' ? '#4338ca' : '#b45309',
                }}
              >
                Bot Status: {interview.bot_status || 'none'}
              </span>
            </div>
            <p style={{ color: '#64748b', fontSize: '0.875rem', margin: 0 }}>
              Session ID: <code style={{ color: '#0f172a', background: '#f1f5f9', padding: '2px 6px', borderRadius: '4px' }}>{interview.id}</code>
              {interview.meetstream_bot_id && (
                <span style={{ marginLeft: '12px' }}>
                  MeetStream Bot ID: <code style={{ color: '#0f172a', background: '#f1f5f9', padding: '2px 6px', borderRadius: '4px' }}>{interview.meetstream_bot_id}</code>
                </span>
              )}
            </p>
          </div>
          <div style={{ textAlign: 'right' }}>
            <div style={{ fontSize: '0.8125rem', color: '#64748b' }}>Assigned Job</div>
            <div style={{ fontSize: '1rem', fontWeight: 600, color: '#0f172a' }}>{job.title || interview.job_title}</div>
            <div style={{ fontSize: '0.75rem', color: '#94a3b8', marginTop: '4px' }}>
              Created by: {interview.created_by_email || 'Recruiter'}
            </div>
          </div>
        </div>

        {/* Premature Termination Alert Banner */}
        {isPremature && (
          <div
            style={{
              marginTop: '20px',
              background: '#fffbeb',
              border: '1px solid #fde68a',
              borderRadius: '8px',
              padding: '14px 18px',
              display: 'flex',
              alignItems: 'flex-start',
              gap: '12px',
            }}
          >
            <AlertTriangle size={20} color="#d97706" style={{ flexShrink: 0, marginTop: '2px' }} />
            <div>
              <div style={{ fontWeight: 700, color: '#92400e', fontSize: '0.875rem' }}>
                Premature Termination Flagged
              </div>
              <div style={{ color: '#78350f', fontSize: '0.8125rem', marginTop: '2px' }}>
                <strong>Reason:</strong> {terminationReason || 'Candidate departed the call prior to completing interview questions.'}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Navigation Tabs */}
      <div
        style={{
          display: 'flex',
          gap: '8px',
          borderBottom: '1px solid #e2e8f0',
          marginBottom: '24px',
        }}
      >
        {[
          { id: 'overview', label: 'Overview & Profiles', icon: FileText },
          { id: 'questions', label: `Interview Questions (${questions.length})`, icon: HelpCircle },
          { id: 'transcripts', label: `Transcripts (${transcripts.length})`, icon: MessageSquare },
          { id: 'evaluation', label: 'Evaluation & Recommendation', icon: ShieldAlert },
        ].map((tab) => {
          const Icon = tab.icon;
          const isActive = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              onClick={() => setActiveTab(tab.id)}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: '8px',
                padding: '12px 18px',
                fontSize: '0.875rem',
                fontWeight: isActive ? 700 : 500,
                color: isActive ? '#4f46e5' : '#64748b',
                border: 'none',
                background: 'none',
                borderBottom: isActive ? '3px solid #4f46e5' : '3px solid transparent',
                cursor: 'pointer',
              }}
            >
              <Icon size={16} />
              {tab.label}
            </button>
          );
        })}
      </div>

      {/* TAB 1: OVERVIEW & PROFILES */}
      {activeTab === 'overview' && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(360px, 1fr))', gap: '24px' }}>
          {/* Candidate Profile Card */}
          <div
            style={{
              background: '#ffffff',
              borderRadius: '12px',
              padding: '24px',
              border: '1px solid #e2e8f0',
              boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '16px' }}>
              <User size={20} color="#4f46e5" />
              <h2 style={{ fontSize: '1.125rem', fontWeight: 700, color: '#0f172a', margin: 0 }}>
                Candidate Profile
              </h2>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px', fontSize: '0.875rem' }}>
              <div>
                <span style={{ color: '#64748b' }}>Full Name:</span>{' '}
                <strong style={{ color: '#0f172a' }}>{candidate.full_name || interview.candidate_name}</strong>
              </div>
              <div>
                <span style={{ color: '#64748b' }}>Email:</span>{' '}
                <span style={{ color: '#0f172a' }}>{candidate.email || 'N/A'}</span>
              </div>
              <div>
                <span style={{ color: '#64748b' }}>Phone:</span>{' '}
                <span style={{ color: '#0f172a' }}>{candidate.phone_number || 'N/A'}</span>
              </div>
              <div>
                <span style={{ color: '#64748b' }}>Consent Status:</span>{' '}
                <span
                  style={{
                    display: 'inline-block',
                    padding: '2px 8px',
                    borderRadius: '4px',
                    fontSize: '0.75rem',
                    fontWeight: 600,
                    background: candidate.consent_status === 'granted' ? '#dcfce7' : '#f1f5f9',
                    color: candidate.consent_status === 'granted' ? '#15803d' : '#475569',
                  }}
                >
                  {candidate.consent_status || 'pending'}
                </span>
              </div>
              {candidate.resume && (
                <div>
                  <span style={{ color: '#64748b' }}>Resume:</span>{' '}
                  <a
                    href={candidate.resume}
                    target="_blank"
                    rel="noreferrer"
                    style={{ color: '#4f46e5', fontWeight: 600, textDecoration: 'none' }}
                  >
                    View Uploaded Resume <ExternalLink size={12} style={{ display: 'inline' }} />
                  </a>
                </div>
              )}
              {candidate.extracted_resume_text && (
                <div style={{ marginTop: '8px' }}>
                  <div style={{ color: '#64748b', marginBottom: '4px' }}>Extracted Resume Text:</div>
                  <div
                    style={{
                      maxHeight: '160px',
                      overflowY: 'auto',
                      background: '#f8fafc',
                      padding: '12px',
                      borderRadius: '6px',
                      fontSize: '0.8125rem',
                      color: '#334155',
                      whiteSpace: 'pre-wrap',
                      lineHeight: 1.5,
                      border: '1px solid #e2e8f0',
                    }}
                  >
                    {candidate.extracted_resume_text}
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Job Details Card */}
          <div
            style={{
              background: '#ffffff',
              borderRadius: '12px',
              padding: '24px',
              border: '1px solid #e2e8f0',
              boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '16px' }}>
              <Briefcase size={20} color="#4f46e5" />
              <h2 style={{ fontSize: '1.125rem', fontWeight: 700, color: '#0f172a', margin: 0 }}>
                Job Posting Details
              </h2>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px', fontSize: '0.875rem' }}>
              <div>
                <span style={{ color: '#64748b' }}>Job Title:</span>{' '}
                <strong style={{ color: '#0f172a' }}>{job.title || interview.job_title}</strong>
              </div>
              <div>
                <span style={{ color: '#64748b' }}>Status:</span>{' '}
                <span
                  style={{
                    display: 'inline-block',
                    padding: '2px 8px',
                    borderRadius: '4px',
                    fontSize: '0.75rem',
                    fontWeight: 600,
                    background: job.is_active ? '#dcfce7' : '#fee2e2',
                    color: job.is_active ? '#15803d' : '#b91c1c',
                  }}
                >
                  {job.is_active ? 'Active' : 'Inactive'}
                </span>
              </div>
              {job.required_skills && job.required_skills.length > 0 && (
                <div>
                  <div style={{ color: '#64748b', marginBottom: '6px' }}>Required Skills:</div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                    {job.required_skills.map((s, idx) => (
                      <span
                        key={idx}
                        style={{
                          background: '#eff6ff',
                          color: '#1d4ed8',
                          padding: '3px 8px',
                          borderRadius: '4px',
                          fontSize: '0.75rem',
                          fontWeight: 600,
                        }}
                      >
                        {s}
                      </span>
                    ))}
                  </div>
                </div>
              )}
              {job.experience_requirements && (
                <div>
                  <span style={{ color: '#64748b' }}>Experience Requirements:</span>{' '}
                  <span style={{ color: '#0f172a' }}>{job.experience_requirements}</span>
                </div>
              )}
              {job.description && (
                <div style={{ marginTop: '8px' }}>
                  <div style={{ color: '#64748b', marginBottom: '4px' }}>Job Description:</div>
                  <div
                    style={{
                      maxHeight: '160px',
                      overflowY: 'auto',
                      background: '#f8fafc',
                      padding: '12px',
                      borderRadius: '6px',
                      fontSize: '0.8125rem',
                      color: '#334155',
                      whiteSpace: 'pre-wrap',
                      lineHeight: 1.5,
                      border: '1px solid #e2e8f0',
                    }}
                  >
                    {job.description}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* TAB 2: QUESTIONS */}
      {activeTab === 'questions' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
          {questions.map((q) => (
            <div
              key={q.id}
              style={{
                background: '#ffffff',
                borderRadius: '12px',
                padding: '20px 24px',
                border: '1px solid #e2e8f0',
                boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
              }}
            >
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px' }}>
                <span
                  style={{
                    background: '#e0e7ff',
                    color: '#4338ca',
                    padding: '4px 10px',
                    borderRadius: '9999px',
                    fontSize: '0.75rem',
                    fontWeight: 700,
                  }}
                >
                  Question {q.sequence_number}
                </span>
                {q.competency && (
                  <span
                    style={{
                      background: '#f1f5f9',
                      color: '#475569',
                      padding: '4px 10px',
                      borderRadius: '6px',
                      fontSize: '0.75rem',
                      fontWeight: 600,
                    }}
                  >
                    Competency: {q.competency}
                  </span>
                )}
              </div>
              <h3 style={{ fontSize: '1rem', fontWeight: 600, color: '#0f172a', margin: '0 0 10px 0', lineHeight: 1.5 }}>
                {q.question_text}
              </h3>
              {q.expected_evidence && (
                <div style={{ fontSize: '0.8125rem', color: '#475569', background: '#f8fafc', padding: '10px 14px', borderRadius: '6px', marginTop: '8px' }}>
                  <strong>Expected Evidence:</strong> {q.expected_evidence}
                </div>
              )}
              {q.suggested_follow_up && (
                <div style={{ fontSize: '0.8125rem', color: '#64748b', marginTop: '6px' }}>
                  <em>Follow-up:</em> {q.suggested_follow_up}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {/* TAB 3: TRANSCRIPTS */}
      {activeTab === 'transcripts' && (
        <div
          style={{
            background: '#ffffff',
            borderRadius: '12px',
            padding: '24px',
            border: '1px solid #e2e8f0',
            boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
            <h2 style={{ fontSize: '1.125rem', fontWeight: 700, color: '#0f172a', margin: 0 }}>
              Chronological Dialogue Transcripts ({transcripts.length} entries)
            </h2>
            <div style={{ display: 'flex', gap: '16px', fontSize: '0.8125rem' }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', color: '#4338ca' }}>
                <span style={{ width: '10px', height: '10px', borderRadius: '50%', background: '#4f46e5' }}></span> AI Interviewer
              </span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', color: '#059669' }}>
                <span style={{ width: '10px', height: '10px', borderRadius: '50%', background: '#10b981' }}></span> Candidate
              </span>
            </div>
          </div>
          <InterviewTranscriptViewer transcripts={transcripts} />
        </div>
      )}

      {/* TAB 4: EVALUATION */}
      {activeTab === 'evaluation' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
          {evalData && evalData.evaluation_status === 'insufficient_data' && (
            <div
              style={{
                background: '#fffbeb',
                border: '1px solid #fde68a',
                borderRadius: '12px',
                padding: '24px',
                boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '14px' }}>
                <AlertTriangle size={24} color="#d97706" />
                <h2 style={{ fontSize: '1.25rem', fontWeight: 700, color: '#92400e', margin: 0 }}>
                  INCONCLUSIVE - INSUFFICIENT INTERVIEW DATA - RESCHEDULE
                </h2>
              </div>
              <p style={{ fontSize: '0.9375rem', color: '#78350f', lineHeight: 1.6, margin: '0 0 16px 0' }}>
                {evalData.evidence_summary}
              </p>
              {evalData.improvement_areas && evalData.improvement_areas.length > 0 && (
                <div style={{ background: '#ffffff', borderRadius: '8px', padding: '16px', border: '1px solid #fed7aa' }}>
                  <div style={{ fontWeight: 600, color: '#9a3412', marginBottom: '8px', fontSize: '0.875rem' }}>
                    Observations & Improvement Notes:
                  </div>
                  <ul style={{ margin: 0, paddingLeft: '20px', color: '#7c2d12', fontSize: '0.875rem' }}>
                    {evalData.improvement_areas.map((area, idx) => (
                      <li key={idx} style={{ marginBottom: '4px' }}>{area}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {evalData && evalData.evaluation_status !== 'insufficient_data' && (
            <div
              style={{
                background: '#ffffff',
                borderRadius: '12px',
                padding: '24px',
                border: '1px solid #e2e8f0',
                boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
              }}
            >
              <h2 style={{ fontSize: '1.125rem', fontWeight: 700, color: '#0f172a', marginBottom: '12px' }}>
                Evaluation Status: {evalData.evaluation_status || 'None'}
              </h2>
              <div>Overall Score: {evalData.overall_score ?? 'N/A'}</div>
              <div>Review Status: {evalData.review_status || 'Pending'}</div>
              <div style={{ marginTop: '12px', whiteSpace: 'pre-wrap' }}>{evalData.evidence_summary}</div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
