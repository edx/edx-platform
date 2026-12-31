"""
Test of custom django-oauth-toolkit behavior
"""

# pylint: disable=protected-access

import datetime
import hashlib
from unittest import mock

from django.conf import settings
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from common.djangoapps.student.models import LoginFailures
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.oauth_dispatch.tests.factories import ApplicationAccessFactory, ApplicationFactory
from openedx.core.djangolib.testing.utils import skip_unless_lms

# oauth_dispatch is not in CMS' INSTALLED_APPS so these imports will error during test collection
if settings.ROOT_URLCONF == 'lms.urls':
    from oauth2_provider import models as dot_models

    from .. import adapters, models
    from ..dot_overrides.validators import EdxOAuth2Validator
    from .constants import DUMMY_REDIRECT_URL


@skip_unless_lms
class AuthenticateTestCase(TestCase):
    """
    Test that users can authenticate with either username or email
    """

    def setUp(self):
        super().setUp()
        self.TEST_PASSWORD = 'Password1234'
        self.user = UserFactory.create(
            username='darkhelmet',
            password=self.TEST_PASSWORD,
            email='darkhelmet@spaceball_one.org',
        )
        self.validator = EdxOAuth2Validator()

    def test_authenticate_with_username(self):
        user = self.validator._authenticate(username='darkhelmet', password=self.TEST_PASSWORD)
        assert self.user == user

    def test_authenticate_with_email(self):
        user = self.validator._authenticate(username='darkhelmet@spaceball_one.org', password=self.TEST_PASSWORD)
        assert self.user == user


@skip_unless_lms
class CustomValidationTestCase(TestCase):
    """
    Test custom user validation works.

    In particular, inactive users should be able to validate.
    """

    def setUp(self):
        super().setUp()
        self.TEST_PASSWORD = 'Password1234'
        self.user = UserFactory.create(
            username='darkhelmet',
            password=self.TEST_PASSWORD,
            email='darkhelmet@spaceball_one.org',
        )
        self.validator = EdxOAuth2Validator()
        self.request_factory = RequestFactory()
        self.default_scopes = list(settings.OAUTH2_DEFAULT_SCOPES.keys())

    def test_active_user_validates(self):
        assert self.user.is_active
        request = self.request_factory.get('/')
        assert self.validator.validate_user('darkhelmet', self.TEST_PASSWORD, client=None, request=request)

    def test_inactive_user_validates(self):
        self.user.is_active = False
        self.user.save()
        request = self.request_factory.get('/')
        assert self.validator.validate_user('darkhelmet', self.TEST_PASSWORD, client=None, request=request)

    def test_get_default_scopes_with_user_id(self):
        """
        Test that get_default_scopes returns the default scopes plus the user_id scope if it's available.
        """
        application_access = ApplicationAccessFactory(scopes=['user_id'])

        request = mock.Mock(grant_type='client_credentials', client=application_access.application, scopes=None)
        overriden_default_scopes = self.validator.get_default_scopes(request=request, client_id='client_id')

        self.assertEqual(overriden_default_scopes, self.default_scopes + ['user_id'])

    def test_get_default_scopes(self):
        """
        Test that get_default_scopes returns the default scopes if user_id scope is not available.
        """
        request = mock.Mock(grant_type='client_credentials', client=None, scopes=None)
        overriden_default_scopes = self.validator.get_default_scopes(request=request, client_id='client_id')

        self.assertEqual(overriden_default_scopes, self.default_scopes)


