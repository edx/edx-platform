"""API View for the chat with the Authoring Assistant."""

import json
import logging
from itertools import dropwhile

import edx_api_doc_tools as apidocs
import requests
from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from cms.djangoapps.contentstore.toggles import enable_authoring_assistant_chatbot
from openedx.core.lib.api.view_utils import DeveloperErrorViewMixin, validate_course_key, view_auth_classes

from ..permissions import can_use_authoring_assistant
from ..serializers import AuthoringAssistantChatSerializer, AuthoringAssistantMessageSerializer

log = logging.getLogger(__name__)

# Much shorter than the timeout for the answer, so that a chat API that is down does not keep Studio workers busy.
CONNECT_TIMEOUT_SECONDS = 1
# Limits for the conversation that goes to the chat API. The size is in characters of JSON, because a letter that is not
# ASCII counts 6 times there, and it needs more tokens too: 60,000 are 13,000 tokens of English or 34,000 of Chinese.
MAX_MESSAGES = 20
MAX_CONVERSATION_SIZE = 60_000


def _get_newest_messages(messages: list[dict]) -> list[dict]:
    """
    Return the new question and as many of the messages before it as the limits allow.
    """
    newest_messages: list[dict] = []
    size = 0
    for message in reversed(messages[-MAX_MESSAGES:]):
        size += len(json.dumps(message))
        if newest_messages and size > MAX_CONVERSATION_SIZE:
            break
        newest_messages.insert(0, message)
    # A conversation starts with a question, also when the older messages are left out.
    return list(dropwhile(lambda message: message['role'] == 'assistant', newest_messages))


class AuthoringAssistantChatThrottle(UserRateThrottle):
    """
    Per-user rate limit for questions to the Authoring Assistant.

    Its own scope keeps its count apart from other per-user throttles.
    """
    scope = 'authoring_assistant_chat'
    rate = settings.AUTHORING_ASSISTANT_RATE_LIMIT


@view_auth_classes(is_authenticated=True)
class AuthoringAssistantChatView(DeveloperErrorViewMixin, APIView):
    """
    View to ask the Authoring Assistant a question.
    """
    throttle_classes = (AuthoringAssistantChatThrottle,)

    @apidocs.schema(
        body=AuthoringAssistantChatSerializer,
        parameters=[
            apidocs.string_parameter(
                "course_id",
                apidocs.ParameterLocation.PATH,
                description="Course ID. Left out on pages outside of a course, for example Studio home.",
            ),
        ],
        responses={
            200: "The answer.",
            400: "The question is not valid, or the chatbot is not enabled.",
            401: "The requester is not authenticated.",
            403: "The requester cannot access the specified course, or is not an author of any course or library.",
            429: "The requester has exceeded the per-user rate limit.",
            502: "The chat API did not answer.",
        },
    )
    def post(self, request: Request, course_id: str | None = None) -> Response:
        """
        Send a conversation to the chat API and return the answer to its last message.

        Studio does not store the conversation, so every request has all of it.

        **Example Request**

            POST /api/contentstore/v1/authoring_assistant_chat/{course_id}
            POST /api/contentstore/v1/authoring_assistant_chat

        ```json
        {
            "conversation_id": "0b7a4a5e-5d0c-4f0f-9f4e-3c1d1f0f5a11",
            "messages": [
                {"role": "user", "content": "How do I add a video?"}
            ]
        }
        ```

        **Response Values**
        ```json
        {
            "role": "assistant",
            "content": "Open a unit and select **Video**."
        }
        ```
        """
        course_key = validate_course_key(course_id) if course_id else None
        if not can_use_authoring_assistant(request.user, course_key):
            self.permission_denied(request)

        if not enable_authoring_assistant_chatbot(course_key):
            return Response(
                {"error": "The Authoring Assistant chatbot is not enabled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AuthoringAssistantChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            response = requests.post(
                settings.AUTHORING_ASSISTANT_API_URL,
                json={
                    'client_id': settings.AUTHORING_ASSISTANT_CLIENT_ID,
                    'conversation_id': serializer.data['conversation_id'],
                    'messages': _get_newest_messages(serializer.data['messages']),
                },
                timeout=(CONNECT_TIMEOUT_SECONDS, settings.AUTHORING_ASSISTANT_REQUEST_TIMEOUT_SECONDS),
            )
            response.raise_for_status()
            answer = AuthoringAssistantMessageSerializer(data=response.json()[-1])
            answer.is_valid(raise_exception=True)
        except (requests.RequestException, LookupError, TypeError, ValidationError):
            log.exception('The Authoring Assistant chat API did not answer.')
            return Response(status=status.HTTP_502_BAD_GATEWAY)

        return Response(answer.data)
