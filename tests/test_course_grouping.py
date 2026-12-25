"""Run with: python3 -m unittest discover tests"""
import contextlib
import io
import unittest

from backend.course_grouping_service import CourseGroupingService
from backend.course_groups_data import COURSE_GROUPS, REVIEWED_CODES
from backend.percentiles import build_benchmark

RECORD = {'instructor_name': 'A Professor', 'overall_quality_frequency': {'Good': 10},
          'workload_frequency': {'Typical': 10}}


class CourseGroupingTests(unittest.TestCase):
    def setUp(self):
        self.service = CourseGroupingService()

    def courses(self, code):
        return self.service.get_grouped_courses(code)

    def test_cross_listed_numbers_are_grouped(self):
        self.assertIn('EN.553.620', self.courses('EN.553.420'))
        self.assertIn('AS.171.610', self.courses('AS.171.416'))

    def test_renumbered_courses_keep_their_history(self):
        self.assertIn('EN.600.465', self.courses('EN.601.465'))
        self.assertIn('EN.550.420', self.courses('EN.553.420'))

    def test_unrelated_courses_stay_apart(self):
        for a, b in [('AS.050.303', 'AS.050.603'),   # same last digits, different courses
                     ('AS.130.400', 'AS.130.401'),   # two halves of one year
                     ('AS.110.202', 'AS.110.211'),   # regular and honors
                     ('EN.553.413', 'EN.553.414'),   # parts one and two
                     ('EN.580.311', 'EN.580.411'),   # design team by year
                     ('AS.060.351', 'AS.060.403')]:  # one number was reused
            self.assertNotIn(b, self.courses(a), (a, b))

    def test_every_number_belongs_to_one_group(self):
        codes = {code for group in COURSE_GROUPS for code in group} | {
            code for group in CourseGroupingService.EXPLICIT_GROUPS for code in group['courses']} | set(REVIEWED_CODES)
        for code in codes:
            group = self.courses(code)
            self.assertIn(code, group)
            for other in group:
                self.assertEqual(group, self.courses(other), (code, other))

    def test_manual_groups_always_apply(self):
        for group in CourseGroupingService.EXPLICIT_GROUPS:
            self.assertLessEqual(set(group['courses']), set(self.courses(group['courses'][0])))

    def test_overlapping_groups_merge(self):
        self.service._add(['AS.999.101', 'AS.999.102'])
        self.service._add(['AS.999.102', 'AS.999.103'])
        self.assertEqual(self.courses('AS.999.101'), ['AS.999.101', 'AS.999.102', 'AS.999.103'])

    def test_level_pattern_only_covers_new_numbers(self):
        new = next(n for n in range(401, 500) if not {f'EN.601.{n}', f'EN.601.{n + 200}'} & set(REVIEWED_CODES))
        self.assertEqual(self.courses(f'EN.601.{new}'), [f'EN.601.{new}', f'EN.601.{new + 200}'])

    def test_ungrouped_course(self):
        self.assertEqual(self.service.get_group_info('AS.000.000'), {})
        self.assertFalse(self.service.is_course_grouped('AS.000.000'))
        self.assertEqual(self.courses('not a code'), ['not a code'])

    def test_callers_cannot_change_a_group(self):
        self.courses('EN.601.465').append('EN.000.000')
        self.assertNotIn('EN.000.000', self.courses('EN.601.465'))

    def test_percentiles_count_a_group_once(self):
        records = [(f'{code}.01.FA2{i}', code, RECORD) for i, code in enumerate(self.courses('EN.601.465'))]
        benchmark = build_benchmark(records)
        self.assertEqual(benchmark['metrics']['overall_quality']['course_count'], 1)


if __name__ == '__main__':
    unittest.main()
