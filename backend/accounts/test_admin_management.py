import pytest
import uuid
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview


@pytest.fixture
def admin_user(db):
    return User.objects.create_superuser(
        email="admin_test@people-prime.com",
        password="AdminPassword123!",
        is_active=True,
    )


@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="recruiter_test@people-prime.com",
        password="RecruiterPassword123!",
        is_active=True,
    )


@pytest.fixture
def candidate_obj(db, recruiter_user):
    return Candidate.objects.create(
        created_by=recruiter_user,
        full_name="John Doe",
        email="john.doe@example.com",
        phone_number="+15550199",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="web_form",
    )


@pytest.fixture
def job_obj(db, recruiter_user):
    return Job.objects.create(
        created_by=recruiter_user,
        title="Senior Python Backend Developer",
        description="Build highly scalable async services using Django and Celery.",
        required_skills=["Python", "Django", "PostgreSQL", "Docker"],
        experience_requirements="4+ years backend engineering",
        is_active=True,
    )


@pytest.fixture
def interview_with_history(db, recruiter_user, candidate_obj, job_obj):
    return Interview.objects.create(
        created_by=recruiter_user,
        candidate=candidate_obj,
        job=job_obj,
        status=Interview.STATUS_COMPLETED,
        meeting_url="https://meet.google.com/abc-defg-hij",
    )


