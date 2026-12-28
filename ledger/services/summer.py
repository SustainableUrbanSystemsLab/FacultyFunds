"""Summer salary: the three months a 9-month contract leaves unpaid, split across funds.

A plan stays a draft until it is applied, which turns it into ordinary appointments. Checks look at each
summer with every earlier summer's draft counted too, since those would spend the money first.
"""

import calendar
import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby

from django.db import transaction
from django.utils import timezone

from ..fiscal import fiscal_year, fiscal_year_bounds
from ..models import ZERO, Appointment, Category, Person, SummerPlan, Worktag
from .projections import prefetch_fund_data, summarize_fund
from .rates import RateTable

SUMMER_MONTHS = 3


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    start: dt.date
    end: dt.date

    @property
    def fraction(self) -> Decimal:
        """Share of the calendar month, prorated by days like every other appointment."""
        return Decimal((self.end - self.start).days + 1) / calendar.monthrange(self.start.year, self.start.month)[1]


def summer_columns(year: int) -> list[Column]:
    """May 16 to August 15: 16/31 + 1 + 1 + 15/31 = exactly 3 months."""
    return [
        Column("may", "May 16–31", dt.date(year, 5, 16), dt.date(year, 5, 31)),
        Column("jun", "June", dt.date(year, 6, 1), dt.date(year, 6, 30)),
        Column("jul", "July", dt.date(year, 7, 1), dt.date(year, 7, 31)),
        Column("aug", "Aug 1–15", dt.date(year, 8, 1), dt.date(year, 8, 15)),
    ]


@dataclass
class FundShare:
    fund: Worktag
    appointments: list[Appointment]
    months: Decimal = ZERO
    salary: Decimal = ZERO
    fringe: Decimal = ZERO
    fa: Decimal = ZERO
    left: Decimal | None = None  # projected balance once this plan is counted

    @property
    def total(self) -> Decimal:
        return self.salary + self.fringe + self.fa


@dataclass
class PlanReview:
    plan: SummerPlan
    covered: list[Decimal]  # % per column
    shares: list[FundShare]
    applied: bool  # the fund projections already match this plan
    warnings: list[str] = field(default_factory=list)

    @property
    def months(self) -> Decimal:
        return sum((share.months for share in self.shares), ZERO)

    @property
    def missing_months(self) -> Decimal:
        return SUMMER_MONTHS - self.months

    @property
    def missing_salary(self) -> Decimal:
        return self.missing_months * self.plan.monthly_salary

    @property
    def total(self) -> Decimal:
        return sum((share.total for share in self.shares), ZERO)


def planned_appointments(plan: SummerPlan, funds: dict[int, Worktag]) -> list[Appointment]:
    """Unsaved appointments for a plan; neighboring months with the same effort become one."""
    appointments = []
    for fund_id, cells in plan.efforts.items():
        fund = funds.get(int(fund_id))
        if fund is None:  # deleted since
            continue
        for effort, group in groupby(summer_columns(plan.year), key=lambda c: Decimal(cells.get(c.key) or 0)):
            columns = list(group)
            if effort:
                appointments.append(Appointment(
                    person=plan.person, worktag=fund, summer_plan=plan, kind=Appointment.Kind.SUMMER,
                    start_date=columns[0].start, end_date=columns[-1].end,
                    monthly_salary=plan.monthly_salary, effort_pct=effort,
                ))
    return appointments


@transaction.atomic
def apply_plan(plan: SummerPlan) -> None:
    """Replace the appointments this plan created earlier, so its salary counts in fund projections."""
    plan.appointments.all().delete()
    Appointment.objects.bulk_create(planned_appointments(plan, Worktag.objects.in_bulk()))


def _signature(appointments) -> set[tuple]:
    return {
        (a.person_id, a.worktag_id, a.start_date, a.end_date, a.monthly_salary, a.effort_pct) for a in appointments
    }


