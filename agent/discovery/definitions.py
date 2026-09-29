"""What Nexora's own numbers mean, in one place the assistant can quote.

"What does overtime mean?" and "why is my attendance rate not just present /
total?" have real answers, and those answers live in HRM's calculation code
today -- as a docstring nobody outside the codebase reads. This module is
that docstring, copied to where the assistant can find it, so those
questions are answered from the company's own definition rather than a
model's guess at what an HR term "usually" means. A guess is right often
enough to be dangerous: a model asked what "active employee" means will
produce something plausible, and plausible is exactly how a wrong headcount
gets quoted with confidence.

Every entry here is traceable to the calculation it describes -- see
``source`` -- and this module is not the place to add a term whose
definition cannot be pointed at in code. An invented definition is worse
than no definition: at least "I don't know what your company means by
that" is honest.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Definition:
    term: str
    #: One or two sentences, in the vocabulary a person asking would use.
    explanation: str
    #: Where this is computed, for whoever is checking the definition is
    #: still accurate -- a file:function, not a URL or a ticket, because
    #: those move and this doesn't need to.
    source: str
    synonyms: tuple = ()


DEFINITIONS = {
    'attendance_rate': Definition(
        term='attendance rate',
        explanation=(
            'The percentage of owed working days an employee actually met: '
            '(present + late + half-day + on-leave + exchanged-leave days) '
            'divided by working days, as a percentage. A period with no '
            'working days at all -- a month of nothing but holidays -- has '
            'no defined rate, not a 0% one; reporting it as 0% would read as '
            '"never showed up" for someone who was never owed a single day.'
        ),
        source='attendance/metrics.py::attendance_rate',
        synonyms=('attendance percentage', 'attendance %'),
    ),
    'overtime': Definition(
        term='overtime',
        explanation=(
            'A subset of hours worked, not an addition to them: overtime is '
            'never added on top of total work hours to get a bigger number. '
            'On a holiday the two are equal, because every hour worked on a '
            'holiday is overtime.'
        ),
        source='dashboard/providers/payroll.py (payroll overtime totals); '
               'see the project note on this relationship before changing '
               'any report that shows both figures together',
        synonyms=('OT',),
    ),
    'net_salary': Definition(
        term='net salary',
        explanation=(
            'Gross salary minus total deductions, floored at zero -- a '
            'payroll record never shows a negative net salary; deductions '
            'that would take it below zero are capped, not carried forward '
            'as a debt on this figure.'
        ),
        source='service_payroll/models.py (PayrollRecord.net_salary), '
               'service_payroll/utils/utils_salary_structure.py',
        synonyms=('take-home pay', 'take home salary'),
    ),
}


def lookup(term):
    """The :class:`Definition` for ``term``, or ``None``.

    Matched case-insensitively against the key, the written-out ``term``,
    and every synonym -- "OT" and "overtime" and "Overtime" all find the
    same entry. Not a fuzzy match: a glossary that guesses at typos is a
    glossary that occasionally answers the wrong question with confidence,
    which is the exact failure this module exists to avoid.
    """
    needle = (term or '').strip().lower()
    if not needle:
        return None
    for key, definition in DEFINITIONS.items():
        candidates = (key, definition.term, *definition.synonyms)
        if needle in (candidate.lower() for candidate in candidates):
            return definition
    return None
