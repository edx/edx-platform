"""
Tests for blocking disposable email domains during registration, password reset and email changes.
"""

from unittest.mock import patch

import ddt
import pytest
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.test.utils import override_settings
from django.urls import reverse
from edx_toggles.toggles.testutils import override_waffle_switch
from waffle.testutils import override_switch

from common.djangoapps.student.models import (
    AccountRecovery,
    PendingEmailChange,
    PendingSecondaryEmailChange,
    User,
)
from common.djangoapps.student.tests.factories import TEST_PASSWORD, UserFactory
from openedx.core.djangoapps.ace_common.tests.mixins import EmailTemplateTagMixin
from openedx.core.djangoapps.user_api.accounts.api import update_account_settings
from openedx.core.djangoapps.user_api.accounts.utils import ENABLE_SECONDARY_EMAIL_FEATURE_SWITCH
from openedx.core.djangoapps.user_api.errors import AccountValidationError
from openedx.core.djangoapps.user_authn.config.waffle import BLOCK_DISPOSABLE_EMAILS
from openedx.core.djangoapps.user_authn.utils import is_disposable_email_domain, validate_not_disposable_email
from openedx.core.djangoapps.user_authn.views.password_reset import PasswordResetFormNoActive
from openedx.core.djangolib.testing.utils import CacheIsolationTestCase, skip_unless_lms

BLOCKED_DOMAINS = ['mailinator.com', 'yopmail.com']
BLOCKED_EMAIL = 'learner@mailinator.com'
BLOCKED_SUBDOMAIN_EMAIL = 'learner@xyz.Mailinator.com'
BLOCKED_UNICODE_EMAIL = 'learner@ｍａｉｌｉｎａｔｏｒ.com'
ALLOWED_EMAIL = 'learner@example.com'
NO_LONGER_PERMITTED_MESSAGE = 'This email domain is no longer permitted.'
BLOCKED_MESSAGE = 'Email addresses from this provider are not allowed. Please use a different email address.'


@ddt.ddt
@override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=BLOCKED_DOMAINS)
class IsDisposableEmailDomainTests(SimpleTestCase):
    """
    Tests for is_disposable_email_domain.
    """

    @ddt.data(
        'user@mailinator.com',
        'user@yopmail.com',
        'user@xyz.mailinator.com',
        'user@a.b.mailinator.com',
        'user@MAILINATOR.com',
        'USER@Xyz.Mailinator.Com',
        ' user@mailinator.com ',
        'user@mailinator.com.',
        '"odd@example.com"@mailinator.com',
    )
    def test_blocked(self, email):
        assert is_disposable_email_domain(email)

    @ddt.data(
        'user@example.com',
        'user@notmailinator.com',
        'user@mailinator.com.example.com',
        'user@mailinator.org',
        'user@com',
        'mailinator.com@example.com',
        'mailinator.com',
        'user@',
        '',
        None,
    )
    def test_not_blocked(self, email):
        assert not is_disposable_email_domain(email)

    @ddt.data('MAILINATOR.COM', ' mailinator.com ', '@mailinator.com', '.mailinator.com')
    def test_setting_is_normalized(self, configured_domain):
        with override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=[configured_domain]):
            assert is_disposable_email_domain('user@mailinator.com')
            assert is_disposable_email_domain('user@xyz.mailinator.com')
            assert not is_disposable_email_domain('user@example.com')

    @ddt.data(
        'user@ｍａｉｌｉｎａｔｏｒ.com',
        'user@ＭＡＩＬＩＮＡＴＯＲ.ＣＯＭ',
        'user@mailinator\u3002com',
        'user@xyz\uff0emailinator.com',
        'user@mail\u00adinator.com',
        'user@bücher.example',
        'user@BÜCHER.example',
        'user@xn--bcher-kva.example',
        'user@mail.bücher.example',
    )
    def test_idna_equivalent_domains(self, email):
        """
        Unicode and ASCII spellings of a domain are equivalent, in both the email and the setting.
        """
        for configured_domains in (
            ['mailinator.com', 'bücher.example'],
            ['ｍａｉｌｉｎａｔｏｒ.com', 'xn--bcher-kva.example'],
        ):
            with override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=configured_domains):
                assert is_disposable_email_domain(email)

    @ddt.data(
        'user@bücher.example',
        'user@mailìnator.com',
        'user@a..com',
        f'user@{"a" * 64}.com',
        f'user@{"ü" * 64}.com',
    )
    def test_other_international_or_unencodable_domains(self, email):
        assert not is_disposable_email_domain(email)

    def test_unencodable_setting_entry_is_harmless(self):
        with override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=['a..com', 'mailinator.com']):
            assert is_disposable_email_domain('user@mailinator.com')
            assert not is_disposable_email_domain('user@example.com')

    @ddt.data([], None, [''])
    def test_nothing_configured(self, configured_domains):
        with override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=configured_domains):
            assert not is_disposable_email_domain('user@mailinator.com')


