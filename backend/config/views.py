import mimetypes
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.http import FileResponse, Http404
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


_EXPLICIT_MIME_TYPES = {
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".wasm": "application/wasm",
    ".onnx": "application/octet-stream",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".html": "text/html",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


def _get_frontend_dist_dir() -> Path:
    configured = getattr(settings, "FRONTEND_DIST_DIR", None)
    if configured:
        return Path(configured).resolve()
    return (Path(settings.BASE_DIR).parent / "frontend" / "dist").resolve()


def _resolve_safe_file(base_dir: Path, rel_path: str) -> Path:
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise Http404("Asset not found.")
    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise Http404("Asset not found.")
    candidate = (base_dir / Path(*parts)).resolve()
    try:
        is_inside = candidate.is_relative_to(base_dir.resolve())
    except AttributeError:
        is_inside = str(candidate).startswith(str(base_dir.resolve()))
    if not is_inside or not candidate.is_file():
        raise Http404("Asset not found.")
    return candidate


def _guess_content_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in _EXPLICIT_MIME_TYPES:
        return _EXPLICIT_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def serve_frontend_asset(request, path: str):
    """Serves hashed Vite build assets from frontend/dist/assets/ with path-traversal protection."""
    assets_dir = _get_frontend_dist_dir() / "assets"
    target = _resolve_safe_file(assets_dir, path)
    response = FileResponse(target.open("rb"), content_type=_guess_content_type(target))
    response["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


def serve_frontend_vad_asset(request, path: str):
    """Serves Silero VAD and ONNX Runtime assets from frontend/dist/vad/ with explicit MIME types."""
    vad_dir = _get_frontend_dist_dir() / "vad"
    target = _resolve_safe_file(vad_dir, path)
    response = FileResponse(target.open("rb"), content_type=_guess_content_type(target))
    response["Cache-Control"] = "public, max-age=86400"
    return response


def serve_frontend_root_file(request, filename: str):
    """Serves explicitly allowlisted root files (e.g. vite.svg) from frontend/dist/."""
    dist_dir = _get_frontend_dist_dir()
    target = _resolve_safe_file(dist_dir, filename)
    response = FileResponse(target.open("rb"), content_type=_guess_content_type(target))
    response["Cache-Control"] = "public, max-age=3600"
    return response


def serve_frontend_spa(request):
    """Serves frontend/dist/index.html for explicit SPA routes with no-cache headers."""
    dist_dir = _get_frontend_dist_dir()
    index_path = _resolve_safe_file(dist_dir, "index.html")
    response = FileResponse(index_path.open("rb"), content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


class HealthCheckView(APIView):
    """
    Lightweight health check endpoint performing database connectivity verification.
    Returns HTTP 200 if healthy, HTTP 503 if database check fails.
    Sensitive details and stack traces are excluded.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        db_healthy = False
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1;")
                row = cursor.fetchone()
                if row and row[0] == 1:
                    db_healthy = True
        except Exception:
            db_healthy = False

        if db_healthy:
            return Response(
                {
                    "status": "healthy",
                    "database": "connected",
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "status": "unhealthy",
                "database": "disconnected",
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
