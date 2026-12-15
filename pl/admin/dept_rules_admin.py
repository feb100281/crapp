"""Правила подразделений и список платежей, которые ещё не отнесены к подразделению."""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max, Sum
from django.template.response import TemplateResponse
from django.urls import path, reverse
from unfold.contrib.filters.admin import RelatedDropdownFilter
from unfold.decorators import action

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money_cell

from ..models import DeptRule, PLLine, PLSource
from ..services.seed import COMMON


@admin.register(DeptRule)
class DeptRuleAdmin(AppModelAdmin):
    list_display = ("department", "cp", "cf_item", "text", "date_from", "date_to", "is_active", "note")
    list_editable = ("is_active",)
    list_filter = (("department", RelatedDropdownFilter), "is_active")
    search_fields = ("cp__name", "cp__title", "cp__inn", "cf_item__code", "cf_item__name", "text", "note")
    autocomplete_fields = ("cp", "cf_item")
    fields = ("department", "cp", "cf_item", "text", ("date_from", "date_to"), "is_active", "note")
    list_select_related = ("department", "cp", "cf_item")
    list_per_page = 200
    actions_list = ["unassigned_link"]

    def get_urls(self):
        return [
            path("unassigned/", self.admin_site.admin_view(self.unassigned_view), name="pl_deptrule_unassigned"),
            *super().get_urls(),
        ]

    @action(description="Что не распределено", url_path="unassigned-link", icon="call_split")
    def unassigned_link(self, request):
        from django.shortcuts import redirect

        return redirect(reverse("admin:pl_deptrule_unassigned"))

    def unassigned_view(self, request):
        """Платежи из ДДС в «Общих расходах» — по контрагенту и статье, крупные сверху."""
        from cp.models.cp_model import CP
        from treasury.models.cf_item_model import CFItem

        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        year = request.GET.get("y", "")
        qs = PLLine.objects.filter(department=COMMON, source=PLSource.BANK)
        years = sorted(qs.order_by().values_list("year", flat=True).distinct())
        if year.isdigit():
            qs = qs.filter(year=int(year))
        rows = list(
            qs.values("cf_code", "group_name", "cp_inn", "cp_name")
            .annotate(s=Sum("amount"), n=Count("id"), last=Max("period"))
            .order_by("s")[:400]
        )
        cps = dict(CP.objects.filter(inn__in={r["cp_inn"] for r in rows if r["cp_inn"]}).values_list("inn", "pk"))
        items = dict(CFItem.objects.filter(code__in={r["cf_code"] for r in rows}).values_list("code", "pk"))
        add = reverse("admin:pl_deptrule_add")
        ops = reverse("admin:pl_plline_ops")
        for r in rows:
            q = {}
            if r["cp_inn"] in cps:
                q["cp"] = cps[r["cp_inn"]]
            if r["cf_code"] in items:
                q["cf_item"] = items[r["cf_code"]]
            r["add_url"] = f"{add}?{urlencode(q)}" if q else add
            r["cp_add_url"] = f"{add}?cp={cps[r['cp_inn']]}" if r["cp_inn"] in cps else ""
            r["cell"] = money_cell(r["s"], signed=True)
        total = qs.aggregate(s=Sum("amount"))["s"] or 0
        return TemplateResponse(request, "pl/unassigned.html", {
            **self.admin_site.each_context(request),
            "title": "Не распределено по подразделениям",
            "opts": self.model._meta,
            "rows": rows,
            "years": years,
            "year": year,
            "total": money_cell(total, signed=True),
            "rules_url": reverse("admin:pl_deptrule_changelist"),
            "ops": ops,
        })
