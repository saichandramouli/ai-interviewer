from django.contrib import admin
from django.urls import path, include, re_path
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView,
)
from config.views import (
    HealthCheckView,
    serve_frontend_asset,
    serve_frontend_vad_asset,
    serve_frontend_root_file,
    serve_frontend_spa,
)
from candidates.views import CandidateViewSet, AdminCandidateViewSet
from jobs.views import JobViewSet, AdminJobViewSet
from interviews.views import InterviewViewSet, AdminInterviewViewSet
from operations.views import AsyncOperationViewSet
from accounts.views import (
    CurrentUserView,
    AdminUserManagementViewSet,
    AdminInvitationViewSet,
    ValidateInvitationView,
    RegisterWithInvitationView,
)
from interviews.candidate_views import (
    CandidateSessionView,
    CandidateConsentView,
    CandidateStartInterviewView,
    CandidateSubmitTurnView,
    CandidateSynthesizeSpeechView,
)
from interviews.webhook_views import (
    MeetStreamLiveTranscriptWebhookView,
    MeetStreamLifecycleWebhookView,
)

router = DefaultRouter()
router.register(r'candidates', CandidateViewSet, basename='candidate')
router.register(r'jobs', JobViewSet, basename='job')
router.register(r'interviews', InterviewViewSet, basename='interview')
router.register(r'operations', AsyncOperationViewSet, basename='operation')
router.register(r'admin/users', AdminUserManagementViewSet, basename='admin-user')
router.register(r'admin/invitations', AdminInvitationViewSet, basename='admin-invitation')
router.register(r'admin/candidates', AdminCandidateViewSet, basename='admin-candidate')
router.register(r'admin/jobs', AdminJobViewSet, basename='admin-job')
router.register(r'admin/interviews', AdminInterviewViewSet, basename='admin-interview')

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/v1/health/', HealthCheckView.as_view(), name='health-check'),

    # JWT Authentication Endpoints
    path('api/v1/auth/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/v1/auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/v1/auth/token/verify/', TokenVerifyView.as_view(), name='token_verify'),
    path('api/v1/auth/me/', CurrentUserView.as_view(), name='auth_current_user'),

    # Invitation & Registration Endpoints
    path('api/v1/auth/invitations/validate/', ValidateInvitationView.as_view(), name='auth_validate_invitation'),
    path('api/v1/auth/register/', RegisterWithInvitationView.as_view(), name='auth_register'),

    # Candidate Voice Interview Endpoints (Token-Authenticated)
    path('api/v1/candidate/session/', CandidateSessionView.as_view(), name='candidate-session'),
    path('api/v1/candidate/consent/', CandidateConsentView.as_view(), name='candidate-consent'),
    path('api/v1/candidate/start/', CandidateStartInterviewView.as_view(), name='candidate-start'),
    path('api/v1/candidate/submit-turn/', CandidateSubmitTurnView.as_view(), name='candidate-submit-turn'),
    path('api/v1/candidate/synthesize-speech/', CandidateSynthesizeSpeechView.as_view(), name='candidate-synthesize-speech'),

    # MeetStream Native Live Transcription Webhook
    path(
        'api/v1/interviews/meetstream/transcript/<uuid:interview_id>/<str:token>/',
        MeetStreamLiveTranscriptWebhookView.as_view(),
        name='meetstream-live-transcript'
    ),
    # MeetStream Lifecycle Webhook
    path(
        'api/v1/interviews/meetstream/events/<uuid:interview_id>/<str:token>/',
        MeetStreamLifecycleWebhookView.as_view(),
        name='meetstream-lifecycle-events'
    ),

    # Core Resource Endpoints
    path('api/v1/', include(router.urls)),
]

from django.conf import settings
from django.conf.urls.static import static

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

# Explicit React SPA & asset routes (mounted after all API, webhook, admin, and media routes)
urlpatterns += [
    re_path(r'^assets/(?P<path>.+)$', serve_frontend_asset, name='frontend-assets'),
    re_path(r'^vad/(?P<path>.+)$', serve_frontend_vad_asset, name='frontend-vad-assets'),
    path('vite.svg', serve_frontend_root_file, {'filename': 'vite.svg'}, name='frontend-vite-svg'),
    re_path(r'^interview/session/?$', serve_frontend_spa, name='frontend-candidate-session'),
]

