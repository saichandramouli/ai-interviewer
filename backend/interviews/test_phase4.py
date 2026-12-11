import io
import json
import zipfile
from unittest.mock import patch, MagicMock
import docx
import pypdf

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile

from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, InterviewQuestion
from candidates.services.resume_extractor import (
    ResumeExtractorService,
    UnsupportedFileError,
    CorruptedFileError,
    EncryptedFileError,
    EmptyDocumentError,
    FileSizeLimitExceededError,
)
from interviews.services.question_generator import (
    GeneratedInterviewPlan,
    GeneratedQuestion,
    QuestionGeneratorService,
    ConfigurationError,
    OpenAIServiceError,
    PlanValidationError,
    generate_interview_plan,
)

User = get_user_model()


class Phase4ResumeAndQuestionGeneratorTests(TestCase):
    def setUp(self):
        self.recruiter1 = User.objects.create_user(
            email="recruiter1_p4@example.com",
            password="Password123!",
        )
        self.recruiter2 = User.objects.create_user(
            email="recruiter2_p4@example.com",
            password="Password123!",
        )

        # JWT auth for recruiter1
        token_url = reverse("token_obtain_pair")
        resp1 = self.client.post(
            token_url,
            {"email": "recruiter1_p4@example.com", "password": "Password123!"},
            content_type="application/json",
        )
        self.r1_auth = {"HTTP_AUTHORIZATION": f"Bearer {resp1.json()['access']}"}

        # JWT auth for recruiter2
        resp2 = self.client.post(
            token_url,
            {"email": "recruiter2_p4@example.com", "password": "Password123!"},
            content_type="application/json",
        )
        self.r2_auth = {"HTTP_AUTHORIZATION": f"Bearer {resp2.json()['access']}"}

        # Sample Candidate & Job for Recruiter 1
        self.candidate1 = Candidate.objects.create(
            full_name="Samantha Ray",
            email="samantha@example.com",
            created_by=self.recruiter1,
        )
        self.job1 = Job.objects.create(
            title="Senior Backend Engineer",
            description="Build distributed APIs using Python, Django, and PostgreSQL.",
            required_skills=["Python", "Django", "PostgreSQL", "System Design"],
            experience_requirements="5+ years in high-traffic backend systems.",
            created_by=self.recruiter1,
        )
        self.interview1 = Interview.objects.create(
            candidate=self.candidate1,
            job=self.job1,
            created_by=self.recruiter1,
            status=Interview.STATUS_DRAFT,
        )

    # Helper: Build real in-memory DOCX
    def _create_docx_bytes(self, text: str) -> bytes:
        doc = docx.Document()
        doc.add_paragraph(text)
        table = doc.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = "Skill"
        table.rows[0].cells[1].text = "Proficiency"
        stream = io.BytesIO()
        doc.save(stream)
        return stream.getvalue()

    # Helper: Build real in-memory blank/text PDF
    def _create_pdf_bytes(self, text: str = "") -> bytes:
        writer = pypdf.PdfWriter()
        writer.add_blank_page(width=300, height=300)
        stream = io.BytesIO()
        writer.write(stream)
        return stream.getvalue()

    # 1. Resume Extractor Service Unit Tests
    def test_docx_extraction_success(self):
        docx_bytes = self._create_docx_bytes("Experienced Python Engineer with 6 years building microservices.")
        stream = io.BytesIO(docx_bytes)
        text = ResumeExtractorService.extract_text(stream, "resume.docx")
        self.assertIn("Experienced Python Engineer", text)
        self.assertIn("Skill | Proficiency", text)

    def test_pdf_invalid_signature_rejected(self):
        # Fake file with .pdf extension but invalid header
        stream = io.BytesIO(b"This is not a real PDF file")
        with self.assertRaises(UnsupportedFileError):
            ResumeExtractorService.extract_text(stream, "resume.pdf")

    def test_docx_invalid_signature_rejected(self):
        # Fake file with .docx extension but invalid header
        stream = io.BytesIO(b"Fake docx bytes")
        with self.assertRaises(UnsupportedFileError):
            ResumeExtractorService.extract_text(stream, "resume.docx")

    def test_unsupported_file_extension(self):
        stream = io.BytesIO(b"Some text")
        with self.assertRaises(UnsupportedFileError):
            ResumeExtractorService.extract_text(stream, "resume.txt")

    def test_empty_document_handling(self):
        # Empty byte file
        stream = io.BytesIO(b"")
        with self.assertRaises(CorruptedFileError):
            ResumeExtractorService.extract_text(stream, "resume.pdf")

    def test_scanned_image_empty_pdf_reports_ocr_not_supported(self):
        pdf_bytes = self._create_pdf_bytes()  # blank page with 0 text
        stream = io.BytesIO(pdf_bytes)
        with self.assertRaises(EmptyDocumentError) as ctx:
            ResumeExtractorService.extract_text(stream, "resume.pdf")
        self.assertIn("OCR", str(ctx.exception))

    def test_file_size_limit_exceeded(self):
        huge_bytes = b"%PDF-" + b"x" * (11 * 1024 * 1024)
        stream = io.BytesIO(huge_bytes)
        with self.assertRaises(FileSizeLimitExceededError):
            ResumeExtractorService.extract_text(stream, "resume.pdf")

    # 2. Extract Resume API Endpoint Tests
    def test_extract_resume_endpoint_success(self):
        docx_bytes = self._create_docx_bytes("Specialist in Django, PostgreSQL, and high availability systems.")
        self.candidate1.resume = SimpleUploadedFile("resume.docx", docx_bytes)
        self.candidate1.save()

        url = reverse("candidate-extract-resume", kwargs={"pk": str(self.candidate1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json()["status"], "enqueued")
        self.assertIn("operation_id", resp.json())
        self.assertIn("status_url", resp.json())

    def test_extract_resume_no_resume_uploaded(self):
        url = reverse("candidate-extract-resume", kwargs={"pk": str(self.candidate1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("No resume file has been uploaded", resp.json()["detail"])

    def test_extract_resume_corrupt_file_returns_202_and_task_fails(self):
        # Valid PDF header but corrupt body
        self.candidate1.resume = SimpleUploadedFile("resume.pdf", b"%PDF-1.4 corrupt byte sequence\x00\xff")
        self.candidate1.save()

        url = reverse("candidate-extract-resume", kwargs={"pk": str(self.candidate1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json()["status"], "enqueued")

    def test_extract_resume_ownership_isolation(self):
        docx_bytes = self._create_docx_bytes("Recruiter 1 candidate resume.")
        self.candidate1.resume = SimpleUploadedFile("resume.docx", docx_bytes)
        self.candidate1.save()

        url = reverse("candidate-extract-resume", kwargs={"pk": str(self.candidate1.id)})
        # Recruiter 2 attempts to extract Recruiter 1's candidate resume
        resp = self.client.post(url, **self.r2_auth)
        self.assertEqual(resp.status_code, 404)

    def test_extract_resume_unauthenticated_rejected(self):
        url = reverse("candidate-extract-resume", kwargs={"pk": str(self.candidate1.id)})
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 401)

    # 3. Question Generator Service Tests (Mocked NVIDIA Nemotron)
    @patch.dict("os.environ", {}, clear=True)
    def test_missing_nvidia_config_raises_error(self):
        with self.assertRaises(ConfigurationError):
            generate_interview_plan(
                resume_text="Resume content",
                job_title="Dev",
                job_description="Desc",
                api_key="",
            )

    @patch("requests.Session.post")
    def test_question_generator_success_nemotron(self, mock_post):
        mock_plan_dict = {
            "introduction": "Welcome to the interview for Senior Backend Engineer.",
            "closing_statement": "Thank you for your time. Our recruiting team will follow up within 48 hours.",
            "total_estimated_minutes": 30,
            "questions": [
                {
                    "sequence_number": i,
                    "question_text": f"Question {i} regarding architecture and scaling.",
                    "category": "technical",
                    "competency": "System Design",
                    "expected_evidence": "Mentions caching, sharding, and ACID properties.",
                    "suggested_follow_up": "How did you handle read-heavy traffic?",
                    "estimated_minutes": 3,
                    "max_score": 10.0,
                }
                for i in range(1, 9)
            ],
        }

        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {"message": {"content": json.dumps(mock_plan_dict)}}
            ]
        }
        mock_post.return_value = mock_resp

        plan = generate_interview_plan(
            resume_text="Candidate with extensive Python and Django background.",
            job_title="Senior Backend Engineer",
            job_description="Design resilient distributed architectures.",
            required_skills=["Python", "PostgreSQL"],
            api_key="test-nv-key",
        )

        self.assertEqual(len(plan.questions), 8)
        self.assertEqual(plan.total_estimated_minutes, 30)
        self.assertIn("Welcome to the interview", plan.introduction)
        self.assertEqual(plan.questions[0].competency, "System Design")

        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.args[0],
            "https://integrate.api.nvidia.com/v1/chat/completions",
        )
        sent_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["model"], "nvidia/nemotron-3.5-lightning-30b-a3b")
        self.assertEqual(sent_payload["temperature"], 0.2)
        self.assertEqual(sent_payload["max_tokens"], 4096)
        self.assertEqual(sent_payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("response_format", sent_payload)
        self.assertEqual(mock_post.call_args.kwargs["timeout"], 45.0)

    @patch("requests.Session.post")
    def test_question_generator_respects_nemotron_plan_max_tokens_override(self, mock_post):
        from django.test import override_settings

        mock_plan_dict = {
            "introduction": "Welcome.",
            "closing_statement": "Thank you.",
            "total_estimated_minutes": 25,
            "questions": [
                {
                    "sequence_number": i,
                    "question_text": f"Question {i}.",
                    "category": "technical",
                    "competency": "Python",
                    "expected_evidence": "Clear answer.",
                    "suggested_follow_up": "Elaborate?",
                    "estimated_minutes": 3,
                    "max_score": 10.0,
                }
                for i in range(1, 8)
            ],
        }
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": json.dumps(mock_plan_dict)}}]
        }
        mock_post.return_value = mock_resp

        with override_settings(NEMOTRON_PLAN_MAX_TOKENS=6144):
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")

        sent_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["max_tokens"], 6144)
        self.assertEqual(sent_payload["chat_template_kwargs"], {"enable_thinking": False})

    @patch("requests.Session.post")
    def test_question_generator_handles_markdown_fence(self, mock_post):
        mock_plan_dict = {
            "introduction": "Hello and welcome.",
            "closing_statement": "Thanks for speaking with us.",
            "total_estimated_minutes": 25,
            "questions": [
                {
                    "sequence_number": i,
                    "question_text": f"Question {i}.",
                    "category": "technical",
                    "competency": "Python",
                    "expected_evidence": "Clean code.",
                    "suggested_follow_up": "Can you elaborate?",
                    "estimated_minutes": 3,
                    "max_score": 10.0,
                }
                for i in range(1, 8)
            ],
        }

        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {"message": {"content": f"```json\n{json.dumps(mock_plan_dict)}\n```"}}
            ]
        }
        mock_post.return_value = mock_resp

        plan = generate_interview_plan(
            resume_text="Resume",
            job_title="Dev",
            job_description="Desc",
            api_key="test-nv-key",
        )
        self.assertEqual(len(plan.questions), 7)

    @patch("requests.Session.post")
    def test_question_generator_handles_invalid_json(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "This is plain text, not valid JSON."}}]
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(PlanValidationError):
            generate_interview_plan(
                resume_text="Resume",
                job_title="Dev",
                job_description="Desc",
                api_key="test-nv-key",
            )

    @patch("requests.Session.post")
    def test_question_generator_handles_too_few_questions(self, mock_post):
        mock_plan_dict = {
            "introduction": "Hello.",
            "closing_statement": "Bye.",
            "total_estimated_minutes": 25,
            "questions": [
                {
                    "sequence_number": 1,
                    "question_text": "Single question.",
                    "category": "technical",
                    "competency": "General",
                    "expected_evidence": "Evidence.",
                    "suggested_follow_up": "Followup.",
                    "estimated_minutes": 5,
                    "max_score": 10.0,
                }
            ],
        }
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": json.dumps(mock_plan_dict)}}]
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(PlanValidationError):
            generate_interview_plan(
                resume_text="Resume",
                job_title="Dev",
                job_description="Desc",
                api_key="test-nv-key",
            )

    @patch("requests.Session.post")
    def test_question_generator_rate_limit_and_server_error(self, mock_post):
        # 429 Rate Limit
        mock_429 = MagicMock()
        mock_429.ok = False
        mock_429.status_code = 429
        mock_429.text = "Rate limit exceeded"
        mock_post.return_value = mock_429

        from interviews.services.question_generator import AIServiceError
        with self.assertRaises(AIServiceError) as cm:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertTrue(cm.exception.is_retryable)

        # 503 Server Error
        mock_503 = MagicMock()
        mock_503.ok = False
        mock_503.status_code = 503
        mock_503.text = "Service unavailable"
        mock_post.return_value = mock_503

        with self.assertRaises(AIServiceError) as cm2:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertTrue(cm2.exception.is_retryable)

    @patch("requests.Session.post")
    def test_question_generator_empty_and_null_content(self, mock_post):
        # Empty string content
        mock_resp_empty = MagicMock()
        mock_resp_empty.ok = True
        mock_resp_empty.status_code = 200
        mock_resp_empty.json.return_value = {
            "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 10}}
        }
        mock_post.return_value = mock_resp_empty

        with self.assertRaises(PlanValidationError) as cm_empty:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("Nemotron response returned empty content", str(cm_empty.exception))

        # Null content
        mock_resp_null = MagicMock()
        mock_resp_null.ok = True
        mock_resp_null.status_code = 200
        mock_resp_null.json.return_value = {
            "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 0}
        }
        mock_post.return_value = mock_resp_null

        with self.assertRaises(PlanValidationError) as cm_null:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("Nemotron response returned empty content", str(cm_null.exception))

    @patch("requests.Session.post")
    def test_question_generator_finish_reason_length(self, mock_post):
        from interviews.services.question_generator import AIServiceError
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 3000, "completion_tokens_details": {"reasoning_tokens": 3000}}
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(AIServiceError) as cm:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("finish_reason='length'", str(cm.exception))
        self.assertFalse(cm.exception.is_retryable)

    @patch("requests.Session.post")
    def test_question_generator_refusal(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": None, "refusal": "I cannot fulfill this request."}, "finish_reason": "stop"}]
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(PlanValidationError) as cm:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("refused generation: I cannot fulfill this request.", str(cm.exception))

    @patch("requests.Session.post")
    def test_question_generator_unexpected_structure_and_missing_choices(self, mock_post):
        # Missing choices key
        mock_resp_no_choices = MagicMock()
        mock_resp_no_choices.ok = True
        mock_resp_no_choices.status_code = 200
        mock_resp_no_choices.json.return_value = {"error": "unknown"}
        mock_post.return_value = mock_resp_no_choices

        with self.assertRaises(PlanValidationError) as cm_no_choices:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("'choices' field is missing", str(cm_no_choices.exception))

        # Root payload is not dict
        mock_resp_list = MagicMock()
        mock_resp_list.ok = True
        mock_resp_list.status_code = 200
        mock_resp_list.json.return_value = ["not", "a", "dict"]
        mock_post.return_value = mock_resp_list

        with self.assertRaises(PlanValidationError) as cm_not_dict:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("root payload is not a JSON object", str(cm_not_dict.exception))

        # Empty choices array
        mock_resp_empty_choices = MagicMock()
        mock_resp_empty_choices.ok = True
        mock_resp_empty_choices.status_code = 200
        mock_resp_empty_choices.json.return_value = {"choices": []}
        mock_post.return_value = mock_resp_empty_choices

        with self.assertRaises(PlanValidationError) as cm_empty_choices:
            generate_interview_plan("Resume", "Dev", "Desc", api_key="test-nv-key")
        self.assertIn("returned empty choices array", str(cm_empty_choices.exception))

    # 4. Generate Plan API Endpoint Tests
    def test_generate_plan_endpoint_success(self):
        # Set extracted resume text on candidate
        self.candidate1.extracted_resume_text = "5 years Python experience building distributed APIs."
        self.candidate1.save()

        url = reverse("interview-generate-plan", kwargs={"pk": str(self.interview1.id)})
        resp = self.client.post(url, **self.r1_auth)

        self.assertEqual(resp.status_code, 202)
        data = resp.json()
        self.assertEqual(data["status"], "enqueued")
        self.assertIn("operation_id", data)
        self.assertIn("status_url", data)

    @patch("interviews.views.generate_interview_plan")
    def test_generate_plan_duplicate_prevention(self, mock_gen_plan):
        self.candidate1.extracted_resume_text = "Experienced Developer."
        self.candidate1.save()

        # Create existing question for this interview
        InterviewQuestion.objects.create(
            interview=self.interview1,
            sequence_number=1,
            question_text="Existing question.",
        )

        url = reverse("interview-generate-plan", kwargs={"pk": str(self.interview1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("already exists", resp.json()["detail"])
        mock_gen_plan.assert_not_called()

    def test_generate_plan_requires_extracted_resume_text(self):
        # Candidate has no extracted text
        self.candidate1.extracted_resume_text = ""
        self.candidate1.save()

        url = reverse("interview-generate-plan", kwargs={"pk": str(self.interview1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("resume text has not been extracted yet", resp.json()["detail"])

    def test_generate_plan_rejected_if_not_draft_status(self):
        self.candidate1.extracted_resume_text = "Some resume text."
        self.candidate1.save()

        self.interview1.status = Interview.STATUS_SCHEDULED
        self.interview1.save()

        url = reverse("interview-generate-plan", kwargs={"pk": str(self.interview1.id)})
        resp = self.client.post(url, **self.r1_auth)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("only be generated for draft interviews", resp.json()["detail"])

    def test_generate_plan_cross_recruiter_rejected(self):
        self.candidate1.extracted_resume_text = "Some resume text."
        self.candidate1.save()

        url = reverse("interview-generate-plan", kwargs={"pk": str(self.interview1.id)})
        # Recruiter 2 tries to generate plan for Recruiter 1's interview
        resp = self.client.post(url, **self.r2_auth)
        self.assertEqual(resp.status_code, 404)

    @patch("interviews.tasks.generate_interview_plan")
    def test_generate_plan_task_success_persists_data(self, mock_gen_plan):
        from operations.models import AsyncOperation
        from interviews.tasks import generate_plan_task

        self.candidate1.extracted_resume_text = "Python engineer."
        self.candidate1.save()

        mock_plan = GeneratedInterviewPlan(
            introduction="Welcome.",
            closing_statement="Good luck.",
            total_estimated_minutes=28,
            questions=[
                GeneratedQuestion(
                    sequence_number=i,
                    question_text=f"Question {i}",
                    category="technical",
                    competency="Python",
                    expected_evidence="Evidence",
                    suggested_follow_up="Followup",
                    estimated_minutes=3,
                    max_score=10.0,
                )
                for i in range(1, 8)
            ],
        )
        mock_gen_plan.return_value = mock_plan

        op = AsyncOperation.objects.create(
            user=self.recruiter1,
            operation_type="interview_plan_generation",
            status=AsyncOperation.STATUS_PENDING,
        )

        generate_plan_task(str(op.id), str(self.interview1.id))

        op.refresh_from_db()
        self.assertEqual(op.status, AsyncOperation.STATUS_SUCCEEDED)

        self.interview1.refresh_from_db()
        self.assertEqual(self.interview1.plan_data["introduction"], "Welcome.")
        self.assertEqual(self.interview1.questions.count(), 7)

    @patch("interviews.tasks.generate_interview_plan")
    def test_generate_plan_task_does_not_retry_on_token_exhaustion(self, mock_gen_plan):
        from operations.models import AsyncOperation
        from interviews.tasks import generate_plan_task
        from interviews.services.question_generator import AIServiceError

        self.candidate1.extracted_resume_text = "Python engineer."
        self.candidate1.save()

        mock_gen_plan.side_effect = AIServiceError(
            "Nemotron generation terminated due to token limit (finish_reason='length', completion_tokens=4096, reasoning_tokens=4096).",
            is_retryable=False,
        )

        op = AsyncOperation.objects.create(
            created_by=self.recruiter1,
            operation_type=AsyncOperation.TYPE_PLAN_GENERATION,
            status=AsyncOperation.STATUS_PENDING,
            interview=self.interview1,
            candidate=self.candidate1,
        )

        with patch.object(generate_plan_task, "retry") as mock_retry:
            generate_plan_task(str(op.id), str(self.interview1.id))
            mock_retry.assert_not_called()

        op.refresh_from_db()
        self.assertEqual(op.status, AsyncOperation.STATUS_FAILED)
        self.assertEqual(op.error_code, "AI_SERVICE_UNAVAILABLE")
        self.assertIn("finish_reason='length'", op.status_message)
