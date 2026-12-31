"""
SubsectionGrade Factory Class
"""


from collections import OrderedDict
from logging import getLogger

from django.conf import settings
from lazy import lazy
from submissions import api as submissions_api

from common.djangoapps.student.models import anonymous_id_for_user
from lms.djangoapps.courseware.model_data import ScoresClient
from lms.djangoapps.grades.models import PersistentSubsectionGrade
from lms.djangoapps.grades.scores import get_score, possibly_scored
from openedx.core.djangoapps.signals.signals import COURSE_ASSESSMENT_GRADE_CHANGED
from openedx.core.lib.grade_utils import is_score_higher_or_equal

from xmodule import graders  # lint-amnesty, pylint: disable=wrong-import-order

from .course_data import CourseData
from .grade_utils import are_grades_frozen
from .subsection_grade import CreateSubsectionGrade, ReadSubsectionGrade, ZeroSubsectionGrade

log = getLogger(__name__)


class SubsectionGradeFactory:
    """
    Factory for Subsection Grades.
    """
    def __init__(self, student, course=None, course_structure=None, course_data=None):
        self.student = student
        self.course_data = course_data or CourseData(student, course=course, structure=course_structure)

        self._cached_subsection_grades = None
        self._unsaved_subsection_grades = OrderedDict()

    def create(self, subsection, read_only=False, force_calculate=False):
        """
        Returns the SubsectionGrade object for the student and subsection.

        If read_only is True, doesn't save any updates to the grades.
        force_calculate - If true, will cause this function to return a `CreateSubsectionGrade` object if no cached
        grade currently exists.
        """
        self._log_event(
            log.debug, f"create, read_only: {read_only}, subsection: {subsection.location}", subsection,
        )

        subsection_grade = self._get_bulk_cached_grade(subsection)
        if not subsection_grade:
            if not force_calculate:
                subsection_grade = ZeroSubsectionGrade(subsection, self.course_data)
            else:
                subsection_grade = CreateSubsectionGrade(
                    subsection, self.course_data.structure, self._submissions_scores, self._csm_scores,
                )
                if read_only:
                    self._unsaved_subsection_grades[subsection_grade.location] = subsection_grade
                else:
                    grade_model = subsection_grade.update_or_create_model(self.student)
                    self._update_saved_subsection_grade(subsection.location, grade_model)
        return subsection_grade

    def bulk_create_unsaved(self):
        """
        Bulk creates all the unsaved subsection_grades to this point.
        """
        CreateSubsectionGrade.bulk_create_models(
            self.student, list(self._unsaved_subsection_grades.values()), self.course_data.course_key
        )
        self._unsaved_subsection_grades.clear()

    def update(self, subsection, only_if_higher=None, score_deleted=False, force_update_subsections=False, persist_grade=True):  # lint-amnesty, pylint: disable=line-too-long
        """
        Updates the SubsectionGrade object for the student and subsection.
        """
        self._log_event(log.debug, f"update, subsection: {subsection.location}", subsection)

        calculated_grade = CreateSubsectionGrade(
            subsection, self.course_data.structure, self._submissions_scores, self._csm_scores,
        )

        if persist_grade:
            if only_if_higher:
                try:
                    grade_model = PersistentSubsectionGrade.read_grade(self.student.id, subsection.location)
                except PersistentSubsectionGrade.DoesNotExist:
                    pass
                else:
                    orig_subsection_grade = ReadSubsectionGrade(subsection, grade_model, self)
                    if not is_score_higher_or_equal(
                        orig_subsection_grade.graded_total.earned,
                        orig_subsection_grade.graded_total.possible,
                        calculated_grade.graded_total.earned,
                        calculated_grade.graded_total.possible,
                        treat_undefined_as_zero=True,
                    ):
                        return orig_subsection_grade

            grade_model = calculated_grade.update_or_create_model(
                self.student,
                score_deleted,
                force_update_subsections
            )
            self._update_saved_subsection_grade(subsection.location, grade_model)

            if settings.FEATURES.get('ENABLE_COURSE_ASSESSMENT_GRADE_CHANGE_SIGNAL'):
                COURSE_ASSESSMENT_GRADE_CHANGED.send(
                    sender=self,
                    course_id=self.course_data.course_key,
                    user=self.student,
                    subsection_id=calculated_grade.location,
                    subsection_grade=calculated_grade.graded_total.earned
                )

        return calculated_grade

    @lazy
    def _csm_scores(self):
        """
        Lazily queries and returns all the scores stored in the user
        state (in CSM) for the course, while caching the result.
        """
        scorable_locations = [block_key for block_key in self.course_data.structure if possibly_scored(block_key)]
        return ScoresClient.create_for_locations(self.course_data.course_key, self.student.id, scorable_locations)

    @lazy
    def _submissions_scores(self):
        """
        Lazily queries and returns the scores stored by the
        Submissions API for the course, while caching the result.
        """
        anonymous_user_id = anonymous_id_for_user(self.student, self.course_data.course_key)
        return submissions_api.get_scores(str(self.course_data.course_key), anonymous_user_id)

    def _get_bulk_cached_grade(self, subsection):
        """
        Returns the student's SubsectionGrade for the subsection,
        while caching the results of a bulk retrieval for the
        course, for future access of other subsections.
        Returns None if not found.
        """
        saved_subsection_grades = self._get_bulk_cached_subsection_grades()
        grade = saved_subsection_grades.get(subsection.location)
        if grade:
            return self._read_without_removed_blocks(subsection, grade) or ReadSubsectionGrade(subsection, grade, self)

    def _read_without_removed_blocks(self, subsection, grade):
        """
        If the given saved grade counts a block that has since been deleted
        from the course, returns the saved grade with its totals recomputed
        over the blocks that remain. Otherwise, returns None.

        Nothing is saved here, but course grades are computed from what this
        returns and then saved. So the saved grade is kept (None is returned)
        wherever a regrade would not give the recomputed totals: for overridden
        grades, frozen grades, totals that would drop, and subsections that
        changed in any other way (a block replaced, added or moved away).
        """
        saved_for = grade.subtree_edited_timestamp
        edited_on = getattr(subsection, 'subtree_edited_on', None)
        if hasattr(grade, 'override') or not (saved_for and edited_on and saved_for < edited_on):
            return None

        # Check the full course, not the learner's view of it or this subsection alone:
        # a block the learner lost access to, or one moved to another subsection, still
        # exists, and the score saved for it here must be kept.
        collected_structure = self.course_data.collected_structure
        saved_blocks = list(grade.visible_blocks.blocks)
        remaining_blocks = [block for block in saved_blocks if block.locator in collected_structure]
        if len(remaining_blocks) == len(saved_blocks):
            return None

        # The subsection may have changed in other ways too: a block replaced, added or moved away.
        # Leaving out only the deleted block would then give a wrong total: keep the saved grade.
        scored_keys = {
            key for key in collected_structure.post_order_traversal(start_node=subsection.location)
            if collected_structure.get_xblock_field(key, 'has_score', False)
        }
        if scored_keys != {block.locator for block in remaining_blocks}:
            return None

        if are_grades_frozen(self.course_data.course_key):
            return None

        # Scores are looked up for the saved blocks only, so that the learner's own course
        # structure is not built here: that is expensive, and gradebook reads avoid it.
        # They use the points each block is worth now, as a regrade would.
        csm_scores = ScoresClient.create_for_locations(
            self.course_data.course_key, self.student.id, [block.locator for block in remaining_blocks],
        )
        scores = [
            get_score(self._submissions_scores, csm_scores, None, collected_structure[block.locator])
            for block in remaining_blocks
        ]
        all_total, graded_total = graders.aggregate_scores([score for score in scores if score])
        # A learner who earned points on the deleted block must not see their grade drop.
        if not is_score_higher_or_equal(
            grade.earned_graded, grade.possible_graded, graded_total.earned, graded_total.possible,
            treat_undefined_as_zero=True,
        ):
            return None

        # The listed problem scores must use current points too, to agree with these totals.
        read_grade = ReadSubsectionGrade(subsection, grade, self, use_current_points=True)
        read_grade.all_total, read_grade.graded_total = all_total, graded_total
        return read_grade

    def _get_bulk_cached_subsection_grades(self):
        """
        Returns and caches (for future access) the results of
        a bulk retrieval of all subsection grades in the course.
        """
        if self._cached_subsection_grades is None:
            self._cached_subsection_grades = {
                record.full_usage_key: record
                for record in PersistentSubsectionGrade.bulk_read_grades(self.student.id, self.course_data.course_key)
            }
        return self._cached_subsection_grades

    def _update_saved_subsection_grade(self, subsection_usage_key, subsection_model):
        """
        Updates (or adds) the subsection grade for the given
        subsection usage key in the local cache, iff the cache
        is populated.
        """
        if self._cached_subsection_grades is not None:
            self._cached_subsection_grades[subsection_usage_key] = subsection_model

    def _log_event(self, log_func, log_statement, subsection):
        """
        Logs the given statement, for this instance.
        """
        log_func("Grades: SGF.{}, course: {}, version: {}, edit: {}, user: {}".format(
            log_statement,
            self.course_data.course_key,
            getattr(subsection, 'course_version', None),
            getattr(subsection, 'subtree_edited_on', None),
            self.student.id,
        ))
