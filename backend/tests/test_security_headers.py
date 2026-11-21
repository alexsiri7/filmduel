"""Tests for security response headers set by the add_security_headers middleware."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.main
from backend.config import Settings
from backend.main import app

client = TestClient(app)

_SETTINGS_DEFAULTS = {
    "SECRET_KEY": "test-secret-key-for-unit-tests!!",
    "TRAKT_CLIENT_ID": "",
    "TRAKT_CLIENT_SECRET": "",
    "DATABASE_URL": "postgresql+asyncpg://localhost/test",
}


def _make_settings(**overrides) -> Settings:
    return Settings(**{**_SETTINGS_DEFAULTS, **overrides})


@pytest.fixture(scope="module")
def response():
    return client.get("/health")


def test_csp_frame_ancestors(response):
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_route_without_own_csp_gets_only_global_policy(response):
    assert len(response.headers.get_list("content-security-policy")) == 1


def test_csp_base_uri(response):
    assert "base-uri 'self'" in response.headers["content-security-policy"]


def test_csp_form_action(response):
    assert "form-action 'self'" in response.headers["content-security-policy"]


def test_csp_object_src(response):
    assert "object-src 'none'" in response.headers["content-security-policy"]


def test_csp_no_unsafe_inline_style(response):
    csp = response.headers["content-security-policy"]
    assert "'unsafe-inline'" not in csp


def test_permissions_policy_present(response):
    assert "permissions-policy" in response.headers


def test_permissions_policy_disables_geolocation(response):
    assert "geolocation=()" in response.headers["permissions-policy"]


def test_coop_same_origin(response):
    assert response.headers["cross-origin-opener-policy"] == "same-origin"


def test_corp_same_origin(response):
    assert response.headers["cross-origin-resource-policy"] == "same-origin"


def test_csp_reports_violations(response):
    csp = response.headers["content-security-policy"]
    assert "report-uri /api/csp-report" in csp
    assert "report-to csp-endpoint" in csp


def test_reporting_endpoints_names_csp_endpoint(response):
    assert response.headers["reporting-endpoints"] == 'csp-endpoint="/api/csp-report"'


class TestHSTS:
    def test_hsts_present_when_https_base_url(self, monkeypatch):
        """HSTS header emitted when BASE_URL uses https://."""
        monkeypatch.setattr(
            backend.main, "settings", _make_settings(BASE_URL="https://filmduel.example.com")
        )
        r = client.get("/health")
        assert "strict-transport-security" in r.headers

    def test_hsts_present_when_secure_cookies_proxy_override(self, monkeypatch):
        """HSTS header emitted when SECURE_COOKIES=True even with http:// BASE_URL."""
        monkeypatch.setattr(
            backend.main,
            "settings",
            _make_settings(BASE_URL="http://localhost:8000", SECURE_COOKIES=True),
        )
        r = client.get("/health")
        assert "strict-transport-security" in r.headers

    def test_hsts_absent_when_http_base_url_no_override(self, monkeypatch):
        """HSTS header not emitted for plain http:// without SECURE_COOKIES override."""
        monkeypatch.setattr(
            backend.main,
            "settings",
            _make_settings(BASE_URL="http://localhost:8000"),
        )
        r = client.get("/health")
        assert "strict-transport-security" not in r.headers

    def test_hsts_absent_when_secure_cookies_false_overrides_https(self, monkeypatch):
        """HSTS header not emitted when SECURE_COOKIES=False overrides an https:// BASE_URL.

        This documents an unusual but reachable branch: an operator who explicitly sets
        SECURE_COOKIES=False on an HTTPS deployment forces cookie_secure to False, which
        also suppresses HSTS emission because the guard uses cookie_secure as its signal.
        """
        monkeypatch.setattr(
            backend.main,
            "settings",
            _make_settings(BASE_URL="https://filmduel.example.com", SECURE_COOKIES=False),
        )
        r = client.get("/health")
        assert "strict-transport-security" not in r.headers


class TestConnectSrc:
    def _csp(self, monkeypatch, **overrides) -> str:
        monkeypatch.setattr(backend.main, "settings", _make_settings(**overrides))
        return client.get("/health").headers["content-security-policy"]

    def test_names_only_the_frontend_dsn_ingest_host(self, monkeypatch):
        csp = self._csp(
            monkeypatch, VITE_SENTRY_DSN="https://pubkey@o123.ingest.us.sentry.io/456"
        )
        assert "connect-src 'self' https://o123.ingest.us.sentry.io;" in csp
        assert "*.sentry.io" not in csp
        assert "pubkey" not in csp

    def test_backend_dsn_does_not_open_connect_src(self, monkeypatch):
        csp = self._csp(
            monkeypatch,
            VITE_SENTRY_DSN="",
            SENTRY_DSN="https://pubkey@o123.ingest.us.sentry.io/456",
        )
        assert "connect-src 'self';" in csp

    def test_keeps_self_hosted_port(self, monkeypatch):
        csp = self._csp(monkeypatch, VITE_SENTRY_DSN="https://k@sentry.example.com:9000/1")
        assert "connect-src 'self' https://sentry.example.com:9000;" in csp

    @pytest.mark.parametrize(
        "dsn",
        [
            "https://host.example/1",  # no public key
            "https://key@host.example",  # no project id
            "https://key@host.example/abc",  # non-numeric project id
            "ftp://key@host.example/1",
            "https://key@host.example;frame-ancestors 'self'/1",  # directive injection
            "https://key@[notv6]/1",  # urlsplit raises
            "https://key@host.example:notaport/1",
        ],
    )
    def test_malformed_dsn_adds_no_source(self, monkeypatch, dsn):
        csp = self._csp(monkeypatch, VITE_SENTRY_DSN=dsn)
        assert "connect-src 'self';" in csp
        assert csp.count("frame-ancestors") == 1

    def test_runtime_image_carries_the_frontend_dsn(self):
        dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
        runtime_stage = dockerfile.split("\nFROM ")[2]
        assert "ENV VITE_SENTRY_DSN=${VITE_SENTRY_DSN}" in runtime_stage


class TestCacheControl:
    def test_api_response_is_no_store(self):
        r = client.get("/api/me")
        assert r.headers["cache-control"] == "no-store"

    def test_auth_response_is_no_store(self):
        r = client.get("/auth/login", follow_redirects=False)
        assert r.headers["cache-control"] == "no-store"

    def test_non_api_response_is_not_no_store(self, response):
        assert "cache-control" not in response.headers