@override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=BLOCKED_DOMAINS)
class ValidateNotDisposableEmailTests(TestCase):
    """
    Tests for validate_not_disposable_email.
    """

    def test_switch_defaults_to_off(self):
        validate_not_disposable_email(BLOCKED_EMAIL)

    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=False)
    def test_switch_off(self):
        validate_not_disposable_email(BLOCKED_EMAIL)

    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_switch_on(self):
        validate_not_disposable_email(ALLOWED_EMAIL)
        with pytest.raises(ValidationError) as excinfo:
            validate_not_disposable_email(BLOCKED_EMAIL)
        assert excinfo.value.code == 'disposable_email'
        assert excinfo.value.messages == [BLOCKED_MESSAGE]

    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    @override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=[])
    def test_switch_on_without_domains(self):
        validate_not_disposable_email(BLOCKED_EMAIL)


@skip_unless_lms
@ddt.ddt
@override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=BLOCKED_DOMAINS)
class RegistrationDisposableEmailTests(CacheIsolationTestCase):
    """
    Tests for disposable email domains in the registration API.
    """
    ENABLED_CACHES = ['default']

    def _register(self, email):
        """
        Submit a registration with the given email address.
        """
        return self.client.post(reverse('user_api_registration'), {
            'email': email,
            'name': 'Test Learner',
            'username': 'test_learner',
            'password': 'Tr0ub4dor-and-3',
            'honor_code': 'true',
        })

    @ddt.data(BLOCKED_EMAIL, BLOCKED_SUBDOMAIN_EMAIL, BLOCKED_UNICODE_EMAIL)
    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_blocked(self, email):
        response = self._register(email)
        assert response.status_code == 400
        assert response.json()['email'] == [{'user_message': BLOCKED_MESSAGE}]
        assert not User.objects.filter(username='test_learner').exists()

    @ddt.data((True, ALLOWED_EMAIL), (False, BLOCKED_EMAIL))
    @ddt.unpack
    def test_allowed(self, switch_active, email):
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=switch_active):
            response = self._register(email)
        assert response.status_code == 200
        assert User.objects.filter(username='test_learner', email=email).exists()


@skip_unless_lms
@ddt.ddt
@override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=BLOCKED_DOMAINS)
class PasswordResetDisposableEmailTests(CacheIsolationTestCase):
    """
    Tests for disposable email domains in the password reset endpoints.
    """
    ENABLED_CACHES = ['default']
    # The logistration endpoint and the account API endpoint.
    URL_NAMES = ('password_reset', 'password_change_request')

    def _request_reset(self, url_name, email):
        """
        Request a password reset without being logged in, and return the response.
        """
        cache.clear()  # Reset the rate limits.
        return self.client.post(reverse(url_name), {'email': email})

    @ddt.data(*(
        (url_name, email)
        for url_name in URL_NAMES
        for email in (BLOCKED_EMAIL, BLOCKED_UNICODE_EMAIL)
    ))
    @ddt.unpack
    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_blocked(self, url_name, email):
        """
        No email is sent, and the response is the same as for an unknown address.
        """
        UserFactory.create(email=email)
        response = self._request_reset(url_name, email)
        assert not mail.outbox

        unknown_response = self._request_reset(url_name, 'unknown@example.com')
        assert response.status_code == unknown_response.status_code == 200
        assert response.content == unknown_response.content

    @ddt.data(*(
        (url_name, switch_active, email)
        for url_name in URL_NAMES
        for switch_active, email in ((True, ALLOWED_EMAIL), (False, BLOCKED_EMAIL))
    ))
    @ddt.unpack
    def test_allowed(self, url_name, switch_active, email):
        UserFactory.create(email=email)
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=switch_active):
            response = self._request_reset(url_name, email)
        assert response.status_code == 200
        assert [message.to for message in mail.outbox] == [[email]]

    @ddt.data((True, 0), (False, 1))
    @ddt.unpack
    @patch.dict(settings.FEATURES, {'ENABLE_PASSWORD_RESET_FAILURE_EMAIL': True})
    def test_failure_email(self, switch_active, expected_emails):
        """
        The optional "no such account" email is not sent to disposable addresses either.
        """
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=switch_active):
            response = self._request_reset('password_change_request', BLOCKED_EMAIL)
        assert response.status_code == 200
        assert len(mail.outbox) == expected_emails

    @ddt.data(
        # The submitted address decides which of the user's addresses receives the reset link.
        (ALLOWED_EMAIL, BLOCKED_EMAIL, BLOCKED_EMAIL, False),
        (ALLOWED_EMAIL, BLOCKED_EMAIL, ALLOWED_EMAIL, True),
        (BLOCKED_EMAIL, ALLOWED_EMAIL, ALLOWED_EMAIL, True),
        (BLOCKED_EMAIL, ALLOWED_EMAIL, BLOCKED_EMAIL, False),
    )
    @ddt.unpack
    @override_switch(ENABLE_SECONDARY_EMAIL_FEATURE_SWITCH, active=True)
    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_account_recovery(self, primary_email, secondary_email, submitted_email, is_sent):
        user = UserFactory.create(email=primary_email)
        AccountRecovery.objects.create(user=user, secondary_email=secondary_email, is_active=True)
        response = self._request_reset('password_change_request', submitted_email)
        assert response.status_code == 200
        assert [message.to for message in mail.outbox] == ([[submitted_email]] if is_sent else [])

    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_stored_address_is_checked(self):
        """
        The domain check applies to the user's stored email address.
        """
        user = UserFactory.create(email=BLOCKED_EMAIL)
        with patch.object(User.objects, 'filter', return_value=[user]):
            form = PasswordResetFormNoActive({'email': ALLOWED_EMAIL})
            assert not form.is_valid()
        assert form.has_error('email', code='disposable_email')


