"""
Waffle flags and switches for user authn.
"""

from edx_toggles.toggles import WaffleSwitch

_WAFFLE_NAMESPACE = 'user_authn'

# .. toggle_name: user_authn.enable_login_using_thirdparty_auth_only
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: When enabled, users must be sign in using their allowed domain SSO account. This includes sign-
#   ins to the Django admin dashboard at "/admin".
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2019-11-20
# .. toggle_target_removal_date: 2020-01-31
# .. toggle_warning: Requires THIRD_PARTY_AUTH_ONLY_DOMAIN to also be set.
# .. toggle_tickets: ENT-2461
ENABLE_LOGIN_USING_THIRDPARTY_AUTH_ONLY = WaffleSwitch(
    f'{_WAFFLE_NAMESPACE}.enable_login_using_thirdparty_auth_only', __name__
)

# .. toggle_name: user_authn.enable_pwned_password_api
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: When enabled, user password's vulnerability would be checked via pwned password database
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2021-09-22
# .. toggle_target_removal_date: 2021-12-31
# .. toggle_tickets: VAN-664
ENABLE_PWNED_PASSWORD_API = WaffleSwitch(
    f'{_WAFFLE_NAMESPACE}.enable_pwned_password_api', __name__
)

# .. toggle_name: user_authn.block_disposable_emails
# .. toggle_implementation: WaffleSwitch
# .. toggle_default: False
# .. toggle_description: When enabled, email addresses on the domains listed in DISPOSABLE_EMAIL_DOMAINS_BLOCKED (and
#   their subdomains) are rejected for registration, primary email changes and recovery email changes, and password
#   reset emails are not sent to them.
# .. toggle_use_cases: opt_in
# .. toggle_creation_date: 2026-12-28
# .. toggle_warning: Requires DISPOSABLE_EMAIL_DOMAINS_BLOCKED to also be set. Existing users whose email address is on
#   a blocked domain will no longer receive password reset emails.
# .. toggle_tickets: https://2u-internal.atlassian.net/browse/AUT-423
BLOCK_DISPOSABLE_EMAILS = WaffleSwitch(
    f'{_WAFFLE_NAMESPACE}.block_disposable_emails', __name__
)
