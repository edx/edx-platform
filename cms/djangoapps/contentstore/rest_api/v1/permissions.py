"""
Access checks for the v1 contentstore API.
"""
from common.djangoapps.student.auth import has_course_author_access, user_has_role
from common.djangoapps.student.models import CourseAccessRole
from common.djangoapps.student.roles import (
    CourseCreatorRole,
    CourseInstructorRole,
    CourseStaffRole,
    LibraryUserRole,
    OrgContentCreatorRole,
)
from openedx.core.djangoapps.content_libraries.api import get_libraries_for_user


def can_use_authoring_assistant(user, course_key) -> bool:
    """
    Whether the user is an author of the course.

    Without a course: whether the user can create courses or is on the team of any course or library. It is not enough
    to be signed in, because learners can open Studio home too.
    """
    if course_key:
        return has_course_author_access(user, course_key)
    return user.is_active and (
        user_has_role(user, CourseCreatorRole())
        or CourseAccessRole.objects.filter(
            user=user,
            role__in=[
                CourseInstructorRole.ROLE, CourseStaffRole.ROLE, LibraryUserRole.ROLE, OrgContentCreatorRole.ROLE,
            ],
        ).exists()
        or get_libraries_for_user(user).exists()
    )
