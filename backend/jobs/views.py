from rest_framework import viewsets, permissions, status, filters
from rest_framework.response import Response
from accounts.permissions import IsRecruiterUser, IsAdminUser
from jobs.models import Job
from jobs.serializers import JobSerializer


class JobViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated, IsRecruiterUser]
    serializer_class = JobSerializer

    def get_queryset(self):
        return Job.objects.filter(created_by=self.request.user)

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        job = self.get_object()
        if job.interviews.exists():
            return Response(
                {"detail": "Cannot delete job with associated interviews. Mark it inactive instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)


class AdminJobViewSet(viewsets.ModelViewSet):
    """
    Dedicated Admin-only endpoint for full CRUD, searching, filtering,
    sorting, and paginating all job postings across the platform.
    Strictly restricted to Admin users (is_staff or is_superuser).
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]
    serializer_class = JobSerializer
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['title', 'description', 'experience_requirements']
    ordering_fields = ['created_at', 'updated_at', 'title', 'is_active']
    ordering = ['-created_at']

    def get_queryset(self):
        qs = Job.objects.all().select_related('created_by').prefetch_related('interviews')
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            if is_active.lower() in ['true', '1']:
                qs = qs.filter(is_active=True)
            elif is_active.lower() in ['false', '0']:
                qs = qs.filter(is_active=False)
        skill = self.request.query_params.get('skill')
        if skill:
            qs = qs.filter(required_skills__icontains=skill.strip())
        return qs

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        job = self.get_object()
        # Enforce historical safety check: prevent deletion if job is referenced in interviews
        if job.interviews.exists():
            return Response(
                {
                    "detail": f"Cannot delete job '{job.title}' because it has "
                              f"{job.interviews.count()} associated interview record(s). "
                              f"To withdraw this job without breaking interview history, toggle status to Inactive."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