def review_plans(today: dt.date | None = None) -> dict[int, PlanReview]:
    """Coverage, cost and warnings for every saved plan, by year."""
    today = today or timezone.localdate()
    plans = list(SummerPlan.objects.select_related("person__person_type").prefetch_related("appointments"))
    funds = Worktag.objects.in_bulk()
    drafts = {plan.year: planned_appointments(plan, funds) for plan in plans}
    used = {a.worktag_id for appointments in drafts.values() for a in appointments}
    prefetch_fund_data([funds[pk] for pk in used])
    categories = list(Category.objects.all())
    eligible = {c.code for c in categories if c.fa_eligible}
    people = {person.pk: person for person in Person.objects.select_related("person_type")}
    rates = RateTable()
    reviews, counted = {}, []
    for plan in plans:
        counted += drafts[plan.year]
        columns = summer_columns(plan.year)
        shares: dict[int, FundShare] = {}
        for appointment in drafts[plan.year]:
            share = shares.setdefault(appointment.worktag_id, FundShare(appointment.worktag, []))
            share.appointments.append(appointment)
        covered = [ZERO] * len(columns)
        no_fringe_rate = False
        for fund_id, share in shares.items():
            for index, column in enumerate(columns):
                effort = Decimal(plan.efforts[str(fund_id)].get(column.key) or 0)
                if not effort:
                    continue
                months = effort / 100 * column.fraction
                pay = plan.monthly_salary * months
                rate, source = rates.lookup(plan.person.person_type_id, "fringe_rate", fiscal_year(column.start))
                no_fringe_rate |= source is None
                fringe = pay * rate / 100
                base = (pay if Category.SALARIES in eligible else ZERO) + (fringe if Category.FRINGE in eligible else ZERO)
                covered[index] += effort
                share.months += months
                share.salary += pay
                share.fringe += fringe
                share.fa += base * share.fund.fa_rate / 100
        review = PlanReview(
            plan, covered, list(shares.values()),
            applied=_signature(drafts[plan.year]) == _signature(plan.appointments.all()),
        )
        if no_fringe_rate:
            review.warnings.append(
                f"No fringe rate for {plan.person.alias}, so fringe counts as $0. Set their person type under People "
                "and its rate under Settings."
            )
        by_hand = Appointment.objects.filter(
            person=plan.person, summer_plan=None, start_date__lte=columns[-1].end, end_date__gte=columns[0].start
        ).count()
        if by_hand:
            review.warnings.append(
                f"{plan.person.alias} also has {by_hand} appointment{'s' if by_hand != 1 else ''} entered by hand for "
                "this summer, counted on top of this plan. Delete any that this plan replaces under People."
            )
        for share in review.shares:
            others = [a for a in share.fund.appointments.all() if a.summer_plan_id is None]
            what_if = others + [a for a in counted if a.worktag_id == share.fund.pk]
            review.warnings += _fund_warnings(share, what_if, today, categories, rates, people)
        reviews[plan.year] = review
    return reviews


def _fund_warnings(share: FundShare, what_if, today, categories, rates, people) -> list[str]:
    fund, warnings = share.fund, []
    first, last = share.appointments[0].start_date, share.appointments[-1].end_date
    if fund.end_date and last > fund.end_date:
        warnings.append(f"{fund.display_code} ends {fund.end_date:%b %-d, %Y}, before the salary planned on it does.")
    if fund.start_date and first < fund.start_date:
        warnings.append(f"{fund.display_code} only starts {fund.start_date:%b %-d, %Y}, after the salary planned on it.")

    # State money is one allocation per fiscal year, and July 1 falls in the middle of the summer.
    days = [today]
    if fund.lapses_yearly:
        days = []
        for year in sorted({fiscal_year(day) for a in share.appointments for day in (a.start_date, a.end_date)}):
            start, end = fiscal_year_bounds(year)
            if not fund.end_date or start <= fund.end_date:
                days.append(min(max(today, start), end))
    for day in days:
        summary = summarize_fund(
            fund, today=day, categories=categories, rates=rates, people=people, appointments=what_if
        )
        left = summary.total.projected_remaining
        share.left = left if share.left is None else min(share.left, left)
        period = f" in {summary.period_label}" if summary.period_label else ""
        if not summary.total.budget:
            warnings.append(f"{fund.display_code} has no funding entered{period}.")
        elif left < 0:
            warnings.append(f"{fund.display_code} would be overspent by ${-left:,.0f}{period}, counting everything planned on it.")
    return warnings