@skip_unless_lms
@ddt.ddt
@override_settings(DISPOSABLE_EMAIL_DOMAINS_BLOCKED=BLOCKED_DOMAINS)
class EmailChangeDisposableEmailTests(EmailTemplateTagMixin, CacheIsolationTestCase):
    """
    Tests for disposable email domains when changing the primary or recovery email address.
    """
    FIELDS = (
        ('email', PendingEmailChange, 'new_email'),
        ('secondary_email', PendingSecondaryEmailChange, 'new_secondary_email'),
    )

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(email='original@example.com', password=TEST_PASSWORD)
        self.fake_request.user = self.user
        patcher = patch('crum.get_current_request', return_value=self.fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    @ddt.data(*(
        (field, pending_model, email)
        for field, pending_model, _ in FIELDS
        for email in (BLOCKED_EMAIL, BLOCKED_SUBDOMAIN_EMAIL, BLOCKED_UNICODE_EMAIL)
    ))
    @ddt.unpack
    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_blocked(self, field, pending_model, email):
        with pytest.raises(AccountValidationError) as excinfo:
            update_account_settings(self.user, {field: email})
        assert excinfo.value.field_errors[field]['user_message'] == BLOCKED_MESSAGE
        assert not pending_model.objects.filter(user=self.user).exists()
        assert not mail.outbox

    @ddt.data(*(
        (*field, switch_active, email)
        for field in FIELDS
        for switch_active, email in ((True, ALLOWED_EMAIL), (False, BLOCKED_EMAIL))
    ))
    @ddt.unpack
    def test_allowed(self, field, pending_model, pending_field, switch_active, email):
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=switch_active):
            update_account_settings(self.user, {field: email})
        assert getattr(pending_model.objects.get(user=self.user), pending_field) == email
        assert [message.to for message in mail.outbox] == [[email]]

    @override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=True)
    def test_account_api(self):
        """
        The accounts endpoint reports the problem to the client as a field error.
        """
        self.client.login(username=self.user.username, password=TEST_PASSWORD)
        response = self.client.patch(
            reverse('accounts_api', kwargs={'username': self.user.username}),
            data={'email': BLOCKED_EMAIL},
            content_type='application/merge-patch+json',
        )
        assert response.status_code == 400
        assert response.json()['field_errors']['email']['user_message'] == BLOCKED_MESSAGE

    def _request_change_and_confirm(self, field, pending_model, url_name, switch_active):
        """
        Request a change to a disposable address while it's still allowed, then follow the confirmation
        link with the switch in the given state. Returns the response to the confirmation request.
        """
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=False):
            update_account_settings(self.user, {field: BLOCKED_EMAIL})
        mail.outbox.clear()
        activation_key = pending_model.objects.get(user=self.user).activation_key
        with override_waffle_switch(BLOCK_DISPOSABLE_EMAILS, active=switch_active):
            return self.client.get(reverse(url_name, kwargs={'key': activation_key}))

    def test_pending_email_change_blocked(self):
        """
        A primary email change requested before the domain was blocked can't be confirmed afterwards.
        """
        response = self._request_change_and_confirm('email', PendingEmailChange, 'confirm_email_change', True)
        self.assertContains(response, NO_LONGER_PERMITTED_MESSAGE)
        self.user.refresh_from_db()
        assert self.user.email == 'original@example.com'
        assert not mail.outbox

    def test_pending_email_change_allowed(self):
        response = self._request_change_and_confirm('email', PendingEmailChange, 'confirm_email_change', False)
        self.assertNotContains(response, NO_LONGER_PERMITTED_MESSAGE)
        self.user.refresh_from_db()
        assert self.user.email == BLOCKED_EMAIL

    def test_pending_secondary_email_change_blocked(self):
        """
        A recovery email change requested before the domain was blocked can't be activated afterwards.
        """
        response = self._request_change_and_confirm(
            'secondary_email', PendingSecondaryEmailChange, 'activate_secondary_email', True
        )
        self.assertContains(response, NO_LONGER_PERMITTED_MESSAGE)
        assert not AccountRecovery.objects.filter(user=self.user).exists()

    def test_pending_secondary_email_change_allowed(self):
        response = self._request_change_and_confirm(
            'secondary_email', PendingSecondaryEmailChange, 'activate_secondary_email', False
        )
        self.assertNotContains(response, NO_LONGER_PERMITTED_MESSAGE)
        assert AccountRecovery.objects.get(user=self.user).secondary_email == BLOCKED_EMAIL
