"""API View for the chat with the Authoring Assistant."""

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
from common.djangoapps.student.auth import has_course_author_access, user_has_role
from common.djangoapps.student.models import CourseAccessRole
from common.djangoapps.student.roles import (
    CourseCreatorRole,
    CourseInstructorRole,
    CourseStaffRole,
    OrgContentCreatorRole,
)
from openedx.core.lib.api.view_utils import DeveloperErrorViewMixin, validate_course_key, view_auth_classes

from ..serializers import AuthoringAssistantChatSerializer, AuthoringAssistantMessageSerializer

log = logging.getLogger(__name__)

MAX_MESSAGES = 20


def _is_author(user, course_key) -> bool:
    """
    Whether the user is an author of the course.

    Without a course: whether the user can create courses or is on the team of any course. It is not enough to be
    signed in, because learners can open Studio home too.
    """
    if course_key:
        return has_course_author_access(user, course_key)
    return user.is_active and (user_has_role(user, CourseCreatorRole()) or CourseAccessRole.objects.filter(
        user=user, role__in=[CourseInstructorRole.ROLE, CourseStaffRole.ROLE, OrgContentCreatorRole.ROLE],
    ).exists())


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
            403: "The requester cannot access the specified course, or is not a course author.",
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
        if not _is_author(request.user, course_key):
            self.permission_denied(request)

        if not enable_authoring_assistant_chatbot(course_key):
            return Response(
                {"error": "The Authoring Assistant chatbot is not enabled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AuthoringAssistantChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        newest_messages = serializer.data['messages'][-MAX_MESSAGES:]

        try:
            response = requests.post(
                settings.AUTHORING_ASSISTANT_API_URL,
                json={
                    'client_id': settings.AUTHORING_ASSISTANT_CLIENT_ID,
                    'conversation_id': serializer.data['conversation_id'],
                    # A conversation starts with a question, also when the older messages are left out.
                    'messages': list(dropwhile(lambda message: message['role'] == 'assistant', newest_messages)),
                },
                timeout=settings.AUTHORING_ASSISTANT_REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            answer = AuthoringAssistantMessageSerializer(data=response.json()[-1])
            answer.is_valid(raise_exception=True)
        except (requests.RequestException, LookupError, TypeError, ValidationError):
            log.exception('The Authoring Assistant chat API did not answer.')
            return Response(status=status.HTTP_502_BAD_GATEWAY)

        return Response(answer.data)
