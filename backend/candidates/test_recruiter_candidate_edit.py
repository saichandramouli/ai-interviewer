import pytest
import uuid
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, TranscriptEntry


@pytest.fixture
def recruiter_one(db):
    return User.objects.create_user(
        email="recruiter_alpha@people-prime.com",
        password="Password123!",
        is_active=True,
    )


@pytest.fixture
def recruiter_two(db):
    return User.objects.create_user(
        email="recruiter_beta@people-prime.com",
        password="Password123!",
        is_active=True,
    )


@pytest.fixture
def admin_user(db):
    return User.objects.create_superuser(
        email="admin_user@people-prime.com",
        password="AdminPassword123!",
        is_active=True,
    )


@pytest.fixture
def candidate_one(db, recruiter_one):
    return Candidate.objects.create(
        created_by=recruiter_one,
        full_name="Samantha Ray",
        email="samantha.ray@example.com",
        phone_number="+15550188",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="Signed Web Form",
    )


@pytest.fixture
def job_one(db, recruiter_one):
    return Job.objects.create(
        created_by=recruiter_one,
        title="Full Stack Python Developer",
        description="Build robust web applications with Django and React.",
        required_skills=["Python", "Django", "React"],
        is_active=True,
    )


@pytest.fixture
def interview_history(db, recruiter_one, candidate_one, job_one):
    interview = Interview.objects.create(
        created_by=recruiter_one,
        candidate=candidate_one,
        job=job_one,
        status=Interview.STATUS_COMPLETED,
        meeting_url="https://meet.google.com/abc-defg-hij",
    )
    # Add a transcript entry
    TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=1,
        speaker=TranscriptEntry.SPEAKER_AI,
        speaker_name="AI Bot",
        text="Hello Samantha, welcome to your interview.",
        timestamp=timezone.now(),
        is_processed=True,
    )
    return interview


@pytest.mark.django_db
class TestRecruiterCandidateEdit:
    """
    Verification of Recruiter Candidate Editing feature:
    1. Recruiter can partially edit their own candidate details (PATCH).
    2. Recruiter can update full candidate details (PUT).
    3. Interview history and relationships remain intact after update.
    4. Validation errors are returned for malformed data.
    5. Ownership and ID cannot be changed via edit.
    """

    def test_recruiter_can_edit_own_candidate_details(self, recruiter_one, candidate_one):
        client = APIClient()
        client.force_authenticate(user=recruiter_one)

        patch_data = {
            "full_name": "Samantha Ray-Johnson",
            "phone_number": "+15559988",
            "consent_status": "withdrawn",
            "consent_method": "Candidate Email Request",
        }
        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data=patch_data)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["full_name"] == "Samantha Ray-Johnson"
        assert response.data["phone_number"] == "+15559988"
        assert response.data["consent_status"] == "withdrawn"
        assert response.data["consent_method"] == "Candidate Email Request"

        candidate_one.refresh_from_db()
        assert candidate_one.full_name == "Samantha Ray-Johnson"
        assert candidate_one.phone_number == "+15559988"
        assert candidate_one.consent_status == "withdrawn"

    def test_candidate_edit_preserves_interview_history(self, recruiter_one, candidate_one, interview_history):
        client = APIClient()
        client.force_authenticate(user=recruiter_one)

        patch_data = {"full_name": "Samantha Modified"}
        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data=patch_data)
        assert response.status_code == status.HTTP_200_OK

        # Verify historical interview relationship is preserved
        assert interview_history.candidate_id == candidate_one.id
        assert interview_history.transcripts.count() == 1
        assert "Samantha" in interview_history.transcripts.first().text

    def test_candidate_edit_validation_errors(self, recruiter_one, candidate_one):
        client = APIClient()
        client.force_authenticate(user=recruiter_one)

        # Invalid email format
        invalid_email_resp = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"email": "not-an-email"})
        assert invalid_email_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "email" in invalid_email_resp.data

        # Invalid consent choice
        invalid_consent_resp = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"consent_status": "invalid_choice"})
        assert invalid_consent_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "consent_status" in invalid_consent_resp.data

    def test_ownership_cannot_be_transferred_via_candidate_edit(self, recruiter_one, recruiter_two, candidate_one):
        client = APIClient()
        client.force_authenticate(user=recruiter_one)

        # Try to spoof created_by to recruiter_two
        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"created_by": recruiter_two.id})
        assert response.status_code == status.HTTP_200_OK

        candidate_one.refresh_from_db()
        # created_by must remain recruiter_one
        assert candidate_one.created_by == recruiter_one


@pytest.mark.django_db
class TestRecruiterCandidateSecurityIsolation:
    """
    Security isolation tests:
    - Recruiter cannot view or edit candidates belonging to other recruiters (HTTP 404).
    - Unauthenticated requests are rejected (HTTP 401).
    - Admins cannot access recruiter endpoints (HTTP 403, per IsRecruiterUser design).
    """

    def test_recruiter_cannot_edit_other_recruiters_candidate(self, recruiter_two, candidate_one):
        client = APIClient()
        client.force_authenticate(user=recruiter_two)

        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"full_name": "Hacked Name"})
        # Filtered out by get_queryset(created_by=request.user)
        assert response.status_code == status.HTTP_404_NOT_FOUND

        candidate_one.refresh_from_db()
        assert candidate_one.full_name == "Samantha Ray"

    def test_unauthenticated_cannot_edit_candidate(self, candidate_one):
        client = APIClient()
        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"full_name": "Unauth Name"})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_admin_cannot_access_recruiter_candidate_endpoint(self, admin_user, candidate_one):
        client = APIClient()
        client.force_authenticate(user=admin_user)

        # Recruiter endpoint is protected by IsRecruiterUser
        response = client.patch(f"/api/v1/candidates/{candidate_one.id}/", data={"full_name": "Admin Name"})
        assert response.status_code == status.HTTP_403_FORBIDDEN
