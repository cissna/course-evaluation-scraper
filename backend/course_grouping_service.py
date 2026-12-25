import json
import os
import re
from typing import Dict, List

try:
    from .course_groups_data import COURSE_GROUPS, REVIEWED_CODES
except ImportError:  # Some one-time scripts import this module without the package.
    from course_groups_data import COURSE_GROUPS, REVIEWED_CODES


class CourseGroupingService:
    """Course numbers that are one course, whether cross-listed or renumbered.

    Groups come from three places, in this order:
      1. EXPLICIT_GROUPS below, chosen by hand. These always apply.
      2. COURSE_GROUPS, generated from SIS history by one-time-scripts/build_course_groups.py.
      3. DEPARTMENT_LEVELS, for numbers newer than the generated list.
    Groups that share a number are merged, so every number belongs to at most one.
    """

    EXPLICIT_GROUPS = [
        {'courses': ['AS.050.375', 'AS.050.675', 'EN.601.485', 'EN.601.685'],
         'description': 'Cross-department cognitive science/neuro and computer science advanced/graduate group'},
        {'courses': ['EN.601.315', 'EN.601.415', 'EN.601.615'], 'description': 'Databases'},
        {'courses': ['EN.500.215', 'EN.500.115'], 'description': "Intro Data Science ('Principles')"},
        {'courses': ['EN.580.456', 'EN.580.656']},
        {'courses': ['EN.520.465', 'EN.520.665']},
        {'courses': ['EN.520.438', 'EN.520.638']},
        {'courses': ['EN.600.120', 'EN.601.220']},
        {'courses': ['EN.580.491', 'EN.580.691']},
        {'courses': ['EN.580.458', 'EN.580.658']},
    ]

    # In these departments the last two digits usually match across levels, as in
    # EN.601.465 and EN.601.665. That is only a guess: AS.050.303 and AS.050.603
    # are unrelated. Numbers in REVIEWED_CODES were checked, so they never use it.
    DEPARTMENT_LEVELS = {
        'EN.601': (400, 600),
        'EN.553': (400, 600),
        'AS.050': (300, 400, 600),
    }

    def __init__(self, config_path=None):
        explicit, self.department_levels, generated = self.EXPLICIT_GROUPS, self.DEPARTMENT_LEVELS, COURSE_GROUPS
        self.reviewed_codes = REVIEWED_CODES
        if config_path and os.path.exists(config_path):
            # A config file replaces the built-in groups.
            with open(config_path) as handle:
                config = json.load(handle)
            explicit, generated, self.reviewed_codes = config.get('explicit_groupings', []), (), frozenset()
            self.department_levels = {department: tuple(rule.get('equivalent_levels', ()))
                                      for department, rule in config.get('department_patterns', {}).items()}
        self._groups = {}
        for group in explicit:
            self._add(group['courses'], group.get('description', ''))
        for courses in generated:
            self._add(courses)

    def _add(self, courses, description=''):
        """Add a group, merging it with any group that already holds one of its numbers."""
        members = set(courses)
        for code in courses:
            existing = self._groups.get(code)
            if existing:
                members.update(existing['courses'])
                description = existing['description'] or description
        group = {'courses': sorted(members), 'description': description}
        for code in members:
            self._groups[code] = group

    def _level_group(self, course_code):
        match = re.fullmatch(r'([A-Z]{2}\.\d{3})\.(\d{3})', course_code)
        if not match or course_code in self.reviewed_codes:
            return None
        department, number = match[1], int(match[2])
        levels = self.department_levels.get(department, ())
        if number // 100 * 100 not in levels:
            return None
        candidates = {f'{department}.{level + number % 100:03d}' for level in levels}
        # Never attach a new number to one that was already checked or grouped.
        courses = sorted(code for code in candidates if code not in self.reviewed_codes and code not in self._groups)
        return {'courses': courses, 'description': ''} if len(courses) > 1 else None

    def get_group_info(self, course_code: str) -> Dict:
        """The course's group, or {} if it stands alone."""
        group = self._groups.get(course_code) or self._level_group(course_code)
        return {'courses': list(group['courses']), 'description': group['description']} if group else {}

    def get_grouped_courses(self, course_code: str) -> List[str]:
        return self.get_group_info(course_code).get('courses') or [course_code]

    def is_course_grouped(self, course_code: str) -> bool:
        return bool(self.get_group_info(course_code))
