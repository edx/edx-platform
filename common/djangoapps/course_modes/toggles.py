"""
Toggles for course modes experience.
"""

from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag

WAFFLE_FLAG_NAMESPACE = "course_modes"

# .. toggle_name: course_modes.mfe_track_selection
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: When enabled, GET /course_modes/choose/ redirects to the Learning MFE track
#   selection page (plugin-owned UI). POST enrollment remains on edx-platform.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2026-07-27
# .. toggle_target_removal_date: 2027-01-27
# .. toggle_tickets: LP-837
COURSE_MODES_MFE_TRACK_SELECTION = CourseWaffleFlag(
    f"{WAFFLE_FLAG_NAMESPACE}.mfe_track_selection", __name__
)

# .. toggle_name: course_modes.track_selection_options
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: When enabled, where course_modes.mfe_track_selection is also enabled, the track selection
#   API runs the TrackSelectionAPIRenderStarted filter and picks the options of the page: it adds the options and
#   the program to the page data, reads the upgrade intent, and redirects when one option or none is left. When
#   disabled, the track selection API returns its data as it did before these were added. The course home metadata
#   API runs its CourseHomeMetadataAPIRenderStarted filter whether this flag is on or not, so turning this flag off
#   does not stop the plugin steps there: a plugin that adds a field there only for this flag checks it itself, as
#   the subscription plugin does for its offer, but not for its certificate hold.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2026-11-02
# .. toggle_target_removal_date: 2027-01-27
# .. toggle_tickets: LP-1447, LP-1415, LP-1582
COURSE_MODES_TRACK_SELECTION_OPTIONS = CourseWaffleFlag(
    f"{WAFFLE_FLAG_NAMESPACE}.track_selection_options", __name__
)

# .. toggle_name: course_modes.show_program_on_track_selection
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: When enabled, where course_modes.track_selection_options is also enabled, the track
#   selection API reads the programs of the course and offers the program as an option, so the page shows the
#   Program card. When disabled (the default), the program is hidden: the API reads no programs and offers no
#   program option, so a learner who clicks "Earn a certificate" (the upgrade intent) on a course in a program is
#   left with the Purchase option alone and goes straight to the a la carte checkout, as for any other course.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2026-12-11
# .. toggle_target_removal_date: 2027-03-11
COURSE_MODES_SHOW_PROGRAM_ON_TRACK_SELECTION = CourseWaffleFlag(
    f"{WAFFLE_FLAG_NAMESPACE}.show_program_on_track_selection", __name__
)


def course_modes_mfe_track_selection_is_active(course_key):
    return not course_key.deprecated and COURSE_MODES_MFE_TRACK_SELECTION.is_enabled(
        course_key
    )
