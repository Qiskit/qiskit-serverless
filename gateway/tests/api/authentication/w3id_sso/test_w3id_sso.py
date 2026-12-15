"""Tests for the optional IBM w3id SSO (OIDC) backoffice authentication backend."""

import pytest
from django.contrib.auth import get_user_model

from api.authentication_oidc import W3IDSSOAuthenticationBackend, extract_email

# Access the db so users can be created/rolled back per test.
pytestmark = pytest.mark.django_db


@pytest.fixture(name="oidc_settings")
def _oidc_settings(settings):
    """Minimal OIDC settings so the backend can be instantiated in tests."""
    settings.OIDC_RP_CLIENT_ID = "test-client-id"
    settings.OIDC_RP_CLIENT_SECRET = "test-client-secret"
    settings.OIDC_OP_AUTHORIZATION_ENDPOINT = "https://test.login.w3.ibm.com/authorize"
    settings.OIDC_OP_TOKEN_ENDPOINT = "https://test.login.w3.ibm.com/token"
    settings.OIDC_OP_USER_ENDPOINT = "https://test.login.w3.ibm.com/userinfo"
    settings.OIDC_OP_JWKS_ENDPOINT = "https://test.login.w3.ibm.com/jwks"
    return settings


def test_extract_email_lowercases_common_claims():
    """The email is taken from any of the keys w3id may use, lowercased."""
    assert extract_email({"email": "Alice@IBM.com"}) == "alice@ibm.com"
    assert extract_email({"emailAddress": "Bob@ibm.com"}) == "bob@ibm.com"
    assert extract_email({"sub": "Carol@ibm.com"}) == "carol@ibm.com"
    assert extract_email({"sub": "not-an-email", "email": "dan@ibm.com"}) == "dan@ibm.com"


def test_extract_email_returns_none_when_absent():
    """No usable email claim results in None (login is rejected)."""
    assert extract_email({"sub": "12345"}) is None
    assert extract_email({}) is None


def test_create_user_keyed_by_email_without_touching_flags(oidc_settings):
    """A new user gets the lowercased email as username/email and Django defaults.

    No flag is set: the user is not staff, not superuser, and gets no permission.
    """
    backend = W3IDSSOAuthenticationBackend()

    user = backend.create_user({"email": "NewUser@ibm.com"})

    assert user.username == "newuser@ibm.com"
    assert user.email == "newuser@ibm.com"
    assert user.is_staff is False
    assert user.is_superuser is False
    assert list(user.groups.all()) == []
    assert user.get_all_permissions() == set()


def test_filter_users_by_claims_is_case_insensitive(oidc_settings):
    """An existing user stored with different casing is still matched (no duplicate)."""
    backend = W3IDSSOAuthenticationBackend()
    existing = backend.UserModel.objects.create_user(username="Alberto@ibm.com", email="Alberto@ibm.com")

    found = backend.filter_users_by_claims({"email": "alberto@ibm.com"})

    assert list(found) == [existing]


def test_filter_users_by_claims_empty_without_email(oidc_settings):
    """No email claim yields no candidate users."""
    backend = W3IDSSOAuthenticationBackend()
    assert list(backend.filter_users_by_claims({"sub": "12345"})) == []


def test_update_user_lowercases_email_without_touching_flags(oidc_settings):
    """On login, a mixed-case stored email is normalized to lowercase only."""
    backend = W3IDSSOAuthenticationBackend()
    user = backend.UserModel.objects.create_user(username="Alberto@ibm.com", email="Alberto@ibm.com")
    user.is_staff = True
    user.is_superuser = True
    user.save()

    updated = backend.update_user(user, {"email": "alberto@ibm.com"})
    updated.refresh_from_db()

    assert updated.email == "alberto@ibm.com"
    # The username and every flag are intentionally left untouched.
    assert updated.username == "Alberto@ibm.com"
    assert updated.is_staff is True
    assert updated.is_superuser is True


def test_verify_claims(oidc_settings):
    """Only claims carrying an email are accepted."""
    backend = W3IDSSOAuthenticationBackend()
    assert backend.verify_claims({"email": "ok@ibm.com"}) is True
    assert backend.verify_claims({"sub": "12345"}) is False


