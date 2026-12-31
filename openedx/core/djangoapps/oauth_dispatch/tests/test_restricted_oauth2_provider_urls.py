"""
Tests for the restricted django-oauth-toolkit urlconf mounted at ``/_o/``.

See GHSA-877g-9m6g-mqrf: the toolkit's self-service application-management views
must not be exposed to ordinary authenticated users.
"""
from unittest import mock

import pytest
from django.conf import settings
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from freezegun import freeze_time
from oauth2_provider import urls as dot_urls
from oauth2_provider.models import Application

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.tests.factories import AccessTokenFactory, ApplicationFactory
from openedx.core.djangolib.testing.utils import skip_unless_lms

if settings.ROOT_URLCONF == 'lms.urls':
    from openedx.core.djangoapps.oauth_dispatch import restricted_oauth2_provider_urls as restricted_urls

MANAGEMENT_UI_URLCONF = "openedx.core.djangoapps.oauth_dispatch.tests.management_ui_urls"
TEST_PASSWORD = "test_password_123"

MANAGEMENT_NAMES = {
    "list", "register", "detail", "delete", "update",
    "authorized-token-list", "authorized-token-delete",
}


@skip_unless_lms
class RestrictedOAuth2ProviderURLsTest(TestCase):
    """
    The management views are omitted by default and only mounted, staff-gated,
    when ENABLE_OAUTH2_PROVIDER_MANAGEMENT_UI is enabled.
    """

    def test_protocol_and_oidc_endpoints_are_mounted(self):
        # Protocol and OIDC endpoints always resolve, so reverse() keeps working.
        assert reverse("oauth2_provider:authorize") == "/_o/authorize/"
        assert reverse("oauth2_provider:token") == "/_o/token/"
        assert reverse("oauth2_provider:oidc-connect-discovery-info")

    def test_management_views_are_not_exposed_by_default(self):
        # Not merely access-denied: the routes do not exist at all, for anyone.
        assert self.client.get("/_o/applications/register/").status_code == 404
        assert self.client.get("/_o/applications/").status_code == 404
        with pytest.raises(NoReverseMatch):
            reverse("oauth2_provider:register")

    def test_builder_omits_management_group_when_flag_off(self):
        patterns = restricted_urls._build_urlpatterns()  # pylint: disable=protected-access
        names = {pattern.name for pattern in patterns}
        assert "authorize" in names
        assert "oidc-connect-discovery-info" in names
        assert not (names & MANAGEMENT_NAMES)

    @override_settings(ENABLE_OAUTH2_PROVIDER_MANAGEMENT_UI=True)
    def test_builder_mounts_management_group_when_flag_on(self):
        patterns = restricted_urls._build_urlpatterns()  # pylint: disable=protected-access
        names = {pattern.name for pattern in patterns}
        assert "authorize" in names
        assert MANAGEMENT_NAMES <= names

    def test_staff_only_wraps_a_management_view(self):
        # Unit check: the staff_member_required wrapper redirects a non-staff user.
        wrapped = restricted_urls._staff_only(dot_urls.management_urlpatterns)  # pylint: disable=protected-access
        register = {pattern.name: pattern for pattern in wrapped}["register"]
        request = RequestFactory().get("/_o/applications/register/")
        request.user = UserFactory(is_staff=False)
        response = register.callback(request)
        # staff_member_required redirects non-staff users to the admin login page.
        assert response.status_code == 302
        assert "/login" in response.url

    @override_settings(ROOT_URLCONF=MANAGEMENT_UI_URLCONF)
    def test_every_management_view_requires_staff_when_mounted(self):
        # With the management views mounted, loop over all of them: a non-staff
        # user is redirected and a staff user reaches the view. This would catch a
        # management view that ended up mounted without the staff check.
        staff = UserFactory(is_staff=True, password=TEST_PASSWORD)
        learner = UserFactory(is_staff=False, password=TEST_PASSWORD)
        application = ApplicationFactory(user=staff)
        token = AccessTokenFactory(user=staff, application=application)
        pk_for = {
            "detail": application.pk,
            "update": application.pk,
            "delete": application.pk,
            "authorized-token-delete": token.pk,
        }
        for name in MANAGEMENT_NAMES:
            kwargs = {"pk": pk_for[name]} if name in pk_for else {}
            url = reverse(f"oauth2_provider:{name}", kwargs=kwargs)

            self.client.login(username=learner.username, password=TEST_PASSWORD)
            assert self.client.get(url).status_code == 302, f"{name} not staff-gated for a non-staff user"

            self.client.login(username=staff.username, password=TEST_PASSWORD)
            assert self.client.get(url).status_code == 200, f"{name} did not render for a staff user"


@skip_unless_lms
class TokenEndpointTest(TestCase):
    """
    ``/_o/token/`` behaves like ``/oauth2/access_token``, including its rate limit.
    """

    def setUp(self):
        super().setUp()
        self.user = UserFactory(password=TEST_PASSWORD)
        self.application = ApplicationFactory(
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_PASSWORD,
        )

    def _password_grant(self, url, **overrides):
        """
        Request a token with the password grant, using valid credentials unless overridden.
        """
        return self.client.post(url, {
            "grant_type": "password",
            "client_id": self.application.client_id,
            "username": self.user.username,
            "password": TEST_PASSWORD,
            **overrides,
        })

    def test_token_is_issued(self):
        response = self._password_grant(reverse("oauth2_provider:token"))
        assert response.status_code == 200
        assert "access_token" in response.json()

    def test_jwt_is_issued(self):
        response = self._password_grant(reverse("oauth2_provider:token"), token_type="jwt")
        assert response.status_code == 200
        assert response.json()["token_type"] == "JWT"

    def test_csrf_token_is_not_required(self):
        self.client = Client(enforce_csrf_checks=True)
        assert self._password_grant(reverse("oauth2_provider:token")).status_code == 200

    @override_settings(MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED=3)
    @mock.patch.dict(settings.FEATURES, {"ENABLE_MAX_FAILED_LOGIN_ATTEMPTS": True})
    def test_lockout_applies(self):
        token_url = reverse("oauth2_provider:token")
        for _ in range(3):
            assert self._password_grant(token_url, password="wrong").status_code == 400
        response = self._password_grant(token_url)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"

    # The test settings use DummyCache, which never triggers the limiter. Time is frozen so that
    # the requests can't fall into two rate limit windows.
    @override_settings(CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "oauth_token_rate_limit",
        },
    })
    @freeze_time("2026-01-01 12:00:00")
    def test_rate_limit_is_shared_with_access_token_endpoint(self):
        cache.clear()
        self.addCleanup(cache.clear)
        token_url = reverse("oauth2_provider:token")

        # RATELIMIT_RATE is 2/m in the test settings. A different username each time
        # means that account lockout can't be what blocks the requests.
        for number in range(2):
            assert self._password_grant(token_url, username=f"nobody{number}").status_code == 400
        assert self._password_grant(token_url, username="nobody2").status_code == 429
        # Even valid credentials are refused, and switching routes gives no extra attempts.
        assert self._password_grant(token_url).status_code == 429
        assert self._password_grant(reverse("access_token")).status_code == 429
