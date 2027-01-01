import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from ledger.models import (
    Appointment,
    FiscalYearRate,
    Funding,
    Person,
    PersonType,
    SummerPlan,
    Worktag,
    WorktagType,
)
from ledger.services.projections import summarize_fund
from ledger.services.summer import apply_plan, review_plans, summer_columns

PASSWORD = "correct horse battery staple"
FULL = {"may": "100", "jun": "100", "jul": "100", "aug": "100"}


class SummerPlanTests(TestCase):
    today = dt.date(2026, 12, 28)

    def setUp(self):
        faculty = PersonType.objects.create(name="Test faculty")
        FiscalYearRate.objects.create(person_type=faculty, fiscal_year=2027, fringe_rate=Decimal("30"))
        FiscalYearRate.objects.create(person_type=faculty, fiscal_year=2028, fringe_rate=Decimal("40"))
        self.me = Person.objects.create(alias="ME", person_type=faculty)
        self.grant = self.fund("GR1", "200000", fa_rate=Decimal("50"), end_date=dt.date(2029, 12, 31))

    def fund(self, code, amount, day=dt.date(2026, 8, 1), **extra):
        fund = Worktag.objects.create(code=code, name=code, **extra)
        if amount:
            Funding.objects.create(worktag=fund, date=day, amount=Decimal(amount))
        return fund

    def plan(self, efforts, year=2027):
        return SummerPlan.objects.create(
            year=year, person=self.me, nine_month_salary=Decimal("90000"),
            efforts={str(fund.pk): cells for fund, cells in efforts.items()},
        )

    def review(self, year=2027):
        return review_plans(self.today)[year]

    def test_summer_is_exactly_three_months(self):
        self.assertEqual(sum(c.fraction for c in summer_columns(2027)), 3)

    def test_cost_matches_the_projection_and_fringe_changes_on_july_1(self):
        plan = self.plan({self.grant: FULL})
        review = self.review()
        share = review.shares[0]
        self.assertEqual(share.salary.quantize(Decimal("0.01")), Decimal("30000.00"))
        early = Decimal(16) / 31 + 1
        self.assertAlmostEqual(share.fringe, 10000 * (early * Decimal("0.3") + (3 - early) * Decimal("0.4")), places=6)
        self.assertAlmostEqual(review.missing_months, Decimal(0), places=9)
        self.assertEqual(review.warnings, [])
        apply_plan(plan)
        planned = summarize_fund(Worktag.objects.get(pk=self.grant.pk), today=self.today).total.planned
        self.assertAlmostEqual(planned, share.total, delta=Decimal("0.02"))
        self.assertEqual(share.left, 200000 - planned)

    def test_draft_does_not_count_until_applied_and_reapplying_replaces(self):
        plan = self.plan({self.grant: {"jun": "100", "jul": "50"}})
        self.assertFalse(self.review().applied)
        self.assertEqual(summarize_fund(self.grant, today=self.today).total.planned, 0)
        apply_plan(plan)
        self.assertTrue(self.review().applied)
        self.assertEqual(plan.appointments.count(), 2)
        plan.efforts = {str(self.grant.pk): FULL}
        plan.save()
        self.assertFalse(self.review().applied)
        apply_plan(plan)
        appointment = plan.appointments.get()  # equal months merge into one appointment
        self.assertEqual((appointment.start_date, appointment.end_date), (dt.date(2027, 5, 16), dt.date(2027, 8, 15)))

    def test_warns_when_a_fund_ends_or_runs_out(self):
        ending = self.fund("GR2", "200000", end_date=dt.date(2027, 6, 30))
        small = self.fund("GF1", "1000", type=WorktagType.GIFT)
        self.plan({ending: {"jul": "50"}, small: {"jul": "50"}})
        text = " ".join(self.review().warnings)
        self.assertIn("GR2 ends Jun 30, 2027", text)
        self.assertIn("GF1 would be overspent by $6,000", text)

    def test_earlier_summer_drafts_spend_the_money_first(self):
        gift = self.fund("GF2", "20000", type=WorktagType.GIFT)
        self.plan({gift: {"jun": "100"}})
        self.plan({gift: {"jun": "100"}}, year=2028)
        self.assertEqual(self.review(2027).warnings, [])
        self.assertIn("GF2 would be overspent", self.review(2028).warnings[0])

    def test_state_money_is_checked_for_both_fiscal_years(self):
        state = self.fund("CC1", "20000", type=WorktagType.STATE)
        self.plan({state: {"jun": "100", "jul": "100"}})
        self.assertEqual(self.review().warnings, ["CC1 has no funding entered in FY2028."])

    def test_warns_about_summer_appointments_entered_by_hand(self):
        Appointment.objects.create(
            person=self.me, worktag=self.grant, kind="summer", start_date=dt.date(2027, 6, 1),
            end_date=dt.date(2027, 6, 30), monthly_salary=Decimal("10000"),
        )
        self.plan({self.grant: {"jul": "100"}})
        self.assertIn("1 appointment entered by hand", self.review().warnings[0])

    def sign_in(self):
        user = get_user_model().objects.create_user("owner", password=PASSWORD)
        device = TOTPDevice.objects.create(user=user, name="phone", confirmed=True)
        self.client.post(reverse("accounts:login"), {"username": "owner", "password": PASSWORD})
        token = f"{totp(device.bin_key, device.step, device.t0, device.digits):06d}"
        self.client.post(reverse("accounts:verify"), {"token": token})

    def test_pages_save_apply_reject_over_100_and_survive_a_merge(self):
        self.sign_in()
        other = self.fund("GF3", "50000", type=WorktagType.GIFT)
        url = reverse("ledger:summer_plan", args=[2027])
        self.assertContains(self.client.get(url), "GR1")
        data = {"person": self.me.pk, "nine_month_salary": "90000", f"effort_{self.grant.pk}_jun": "60"}
        page = self.client.post(url, {**data, f"effort_{other.pk}_jun": "50"})
        self.assertContains(page, "June adds up to 110%")
        self.assertFalse(SummerPlan.objects.exists())
        self.client.post(url, {**data, "action": "save"})
        self.assertFalse(Appointment.objects.exists())
        self.assertContains(self.client.get(url), ">draft</span>")
        self.client.post(url, {**data, "action": "apply"})
        self.assertEqual(Appointment.objects.get().effort_pct, Decimal("60"))
        self.assertContains(self.client.get(reverse("ledger:summer_overview")), "applied")
        self.assertContains(self.client.get(reverse("ledger:summer_plan", args=[2028])), "90000")

        target = Person.objects.create(alias="PK", person_type=self.me.person_type)
        self.client.post(reverse("ledger:person_merge", args=[self.me.pk]), {"target": target.pk})
        self.assertEqual(SummerPlan.objects.get().person, target)
        self.assertTrue(self.review().applied)

        self.client.post(url, {"person": target.pk, "nine_month_salary": "90000", "action": "apply"})
        self.assertFalse(Appointment.objects.exists())
