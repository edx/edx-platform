"""
Tests for the Studio Authoring Assistant system prompt.
"""

import re

from django.test import TestCase

from cms.djangoapps.contentstore.authoring_assistant.prompts import SYSTEM_PROMPT, get_system_prompt
from openedx.core.djangoapps.site_configuration.tests.test_util import with_site_configuration_context


class GetSystemPromptTest(TestCase):
    """
    Tests for ``get_system_prompt``.
    """

    def test_default_prompt(self):
        prompt = get_system_prompt()

        assert prompt == SYSTEM_PROMPT
        assert prompt.startswith("You are Xpert, the edX Studio Authoring Assistant.")
        assert "edX learning design team" in prompt
        assert len(re.findall(r"https://\S+\.html", prompt)) == 11
        assert "cannot see, edit, create" in prompt
        assert "Do not write course content" in prompt
        assert "Do not invent Studio features" in prompt

    def test_site_configuration_replaces_prompt(self):
        with with_site_configuration_context(configuration={"AUTHORING_ASSISTANT_SYSTEM_PROMPT": "Custom prompt."}):
            assert get_system_prompt() == "Custom prompt."

    def test_empty_site_configuration_value_uses_default(self):
        with with_site_configuration_context(configuration={"AUTHORING_ASSISTANT_SYSTEM_PROMPT": ""}):
            assert get_system_prompt() == SYSTEM_PROMPT
