"""
Use the 'Dummy' auth provider for generic integration tests of third_party_auth.
"""
from unittest.mock import patch

import ddt
from django.contrib.auth import get_user_model
from django.urls import reverse
from social_django.models import UserSocialAuth

from common.djangoapps.third_party_auth.tests import testutil
from common.djangoapps.third_party_auth.tests.utils import skip_unless_thirdpartyauth
from openedx.core.djangoapps.user_authn.views import register
from openedx.core.djangolib.testing.utils import skip_unless_lms
from .base import IntegrationTestMixin


@skip_unless_thirdpartyauth()
class GenericIntegrationTest(IntegrationTestMixin, testutil.TestCase):
    """
    Basic integration tests of third_party_auth using Dummy provider
    """
    PROVIDER_ID = "oa2-dummy"
    PROVIDER_NAME = "Dummy"
    PROVIDER_BACKEND = "dummy"

    USER_EMAIL = "adama@fleet.colonies.gov"
    USER_NAME = "William Adama"
    USER_USERNAME = "Galactica1"

    def setUp(self):
        super().setUp()
        self.configure_dummy_provider(enabled=True, visible=True)

    def do_provider_login(self, provider_redirect_url):
        """
        Mock logging in to the Dummy provider
        """
        # For the Dummy provider, the provider redirect URL is self.complete_url
        assert provider_redirect_url == (self.url_prefix + self.complete_url)
        return self.client.get(provider_redirect_url)


@ddt.ddt
@skip_unless_lms
@skip_unless_thirdpartyauth()
class SingleRegistrationPerPipelineTest(testutil.TestCase):
    """
    Test that each running pipeline can be used for one registration.
    """
    ENABLED_CACHES = ['default']

    def setUp(self):
        super().setUp()
        self.configure_dummy_provider(enabled=True, visible=True)
        self.url = reverse('user_api_registration')

    def _sign_in_with_provider(self):
        """Start a pipeline that waits for the user to register."""
        self.client.get(reverse('social:begin', args=['dummy']), {'auth_entry': 'register'})
        response = self.client.get(reverse('social:complete', args=['dummy']))
        assert response['Location'] == reverse('register_user')

    def _register(self, username, **extra):
        """Submit the registration form."""
        return self.client.post(self.url, {
            'email': f'{username}@example.com', 'name': 'Test Name', 'username': username, 'honor_code': 'true', **extra
        })

    def _assert_session_expired(self, response):
        """Check for the error of a pipeline that can't be used."""
        assert response.status_code == 400
        assert response.json()['error_code'] == 'tpa-session-expired'
        assert response.json()['session_expired'][0]['user_message'] == 'Registration using Dummy has timed out.'

    def _usernames(self):
        """Return the usernames of the accounts created by the test."""
        return set(get_user_model().objects.filter(email__endswith='@example.com').values_list('username', flat=True))

    def test_second_registration_rejected_and_first_can_be_linked(self):
        self._sign_in_with_provider()

        assert self._register('first').status_code == 200
        self._assert_session_expired(self._register('second'))
        assert self._usernames() == {'first'}

        response = self.client.get(reverse('social:complete', args=['dummy']))
        assert response.status_code == 302
        assert UserSocialAuth.objects.get().user.username == 'first'

        # Resuming the pipeline stores a new token in the session. It doesn't allow another registration.
        self._assert_session_expired(self._register('third'))
        assert self._usernames() == {'first'}

    def test_new_sign_in_allows_new_registration(self):
        self._sign_in_with_provider()
        assert self._register('first').status_code == 200

        self.client.logout()
        self._sign_in_with_provider()
        assert self._register('second').status_code == 200

    def test_retry_after_validation_error(self):
        self._sign_in_with_provider()

        response = self._register('first', name='')
        assert response.status_code == 400
        assert 'name' in response.json()
        assert self._register('first').status_code == 200

    def test_retry_after_failed_account_creation(self):
        self._sign_in_with_provider()

        with patch.object(register, 'authenticate_new_user', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self._register('first')
        assert self._usernames() == set()
        assert self._register('first').status_code == 200

    @ddt.data(False, True)
    def test_parallel_registration_rejected(self, resume_pipeline):
        self._sign_in_with_provider()
        create_account = register.do_create_account
        parallel_responses = []

        def create_account_during_other_request(*args, **kwargs):
            """Submit another registration while the first one is being processed."""
            if not parallel_responses:
                parallel_responses.append(None)
                if resume_pipeline:
                    self.client.get(reverse('social:complete', args=['dummy']))
                parallel_responses[0] = self._register('second')
            return create_account(*args, **kwargs)

        with patch.object(register, 'do_create_account', side_effect=create_account_during_other_request):
            response = self._register('first')

        assert response.status_code == 200
        self._assert_session_expired(parallel_responses[0])
        assert self._usernames() == {'first'}

    def test_password_registration_not_limited(self):
        for username in ('first', 'second'):
            assert self._register(username, password='Password1234').status_code == 200
        assert self._usernames() == {'first', 'second'}