@pytest.mark.django_db
class TestAdminCandidateManagement:
    """
    Comprehensive tests for Phase 2 & 4 Admin Candidate Management:
    - View candidates
    - Search & filter candidates
    - Create candidate
    - Edit candidate
    - Delete candidate (safety check against linked interviews)
    - Admin permissions enforcement
    """

    def test_admin_can_list_candidates(self, admin_user, candidate_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        response = client.get("/api/v1/admin/candidates/")
        assert response.status_code == status.HTTP_200_OK
        results = response.data.get("results", response.data)
        assert len(results) >= 1
        found = any(c["id"] == str(candidate_obj.id) for c in results)
        assert found is True

    def test_admin_can_search_candidates(self, admin_user, candidate_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Search by name
        resp = client.get("/api/v1/admin/candidates/?search=John")
        assert resp.status_code == status.HTTP_200_OK
        assert len(resp.data.get("results", resp.data)) >= 1

        # Search non-existent
        resp_empty = client.get("/api/v1/admin/candidates/?search=NonExistentPersonXYZ")
        assert resp_empty.status_code == status.HTTP_200_OK
        assert len(resp_empty.data.get("results", resp_empty.data)) == 0

    def test_admin_can_filter_candidates_by_consent(self, admin_user, candidate_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        resp = client.get("/api/v1/admin/candidates/?consent_status=granted")
        assert resp.status_code == status.HTTP_200_OK
        assert len(resp.data.get("results", resp.data)) >= 1

        resp_pending = client.get("/api/v1/admin/candidates/?consent_status=pending")
        assert resp_pending.status_code == status.HTTP_200_OK
        assert not any(c["id"] == str(candidate_obj.id) for c in resp_pending.data.get("results", resp_pending.data))

    def test_admin_can_create_candidate(self, admin_user):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        payload = {
            "full_name": "Alice Smith",
            "email": "alice.smith@example.com",
            "phone_number": "+1234567890",
            "consent_status": "granted",
            "consent_method": "Admin Portal Creation",
        }
        response = client.post("/api/v1/admin/candidates/", data=payload)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["full_name"] == "Alice Smith"
        assert response.data["created_by"] == admin_user.id

        created_in_db = Candidate.objects.filter(email="alice.smith@example.com").first()
        assert created_in_db is not None
        assert created_in_db.created_by == admin_user

    def test_admin_can_edit_candidate(self, admin_user, candidate_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        update_payload = {
            "full_name": "Johnathan Doe Updated",
            "phone_number": "+1999888777",
            "consent_status": "withdrawn",
        }
        response = client.patch(f"/api/v1/admin/candidates/{candidate_obj.id}/", data=update_payload)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["full_name"] == "Johnathan Doe Updated"
        assert response.data["consent_status"] == "withdrawn"

        candidate_obj.refresh_from_db()
        assert candidate_obj.full_name == "Johnathan Doe Updated"
        assert candidate_obj.consent_status == "withdrawn"

    def test_admin_safe_delete_candidate_without_interviews(self, admin_user):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        cand_to_delete = Candidate.objects.create(
            created_by=admin_user,
            full_name="Disposable Candidate",
            email="disposable@example.com",
        )
        response = client.delete(f"/api/v1/admin/candidates/{cand_to_delete.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Candidate.objects.filter(id=cand_to_delete.id).exists()

    def test_admin_cannot_delete_candidate_with_historical_interviews(self, admin_user, candidate_obj, interview_with_history):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        response = client.delete(f"/api/v1/admin/candidates/{candidate_obj.id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot delete candidate" in response.data["detail"]
        assert Candidate.objects.filter(id=candidate_obj.id).exists()


@pytest.mark.django_db
class TestAdminJobManagement:
    """
    Comprehensive tests for Phase 3 & 4 Admin Job Management:
    - View jobs
    - Search & filter jobs
    - Create job posting
    - Edit job posting
    - Toggle active/inactive status
    - Delete job (safety check against linked interviews)
    - Admin permissions enforcement
    """

    def test_admin_can_list_jobs(self, admin_user, job_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        response = client.get("/api/v1/admin/jobs/")
        assert response.status_code == status.HTTP_200_OK
        results = response.data.get("results", response.data)
        assert len(results) >= 1
        found = any(j["id"] == str(job_obj.id) for j in results)
        assert found is True

    def test_admin_can_search_and_filter_jobs(self, admin_user, job_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Search by title
        resp = client.get("/api/v1/admin/jobs/?search=Python")
        assert resp.status_code == status.HTTP_200_OK
        assert len(resp.data.get("results", resp.data)) >= 1

        # Filter by active
        resp_active = client.get("/api/v1/admin/jobs/?is_active=true")
        assert resp_active.status_code == status.HTTP_200_OK
        assert any(j["id"] == str(job_obj.id) for j in resp_active.data.get("results", resp_active.data))

        # Filter by skill
        resp_skill = client.get("/api/v1/admin/jobs/?skill=PostgreSQL")
        assert resp_skill.status_code == status.HTTP_200_OK
        assert any(j["id"] == str(job_obj.id) for j in resp_skill.data.get("results", resp_skill.data))

    def test_admin_can_create_job(self, admin_user):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        payload = {
            "title": "Lead DevOps Architect",
            "description": "Architect AWS, Kubernetes, and CI/CD pipelines.",
            "required_skills": ["AWS", "Kubernetes", "Terraform", "GitHub Actions"],
            "experience_requirements": "7+ years cloud infrastructure",
            "is_active": True,
        }
        response = client.post("/api/v1/admin/jobs/", data=payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["title"] == "Lead DevOps Architect"
        assert response.data["created_by"] == admin_user.id

        created_in_db = Job.objects.filter(title="Lead DevOps Architect").first()
        assert created_in_db is not None
        assert created_in_db.created_by == admin_user

    def test_admin_can_edit_job_and_toggle_status(self, admin_user, job_obj):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Edit fields
        update_payload = {
            "title": "Principal Python Engineer",
            "is_active": False,
        }
        response = client.patch(f"/api/v1/admin/jobs/{job_obj.id}/", data=update_payload, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["title"] == "Principal Python Engineer"
        assert response.data["is_active"] is False

        job_obj.refresh_from_db()
        assert job_obj.title == "Principal Python Engineer"
        assert job_obj.is_active is False

    def test_admin_safe_delete_job_without_interviews(self, admin_user):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        job_to_delete = Job.objects.create(
            created_by=admin_user,
            title="Temporary Job Position",
            description="Short-term role without candidates",
        )
        response = client.delete(f"/api/v1/admin/jobs/{job_to_delete.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Job.objects.filter(id=job_to_delete.id).exists()

    def test_admin_cannot_delete_job_with_associated_interviews(self, admin_user, job_obj, interview_with_history):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        response = client.delete(f"/api/v1/admin/jobs/{job_obj.id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot delete job" in response.data["detail"]
        assert Job.objects.filter(id=job_obj.id).exists()


@pytest.mark.django_db
class TestSecurityAndPermissions:
    """
    Strict security and permission isolation tests:
    - Unauthenticated users cannot access admin endpoints
    - Standard recruiters cannot access admin endpoints (HTTP 403 Forbidden)
    - Admins cannot access operational recruiter endpoints (strictly enforced by IsRecruiterUser)
    """

    def test_unauthenticated_requests_rejected(self, candidate_obj, job_obj):
        client = APIClient()

        assert client.get("/api/v1/admin/candidates/").status_code == status.HTTP_401_UNAUTHORIZED
        assert client.post("/api/v1/admin/candidates/", data={}).status_code == status.HTTP_401_UNAUTHORIZED
        assert client.get("/api/v1/admin/jobs/").status_code == status.HTTP_401_UNAUTHORIZED
        assert client.post("/api/v1/admin/jobs/", data={}).status_code == status.HTTP_401_UNAUTHORIZED

    def test_recruiter_forbidden_from_admin_candidates_and_jobs(self, recruiter_user, candidate_obj, job_obj):
        client = APIClient()
        client.force_authenticate(user=recruiter_user)

        # Candidates Admin API
        resp_cand_list = client.get("/api/v1/admin/candidates/")
        assert resp_cand_list.status_code == status.HTTP_403_FORBIDDEN

        resp_cand_post = client.post("/api/v1/admin/candidates/", data={"full_name": "Test"})
        assert resp_cand_post.status_code == status.HTTP_403_FORBIDDEN

        resp_cand_del = client.delete(f"/api/v1/admin/candidates/{candidate_obj.id}/")
        assert resp_cand_del.status_code == status.HTTP_403_FORBIDDEN

        # Jobs Admin API
        resp_job_list = client.get("/api/v1/admin/jobs/")
        assert resp_job_list.status_code == status.HTTP_403_FORBIDDEN

        resp_job_post = client.post("/api/v1/admin/jobs/", data={"title": "Test"})
        assert resp_job_post.status_code == status.HTTP_403_FORBIDDEN

        resp_job_del = client.delete(f"/api/v1/admin/jobs/{job_obj.id}/")
        assert resp_job_del.status_code == status.HTTP_403_FORBIDDEN
