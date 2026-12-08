import React, { useState, useEffect, useMemo, useRef } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api } from '../api/client';
import {
  Plus,
  FileText,
  RefreshCw,
  Search,
  Users,
  AlertCircle,
  CheckCircle,
  Clock,
  UserCheck,
  Edit2,
  X,
  Upload,
} from 'lucide-react';
import { PageHeader, Card, Button, Badge, DataTable, Input, Modal } from '../components/ui';

export default function CandidatesPage() {
  const navigate = useNavigate();
  const [candidates, setCandidates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [extractingId, setExtractingId] = useState(null);
  const [operationMsg, setOperationMsg] = useState('');

  // Edit Candidate Modal state
  const [editCandidate, setEditCandidate] = useState(null);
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

  // Ref to hold active interval timer for safe cleanup on unmount
  const pollIntervalRef = useRef(null);

  const fetchCandidates = async () => {
    setLoading(true);
    try {
      const resp = await api.get('/candidates/');
      const data = resp.data.results || (Array.isArray(resp.data) ? resp.data : []);
      setCandidates(data);
    } catch (err) {
      setError('Failed to fetch candidates list.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchCandidates();
    return () => {
      if (pollIntervalRef.current) {
        clearInterval(pollIntervalRef.current);
      }
    };
  }, []);

  const handleExtractResume = async (candidateId) => {
    if (extractingId) return; // Prevent concurrent extractions
    setExtractingId(candidateId);
    setOperationMsg('');
    setError('');

    try {
      const resp = await api.post(`/candidates/${candidateId}/extract-resume/`);
      const { operation_id } = resp.data;
      setOperationMsg(`Resume extraction enqueued. Operation ID: ${operation_id}`);

      // Poll operation status until succeeded or failed every 2,000 ms
      pollIntervalRef.current = setInterval(async () => {
        try {
          const opResp = await api.get(`/operations/${operation_id}/`);
          const opStatus = opResp.data.status;
          if (opStatus === 'succeeded') {
            clearInterval(pollIntervalRef.current);
            pollIntervalRef.current = null;
            setExtractingId(null);
            setOperationMsg('Resume extracted successfully! Candidate updated.');
            fetchCandidates();
          } else if (opStatus === 'failed') {
            clearInterval(pollIntervalRef.current);
            pollIntervalRef.current = null;
            setExtractingId(null);
            setError(
              `Resume extraction failed: ${opResp.data.status_message || opResp.data.error_code || 'Unknown error'}`
            );
          }
        } catch {
          clearInterval(pollIntervalRef.current);
          pollIntervalRef.current = null;
          setExtractingId(null);
          setError('Connection lost while checking resume extraction status. Please refresh and try again.');
        }
      }, 2000);
    } catch (err) {
      setExtractingId(null);
      setError(err.response?.data?.detail || 'Failed to dispatch extraction task.');
    }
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

  const openEditModal = (c) => {
    setEditCandidate(c);
    setEditFormData({
      full_name: c.full_name || '',
      email: c.email || '',
      phone_number: c.phone_number || '',
      consent_status: c.consent_status || 'pending',
      consent_method: c.consent_method || '',
      resumeFile: null,
    });
    setEditError('');
  };

  const handleEditSubmit = async (e) => {
    e.preventDefault();
    if (!editCandidate) return;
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
      const resp = await api.patch(`/candidates/${editCandidate.id}/`, body, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      setOperationMsg(`Candidate '${editFormData.full_name.trim()}' updated successfully.`);
      // Smooth in-place state update without full reload
      setCandidates((prev) =>
        prev.map((item) => (item.id === editCandidate.id ? { ...item, ...resp.data } : item))
      );
      setEditCandidate(null);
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

  // Client-side search filtering across Name, Email, and Phone
  const filteredCandidates = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return candidates;
    return candidates.filter((c) => {
      const name = (c.full_name || '').toLowerCase();
      const email = (c.email || '').toLowerCase();
      const phone = (c.phone_number || '').toLowerCase();
      return name.includes(q) || email.includes(q) || phone.includes(q);
    });
  }, [candidates, searchQuery]);

  // Column definitions for DataTable
  const columns = [
    {
      header: 'Name',
      accessor: 'full_name',
      render: (row) => (
        <span style={{ fontWeight: 600, color: 'var(--text-main, #111827)' }}>
          {row.full_name || '—'}
        </span>
      ),
    },
    {
      header: 'Email',
      accessor: 'email',
      render: (row) => (
        <span style={{ color: 'var(--text-muted, #4B5563)' }}>
          {row.email || '—'}
        </span>
      ),
    },
    {
      header: 'Phone',
      accessor: 'phone_number',
      render: (row) => (
        <span style={{ color: 'var(--text-muted, #4B5563)' }}>
          {row.phone_number || '—'}
        </span>
      ),
    },
    {
      header: 'Consent Status',
      accessor: 'consent_status',
      render: (row) => (
        <Badge status={row.consent_status}>
          {row.consent_status}
        </Badge>
      ),
    },
    {
      header: 'Resume Status',
      render: (row) => (
        <Button
          variant="secondary"
          size="sm"
          onClick={() => handleExtractResume(row.id)}
          disabled={extractingId === row.id}
          icon={extractingId === row.id ? RefreshCw : FileText}
        >
          {extractingId === row.id ? 'Extracting...' : 'Extract Resume'}
        </Button>
      ),
    },
    {
      header: 'Action',
      render: (row) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          <Button
            size="sm"
            variant="outline"
            onClick={() => openEditModal(row)}
            icon={Edit2}
            title="Edit candidate profile"
          >
            Edit
          </Button>
          <Link
            to={`/candidates/${row.id}`}
            style={{
              color: 'var(--primary-accent, #2563eb)',
              fontWeight: 600,
              fontSize: 'var(--text-xs, 0.75rem)',
              textDecoration: 'none',
              marginLeft: '4px',
            }}
            onMouseEnter={(e) => (e.currentTarget.style.textDecoration = 'underline')}
            onMouseLeave={(e) => (e.currentTarget.style.textDecoration = 'none')}
          >
            View Details
          </Link>
        </div>
      ),
    },
  ];

  return (
    <div>
      {/* PageHeader with Action Button */}
      <PageHeader
        title="Candidates"
        description="Manage candidate profiles, resumes, and consent records"
        actions={
          <Button
            variant="primary"
            size="md"
            icon={Plus}
            onClick={() => navigate('/candidates/new')}
          >
            Add Candidate
          </Button>
        }
      />

      {/* Operation Feedback Alert */}
      {operationMsg && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            padding: '10px 14px',
            borderRadius: 'var(--radius-sm, 6px)',
            backgroundColor: 'var(--success-bg, #ecfdf5)',
            border: '1px solid var(--success-border, #bbf7d0)',
            color: 'var(--success-text, #166534)',
            fontSize: 'var(--text-sm, 0.8125rem)',
            marginBottom: '16px',
          }}
        >
          <CheckCircle size={16} style={{ flexShrink: 0 }} />
          <span>{operationMsg}</span>
        </div>
      )}

      {/* Error Feedback Alert */}
      {error && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            padding: '10px 14px',
            borderRadius: 'var(--radius-sm, 6px)',
            backgroundColor: 'var(--danger-bg, #fef2f2)',
            border: '1px solid var(--danger-border, #fecaca)',
            color: 'var(--danger-text, #991b1b)',
            fontSize: 'var(--text-sm, 0.8125rem)',
            marginBottom: '16px',
          }}
        >
          <AlertCircle size={16} style={{ flexShrink: 0 }} />
          <span>{error}</span>
        </div>
      )}

      {/* Main Directory Card */}
      <Card padding="0">
        {/* Search & Filter Bar */}
        <div
          style={{
            padding: '16px 20px',
            borderBottom: '1px solid var(--border-subtle, #e2e8f0)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '16px',
            flexWrap: 'wrap',
          }}
        >
          <div style={{ position: 'relative', width: '100%', maxWidth: '360px' }}>
            <Search
              size={16}
              style={{
                position: 'absolute',
                left: '12px',
                top: '50%',
                transform: 'translateY(-50%)',
                color: 'var(--text-muted, #737d8c)',
                pointerEvents: 'none',
              }}
            />
            <input
              type="text"
              placeholder="Search by name, email, or phone..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="form-input"
              style={{
                paddingLeft: '36px',
                fontSize: 'var(--text-sm, 0.8125rem)',
                backgroundColor: '#ffffff',
                border: '1px solid var(--border-subtle, #e2e8f0)',
                borderRadius: 'var(--radius-sm, 6px)',
                width: '100%',
              }}
            />
          </div>

          <div style={{ fontSize: 'var(--text-xs, 0.75rem)', color: 'var(--text-muted, #737d8c)' }}>
            Showing <strong>{filteredCandidates.length}</strong> of <strong>{candidates.length}</strong> candidates
          </div>
        </div>

        {/* Candidate DataTable */}
        {loading ? (
          <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text-muted, #737d8c)' }}>
            Loading candidate directory...
          </div>
        ) : candidates.length === 0 ? (
          <div style={{ padding: '48px 20px', textAlign: 'center', color: 'var(--text-muted, #737d8c)' }}>
            <Users size={32} style={{ color: 'var(--text-faint, #94a3b8)', margin: '0 auto 12px auto' }} />
            <p style={{ fontSize: 'var(--text-sm, 0.8125rem)', margin: '0 0 16px 0' }}>
              No candidates registered yet. Click "Add Candidate" above to create your first candidate.
            </p>
            <Button
              variant="primary"
              size="sm"
              icon={Plus}
              onClick={() => navigate('/candidates/new')}
            >
              Add Candidate
            </Button>
          </div>
        ) : filteredCandidates.length === 0 ? (
          <div style={{ padding: '40px 20px', textAlign: 'center', color: 'var(--text-muted, #737d8c)' }}>
            <p style={{ fontSize: 'var(--text-sm, 0.8125rem)', margin: 0 }}>
              No candidates match your search query: "<strong>{searchQuery}</strong>"
            </p>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setSearchQuery('')}
              style={{ marginTop: '10px' }}
            >
              Clear search filter
            </Button>
          </div>
        ) : (
          <DataTable
            columns={columns}
            data={filteredCandidates}
            style={{ border: 'none', borderRadius: 0 }}
          />
        )}
      </Card>

      {/* Edit Candidate Modal */}
      {editCandidate && (
        <Modal
          isOpen={Boolean(editCandidate)}
          onClose={() => setEditCandidate(null)}
          title={`Edit Candidate: ${editCandidate.full_name}`}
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
                {editCandidate.resume && (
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
                  onClick={() => setEditCandidate(null)}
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
