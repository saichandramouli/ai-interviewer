import React, { useState, useEffect, useCallback } from 'react';
import { api } from '../api/client';
import {
  Briefcase,
  Search,
  Plus,
  RefreshCw,
  AlertCircle,
  CheckCircle,
  Eye,
  Edit2,
  Trash2,
  Check,
  X,
  FileText,
  Calendar,
  Layers,
  Power,
} from 'lucide-react';
import { PageHeader, Card, Button, Badge, DataTable, Input, Modal } from '../components/ui';

export default function AdminJobsPage() {
  const [jobs, setJobs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  // Search, filter, sorting, pagination state
  const [searchQuery, setSearchQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [skillFilter, setSkillFilter] = useState('');
  const [ordering, setOrdering] = useState('-created_at');
  const [currentPage, setCurrentPage] = useState(1);
  const [totalCount, setTotalCount] = useState(0);
  const [pageSize] = useState(10);

  // Modals state
  const [viewJob, setViewJob] = useState(null);
  const [isCreateOpen, setIsCreateOpen] = useState(false);
  const [editJob, setEditJob] = useState(null);
  const [deleteJob, setDeleteJob] = useState(null);

  // Form states
  const [formData, setFormData] = useState({
    title: '',
    description: '',
    required_skills_input: '',
    experience_requirements: '',
    is_active: true,
  });
  const [formLoading, setFormLoading] = useState(false);
  const [formError, setFormError] = useState('');

  // Fetch jobs from backend API
  const fetchJobs = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const params = new URLSearchParams();
      params.append('page', currentPage);
      if (searchQuery.trim()) params.append('search', searchQuery.trim());
      if (statusFilter === 'active') params.append('is_active', 'true');
      if (statusFilter === 'inactive') params.append('is_active', 'false');
      if (skillFilter.trim()) params.append('skill', skillFilter.trim());
      if (ordering) params.append('ordering', ordering);

      const resp = await api.get(`/admin/jobs/?${params.toString()}`);
      if (resp.data.results) {
        setJobs(resp.data.results);
        setTotalCount(resp.data.count || 0);
      } else if (Array.isArray(resp.data)) {
        setJobs(resp.data);
        setTotalCount(resp.data.length);
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load job postings.');
    } finally {
      setLoading(false);
    }
  }, [currentPage, searchQuery, statusFilter, skillFilter, ordering]);

  useEffect(() => {
    fetchJobs();
  }, [fetchJobs]);

  const resetForm = () => {
    setFormData({
      title: '',
      description: '',
      required_skills_input: '',
      experience_requirements: '',
      is_active: true,
    });
    setFormError('');
  };

  const handleCreateSubmit = async (e) => {
    e.preventDefault();
    if (!formData.title.trim() || !formData.description.trim()) {
      setFormError('Job title and description are required.');
      return;
    }
    setFormLoading(true);
    setFormError('');

    const skills = formData.required_skills_input
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);

    const payload = {
      title: formData.title.trim(),
      description: formData.description.trim(),
      required_skills: skills,
      experience_requirements: formData.experience_requirements.trim(),
      is_active: formData.is_active,
    };

    try {
      await api.post('/admin/jobs/', payload);
      setSuccess('Job posting created successfully.');
      setIsCreateOpen(false);
      resetForm();
      fetchJobs();
    } catch (err) {
      const detail = err.response?.data;
      if (typeof detail === 'object') {
        const firstErr = Object.entries(detail)
          .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' ') : v}`)
          .join(', ');
        setFormError(firstErr || 'Failed to create job posting.');
      } else {
        setFormError(err.response?.data?.detail || 'Failed to create job posting.');
      }
    } finally {
      setFormLoading(false);
    }
  };

  const handleEditSubmit = async (e) => {
    e.preventDefault();
    if (!editJob) return;
    if (!formData.title.trim() || !formData.description.trim()) {
      setFormError('Job title and description are required.');
      return;
    }
    setFormLoading(true);
    setFormError('');

    const skills = formData.required_skills_input
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);

    const payload = {
      title: formData.title.trim(),
      description: formData.description.trim(),
      required_skills: skills,
      experience_requirements: formData.experience_requirements.trim(),
      is_active: formData.is_active,
    };

    try {
      await api.patch(`/admin/jobs/${editJob.id}/`, payload);
      setSuccess(`Job posting '${formData.title.trim()}' updated successfully.`);
      setEditJob(null);
      resetForm();
      fetchJobs();
    } catch (err) {
      const detail = err.response?.data;
      if (typeof detail === 'object') {
        const firstErr = Object.entries(detail)
          .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' ') : v}`)
          .join(', ');
        setFormError(firstErr || 'Failed to update job posting.');
      } else {
        setFormError(err.response?.data?.detail || 'Failed to update job posting.');
      }
    } finally {
      setFormLoading(false);
    }
  };

  const handleDeleteSubmit = async () => {
    if (!deleteJob) return;
    setFormLoading(true);
    setFormError('');
    try {
      await api.delete(`/admin/jobs/${deleteJob.id}/`);
      setSuccess(`Job posting '${deleteJob.title}' was deleted successfully.`);
      setDeleteJob(null);
      fetchJobs();
    } catch (err) {
      setFormError(err.response?.data?.detail || 'Failed to delete job posting.');
    } finally {
      setFormLoading(false);
    }
  };

  const handleToggleStatus = async (job) => {
    try {
      const updated = !job.is_active;
      await api.patch(`/admin/jobs/${job.id}/`, { is_active: updated });
      setSuccess(`Job '${job.title}' marked as ${updated ? 'Active' : 'Inactive'}.`);
      fetchJobs();
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to toggle job active status.');
    }
  };

  const openEditModal = (job) => {
    setEditJob(job);
    setFormData({
      title: job.title || '',
      description: job.description || '',
      required_skills_input: Array.isArray(job.required_skills) ? job.required_skills.join(', ') : '',
      experience_requirements: job.experience_requirements || '',
      is_active: job.is_active !== undefined ? job.is_active : true,
    });
    setFormError('');
  };

  const totalPages = Math.ceil(totalCount / pageSize) || 1;

  // Table Columns
  const columns = [
    {
      header: 'Job Title',
      accessor: 'title',
      render: (row) => (
        <div>
          <div style={{ fontWeight: 600, color: 'var(--text-main, #111827)' }}>{row.title}</div>
          <div style={{ fontSize: '0.75rem', color: '#64748b' }}>
            {row.experience_requirements ? row.experience_requirements.slice(0, 50) + '...' : 'Standard requirements'}
          </div>
        </div>
      ),
    },
    {
      header: 'Required Skills',
      accessor: 'required_skills',
      render: (row) => {
        const skills = Array.isArray(row.required_skills) ? row.required_skills : [];
        if (skills.length === 0) return <span style={{ color: '#94a3b8' }}>None</span>;
        return (
          <div style={{ display: 'flex', gap: '4px', flexWrap: 'wrap', maxWidth: '280px' }}>
            {skills.slice(0, 4).map((s, i) => (
              <span
                key={i}
                style={{
                  backgroundColor: '#f1f5f9',
                  border: '1px solid #e2e8f0',
                  color: '#334155',
                  fontSize: '0.6875rem',
                  fontWeight: 500,
                  padding: '2px 6px',
                  borderRadius: '4px',
                }}
              >
                {s}
              </span>
            ))}
            {skills.length > 4 && (
              <span style={{ fontSize: '0.6875rem', color: '#64748b' }}>+{skills.length - 4} more</span>
            )}
          </div>
        );
      },
    },
    {
      header: 'Status',
      accessor: 'is_active',
      render: (row) => (
        <Badge variant={row.is_active ? 'success' : 'neutral'} dot>
          {row.is_active ? 'Active' : 'Inactive'}
        </Badge>
      ),
    },
    {
      header: 'Associated Interviews',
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
      header: 'Date Created',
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
            onClick={() => setViewJob(row)}
            title="View job description"
            style={{ padding: '4px 8px' }}
          >
            <Eye size={14} />
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => openEditModal(row)}
            title="Edit job posting"
            style={{ padding: '4px 8px' }}
          >
            <Edit2 size={14} />
          </Button>
          <Button
            size="sm"
            variant={row.is_active ? 'outline' : 'primary'}
            onClick={() => handleToggleStatus(row)}
            title={row.is_active ? 'Deactivate job' : 'Activate job'}
            style={{ padding: '4px 8px' }}
          >
            <Power size={14} color={row.is_active ? '#e11d48' : '#16a34a'} />
          </Button>
          <Button
            size="sm"
            variant="danger"
            onClick={() => {
              setDeleteJob(row);
              setFormError('');
            }}
            title="Delete job posting"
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
        title="Job Posting Management"
        description="Comprehensive administration of all job positions and AI evaluation competencies across the platform"
        breadcrumbs={[
          { label: 'Admin', to: '/admin/dashboard' },
          { label: 'Job Postings' },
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
            Create Job Posting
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
              placeholder="Search by job title, description, or requirements..."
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
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value);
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
              <option value="all">All Statuses</option>
              <option value="active">Active Only</option>
              <option value="inactive">Inactive Only</option>
            </select>
          </div>

          <div style={{ minWidth: '160px' }}>
            <Input
              placeholder="Filter by skill (e.g. Python)..."
              value={skillFilter}
              onChange={(e) => {
                setSkillFilter(e.target.value);
                setCurrentPage(1);
              }}
            />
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
              <option value="title">Title (A-Z)</option>
              <option value="-title">Title (Z-A)</option>
            </select>
          </div>

          <Button variant="outline" onClick={fetchJobs} disabled={loading} title="Refresh records">
            <RefreshCw size={14} style={{ animation: loading ? 'spin 1s linear infinite' : 'none' }} />
          </Button>
        </div>
      </Card>

      {/* Main Jobs Table */}
      <Card padding="0">
        <DataTable
          columns={columns}
          data={jobs}
          loading={loading}
          emptyMessage="No job postings found matching the specified filters."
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
            Showing {jobs.length} of {totalCount} job postings (Page {currentPage} of {totalPages})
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

      {/* View Job Description Modal */}
      {viewJob && (
        <Modal
          isOpen={Boolean(viewJob)}
          onClose={() => setViewJob(null)}
          title="Job Posting Details"
          maxWidth="680px"
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px', fontSize: '0.875rem' }}>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '16px' }}>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>JOB TITLE</label>
                <div style={{ fontWeight: 600, color: '#0f172a', fontSize: '1rem', marginTop: '2px' }}>
                  {viewJob.title}
                </div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>STATUS</label>
                <div style={{ marginTop: '2px' }}>
                  <Badge variant={viewJob.is_active ? 'success' : 'neutral'} dot>
                    {viewJob.is_active ? 'Active' : 'Inactive'}
                  </Badge>
                </div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>POSTED BY</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>{viewJob.created_by_email || '—'}</div>
              </div>
              <div>
                <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>DATE CREATED</label>
                <div style={{ color: '#0f172a', marginTop: '2px' }}>
                  {new Date(viewJob.created_at).toLocaleString()}
                </div>
              </div>
            </div>

            <div>
              <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>REQUIRED SKILLS</label>
              <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', marginTop: '6px' }}>
                {Array.isArray(viewJob.required_skills) && viewJob.required_skills.length > 0 ? (
                  viewJob.required_skills.map((s, i) => (
                    <span
                      key={i}
                      style={{
                        backgroundColor: '#eff6ff',
                        border: '1px solid #bfdbfe',
                        color: '#1d4ed8',
                        fontSize: '0.75rem',
                        fontWeight: 500,
                        padding: '3px 8px',
                        borderRadius: '4px',
                      }}
                    >
                      {s}
                    </span>
                  ))
                ) : (
                  <span style={{ color: '#94a3b8' }}>None specified</span>
                )}
              </div>
            </div>

            <div>
              <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>EXPERIENCE REQUIREMENTS</label>
              <div
                style={{
                  marginTop: '4px',
                  padding: '10px 14px',
                  backgroundColor: '#f8fafc',
                  border: '1px solid #e2e8f0',
                  borderRadius: '6px',
                  color: '#334155',
                }}
              >
                {viewJob.experience_requirements || 'Standard experience requirements apply.'}
              </div>
            </div>

            <div>
              <label style={{ fontSize: '0.75rem', fontWeight: 600, color: '#64748b' }}>FULL JOB DESCRIPTION</label>
              <div
                style={{
                  marginTop: '4px',
                  padding: '14px',
                  backgroundColor: '#f8fafc',
                  border: '1px solid #e2e8f0',
                  borderRadius: '6px',
                  maxHeight: '220px',
                  overflowY: 'auto',
                  whiteSpace: 'pre-wrap',
                  lineHeight: 1.5,
                  color: '#334155',
                }}
              >
                {viewJob.description}
              </div>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '12px' }}>
              <Button variant="outline" onClick={() => setViewJob(null)}>
                Close
              </Button>
            </div>
          </div>
        </Modal>
      )}

      {/* Create Job Posting Modal */}
      {isCreateOpen && (
        <Modal
          isOpen={isCreateOpen}
          onClose={() => {
            setIsCreateOpen(false);
            resetForm();
          }}
          title="Create New Job Posting"
          maxWidth="640px"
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
                label="Job Title *"
                placeholder="e.g. Senior Python Backend Developer"
                value={formData.title}
                onChange={(e) => setFormData({ ...formData, title: e.target.value })}
                required
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Job Description *
                </label>
                <textarea
                  rows={4}
                  placeholder="Describe role responsibilities, key domains, and technical expectations..."
                  value={formData.description}
                  onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                  required
                  style={{
                    width: '100%',
                    padding: '8px 12px',
                    border: '1px solid #cbd5e1',
                    borderRadius: '6px',
                    fontSize: '0.875rem',
                    fontFamily: 'inherit',
                  }}
                />
              </div>

              <Input
                label="Required Skills (comma-separated)"
                placeholder="e.g. Python, Django, PostgreSQL, Celery, Docker"
                value={formData.required_skills_input}
                onChange={(e) => setFormData({ ...formData, required_skills_input: e.target.value })}
              />

              <Input
                label="Experience Requirements"
                placeholder="e.g. 4+ years of backend development, microservices experience"
                value={formData.experience_requirements}
                onChange={(e) => setFormData({ ...formData, experience_requirements: e.target.value })}
              />

              <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginTop: '4px' }}>
                <input
                  type="checkbox"
                  id="create_is_active"
                  checked={formData.is_active}
                  onChange={(e) => setFormData({ ...formData, is_active: e.target.checked })}
                  style={{ width: '16px', height: '16px' }}
                />
                <label htmlFor="create_is_active" style={{ fontSize: '0.875rem', color: '#1e293b', cursor: 'pointer' }}>
                  Publish as Active position (immediately available for candidate interviews)
                </label>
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
                  Create Job Posting
                </Button>
              </div>
            </div>
          </form>
        </Modal>
      )}

      {/* Edit Job Posting Modal */}
      {editJob && (
        <Modal
          isOpen={Boolean(editJob)}
          onClose={() => {
            setEditJob(null);
            resetForm();
          }}
          title={`Edit Job Posting: ${editJob.title}`}
          maxWidth="640px"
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
                label="Job Title *"
                value={formData.title}
                onChange={(e) => setFormData({ ...formData, title: e.target.value })}
                required
              />

              <div>
                <label style={{ display: 'block', fontSize: '0.8125rem', fontWeight: 500, color: '#334155', marginBottom: '4px' }}>
                  Job Description *
                </label>
                <textarea
                  rows={4}
                  value={formData.description}
                  onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                  required
                  style={{
                    width: '100%',
                    padding: '8px 12px',
                    border: '1px solid #cbd5e1',
                    borderRadius: '6px',
                    fontSize: '0.875rem',
                    fontFamily: 'inherit',
                  }}
                />
              </div>

              <Input
                label="Required Skills (comma-separated)"
                value={formData.required_skills_input}
                onChange={(e) => setFormData({ ...formData, required_skills_input: e.target.value })}
              />

              <Input
                label="Experience Requirements"
                value={formData.experience_requirements}
                onChange={(e) => setFormData({ ...formData, experience_requirements: e.target.value })}
              />

              <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginTop: '4px' }}>
                <input
                  type="checkbox"
                  id="edit_is_active"
                  checked={formData.is_active}
                  onChange={(e) => setFormData({ ...formData, is_active: e.target.checked })}
                  style={{ width: '16px', height: '16px' }}
                />
                <label htmlFor="edit_is_active" style={{ fontSize: '0.875rem', color: '#1e293b', cursor: 'pointer' }}>
                  Active job position
                </label>
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '16px' }}>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    setEditJob(null);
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
      {deleteJob && (
        <Modal
          isOpen={Boolean(deleteJob)}
          onClose={() => setDeleteJob(null)}
          title="Confirm Job Posting Deletion"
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
              Are you sure you want to permanently delete job posting <strong>{deleteJob.title}</strong>?
            </p>

            {deleteJob.interviews_count > 0 ? (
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
                <strong>Deletion Blocked:</strong> This job has{' '}
                <strong>{deleteJob.interviews_count}</strong> associated interview session(s). In
                accordance with data integrity policies, jobs referenced by historical interviews cannot be deleted.
                <br /><br />
                <em>Recommendation:</em> Toggle the job status to <strong>Inactive</strong> to archive it cleanly without breaking interview history.
              </div>
            ) : (
              <p style={{ color: '#64748b', fontSize: '0.8125rem' }}>
                This job has 0 associated interviews. This action will permanently remove the record and cannot be undone.
              </p>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '20px' }}>
              <Button variant="outline" onClick={() => setDeleteJob(null)} disabled={formLoading}>
                Cancel
              </Button>
              <Button
                variant="danger"
                onClick={handleDeleteSubmit}
                loading={formLoading}
                disabled={deleteJob.interviews_count > 0}
              >
                Delete Job Posting
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}
