from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone

from ..forms import SummerPlanForm
from ..models import SummerPlan
from ..services.summer import apply_plan, review_plans, summer_columns

YEARS_AHEAD = 4


def summer_overview(request):
    today = timezone.localdate()
    first = today.year if today <= summer_columns(today.year)[-1].end else today.year + 1
    reviews = review_plans(today)
    years = sorted({*range(first, first + YEARS_AHEAD), *reviews})
    return render(request, "ledger/summer_overview.html", {
        "summers": [(year, reviews.get(year)) for year in years], "columns": summer_columns(first),
    })


def summer_plan(request, year):
    if not 2000 <= year <= 2100:
        raise Http404
    plan = SummerPlan.objects.filter(year=year).first()
    if plan is None:
        plan = SummerPlan(year=year)
        latest = SummerPlan.objects.last()
        if latest:
            plan.person, plan.nine_month_salary = latest.person, latest.nine_month_salary
    form = SummerPlanForm(request.POST or None, instance=plan)
    if request.method == "POST" and form.is_valid():
        plan = form.save()
        if request.POST.get("action") == "apply":
            apply_plan(plan)
            messages.success(request, f"Summer {year} applied. It now counts in your fund projections.")
        else:
            messages.success(request, f"Summer {year} draft saved. Fund projections haven't changed.")
        return redirect("ledger:summer_plan", year=year)
    return render(request, "ledger/summer_plan.html", {
        "year": year, "form": form, "review": None if form.is_bound else review_plans().get(year),
    })