@skip_unless_lms
@override_settings(MAX_FAILED_LOGIN_ATTEMPTS_ALLOWED=3)
@mock.patch.dict(settings.FEATURES, {'ENABLE_MAX_FAILED_LOGIN_ATTEMPTS': True})
class PasswordGrantLockoutTestCase(TestCase):
    """
    Test that the password grant enforces the same account lockout as the login view.
    """

    TEST_PASSWORD = 'Password1234'

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(
            username='darkhelmet',
            password=self.TEST_PASSWORD,
            email='darkhelmet@example.com',
        )
        self.validator = EdxOAuth2Validator()

    def _validate(self, username='darkhelmet', password=TEST_PASSWORD, request=None, client=None):
        """
        Run validate_user the way oauthlib does for a password grant.
        """
        request = request or RequestFactory().get('/')
        return self.validator.validate_user(username, password, client=client, request=request)

    def _fail(self, times, username='darkhelmet'):
        """
        Make the given number of attempts with a wrong password.
        """
        for _ in range(times):
            assert not self._validate(username=username, password='wrong')

    def _failure_count(self, user=None):
        """
        Return the recorded number of failures, or None if there is no record.
        """
        record = LoginFailures.objects.filter(user=user or self.user).first()
        return record.failure_count if record else None

    def _expire_lockout(self):
        """
        Move the end of the user's lockout into the past.
        """
        LoginFailures.objects.filter(user=self.user).update(
            lockout_until=timezone.now() - datetime.timedelta(seconds=1)
        )

    def test_success_sets_user_on_request(self):
        for username in (self.user.username, self.user.email):
            request = RequestFactory().get('/')
            assert self._validate(username=username, request=request)
            assert request.user == self.user
        assert self._failure_count() is None

    def test_failure_does_not_set_user_on_request(self):
        request = RequestFactory().get('/')
        assert not self._validate(password='wrong', request=request)
        assert not hasattr(request, 'user')

    def test_not_locked_below_threshold(self):
        self._fail(2)
        assert self._failure_count() == 2
        assert not LoginFailures.is_user_locked_out(self.user)
        assert self._validate()

    def test_username_and_email_share_one_counter(self):
        self._fail(1, username=self.user.username)
        # Authenticating by email makes two attempts internally, but must count as one failure.
        self._fail(1, username=self.user.email)
        assert self._failure_count() == 2
        self._fail(1, username=self.user.username)
        assert LoginFailures.is_user_locked_out(self.user)

    def test_locked_user_rejected_with_correct_password(self):
        self._fail(3)
        request = RequestFactory().get('/')
        assert not self._validate(username=self.user.username, request=request)
        assert not self._validate(username=self.user.email, request=request)
        assert not hasattr(request, 'user')

    def test_password_is_not_checked_while_locked(self):
        self._fail(3)
        with mock.patch.object(self.validator, '_authenticate') as mock_authenticate:
            assert not self._validate()
        mock_authenticate.assert_not_called()

    def test_attempts_while_locked_do_not_extend_lockout(self):
        self._fail(3)
        lockout_until = LoginFailures.objects.get(user=self.user).lockout_until
        self._fail(2)
        assert self._failure_count() == 3
        assert LoginFailures.objects.get(user=self.user).lockout_until == lockout_until

    def test_success_clears_failures(self):
        self._fail(2)
        assert self._validate()
        assert self._failure_count() is None
        # The user gets the full number of attempts again.
        self._fail(2)
        assert self._validate()

    def test_success_after_lockout_expires(self):
        self._fail(3)
        self._expire_lockout()
        assert self._validate()
        assert self._failure_count() is None

    def test_failure_after_lockout_expires_locks_again(self):
        self._fail(3)
        self._expire_lockout()
        self._fail(1)
        assert LoginFailures.is_user_locked_out(self.user)
        assert not self._validate()

    def test_other_users_are_unaffected(self):
        UserFactory.create(username='lonestarr', password=self.TEST_PASSWORD)
        self._fail(3)
        assert self._validate(username='lonestarr')

    def test_unknown_user_is_not_recorded(self):
        self._fail(4, username='nobody')
        self._fail(4, username='nobody@example.com')
        assert not LoginFailures.objects.exists()

    def test_username_matching_another_users_email(self):
        """
        A user whose username is the victim's email can't be used to avoid the victim's lockout.
        """
        attacker = UserFactory.create(
            username=self.user.email, email='attacker@example.com', password='Attacker1234',
        )
        self._fail(2, username=self.user.email)
        assert self._failure_count() == 2
        assert self._failure_count(attacker) == 2

        # Logging in resets the attacker's own counter, but not the victim's.
        request = RequestFactory().get('/')
        assert self._validate(username=self.user.email, password='Attacker1234', request=request)
        assert request.user == attacker
        assert self._failure_count(attacker) is None
        assert self._failure_count() == 2

        self._fail(1, username=self.user.email)
        assert LoginFailures.is_user_locked_out(self.user)
        assert not self._validate(username=self.user.email)
        assert not self._validate(username=self.user.username)

    def test_inactive_user_can_be_locked_out(self):
        self.user.is_active = False
        self.user.save()
        self._fail(2)
        assert self._validate()
        self._fail(3)
        assert not self._validate()

    def test_user_with_unusable_password(self):
        self.user.set_unusable_password()
        self.user.save()
        assert not self._validate()
        assert self._failure_count() == 1

    def test_password_is_normalized(self):
        # Full-width "P" is normalized (NFKC) to an ASCII "P".
        assert self._validate(password='\uff30assword1234')
        assert self._failure_count() is None

    def test_lockout_is_audited_without_pii(self):
        self._fail(3)
        with self.assertLogs('audit', level='WARNING') as logs:
            assert not self._validate(username=self.user.email)
        assert len(logs.output) == 1
        assert f'user.id {self.user.id} is locked out' in logs.output[0]
        assert self.user.email not in logs.output[0]
        assert self.user.username not in logs.output[0]
        assert self.TEST_PASSWORD not in logs.output[0]

    def test_client_with_password_grant_is_accepted(self):
        client = ApplicationFactory(authorization_grant_type=dot_models.Application.GRANT_PASSWORD)
        assert self._validate(client=client)

    def test_client_without_password_grant_is_rejected(self):
        """
        The client is rejected before the password is checked, whatever its grant type is.
        """
        self._fail(2)
        other_grant_types = {
            grant_type for grant_type, _ in dot_models.Application.GRANT_TYPES
        } - {dot_models.Application.GRANT_PASSWORD}
        assert other_grant_types
        for grant_type in other_grant_types:
            client = ApplicationFactory(authorization_grant_type=grant_type)
            request = RequestFactory().get('/')
            with mock.patch.object(self.validator, '_authenticate') as mock_authenticate:
                assert not self._validate(client=client, request=request)
            mock_authenticate.assert_not_called()
            assert not hasattr(request, 'user')
        assert self._failure_count() == 2

    def test_each_failure_is_audited_without_pii(self):
        for lockout_enabled in (True, False):
            with mock.patch.dict(settings.FEATURES, {'ENABLE_MAX_FAILED_LOGIN_ATTEMPTS': lockout_enabled}):
                with self.assertLogs('audit', level='WARNING') as logs:
                    self._fail(2, username=self.user.email)
            assert len(logs.output) == 2
            for line in logs.output:
                assert f'password for user.id {self.user.id} is invalid' in line
                assert self.user.email not in line
                assert self.user.username not in line

    def test_unknown_user_is_audited_without_pii(self):
        with self.assertLogs('audit', level='WARNING') as logs:
            self._fail(1, username='nobody@example.com')
        assert len(logs.output) == 1
        # The same digest as the login view logs, so that attempts can be correlated.
        assert hashlib.shake_128(b'nobody@example.com').hexdigest(16) in logs.output[0]
        assert 'nobody' not in logs.output[0]

    def test_success_is_not_audited_as_failure(self):
        with self.assertNoLogs('audit', level='WARNING'):
            assert self._validate()

    def test_feature_disabled(self):
        self._fail(3)
        with mock.patch.dict(settings.FEATURES, {'ENABLE_MAX_FAILED_LOGIN_ATTEMPTS': False}):
            self._fail(1)
            assert self._validate()
        # The existing record is neither used nor changed.
        assert self._failure_count() == 3


