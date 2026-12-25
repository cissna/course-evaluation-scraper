"""Find course numbers that are the same course and write backend/course_groups_data.py.

    python3 one-time-scripts/build_course_groups.py \
        --history sis_bulk.csv --catalogue ecatalogue_data.csv

Rerun when a new term is posted. Reads SIS's public search index (recent terms,
no key needed) plus two saved files for earlier terms. Standard library only.
Nothing is written to a database. Review the printed changes before committing.

Two numbers are grouped when they are either
  * cross-listed: a shared professor teaches both, under one title, at one time; or
  * renumbered:   one number stopped, the other took over its title and description.

False positives are worse than misses, so each rule below blocks a real mistake
found while tuning:
  * A number can be reused for an unrelated course (AS.060.351), so both numbers
    must have kept their meaning over time, except for changes they made together.
  * Neighbouring numbers that alternate terms are usually parts one and two of a
    sequence that shares a title (AS.130.400 and AS.130.401).
  * Numbers in titles must agree ("Calculus II" is never "Calculus III").
  * Research, seminars, special topics and undergraduate design teams share titles
    without being one course.
  * Part-time programs teach their own versions, usually with other instructors.
  * Groups are built strongest match first, and a merge that would put two
    contradictory numbers together is refused, so A=B and B=C cannot chain badly.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import math
from pathlib import Path
import re
import sys
import unicodedata
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'backend' / 'course_groups_data.py'
CONFIG_URL = 'https://api.sis.jhu.edu/api/coursesearch/configuration'
# SIS rejects Python's default user agent.
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Content-Type': 'application/json'}
FIELDS = ('OfferingName,SectionName,Title,HierarchicalTerm,InstructorsFullName,Meetings,Status,'
          'IsIndependentStudy,Description')
PAGES_PER_REQUEST, PAGE_SIZE = 12, 250

SEASONS = {'Intersession': 0, 'Spring': 1, 'Summer': 2, 'Fall': 3}
CODE = re.compile(r'(?:AS|EN)\.\d{3}\.\d{3}')
ROMAN = {'i': '1', 'ii': '2', 'iii': '3', 'iv': '4', 'v': '5'}
ABBREVIATIONS = {'intro': 'introduction', 'lab': 'laboratory', 'adv': 'advanced', 'eng': 'engineering',
                 'mgmt': 'management', 'rsrch': 'research'}
STOP = set('the a an of and to in for on with is are be will this that as by or from at it its students student '
           'course courses class topics include including introduction introduces cover covers also their which can '
           'may not we what how into these through between using use used new other such more has have who credit '
           'level lectures lecture prerequisite prerequisites recommended required instructor permission en'.split())
# Titles many unrelated courses share.
GENERIC = re.compile(
    r'\b(seminar|independent|research|internship|thesis|dissertation|special topics|topics in|readings?|practicum|'
    r'project|colloquium|graduate study|tutorial|directed|field work|fieldwork|teaching|mentoring|study abroad|'
    r'capstone|proseminar|journal club|workshop|freshman|first year|dean s|special studies|advanced topics|'
    r'design team|design project|senior design|team project|ensemble|orchestra|choir|lessons|recital)\b')
# Words that may differ between an undergraduate and a graduate listing of one course.
SOFT = {'introduction', 'graduate', 'advanced', 'fundamentals', 'foundations', 'principles', 'basic', 'applied',
        'elements', 'undergraduate', 'level', 'grad', 'ms', 'masters'}
# Words that mark a genuinely different version.
VERSION = re.compile(r'\b(honors?|accelerated|recitation|laboratory|lab|discussion|section|majors?|minors?|non|'
                     r'online|abroad|intensive|part|beginning|intermediate)\b')
PART_TIME = set('515 525 535 545 565 575 585 595 605 615 625 635 645 655 665 675 685 695 705'.split())
COMPANION_LEVELS = ({3, 6}, {4, 6}, {3, 4}, {4, 7})
STRENGTH = {'cross-listed': 0, 'cross-listed, thin description': 1, 'renumbered': 2,
            'companion numbers': 3, 'renumbered, new professor': 4}


def term_index(text):
    match = re.search(r'(Intersession|Spring|Summer|Fall) (\d{4})', text or '')
    return int(match[2]) * 4 + SEASONS[match[1]] if match else None


def normalize_title(text):
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode().lower()
    text = re.sub(r'[^a-z0-9: ]', ' ', text.replace('&', ' and ').replace("'", ''))
    return ' '.join(ROMAN.get(word, ABBREVIATIONS.get(word, word)) for word in text.split())


def overlap(a, b):
    a, b = set(a.split()) - STOP, set(b.split()) - STOP
    return len(a & b) / len(a | b) if a | b else 0


def words(text):
    text = re.sub(r'\b[A-Z]{2}\.\d{3}\.\d{3}\b|\b\d{3}\.\d{3}\b', ' ', text)
    return [word for word in re.findall(r'[a-z]{3,}', text.lower()) if word not in STOP]


def level(code):
    return int(code[7])


def program(code):
    area = code[3:6]
    if code.startswith('EN') and area in PART_TIME:
        return 'part-time'
    return 'advanced academic' if code.startswith('AS') and '410' <= area <= '492' else 'campus'


# --- Loading ---------------------------------------------------------------

def fetch_json(url, body=None, headers=None):
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={**HEADERS, **(headers or {})})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def index_sections():
    config = fetch_json(CONFIG_URL)['data']
    base, headers = f"https://{config['typesenseNearestNode']}", {'X-TYPESENSE-API-KEY': config['typesenseApiKey']}
    query = {'collection': config['typesenseSchemaName'], 'q': '*', 'query_by': 'Title'}
    facet = fetch_json(f'{base}/multi_search', {'searches': [
        {**query, 'per_page': 0, 'facet_by': 'HierarchicalTerm.lvl0', 'max_facet_values': 100}]}, headers)
    def term_sections(term):
        found, page = [], 1
        while True:
            searches = [{**query, 'per_page': PAGE_SIZE, 'page': page + offset, 'include_fields': FIELDS,
                         'filter_by': f'HierarchicalTerm.lvl0:=`{term}` && CoursePrefix:=[AS,EN]'}
                        for offset in range(PAGES_PER_REQUEST)]
            results = fetch_json(f'{base}/multi_search', {'searches': searches}, headers)['results']
            if any('hits' not in result for result in results):
                raise RuntimeError(f'SIS search failed for {term}: {results}')
            batch = [hit['document'] for result in results for hit in result['hits']]
            found += batch
            page += PAGES_PER_REQUEST
            if len(batch) < PAGE_SIZE * PAGES_PER_REQUEST:
                return found

    terms = sorted(item['value'] for item in facet['results'][0]['facet_counts'][0]['counts'])
    # A few terms at a time is quick without leaning on SIS.
    with ThreadPoolExecutor(4) as pool:
        return [section for sections in pool.map(term_sections, terms) for section in sections]


class Course:
    def __init__(self):
        self.titles = defaultdict(Counter)       # term -> normalized titles
        self.instructors = set()
        self.slots = defaultdict(set)            # term -> (professors, meeting)
        self.sections = defaultdict(set)
        self.descriptions = set()                # (year, text)
        self.total = self.independent = 0


def load_courses(history, catalogue):
    courses = defaultdict(Course)

    def add(code, section, title, term, instructors, meeting, status, independent, description=None):
        term = term_index(term)
        if status == 'Canceled' or term is None or not CODE.fullmatch(code):
            return
        course = courses[code]
        if section in course.sections[term]:
            return
        course.sections[term].add(section)
        course.total += 1
        course.independent += independent
        course.titles[term][normalize_title(title)] += 1
        people = {name.strip() for name in (instructors or '').split(';')
                  if name.strip() and 'staff' not in name.lower()}
        course.instructors |= people
        if people and (meeting or '').strip():
            course.slots[term].add((frozenset(people), re.sub(r'\s+', ' ', meeting.strip())))
        if description and len(description) > 40:
            course.descriptions.add((term / 4, description))

    for row in index_sections():
        add(row['OfferingName'], row['SectionName'], row['Title'], row['HierarchicalTerm']['lvl0'],
            row.get('InstructorsFullName'), row.get('Meetings'), row.get('Status'),
            row.get('IsIndependentStudy') == 'Y', row.get('Description'))
    csv.field_size_limit(sys.maxsize)
    with open(history, encoding='utf8') as handle:
        for row in csv.DictReader(handle):
            add(row['OfferingName'], row['SectionName'], row['Title'], row['Term'], row['InstructorsFullName'],
                row['Meetings'], row['Status'], 'Independent' in row['Level'])
    with open(catalogue, encoding='utf8') as handle:
        for row in csv.DictReader(handle):
            if row['course_code'] in courses and len(row['description']) > 40:
                courses[row['course_code']].descriptions.add((int(row['catalogue_year'][:4]) + .7, row['description']))
    return dict(courses)


# --- Comparing two numbers -------------------------------------------------

class Matcher:
    def __init__(self, courses):
        self.courses = courses
        self.known_titles = {code: {title for term in course.titles.values() for title in term}
                             for code, course in courses.items()}
        frequency = Counter()
        self.descriptions = {}
        for code, course in courses.items():
            self.descriptions[code] = sorted(course.descriptions)
            frequency.update({word for _, text in course.descriptions for word in words(text)})
        self.weight = {word: math.log(len(courses) / (1 + count)) for word, count in frequency.items()}
        self.vectors, self.current_terms = {}, {}

    def title(self, code, term=None):
        titles = self.courses[code].titles
        return titles[max(titles) if term is None else term].most_common(1)[0][0]

    def text_similarity(self, a, b):
        def vector(text):
            if text not in self.vectors:
                raw = {word: (1 + math.log(count)) * self.weight[word] for word, count in Counter(words(text)).items()}
                size = math.sqrt(sum(value * value for value in raw.values())) or 1
                self.vectors[text] = {word: value / size for word, value in raw.items()}
            return self.vectors[text]
        a, b = vector(a), vector(b)
        return sum(value * b.get(word, 0) for word, value in a.items())

    def similarity(self, a, b):
        """Best match between descriptions from about the same time, or None if either has none."""
        pairs = [(abs(x[0] - y[0]), x[1], y[1]) for x in self.descriptions[a] for y in self.descriptions[b]]
        if not pairs:
            return None
        closest = max(min(gap for gap, _, _ in pairs), 2.1)
        return max(self.text_similarity(x, y) for gap, x, y in pairs if gap <= closest)

    def terms_as_today(self, code):
        """Terms when this number was the course it is now, judged by title or description."""
        if code not in self.current_terms:
            titles, descriptions, same = self.courses[code].titles, self.descriptions[code], set()
            last = max(titles)
            today = self.title(code)
            text = min(descriptions, key=lambda item: abs(item[0] - last / 4))[1] if descriptions else None
            for term, names in titles.items():
                near = [value for year, value in descriptions if abs(year - term / 4) <= .8]
                if max(overlap(name, today) for name in names) >= .5 or (
                        text and near and max(self.text_similarity(value, text) for value in near) >= .6):
                    same.add(term)
            self.current_terms[code] = same
        return self.current_terms[code]

    def drift(self, a, b):
        """Largest share of either number's terms spent as some other course the pair did not share."""
        first, second = self.courses[a].titles, self.courses[b].titles
        shared = {term for term in set(first) & set(second) if set(first[term]) & set(second[term])}
        return max(len(set(self.courses[code].titles) - self.terms_as_today(code) - shared)
                   / len(self.courses[code].titles) for code in (a, b))

    def taught_together(self, a, b):
        """(terms sharing a professor and lecture time, terms where both list times)."""
        first, second = self.courses[a].slots, self.courses[b].slots
        lecture = lambda meeting: meeting.split(',')[0].strip()
        terms = set(first) & set(second)
        return sum(any(x[0] & y[0] and lecture(x[1]) == lecture(y[1]) for x in first[term] for y in second[term])
                   for term in terms), len(terms)

    def meeting_titles(self, a, b):
        """Titles at the point where the two numbers overlap or hand over."""
        first, second = self.courses[a].titles, self.courses[b].titles
        both = set(first) & set(second)
        if both:
            return self.title(a, max(both)), self.title(b, max(both))
        if max(first) < min(second):
            return self.title(a, max(first)), self.title(b, min(second))
        if max(second) < min(first):
            return self.title(a, min(first)), self.title(b, max(second))
        return self.title(a), self.title(b)

    def alternates(self, a, b):
        first, second = set(self.courses[a].titles), set(self.courses[b].titles)
        interleaved = not first & second and max(first) > min(second) and max(second) > min(first)
        return interleaved and a[:6] == b[:6] and abs(int(a[-3:]) - int(b[-3:])) <= 3

    def several_topics(self, code):
        return any(len({title.split(':')[-1] for title in term}) > 1 for term in self.courses[code].titles.values())

    def thin(self, code):
        return all(len(words(text)) < 14 for _, text in self.descriptions[code])

    @staticmethod
    def same_part(a, b):
        return re.findall(r'\b\d+\b', a) == re.findall(r'\b\d+\b', b)

    def reason(self, a, b):
        """Why two numbers are one course, or None."""
        first, second = self.courses[a], self.courses[b]
        now_a, now_b = self.title(a), self.title(b)
        edge = self.meeting_titles(a, b)
        soft_only = (edge[0] != edge[1] and not VERSION.search(' '.join(set(edge[0].split()) ^ set(edge[1].split())))
                     and [w for w in edge[0].split() if w not in SOFT] == [w for w in edge[1].split() if w not in SOFT] != [])
        identical = overlap(now_a, now_b) == 1
        if not (identical or soft_only) or not self.same_part(*edge) or self.alternates(a, b):
            return None
        if max(first.independent / first.total, second.independent / second.total) >= .3:
            return None
        if self.several_topics(a) or self.several_topics(b) or self.drift(a, b) > .25:
            return None
        together, comparable = self.taught_together(a, b)
        if program(a) != program(b) and together < 2:
            return None
        similar = self.similarity(a, b)
        companion = a[:6] == b[:6] and a[-2:] == b[-2:] and {level(a), level(b)} in COMPANION_LEVELS
        # Undergraduate design teams list each year of membership separately; those are different commitments.
        teams = 'design team' in now_a and level(a) <= 4 and level(b) <= 4
        if companion and not teams and together and together >= .5 * comparable:
            return 'cross-listed'
        if GENERIC.search(now_a) or GENERIC.search(now_b):
            return None
        if together and together >= .8 * comparable and similar is not None and similar >= .8:
            return 'cross-listed'
        if together >= 2 and together >= .8 * comparable and (self.thin(a) or self.thin(b)):
            return 'cross-listed, thin description'
        shared_people = first.instructors & second.instructors
        same_term = set(first.titles) & set(second.titles)
        if same_term and not comparable and shared_people and companion and (similar or 0) >= .95:
            return 'companion numbers'
        if not same_term and identical:
            if shared_people and (similar or 0) >= (.9 if abs(level(a) - level(b)) >= 2 else .7):
                return 'renumbered'
            if (similar or 0) >= .9:
                return 'renumbered, new professor'
        return None

    def contradicts(self, a, b):
        together, comparable = self.taught_together(a, b)
        apart = comparable >= 2 and not together and not (self.courses[a].instructors & self.courses[b].instructors)
        return (not self.same_part(self.title(a), self.title(b)) or self.alternates(a, b) or apart
                or overlap(self.title(a), self.title(b)) < .5)

    def candidates(self):
        """Pairs that ever shared a title, or a term, professors and meeting time."""
        buckets = defaultdict(set)
        for code, course in self.courses.items():
            for title in self.known_titles[code]:
                buckets[title].add(code)
            for term, slots in course.slots.items():
                for slot in slots:
                    buckets[(term, slot)].add(code)
        # Large buckets are always generic titles such as "Independent Study".
        return sorted({(a, b) for codes in buckets.values() if 1 < len(codes) <= 25
                       for a in codes for b in codes if a < b})

    def groups(self):
        matches = []
        for a, b in self.candidates():
            reason = self.reason(a, b)
            if reason:
                matches.append((STRENGTH[reason], -self.taught_together(a, b)[0], -(self.similarity(a, b) or 0), a, b))
        owner, members = {}, {}
        for *_, a, b in sorted(matches):
            for code in (a, b):
                if code not in owner:
                    owner[code], members[code] = code, {code}
            first, second = owner[a], owner[b]
            if first == second or any(self.contradicts(x, y) for x in members[first] for y in members[second]):
                continue
            for code in members[second]:
                owner[code] = first
            members[first] |= members.pop(second)
        return sorted(sorted(codes) for codes in members.values() if len(codes) > 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--history', required=True, help='saved SIS sections (CSV)')
    parser.add_argument('--catalogue', required=True, help='saved e-catalogue descriptions (CSV)')
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()

    sys.path.insert(0, str(ROOT))
    from backend.course_grouping_service import CourseGroupingService
    before = CourseGroupingService()
    courses = load_courses(args.history, args.catalogue)
    groups = Matcher(courses).groups()

    patterns = CourseGroupingService.DEPARTMENT_LEVELS
    reviewed = sorted(code for code in courses if code[:6] in patterns)
    lines = ['"""Generated by one-time-scripts/build_course_groups.py. Do not edit by hand.',
             '', 'Put manual groups in EXPLICIT_GROUPS in course_grouping_service.py instead.', '"""',
             '', '# Course numbers that are the same course.', 'COURSE_GROUPS = [']
    lines += [f"    {tuple(group)!r}," for group in groups]
    lines += [']', '', '# Numbers already checked in departments that use a level pattern. The pattern only',
              '# applies to numbers newer than this list.', 'REVIEWED_CODES = frozenset("""']
    lines += ['    ' + ' '.join(reviewed[i:i + 9]) for i in range(0, len(reviewed), 9)]
    lines += ['""".split())', '']
    args.output.write_text('\n'.join(lines))

    owner = {code: group for group in groups for code in group}
    split = sorted({tuple(sorted(set(before.get_group_info(code).get('courses') or []) & set(courses)))
                    for code in courses} - {()})
    split = [group for group in split if len(group) > 1 and len({tuple(owner.get(c, [c])) for c in group}) > 1]
    print(f'{len(courses):,} course numbers, {len(groups)} groups covering {sum(map(len, groups)):,} numbers')
    print(f'Written to {args.output}')
    print('Previously grouped, no longer matched by these rules (manual groups still apply):')
    for group in split:
        print('  ', ' '.join(group))


if __name__ == '__main__':
    main()
