import React, { useState, useEffect, useCallback } from 'react';
import { api } from '../api/client';
import {
  Users,
  Search,
  Plus,
  RefreshCw,
  FileText,
  AlertCircle,
  CheckCircle,
  Eye,
  Edit2,
  Trash2,
  Download,
  Calendar,
  Phone,
  Mail,
  Shield,
  Briefcase,
  X,
  ExternalLink,
} from 'lucide-react';
import { PageHeader, Card, Button, Badge, DataTable, Input, Modal } from '../components/ui';

export default function AdminCandidatesPage() {
  const [candidates, setCandidates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  // Search, filter, sorting, pagination state
  const [searchQuery, setSearchQuery] = useState('');
  const [consentFilter, setConsentFilter] = useState('all');
  const [resumeFilter, setResumeFilter] = useState('all');
  const [ordering, setOrdering] = useState('-created_at');
  const [currentPage, setCurrentPage] = useState(1);
  const [totalCount, setTotalCount] = useState(0);
  const [pageSize] = useState(10);

  // Modals state
  const [viewCandidate, setViewCandidate] = useState(null);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [editCandidate, setEditCandidate] = useState(null);
  const [deleteCandidate, setDeleteCandidate] = useState(null);

  // Form states
  const [formData, setFormData] = useState({
    full_name: '',
    email: '',
    phone_number: '',
    consent_status: 'pending',
    consent_method: '',
    resumeFile: null,
  });
  const [formLoading, setFormLoading] = useState(false);
  const [formError, setFormError] = useState('');

  // Fetch candidates from backend API
  const fetchCandidates = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const params = new URLSearchParams();
      params.append('page', currentPage);
      if (searchQuery.trim()) params.append('search', searchQuery.trim());
      if (consentFilter !== 'all') params.append('consent_status', consentFilter);
      if (resumeFilter === 'has_resume') params.append('has_resume', 'true');
      if (resumeFilter === 'no_resume') params.append('has_resume', 'false');
      if (ordering) params.append('ordering', ordering);

      const resp = await api.get(`/admin/candidates/?${params.toString()}`);
      if (resp.data.results) {
        setCandidates(resp.data.results);
        setTotalCount(resp.data.count || 0);
      } else if (Array.isArray(resp.data)) {
        setCandidates(resp.data);
        setTotalCount(resp.data.length);
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load candidate records.');
    } finally {
      setLoading(false);
    }
  }, [currentPage, searchQuery, consentFilter, resumeFilter, ordering]);

  useEffect(() => {
    fetchCandidates();
  }, [fetchCandidates]);

  // Handle Create Submit
  const handleCreateSubmit = async (e) => {
    e.preventDefault();
    if (!formData.full_name.trim() || !formData.email.trim()) {
      setFormError('Full name and email are required.');
      return;
    }
    setFormLoading(true);
    setFormError('');

    const body = new FormData();
    body.append('full_name', formData.full_name.trim());
    body.append('email', formData.email.trim());
    if (formData.phone_number.trim()) body.append('phone_number', formData.phone_number.trim());
    body.append('consent_status', formData.consent_status);
    if (formData.consent_method.trim()) body.append('consent_method', formData.consent_method.trim());
    if (formData.resumeFile) body.append('resume', formData.resumeFile);

    try {
      await api.post('/admin/candidates/', body, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      setSuccess('Candidate record created successfully.');
      setIsCreateOpen(false);
      resetForm();
      fetchCandidates();
    } catch (err) {
      const detail = err.response?.data;
      if (typeof detail === 'object') {
        const firstErr = Object.entries(detail)
          .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' ') : v}`)
          .join(', ');
        setFormError(firstErr || 'Failed to create candidate.');
      } else {
        setFormError(err.response?.data?.detail || 'Failed to create candidate.');
      }
    } finally {
      setFormLoading(false);
    }
  };

  // Handle Edit Submit
  const handleEditSubmit = async (e) => {
    e.preventDefault();
    if (!editCandidate) return;
    if (!formData.full_name.trim() || !formData.email.trim()) {
      setFormError('Full name and email are required.');
      return;
    }
    setFormLoading(true);
    setFormError('');

    const body = new FormData();
    body.append('full_name', formData.full_name.trim());
    body.append('email', formData.email.trim());
    body.append('phone_number', formData.phone_number.trim());
    body.append('consent_status', formData.consent_status);
    body.append('consent_method', formData.consent_method.trim());
    if (formData.resumeFile) {
      body.append('resume', formData.resumeFile);
    }

    try {
      await api.patch(`/admin/candidates/${editCandidate.id}/`, body, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      setSuccess(`Candidate '${formData.full_name.trim()}' updated successfully.`);
      setEditCandidate(null);
      resetForm();
      fetchCandidates();
    } catch (err) {
      const detail = err.response?.data;
      if (typeof detail === 'object') {
        const firstErr = Object.entries(detail)
          .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' ') : v}`)
          .join(', ');
        setFormError(firstErr || 'Failed to update candidate.');
      } else {
        setFormError(err.response?.data?.detail || 'Failed to update candidate.');
      }
    } finally {
      setFormLoading(false);
    }
  };

  // Handle Delete Submit
  const handleDeleteSubmit = async () => {
    if (!deleteCandidate) return;
    setFormLoading(true);
    setFormError('');
    try {
      await api.delete(`/admin/candidates/${deleteCandidate.id}/`);
      setSuccess(`Candidate '${deleteCandidate.full_name}' was deleted successfully.`);
      setDeleteCandidate(null);
      fetchCandidates();
    } catch (err) {
      setFormError(err.response?.data?.detail || 'Failed to delete candidate.');
    } finally {
      setFormLoading(false);
    }
  };

  const openEditModal = (c) => {
    setEditCandidate(c);
    setFormData({
      full_name: c.full_name || '',
      email: c.email || '',
      phone_number: c.phone_number || '',
      consent_status: c.consent_status || 'pending',
      consent_method: c.consent_method || '',
      resumeFile: null,
    });
    setFormError('');
  };

  const resetForm = () => {
    setFormData({
      full_name: '',
      email: '',
      phone_number: '',
      consent_status: 'pending',
      consent_method: '',
      resumeFile: null,
    });
    setFormError('');
  };

  const handleFileChange = (e) => {
    const file = e.target.files[0];
    if (file) {
      const ext = file.name.split('.').pop().toLowerCase();
      if (!['pdf', 'docx'].includes(ext)) {
        setFormError('Allowed file formats are .pdf and .docx only.');
        return;
      }
      if (file.size > 10 * 1024 * 1024) {
        setFormError('Resume file size cannot exceed 10 MB.');
        return;
      }
      setFormError('');
      setFormData((prev) => ({ ...prev, resumeFile: file }));
    }
  };

  const totalPages = Math.ceil(totalCount / pageSize) || 1;

  // Table Columns
  const columns = [
    {
      header: 'Candidate Name',
      accessor: 'full_name',
      render: (row) => (
        <div>
          <div style={{ fontWeight: 600, color: 'var(--text-main, #111827)' }}>{row.full_name}</div>
          <div style={{ fontSize: '0.75rem', color: 'var(--text-muted, #64748b)' }}>{row.email}</div>
        </div>
      ),
    },
    {
      header: 'Phone',
      accessor: 'phone_number',
      render: (row) => row.phone_number || <span style={{ color: '#94a3b8' }}>—</span>,
    },
    {
      header: 'Consent',
      accessor: 'consent_status',
      render: (row) => {
        const variant =
          row.consent_status === 'granted'
            ? 'success'
            : row.consent_status === 'withdrawn'
            ? 'danger'
            : 'neutral';
        return <Badge variant={variant} dot>{row.consent_status}</Badge>;
      },
    },
    {
      header: 'Resume',
      accessor: 'resume',
      render: (row) =>
        row.resume ? (
          <a
            href={row.resume}
            target="_blank"
            rel="noopener noreferrer"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: '4px',
              color: 'var(--primary-accent, #2563eb)',
              fontSize: '0.8125rem',
              fontWeight: 500,
              textDecoration: 'none',
            }}
          >
            <FileText size={14} />
            <span>View CV</span>
          </a>
        ) : (
          <span style={{ color: '#94a3b8', fontSize: '0.8125rem' }}>No file</span>
        ),
    },
    {
      header: 'Interviews',
      accessor: 'interviews_count',
      render: (row) => (
        <span
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: '2px 8px',
            borderRadius: '12px',
            backgroundColor: row.interviews_count > 0 ? '#e0f2fe' : '#f1f5f9',
            color: row.interviews_count > 0 ? '#0369a1' : '#64748b',
            fontSize: '0.75rem',
            fontWeight: 600,
          }}
        >
          {row.interviews_count || 0}
        </span>
      ),
    },
    {
      header: 'Created By',
      accessor: 'created_by_email',
      render: (row) => (
        <span style={{ fontSize: '0.8125rem', color: '#475569' }}>
          {row.created_by_email || '—'}
        </span>
      ),
    },
    {
      header: 'Registration Date',
      accessor: 'created_at',
      render: (row) => (
        <span style={{ fontSize: '0.8125rem', color: '#64748b' }}>
          {new Date(row.created_at).toLocaleDateString()}
        </span>
      ),
    },
    {
      header: 'Actions',
      accessor: 'id',
      render: (row) => (
        <div style={{ display: 'flex', gap: '6px' }}>
          <Button
            size="sm"
            variant="outline"
            onClick={() => setViewCandidate(row)}
            title="View candidate details"
            style={{ padding: '4px 8px' }}
          >
            <Eye size={14} />
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => openEditModal(row)}
            title="Edit candidate"
            style={{ padding: '4px 8px' }}
          >
            <Edit2 size={14} />
          </Button>
          <Button
            size="sm"
            variant="danger"
            onClick={() => {
              setDeleteCandidate(row);
              setFormError('');
            }}
            title="Delete candidate"
            style={{ padding: '4px 8px' }}
          >
            <Trash2 size={14} />
          </Button>
        </div>
      ),
    },
  ];

  return (
    <div>
      <PageHeader
        title="Candidate Management"
        description="Comprehensive directory and administration of all candidates registered across the platform"
        breadcrumbs={[
          { label: 'Admin', to: '/admin/dashboard' },
          { label: 'Candidates' },
        ]}
        action={
          <Button
            variant="primary"
            onClick={() => {
              resetForm();
              setIsCreateOpen(true);
            }}
          >
            <Plus size={16} style={{ marginRight: '6px' }} />
            Add Candidate
          </Button>
        }
      />

      {/* Global Alerts */}
      {error && (
        <div
          style={{
            padding: '12px 16px',
            backgroundColor: '#fef2f2',
            border: '1px solid #fecaca',
            color: '#991b1b',
            borderRadius: '6px',
            fontSize: '0.875rem',
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            marginBottom: '16px',
          }}
        >
          <AlertCircle size={16} />
          <span>{error}</span>
        </div>
      )}

      {success && (
        <div
          style={{
            padding: '12px 16px',
            backgroundColor: '#f0fdf4',
            border: '1px solid #bbf7d0',
            color: '#166534',
            borderRadius: '6px',
            fontSize: '0.875rem',
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            marginBottom: '16px',
          }}
        >
          <CheckCircle size={16} />
          <span>{success}</span>
          <button
            onClick={() => setSuccess('')}
            style={{ marginLeft: 'auto', background: 'none', border: 'none', cursor: 'pointer', color: '#166534' }}
          >
            <X size={14} />
          </button>
        </div>
      )}

      {/* Filter and Search Bar Card */}
      <Card padding="16px" style={{ marginBottom: '20px' }}>
        <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap', alignItems: 'center' }}>
          <div style={{ flex: '1 1 240px', minWidth: '220px' }}>
            <Input
              placeholder="Search by name, email, phone, or resume keywords..."
              value={searchQuery}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                setCurrentPage(1);
              }}
              prefix={<Search size={16} style={{ color: '#94a3b8' }} />}
            />
          </div>

          <div style={{ minWidth: '150px' }}>
            <select
              value={consentFilter}
              onChange={(e) => {
                setConsentFilter(e.target.value);
                setCurrentPage(1);
              }}
              style={{
                width: '100%',
                padding: '8px 12px',
                border: '1px solid #cbd5e1',
                borderRadius: '6px',
                fontSize: '0.875rem',
                backgroundColor: '#ffffff',
                color: '#1e293b',
              }}
            >
              <option value="all">All Consents</option>
              <option value="granted">Consent Granted</option>
              <option value="pending">Consent Pending</option>
              <option value="withdrawn">Consent Withdrawn</option>
            </select>
          </div>

          <div style={{ minWidth: '150px' }}>
            <select
              value={resumeFilter}
              onChange={(e) => {
                setResumeFilter(e.target.value);
                setCurrentPage(1);
              }}
              style={{
                width: '100%',
                padding: '8px 12px',
                border: '1px solid #cbd5e1',
                borderRadius: '6px',
                fontSize: '0.875rem',
                backgroundColor: '#ffffff',
                color: '#1e293b',
              }}
            >
              <option value="all">All Resumes</option>
              <option value="has_resume">Has Uploaded CV</option>
              <option value="no_resume">No CV Uploaded</option>
            </select>
          </div>

          <div style={{ minWidth: '160px' }}>
            <select
              value={ordering}
              onChange={(e) => {
                setOrdering(e.target.value);
                setCurrentPage(1);
              }}
              style={{
                width: '100%',
                padding: '8px 12px',
                border: '1px solid #cbd5e1',
                borderRadius: '6px',
                fontSize: '0.875rem',
                backgroundColor: '#ffffff',
                color: '#1e293b',
              }}
            >
              <option value="-created_at">Newest First</option>
              <option value="created_at">Oldest First</option>
              <option value="full_name">Name (A-Z)</option>
              <option value="-full_name">Name (Z-A)</option>
            </select>
          </div>

          <Button variant="outline" onClick={fetchCandidates} disabled={loading} title="Refresh records">
            <RefreshCw size={14} style={{ animation: loading ? 'spin 1s linear infinite' : 'none' }} />
          </Button>
        </div>
      </Card>

      {/* Main Candidates Table */}
      <Card padding="0">
        <DataTable
          columns={columns}
          data={candidates}
          loading={loading}
          emptyMessage="No candidate records found matching the specified filters."
        />

        {/* Server-Side Pagination Bar */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            padding: '14px 20px',
            borderTop: '1px solid #e2e8f0',
            backgroundColor: '#fafafa',
            fontSize: '0.875rem',
            color: '#64748b',
          }}
        >
          <div>
            Showing {candidates.length} of {totalCount} candidates (Page {currentPage} of {totalPages})
          </div>
          <div style={{ display: 'flex', gap: '8px' }}>
            <Button
              size="sm"
              variant="outline"
              disabled={currentPage <= 1 || loading}
              onClick={() => setCurrentPage((p) => Math.max(1, p - 1))}
            >
              Previous
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={currentPage >= totalPages || loading}
              onClick={() => setCurrentPage((p) => Math.min(totalPages, p + 1))}
            >
              Next
            </Button>
          </div>
        </div>
      </Card>

      {/* View Candidate Details Modal */}
      {viewCandidate && (
        <Modal
          isOpen={Boolean(viewCandidate)}
          onClose={() => setViewCandidate(null)}
          title="Candidate Profile Details"
          maxWidth="650px"
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px', fontSize: '0.875rem' }}>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '16px' }}>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>FULL NAME</label>
                <div style={{ fontWeight: 600, color: '#0f172a', marginTop: '2px' }}>{viewCandidate.full_name}</div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>EMAIL ADDRESS</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>{viewCandidate.email}</div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>PHONE NUMBER</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>{viewCandidate.phone_number || '—'}</div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>CONSENT STATUS</label>
                <div style={{ marginTop: '2px' }}>
                  <Badge variant={viewCandidate.consent_status === 'granted' ? 'success' : 'neutral'}>
                    {viewCandidate.consent_status}
                  </Badge>
                </div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>RECORDED BY RECRUITER</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>{viewCandidate.created_by_email || '—'}</div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>REGISTRATION DATE</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>
                  {new Date(viewCandidate.created_at).toLocaleString()}
                </div>
              </div>
            </div>

            <div>
              <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>RESUME DOCUMENT</label>
              <div style={{ marginTop: '4px' }}>
                {viewCandidate.resume ? (
                  <a
                    href={viewCandidate.resume}
                    target="_blank"
                    rel="noopener noreferrer"
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: '6px',
                      padding: '8px 12px',
                      backgroundColor: '#eff6ff',
                      color: '#1d4ed8',
                      borderRadius: '6px',
                      textDecoration: 'none',
                      fontWeight: 500,
                    }}
                  >
                    <Download size={16} />
                    <span>Download Uploaded Resume</span>
                    <ExternalLink size={14} style={{ marginLeft: '4px' }} />
                  </a>
                ) : (
                  <span style={{ color: '#94a3b8' }}>No resume file uploaded.</span>
                )}
              </div>
            </div>

            {viewCandidate.extracted_resume_text && (
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>
                  EXTRACTED RESUME TEXT (USED FOR AI QUESTION GENERATION)
                </label>
                <div
                  style={{
                    marginTop: '4px',
                    padding: '12px',
                    backgroundColor: '#f8fafc',
                    border: '1px solid #e2e8f0',
                    borderRadius: '6px',
                    maxHeight: '180px',
                    overflowY: 'auto',
                    whiteSpace: 'pre-wrap',
                    fontFamily: 'monospace',
                    fontSize: '0.75rem',
                    color: '#334155',
                  }}
                >
                  {viewCandidate.extracted_resume_text}
                </div>
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '12px' }}>
              <Button variant="outline" onClick={() => setViewCandidate(null)}>
                Close
              </Button>
            </div>
          </div>
        </Modal>
      )}

      {/* Add Candidate Modal */}
      {isCreateOpen && (
        <Modal
          isOpen={isCreateOpen}
          onClose={() => {
            setIsCreateOpen(false);
            resetForm();
          }}
          title="Add New Candidate"
          maxWidth="560px"
        >
          <form onSubmit={handleCreateSubmit}>
            {formError && (
              <div
                style={{
                  padding: '10px 14px',
                  backgroundColor: '#fef2f2',
                  border: '1px solid #fecaca',
                  color: '#991b1b',
                  borderRadius: '6px',
                  fontSize: '0.8125rem',
                  marginBottom: '16px',
                }}
              >
                {formError}
              </div>
            )}

            <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <Input
                label="Full Name *"
                placeholder="e.g. Sarah Jenkins"
                value={formData.full_name}
                onChange={(e) => setFormData({ ...formData, full_name: e.target.value })}
                required
              />

              <Input
                label="Email Address *"
                type="email"
                placeholder="e.g. sarah.jenkins@example.com"
                value={formData.email}
                onChange={(e) => setFormData({ ...formData, email: e.target.value })}
                required
              />

              <Input
                label="Phone Number"
                placeholder="e.g. +1 555-0199"
                value={formData.phone_number}
                onChange={(e) => setFormData({ ...formData, phone_number: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Consent Status
                </label>
                <select
                  value={formData.consent_status}
                  onChange={(e) => setFormData({ ...formData, consent_status: e.target.value })}
                  style={{
                    width: '100%',
                    padding: '8px 12px',
                    border: '1px solid #cbd5e1',
                    borderRadius: '6px',
                    fontSize: '0.875rem',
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
                placeholder="e.g. Admin portal entry, signed web form"
                value={formData.consent_method}
                onChange={(e) => setFormData({ ...formData, consent_method: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Upload Resume (.pdf or .docx, max 10MB)
                </label>
                <input
                  type="file"
                  accept=".pdf,.docx"
                  onChange={handleFileChange}
                  style={{
                    display: 'block',
                    width: '100%',
                    fontSize: '0.875rem',
                    color: '#64748b',
                  }}
                />
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '16px' }}>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    setIsCreateOpen(false);
                    resetForm();
                  }}
                  disabled={formLoading}
                >
                  Cancel
                </Button>
                <Button type="submit" variant="primary" loading={formLoading}>
                  Create Candidate
                </Button>
              </div>
            </div>
          </form>
        </Modal>
      )}

      {/* Edit Candidate Modal */}
      {editCandidate && (
        <Modal
          isOpen={Boolean(editCandidate)}
          onClose={() => {
            setEditCandidate(null);
            resetForm();
          }}
          title={`Edit Candidate: ${editCandidate.full_name}`}
          maxWidth="560px"
        >
          <form onSubmit={handleEditSubmit}>
            {formError && (
              <div
                style={{
                  padding: '10px 14px',
                  backgroundColor: '#fef2f2',
                  border: '1px solid #fecaca',
                  color: '#991b1b',
                  borderRadius: '6px',
                  fontSize: '0.8125rem',
                  marginBottom: '16px',
                }}
              >
                {formError}
              </div>
            )}

            <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <Input
                label="Full Name *"
                value={formData.full_name}
                onChange={(e) => setFormData({ ...formData, full_name: e.target.value })}
                required
              />

              <Input
                label="Email Address *"
                type="email"
                value={formData.email}
                onChange={(e) => setFormData({ ...formData, email: e.target.value })}
                required
              />

              <Input
                label="Phone Number"
                value={formData.phone_number}
                onChange={(e) => setFormData({ ...formData, phone_number: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Consent Status
                </label>
                <select
                  value={formData.consent_status}
                  onChange={(e) => setFormData({ ...formData, consent_status: e.target.value })}
                  style={{
                    width: '100%',
                    padding: '8px 12px',
                    border: '1px solid #cbd5e1',
                    borderRadius: '6px',
                    fontSize: '0.875rem',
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
                value={formData.consent_method}
                onChange={(e) => setFormData({ ...formData, consent_method: e.target.value })}
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Replace Resume File (optional)
                </label>
                {editCandidate.resume && (
                  <div style={{ fontSize: '0.75rem', color: '#64748b', marginBottom: '6px' }}>
                    Current CV attached. Uploading a new file will replace it.
                  </div>
                )}
                <input
                  type="file"
                  accept=".pdf,.docx"
                  onChange={handleFileChange}
                  style={{
                    display: 'block',
                    width: '100%',
                    fontSize: '0.875rem',
                    color: '#64748b',
                  }}
                />
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '16px' }}>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    setEditCandidate(null);
                    resetForm();
                  }}
                  disabled={formLoading}
                >
                  Cancel
                </Button>
                <Button type="submit" variant="primary" loading={formLoading}>
                  Save Changes
                </Button>
              </div>
            </div>
          </form>
        </Modal>
      )}

      {/* Delete Confirmation Modal */}
      {deleteCandidate && (
        <Modal
          isOpen={Boolean(deleteCandidate)}
          onClose={() => setDeleteCandidate(null)}
          title="Confirm Candidate Deletion"
          maxWidth="480px"
        >
          <div style={{ fontSize: '0.875rem', color: '#334155' }}>
            {formError && (
              <div
                style={{
                  padding: '10px 14px',
                  backgroundColor: '#fef2f2',
                  border: '1px solid #fecaca',
                  color: '#991b1b',
                  borderRadius: '6px',
                  fontSize: '0.8125rem',
                  marginBottom: '16px',
                }}
              >
                {formError}
              </div>
            )}

            <p style={{ marginBottom: '12px' }}>
              Are you sure you want to permanently delete candidate{' '}
              <strong>{deleteCandidate.full_name}</strong> ({deleteCandidate.email})?
            </p>

            {deleteCandidate.interviews_count > 0 ? (
              <div
                style={{
                  padding: '12px',
                  backgroundColor: '#fef2f2',
                  border: '1px solid #fecaca',
                  color: '#991b1b',
                  borderRadius: '6px',
                  fontSize: '0.8125rem',
                  lineHeight: 1.4,
                }}
              >
                <strong>Deletion Blocked:</strong> This candidate has{' '}
                <strong>{deleteCandidate.interviews_count}</strong> associated interview session(s). In
                accordance with data integrity policies, candidates with historical interviews cannot be
                deleted.
              </div>
            ) : (
              <p style={{ color: '#64748b', fontSize: '0.8125rem' }}>
                This candidate has 0 associated interviews. This action will permanently remove the record and cannot be undone.
              </p>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '20px' }}>
              <Button variant="outline" onClick={() => setDeleteCandidate(null)} disabled={formLoading}>
                Cancel
              </Button>
              <Button
                variant="danger"
                onClick={handleDeleteSubmit}
                loading={formLoading}
                disabled={deleteCandidate.interviews_count > 0}
              >
                Delete Candidate
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}
