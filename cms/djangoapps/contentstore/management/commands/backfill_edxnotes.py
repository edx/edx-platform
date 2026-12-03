"""
Management command to turn on edX Notes for existing courses that never configured it.

Courses where the Notes setting was explicitly saved (on or off, from Pages & Resources,
Advanced Settings, an OLX import or a rerun) are left exactly as they are. Only courses
where ``edxnotes`` has never been set get ``edxnotes = True`` saved explicitly and the
Notes tab added, which is what turning Notes on in Pages & Resources does
(see ``EdxNotesCourseApp.set_enabled``).

Running the command a second time changes nothing, because the first run saves the value
explicitly and those courses are skipped from then on.

This should be invoked from the Studio process:

    python manage.py cms backfill_edxnotes --dry-run
    python manage.py cms backfill_edxnotes --org edX --org HarvardX
    python manage.py cms backfill_edxnotes --course-key course-v1:edX+DemoX+Demo_Course
    python manage.py cms backfill_edxnotes --start-index 0 --count 500

Note: an error on one course is logged and the run carries on with the other courses.
If any course had an error, the command exits non-zero at the end (after the summary), so
a job runner shows the run as failed. Search the logs for "backfill_edxnotes" to see the
summary and the list of courses that had errors. Running the command again only retries
the courses that were not updated.
"""
import logging

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from edx_django_utils.cache import RequestCache
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey
from opaque_keys.edx.locator import CourseLocator
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.tabs import CourseTab, CourseTabList

logger = logging.getLogger(__name__)

NOTES_TAB_TYPE = 'edxnotes'


class Command(BaseCommand):
    """
    Turn on edX Notes (setting + tab) for courses that never set ``edxnotes``.
    """
    help = (
        'Turn on edX Notes for existing courses where the Notes setting has never been set. '
        'Courses where Notes was explicitly turned on or off are left unchanged.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Log what would change without saving anything.',
        )
        parser.add_argument(
            '--org',
            action='append',
            dest='orgs',
            default=[],
            help='Only process courses in this org. Can be given more than once.',
        )
        parser.add_argument(
            '--course-key',
            action='append',
            dest='course_keys',
            default=[],
            help='Only process this course. Can be given more than once.',
        )
        parser.add_argument(
            '--start-index',
            type=int,
            default=0,
            help='Index (in the sorted list of matching courses) to start from, for batching.',
        )
        parser.add_argument(
            '--count',
            type=int,
            default=0,
            help='Number of courses to process from --start-index. 0 means all remaining.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        prefix = '[DRY RUN] ' if dry_run else ''

        if not settings.FEATURES.get('ENABLE_EDXNOTES', False):
            logger.warning(
                'backfill_edxnotes: ENABLE_EDXNOTES is off on this server, so learners will not see Notes '
                'even in courses this command updates.'
            )

        course_keys = self._get_course_keys(options)
        logger.info(f'{prefix}backfill_edxnotes: processing {len(course_keys)} courses.')

        store = modulestore()
        updated, skipped, errored = [], [], []
        for course_key in course_keys:
            try:
                course = store.get_course(course_key, depth=0)
                if course is None:
                    logger.warning(f'{prefix}backfill_edxnotes: {course_key} not found, skipping.')
                    errored.append(course_key)
                    continue

                if course.fields['edxnotes'].is_set_on(course):
                    # Someone (or an import/rerun) chose a value for this course: respect it.
                    logger.info(
                        f'{prefix}backfill_edxnotes: skipping {course_key}, Notes explicitly set to {course.edxnotes}.'
                    )
                    skipped.append(course_key)
                    continue

                # Don't read course.edxnotes before this line. XBlock ignores an assignment
                # that equals the cached value, and the default is True, so reading it first
                # would mean nothing gets saved and the course stays "never set".
                course.edxnotes = True
                if CourseTabList.get_tab_by_id(course.tabs, NOTES_TAB_TYPE) is None:
                    course.tabs.append(CourseTab.load(NOTES_TAB_TYPE))

                if dry_run:
                    logger.info(f'{prefix}backfill_edxnotes: would turn on Notes for {course_key}.')
                else:
                    # Publishing the course also refreshes its CourseOverview.
                    store.update_item(course, ModuleStoreEnum.UserID.mgmt_command)
                    logger.info(f'backfill_edxnotes: turned on Notes for {course_key}.')
                updated.append(course_key)
            except Exception:  # pylint: disable=broad-except
                logger.exception(f'{prefix}backfill_edxnotes: error while processing {course_key}.')
                errored.append(course_key)
            finally:
                # The split modulestore keeps every course it loads in the request cache
                # ('course_cache'). A management command is one long "request", so without
                # this the process grows with every course until the pod kills it
                # (exit 137 on stage after ~4.4k updates, and on the prod dry run).
                # Celery tasks clear it the same way (openedx/core/djangoapps/util/signals.py).
                RequestCache.clear_all_namespaces()

        logger.info(
            f'{prefix}backfill_edxnotes: done. '
            f'{"would update" if dry_run else "updated"}={len(updated)} '
            f'skipped_explicitly_set={len(skipped)} errors={len(errored)}'
        )
        if errored:
            error_list = '\n'.join(f' - {key}' for key in errored)
            logger.error(f'{prefix}backfill_edxnotes: these courses had errors and were not updated:\n{error_list}')
            # Exit non-zero so a job runner (e.g. GitHub Actions) shows the run as failed
            # instead of green. Every course has already been processed at this point.
            raise CommandError(
                f'{prefix}backfill_edxnotes: {len(errored)} course(s) had errors, see the log above.'
            )

    @staticmethod
    def _all_course_keys():
        """
        Return the keys of all courses in the split modulestore.

        Reads only the course index (org, course, run), not the course structures.
        ``get_course_summaries()`` asks Mongo for every course structure in a single query,
        which can time out on a site with many courses. The course itself is loaded later,
        one at a time, in ``handle``.

        The split modulestore is the source of truth here, on purpose:
        - ``CourseOverview.get_all_course_keys()`` can hold rows for deleted courses (they
          would be reported as errors and make every run fail) and can miss courses that
          have no overview row yet.
        - Old Mongo courses are left out: the old Mongo store's ``update_item`` raises
          ``NotImplementedError``, so this command could not save them anyway.
        ``_get_modulestore_by_type`` is meant for tests and migration scripts; this one-off
        backfill is such a script.
        """
        split_store = modulestore()._get_modulestore_by_type(  # pylint: disable=protected-access
            ModuleStoreEnum.Type.split
        )
        course_indexes = split_store.find_matching_course_indexes(branch=ModuleStoreEnum.BranchName.draft)
        return [CourseLocator(index['org'], index['course'], index['run']) for index in course_indexes]

    def _get_course_keys(self, options):
        """
        Return the sorted list of course keys to process, after filters and batching.
        """
        if options['course_keys']:
            try:
                course_keys = [CourseKey.from_string(key) for key in options['course_keys']]
            except InvalidKeyError as err:
                raise CommandError(f'Invalid course key: {err}') from err
        else:
            course_keys = self._all_course_keys()

        if options['orgs']:
            orgs = {org.lower() for org in options['orgs']}
            course_keys = [key for key in course_keys if key.org.lower() in orgs]

        course_keys = sorted(course_keys, key=str)

        start = max(options['start_index'], 0)
        count = options['count']
        end = start + count if count > 0 else len(course_keys)
        return course_keys[start:end]