def test_login_view_falls_back_to_normal_login_without_config(client, settings):
    """With no id/secret configured, the SSO entry view sends users to the normal login."""
    settings.W3ID_SSO_CLIENT_ID = ""
    settings.W3ID_SSO_CLIENT_SECRET = ""

    response = client.get("/auth/login")

    assert response.status_code == 302
    assert response.url == "/backoffice/login/"


def test_login_view_falls_back_with_client_id_but_no_secret(client, settings):
    """A client id without a secret is not enough: the flow would fail on token exchange."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = ""

    response = client.get("/auth/login")

    assert response.status_code == 302
    assert response.url == "/backoffice/login/"


def test_login_view_starts_flow_when_id_and_secret_configured(client, settings):
    """With both id and secret configured, the SSO entry view redirects to the provider."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = "a-client-secret"
    settings.OIDC_RP_CLIENT_ID = "a-client-id"
    settings.OIDC_OP_AUTHORIZATION_ENDPOINT = "https://test.login.w3.ibm.com/authorize"

    response = client.get("/auth/login")

    assert response.status_code == 302
    assert response.url.startswith("https://test.login.w3.ibm.com/authorize")


def test_login_view_sends_https_redirect_uri_behind_a_tls_proxy(client, settings):
    """Behind a TLS-terminating proxy the callback url sent to w3id uses https, as registered."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = "a-client-secret"
    settings.OIDC_RP_CLIENT_ID = "a-client-id"
    settings.OIDC_OP_AUTHORIZATION_ENDPOINT = "https://test.login.w3.ibm.com/authorize"

    response = client.get("/auth/login", HTTP_HOST="gateway.example.com", HTTP_X_FORWARDED_PROTO="https")

    assert "redirect_uri=https%3A%2F%2Fgateway.example.com%2Fauth%2Fcallback" in response.url


def test_login_button_hidden_without_secret(client, settings):
    """The backoffice login page hides the SSO button unless id and secret are set."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = ""
    html = client.get("/backoffice/login/").content.decode()
    assert "Login IBM SSO" not in html


def test_login_button_shown_with_id_and_secret(client, settings):
    """The backoffice login page shows the SSO button when id and secret are set."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = "a-client-secret"
    html = client.get("/backoffice/login/").content.decode()
    assert "Login IBM SSO" in html


def test_password_form_hidden_when_sso_enabled(client, settings):
    """With SSO fully configured the login page has no username/password form, only the SSO button."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = "a-client-secret"
    html = client.get("/backoffice/login/").content.decode()
    assert 'name="username"' not in html
    assert 'name="password"' not in html
    assert 'id="login-form"' not in html
    assert "Login IBM SSO" in html


def test_password_form_shown_when_sso_disabled(client, settings):
    """Without SSO the login page keeps the username/password form."""
    settings.W3ID_SSO_CLIENT_ID = ""
    settings.W3ID_SSO_CLIENT_SECRET = ""
    html = client.get("/backoffice/login/").content.decode()
    assert 'name="username"' in html
    assert 'name="password"' in html


def test_password_form_shown_with_only_client_id(client, settings):
    """SSO that is not fully configured does not hide the password form."""
    settings.W3ID_SSO_CLIENT_ID = "a-client-id"
    settings.W3ID_SSO_CLIENT_SECRET = ""
    html = client.get("/backoffice/login/").content.decode()
    assert 'name="username"' in html
    assert 'name="password"' in html


def test_password_login_rejected_when_sso_enabled(client, settings):
    """With only the OIDC backend (SSO enabled) a valid username and password does not log in."""
    settings.AUTHENTICATION_BACKENDS = ["api.authentication_oidc.W3IDSSOAuthenticationBackend"]
    User = get_user_model()
    User.objects.create_superuser(username="admin", password="secret-pass", email="a@b.c")

    client.post("/backoffice/login/", {"username": "admin", "password": "secret-pass", "next": "/backoffice/"})

    assert "_auth_user_id" not in client.session


def test_password_login_works_with_default_backends(client):
    """Without SSO the username and password login keeps working."""
    User = get_user_model()
    User.objects.create_superuser(username="admin", password="secret-pass", email="a@b.c")

    client.post("/backoffice/login/", {"username": "admin", "password": "secret-pass", "next": "/backoffice/"})

    assert "_auth_user_id" in client.session
