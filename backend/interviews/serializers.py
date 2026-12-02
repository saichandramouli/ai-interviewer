import zoneinfo
from django.utils import timezone
from rest_framework import serializers
from interviews.models import Interview, InterviewQuestion, TranscriptEntry, InterviewStatusTransitionError
from candidates.models import Candidate
from jobs.models import Job


class InterviewQuestionSerializer(serializers.ModelSerializer):
    class Meta:
        model = InterviewQuestion
        fields = [
            'id',
            'sequence_number',
            'question_text',
            'category',
            'competency',
            'expected_evidence',
            'suggested_follow_up',
            'estimated_minutes',
            'max_score',
        ]
        read_only_fields = ['id']


class TranscriptEntrySerializer(serializers.ModelSerializer):
    class Meta:
        model = TranscriptEntry
        fields = [
            'id',
            'sequence_number',
            'speaker',
            'text',
            'timestamp',
        ]
        read_only_fields = ['id']


class InterviewListSerializer(serializers.ModelSerializer):
    candidate_name = serializers.ReadOnlyField(source='candidate.full_name')
    job_title = serializers.ReadOnlyField(source='job.title')
    created_by_email = serializers.ReadOnlyField(source='created_by.email')

    class Meta:
        model = Interview
        fields = [
            'id',
            'candidate',
            'candidate_name',
            'job',
            'job_title',
            'status',
            'bot_status',
            'meetstream_bot_id',
            'initiation_type',
            'scheduled_at',
            'timezone',
            'duration_limit_seconds',
            'started_at',
            'ended_at',
            'created_by',
            'created_by_email',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class InterviewDetailSerializer(serializers.ModelSerializer):
    candidate_name = serializers.ReadOnlyField(source='candidate.full_name')
    job_title = serializers.ReadOnlyField(source='job.title')
    created_by_email = serializers.ReadOnlyField(source='created_by.email')
    candidate_profile = serializers.SerializerMethodField()
    job_profile = serializers.SerializerMethodField()
    evaluation_summary = serializers.SerializerMethodField()

    class Meta:
        model = Interview
        fields = [
            'id',
            'candidate',
            'candidate_name',
            'job',
            'job_title',
            'status',
            'bot_status',
            'meetstream_bot_id',
            'meeting_url',
            'initiation_type',
            'scheduled_at',
            'timezone',
            'duration_limit_seconds',
            'started_at',
            'ended_at',
            'provider_call_id',
            'plan_data',
            'created_by',
            'created_by_email',
            'candidate_profile',
            'job_profile',
            'evaluation_summary',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']

    def get_candidate_profile(self, obj):
        if not obj.candidate:
            return None
        return {
            'id': str(obj.candidate.id),
            'full_name': obj.candidate.full_name,
            'email': obj.candidate.email,
            'phone_number': obj.candidate.phone_number,
            'resume': obj.candidate.resume.url if obj.candidate.resume else None,
            'extracted_resume_text': obj.candidate.extracted_resume_text,
            'consent_status': obj.candidate.consent_status,
        }

    def get_job_profile(self, obj):
        if not obj.job:
            return None
        return {
            'id': str(obj.job.id),
            'title': obj.job.title,
            'description': obj.job.description,
            'required_skills': obj.job.required_skills,
            'experience_requirements': obj.job.experience_requirements,
            'is_active': obj.job.is_active,
        }

    def get_evaluation_summary(self, obj):
        if not hasattr(obj, 'evaluation'):
            return None
        ev = obj.evaluation
        return {
            'id': str(ev.id),
            'evaluation_status': ev.evaluation_status,
            'review_status': ev.review_status,
            'overall_score': ev.overall_score,
            'competency_scores': ev.competency_scores,
            'strengths': ev.strengths,
            'improvement_areas': ev.improvement_areas,
            'evidence_summary': ev.evidence_summary,
            'error_message': ev.error_message,
            'recruiter_notes': ev.recruiter_notes,
            'final_decision': ev.final_decision,
        }

    def validate(self, attrs):
        request = self.context.get('request')
        user = request.user if request else None

        # Cross-recruiter validation on create / update
        candidate = attrs.get('candidate')
        if candidate and candidate.created_by != user:
            raise serializers.ValidationError(
                {"candidate": "Candidate does not exist or belongs to another recruiter."}
            )

        job = attrs.get('job')
        if job and job.created_by != user:
            raise serializers.ValidationError(
                {"job": "Job does not exist or belongs to another recruiter."}
            )

        # Status transition validation on update
        if self.instance and 'status' in attrs:
            new_status = attrs['status']
            try:
                self.instance.validate_transition(new_status)
            except InterviewStatusTransitionError as err:
                raise serializers.ValidationError({"status": str(err)})

        # Scheduled interview validation
        initiation_type = attrs.get('initiation_type') or (self.instance.initiation_type if self.instance else Interview.INITIATION_MANUAL)
        if initiation_type == Interview.INITIATION_SCHEDULED:
            scheduled_at = attrs.get('scheduled_at') or (self.instance.scheduled_at if self.instance else None)
            if not scheduled_at:
                raise serializers.ValidationError(
                    {"scheduled_at": "scheduled_at is mandatory when initiation_type is 'scheduled'."}
                )

            # Validate timezone identifier if provided
            tz_str = attrs.get('timezone') or (self.instance.timezone if self.instance else 'UTC')
            try:
                zoneinfo.ZoneInfo(tz_str)
            except Exception:
                raise serializers.ValidationError(
                    {"timezone": f"'{tz_str}' is not a valid IANA timezone identifier."}
                )

            # Reject past scheduled dates
            now = timezone.now()
            if scheduled_at <= now:
                raise serializers.ValidationError(
                    {"scheduled_at": "Scheduled interview date and time must be in the future."}
                )

        return attrs
