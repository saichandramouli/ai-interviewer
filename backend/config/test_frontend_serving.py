from pathlib import Path
from copy import copy

import pytest
from django.template.context import BaseContext
from django.test import override_settings
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db


def _safe_context_copy(self):
    duplicate = self.__class__.__new__(self.__class__)
    duplicate.__dict__.update(self.__dict__)
    duplicate.dicts = self.dicts[:]
    return duplicate


def _build_temp_dist(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        '<!doctype html><html><head><script type="module" src="/assets/app-123.js"></script>'
        '<link rel="stylesheet" href="/assets/app-123.css"></head><body><div id="root"></div></body></html>',
        encoding="utf-8",
    )
    (dist_dir / "vite.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    (assets_dir / "app-123.js").write_text("console.log('ok');", encoding="utf-8")
    (assets_dir / "app-123.css").write_text("body { margin: 0; }", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    return dist_dir


def test_spa_route_and_query_params_served_with_no_cache(tmp_path):
    dist_dir = _build_temp_dist(tmp_path)
    client = APIClient()

    with override_settings(FRONTEND_DIST_DIR=dist_dir):
        resp_plain = client.get("/interview/session")
        assert resp_plain.status_code == 200
        assert "text/html" in resp_plain["Content-Type"]
        assert "no-cache" in resp_plain["Cache-Control"]
        assert b'<div id="root"></div>' in b"".join(resp_plain.streaming_content)

        resp_token = client.get("/interview/session?token=sample_token_123")
        assert resp_token.status_code == 200
        assert "text/html" in resp_token["Content-Type"]
        assert b'<div id="root"></div>' in b"".join(resp_token.streaming_content)


def test_frontend_assets_mime_types_cache_and_vite_svg(tmp_path):
    dist_dir = _build_temp_dist(tmp_path)
    client = APIClient()

    with override_settings(FRONTEND_DIST_DIR=dist_dir):
        js_resp = client.get("/assets/app-123.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp["Content-Type"]
        assert "immutable" in js_resp["Cache-Control"]

        css_resp = client.get("/assets/app-123.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp["Content-Type"]
        assert "immutable" in css_resp["Cache-Control"]

        svg_resp = client.get("/vite.svg")
        assert svg_resp.status_code == 200
        assert "image/svg+xml" in svg_resp["Content-Type"]


def test_missing_assets_and_path_traversal_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(BaseContext, "__copy__", _safe_context_copy)
    dist_dir = _build_temp_dist(tmp_path)
    client = APIClient()

    with override_settings(FRONTEND_DIST_DIR=dist_dir):
        assert client.get("/assets/missing-file.js").status_code == 404
        assert client.get("/assets/../secret.txt").status_code == 404
        assert client.get("/assets/../../secret.txt").status_code == 404
        assert client.get("/assets/..%2Fsecret.txt").status_code == 404
        assert client.get("/assets/..\\secret.txt").status_code == 404


def test_backend_api_health_unknown_api_and_admin_precedence(tmp_path, monkeypatch):
    monkeypatch.setattr(BaseContext, "__copy__", _safe_context_copy)
    dist_dir = _build_temp_dist(tmp_path)
    client = APIClient()

    with override_settings(FRONTEND_DIST_DIR=dist_dir):
        health_resp = client.get("/api/v1/health/")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "healthy"

        unknown_api = client.get("/api/v1/does-not-exist-anywhere/")
        assert unknown_api.status_code == 404
        assert b'<div id="root"></div>' not in unknown_api.content

        admin_resp = client.get("/admin/")
        assert admin_resp.status_code in (200, 302)
        if admin_resp.status_code == 302:
            assert "/admin/login/" in admin_resp["Location"]


def test_real_frontend_dist_build_serves_index_and_assets():
    client = APIClient()
    resp = client.get("/interview/session?token=dummy")
    assert resp.status_code == 200
    body = b"".join(resp.streaming_content).decode("utf-8")
    assert '<div id="root"></div>' in body