@skip_unless_lms
class CustomAuthorizationViewTestCase(TestCase):
    """
    Test custom authorization view works.

    In particular, users should not be re-prompted to approve
    an application even if the access token is expired.
    (This is a temporary override until Auth Scopes is implemented.)
    """

    def setUp(self):
        super().setUp()
        self.TEST_PASSWORD = 'Password1234'
        self.dot_adapter = adapters.DOTAdapter()
        self.user = UserFactory(password=self.TEST_PASSWORD)
        self.client.login(username=self.user.username, password=self.TEST_PASSWORD)

        self.restricted_dot_app = self._create_restricted_app()
        self._create_expired_token(self.restricted_dot_app)

    def _create_restricted_app(self):  # lint-amnesty, pylint: disable=missing-function-docstring
        restricted_app = self.dot_adapter.create_confidential_client(
            name='test restricted dot application',
            user=self.user,
            redirect_uri=DUMMY_REDIRECT_URL,
            client_id='dot-restricted-app-client-id',
        )
        models.RestrictedApplication.objects.create(application=restricted_app)
        return restricted_app

    def _create_expired_token(self, application):
        date_in_the_past = timezone.now() + datetime.timedelta(days=-100)
        dot_models.AccessToken.objects.create(
            user=self.user,
            token='1234567890',
            application=application,
            expires=date_in_the_past,
            scope='profile',
        )

    def _get_authorize(self, scope):
        authorize_url = '/oauth2/authorize/'
        return self.client.get(
            authorize_url,
            {
                'client_id': self.restricted_dot_app.client_id,
                'response_type': 'code',
                'state': 'random_state_string',
                'redirect_uri': DUMMY_REDIRECT_URL,
                'scope': scope,
            },
        )

    def test_no_reprompting(self):
        response = self._get_authorize(scope='profile')
        assert response.status_code == 302
        assert response.url.startswith(DUMMY_REDIRECT_URL)

    def test_prompting_with_new_scope(self):
        response = self._get_authorize(scope='email')
        assert response.status_code == 200
        self.assertContains(response, settings.OAUTH2_PROVIDER['SCOPES']['email'])
        self.assertNotContains(response, settings.OAUTH2_PROVIDER['SCOPES']['profile'])
