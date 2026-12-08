import React, { useState, useEffect } from 'react';
import { useParams, useNavigate, Link } from 'react-router-dom';
import { api } from '../api/client';
import {
  User,
  Mail,
  Phone,
  Calendar,
  FileText,
  AlertCircle,
  Loader2,
  ArrowLeft,
  CheckCircle,
  Clock,
  Shield,
  FileCheck,
  Edit2,
} from 'lucide-react';
import { PageHeader, Card, Button, Badge, Modal, Input } from '../components/ui';

export default function CandidateDetailPage() {
  const { id } = useParams();
  const navigate = useNavigate();

  const [candidate, setCandidate] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  // Edit Candidate Modal state
  const [isEditOpen, setIsEditOpen] = useState(false);
  const [editFormData, setEditFormData] = useState({
    full_name: '',
    email: '',
    phone_number: '',
    consent_status: 'pending',
    consent_method: '',
    resumeFile: null,
  });
  const [editLoading, setEditLoading] = useState(false);
  const [editError, setEditError] = useState('');

  const openEditModal = () => {
    if (!candidate) return;
    setEditFormData({
      full_name: candidate.full_name || '',
      email: candidate.email || '',
      phone_number: candidate.phone_number || '',
      consent_status: candidate.consent_status || 'pending',
      consent_method: candidate.consent_method || '',
      resumeFile: null,
    });
    setEditError('');
    setIsEditOpen(true);
  };

  const handleFileChange = (e) => {
    const file = e.target.files[0];
    if (file) {
      const ext = file.name.split('.').pop().toLowerCase();
      if (!['pdf', 'docx'].includes(ext)) {
        setEditError('Allowed file formats are .pdf and .docx only.');
        return;
      }
      if (file.size > 10 * 1024 * 1024) {
        setEditError('Resume file size cannot exceed 10 MB.');
        return;
      }
      setEditError('');
      setEditFormData((prev) => ({ ...prev, resumeFile: file }));
    }
  };

  const handleEditSubmit = async (e) => {
    e.preventDefault();
    if (!editFormData.full_name.trim() || !editFormData.email.trim()) {
      setEditError('Full name and email are required.');
      return;
    }
    setEditLoading(true);
    setEditError('');

    const body = new FormData();
    body.append('full_name', editFormData.full_name.trim());
    body.append('email', editFormData.email.trim());
    body.append('phone_number', editFormData.phone_number.trim());
    body.append('consent_status', editFormData.consent_status);
    body.append('consent_method', editFormData.consent_method.trim());
    if (editFormData.resumeFile) {
      body.append('resume', editFormData.resumeFile);
    }

    try {
      const resp = await api.patch(`/candidates/${id}/`, body, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      setSuccess('Candidate details updated successfully.');
      setCandidate(resp.data);
      setIsEditOpen(false);
    } catch (err) {
      const detail = err.response?.data;
      if (typeof detail === 'object') {
        const firstErr = Object.entries(detail)
          .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' ') : v}`)
          .join(', ');
        setEditError(firstErr || 'Failed to update candidate.');
      } else {
        setEditError(err.response?.data?.detail || 'Failed to update candidate.');
      }
    } finally {
      setEditLoading(false);
    }
  };

  useEffect(() => {
    const fetchCandidate = async () => {
      setLoading(true);
      setError('');
      try {
        const resp = await api.get(`/candidates/${id}/`);
        setCandidate(resp.data);
      } catch (err) {
        setError(err.response?.data?.detail || 'Failed to load candidate details.');
      } finally {
        setLoading(false);
      }
    };

    if (id) {
      fetchCandidate();
    }
  }, [id]);

  if (loading) {
    return (
      <div>
        <PageHeader
          title="Candidate Profile"
          description="Loading candidate information..."
          breadcrumbs={[
            { label: 'Candidates', to: '/candidates' },
            { label: 'Profile' },
          ]}
        />
        <Card padding="40px" style={{ textAlign: 'center' }}>
          <div
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: '10px',
              color: 'var(--text-muted, #737d8c)',
              fontSize: 'var(--text-sm, 0.8125rem)',
            }}
          >
            <Loader2 size={20} style={{ animation: 'spin 1s linear infinite' }} />
            <span>Loading candidate profile...</span>
          </div>
        </Card>
      </div>
    );
  }

  if (error || !candidate) {
    return (
      <div>
        <PageHeader
          title="Candidate Profile"
          description="Error loading candidate profile"
          breadcrumbs={[
            { label: 'Candidates', to: '/candidates' },
            { label: 'Profile' },
          ]}
        />
        <Card padding="32px">
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: '12px',
              padding: '14px 18px',
              borderRadius: 'var(--radius-sm, 6px)',
              backgroundColor: 'var(--danger-bg, #fef2f2)',
              border: '1px solid var(--danger-border, #fecaca)',
              color: 'var(--danger-text, #991b1b)',
              fontSize: 'var(--text-sm, 0.8125rem)',
              marginBottom: '20px',
            }}
          >
            <AlertCircle size={20} style={{ flexShrink: 0 }} />
            <div>
              <div style={{ fontWeight: 600 }}>Unable to load candidate</div>
              <div>{error || 'Candidate record not found.'}</div>
            </div>
          </div>
          <Button
            variant="secondary"
            icon={ArrowLeft}
            onClick={() => navigate('/candidates')}
          >
            Back to Candidates
          </Button>
        </Card>
      </div>
    );
  }

  return (
    <div>
      {/* Enterprise Slate PageHeader with Breadcrumbs and Back Action */}
      <PageHeader
        title={candidate.full_name || 'Candidate Profile'}
        description={`Registered on ${candidate.created_at ? new Date(candidate.created_at).toLocaleDateString() : '—'}`}
        breadcrumbs={[
          { label: 'Candidates', to: '/candidates' },
          { label: candidate.full_name || 'Profile' },
        ]}
        actions={
          <div style={{ display: 'flex', gap: '8px' }}>
            <Button
              variant="primary"
              size="md"
              icon={Edit2}
              onClick={openEditModal}
            >
              Edit Candidate
            </Button>
            <Button
              variant="secondary"
              size="md"
              icon={ArrowLeft}
              onClick={() => navigate('/candidates')}
            >
              Back to Candidates
            </Button>
          </div>
        }
      />

      {success && (
        <div
          style={{
            padding: '10px 14px',
            backgroundColor: 'var(--success-bg, #ecfdf5)',
            border: '1px solid var(--success-border, #bbf7d0)',
            color: 'var(--success-text, #166534)',
            borderRadius: 'var(--radius-sm, 6px)',
            fontSize: 'var(--text-sm, 0.8125rem)',
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            marginBottom: '16px',
          }}
        >
          <CheckCircle size={16} />
          <span>{success}</span>
        </div>
      )}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))', gap: '20px' }}>
        {/* Contact & Personal Information Card */}
        <Card
          title="Candidate Information"
          description="Contact details and identification"
          padding="24px"
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Full Name
              </div>
              <div style={{ fontSize: 'var(--text-base, 0.875rem)', fontWeight: 600, color: 'var(--text-main, #111827)', marginTop: '2px' }}>
                {candidate.full_name || '—'}
              </div>
            </div>

            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Email Address
              </div>
              <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', color: 'var(--text-body, #374151)', marginTop: '2px', display: 'flex', alignItems: 'center', gap: '6px' }}>
                <Mail size={14} style={{ color: 'var(--text-muted, #4B5563)' }} />
                <span>{candidate.email || '—'}</span>
              </div>
            </div>

            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Phone Number
              </div>
              <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', color: 'var(--text-body, #374151)', marginTop: '2px', display: 'flex', alignItems: 'center', gap: '6px' }}>
                <Phone size={14} style={{ color: 'var(--text-muted, #4B5563)' }} />
                <span>{candidate.phone_number || <span style={{ color: 'var(--text-faint, #6B7280)' }}>Not provided</span>}</span>
              </div>
            </div>

            <div style={{ borderTop: '1px solid var(--border-subtle, #e2e8f0)', paddingTop: '16px' }}>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Record Created
              </div>
              <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', color: 'var(--text-body, #374151)', marginTop: '2px', display: 'flex', alignItems: 'center', gap: '6px' }}>
                <Calendar size={14} style={{ color: 'var(--text-muted, #4B5563)' }} />
                <span>{candidate.created_at ? new Date(candidate.created_at).toLocaleString() : '—'}</span>
              </div>
            </div>
          </div>
        </Card>

        {/* Consent & Compliance Card */}
        <Card
          title="Consent & Privacy"
          description="Candidate authorization status for AI interviews"
          padding="24px"
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Consent Status
              </div>
              <div style={{ marginTop: '6px' }}>
                <Badge status={candidate.consent_status}>
                  {candidate.consent_status}
                </Badge>
              </div>
            </div>

            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Consent Method
              </div>
              <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', color: 'var(--text-body, #374151)', marginTop: '2px' }}>
                {candidate.consent_method || <span style={{ color: 'var(--text-faint, #6B7280)' }}>Not specified</span>}
              </div>
            </div>

            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Consent Recorded At
              </div>
              <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', color: 'var(--text-body, #374151)', marginTop: '2px' }}>
                {candidate.consent_recorded_at
                  ? new Date(candidate.consent_recorded_at).toLocaleString()
                  : <span style={{ color: 'var(--text-faint, #6B7280)' }}>Pending authorization</span>}
              </div>
            </div>

            <div style={{ borderTop: '1px solid var(--border-subtle, #e2e8f0)', paddingTop: '16px' }}>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500 }}>
                Candidate ID
              </div>
              <div style={{ fontSize: '0.75rem', fontFamily: 'monospace', color: 'var(--text-muted, #4B5563)', marginTop: '2px', wordBreak: 'break-all' }}>
                {candidate.id}
              </div>
            </div>
          </div>
        </Card>
      </div>

      {/* Resume Document & Extracted Content Card */}
      <div style={{ marginTop: '20px' }}>
        <Card
          title="Resume & Extracted Content"
          description="Uploaded CV document and parsed text for interview question generation"
          padding="24px"
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            {/* Uploaded File Link */}
            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500, marginBottom: '6px' }}>
                Uploaded File
              </div>
              {candidate.resume ? (
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '10px',
                    padding: '12px 16px',
                    borderRadius: 'var(--radius-sm, 6px)',
                    backgroundColor: 'var(--bg-primary, #f8fafc)',
                    border: '1px solid var(--border-subtle, #e2e8f0)',
                  }}
                >
                  <FileText size={20} style={{ color: 'var(--primary-accent, #2563eb)' }} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: 'var(--text-sm, 0.8125rem)', fontWeight: 600, color: 'var(--text-main, #111827)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {candidate.resume.split('/').pop()}
                    </div>
                  </div>
                  <a
                    href={candidate.resume}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn btn-secondary"
                    style={{ fontSize: 'var(--text-xs, 0.75rem)', padding: '6px 12px' }}
                  >
                    Download File
                  </a>
                </div>
              ) : (
                <div
                  style={{
                    padding: '16px',
                    borderRadius: 'var(--radius-sm, 6px)',
                    backgroundColor: 'var(--bg-primary, #f8fafc)',
                    border: '1px dashed var(--border-subtle, #e2e8f0)',
                    color: 'var(--text-muted, #4B5563)',
                    fontSize: 'var(--text-sm, 0.8125rem)',
                  }}
                >
                  No resume document uploaded for this candidate.
                </div>
              )}
            </div>

            {/* Extracted Text */}
            <div>
              <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #4B5563)', fontWeight: 500, marginBottom: '6px' }}>
                Extracted Resume Text
              </div>
              {candidate.extracted_resume_text ? (
                <div
                  style={{
                    padding: '14px 16px',
                    borderRadius: 'var(--radius-sm, 6px)',
                    backgroundColor: '#ffffff',
                    border: '1px solid var(--border-subtle, #e2e8f0)',
                    fontSize: 'var(--text-sm, 0.8125rem)',
                    color: 'var(--text-body, #374151)',
                    lineHeight: 1.6,
                    maxHeight: '320px',
                    overflowY: 'auto',
                    whiteSpace: 'pre-wrap',
                    fontFamily: 'inherit',
                  }}
                >
                  {candidate.extracted_resume_text}
                </div>
              ) : (
                <div
                  style={{
                    padding: '16px',
                    borderRadius: 'var(--radius-sm, 6px)',
                    backgroundColor: 'var(--bg-primary, #f8fafc)',
                    border: '1px dashed var(--border-subtle, #e2e8f0)',
                    color: 'var(--text-muted, #4B5563)',
                    fontSize: 'var(--text-sm, 0.8125rem)',
                  }}
                >
                  No extracted text available yet. Return to the Candidates directory and click "Extract Resume" to extract text using the AI parser.
                </div>
              )}
            </div>
          </div>
        </Card>
      </div>

      {/* Edit Candidate Modal */}
      {isEditOpen && (
        <Modal
          isOpen={isEditOpen}
          onClose={() => setIsEditOpen(false)}
          title={`Edit Candidate: ${candidate.full_name}`}
          maxWidth="560px"
        >
          <form onSubmit={handleEditSubmit}>
            {editError && (
              <div
                style={{
                  padding: '10px 14px',
                  backgroundColor: 'var(--danger-bg, #fef2f2)',
                  border: '1px solid var(--danger-border, #fecaca)',
                  color: 'var(--danger-text, #991b1b)',
                  borderRadius: 'var(--radius-sm, 6px)',
                  fontSize: 'var(--text-xs, 0.8125rem)',
                  marginBottom: '16px',
                }}
              >
                {editError}
              </div>
            )}

            <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <Input
                label="Full Name *"
                value={editFormData.full_name}
                onChange={(e) => setEditFormData({ ...editFormData, full_name: e.target.value })}
                required
              />

              <Input
                label="Email Address *"
                type="email"
                value={editFormData.email}
                onChange={(e) => setEditFormData({ ...editFormData, email: e.target.value })}
                required
              />

              <Input
                label="Phone Number"
                value={editFormData.phone_number}
                onChange={(e) => setEditFormData({ ...editFormData, phone_number: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: 'var(--text-xs, 0.8125rem)', fontWeight: 500, color: 'var(--text-main, #334155)', marginBottom: '4px' }}>
                  Consent Status
                </label>
                <select
                  value={editFormData.consent_status}
                  onChange={(e) => setEditFormData({ ...editFormData, consent_status: e.target.value })}
                  style={{
                    width: '100%',
                    padding: '8px 12px',
                    border: '1px solid var(--border-subtle, #cbd5e1)',
                    borderRadius: 'var(--radius-sm, 6px)',
                    fontSize: 'var(--text-sm, 0.875rem)',
                    backgroundColor: '#ffffff',
                  }}
                >
                  <option value="pending">Pending</option>
                  <option value="granted">Granted</option>
                  <option value="withdrawn">Withdrawn</option>
                </select>
              </div>

              <Input
                label="Consent Recording Method"
                value={editFormData.consent_method}
                onChange={(e) => setEditFormData({ ...editFormData, consent_method: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: 'var(--text-xs, 0.8125rem)', fontWeight: 500, color: 'var(--text-main, #334155)', marginBottom: '4px' }}>
                  Replace Resume Document (.pdf or .docx, max 10MB)
                </label>
                {candidate.resume && (
                  <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #64748b)', marginBottom: '6px' }}>
                    Current resume attached. Uploading a new file will replace it.
                  </div>
                )}
                <input
                  type="file"
                  accept=".pdf,.docx"
                  onChange={handleFileChange}
                  style={{
                    display: 'block',
                    width: '100%',
                    fontSize: 'var(--text-sm, 0.875rem)',
                    color: 'var(--text-muted, #64748b)',
                  }}
                />
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '16px' }}>
                <Button
                  type="button"
                  variant="secondary"
                  onClick={() => setIsEditOpen(false)}
                  disabled={editLoading}
                >
                  Cancel
                </Button>
                <Button type="submit" variant="primary" loading={editLoading}>
                  Save Changes
                </Button>
              </div>
            </div>
          </form>
        </Modal>
      )}
    </div>
  );
}

