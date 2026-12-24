"""Правила подразделений и список платежей, которые ещё не отнесены к подразделению."""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max, Sum
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.db.models import Q
from unfold.contrib.filters.admin import RelatedDropdownFilter, TextFilter
from unfold.decorators import action

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money_cell

from ..models import DeptRule, PLLine, PLSource
from .refs_admin import RebuildMixin
from ..services.seed import COMMON


class CPTextFilter(TextFilter):
    """Контрагент по части названия или ИНН."""

    title = "Контрагент (название или ИНН)"
    parameter_name = "cpq"

    def queryset(self, request, queryset):
        v = (self.value() or "").strip()
        if not v:
            return queryset
        return queryset.filter(Q(cp__name__icontains=v) | Q(cp__title__icontains=v) | Q(cp__inn__startswith=v))


class RuleKindFilter(admin.SimpleListFilter):
    title = "Условие"
    parameter_name = "kind"

    def lookups(self, request, model_admin):
        return [("cp", "Только контрагент"), ("cp_cf", "Контрагент + статья"), ("text", "Есть текст в назначении"),
                ("nocp", "Без контрагента")]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "cp":
            return queryset.filter(cp__isnull=False, cf_item__isnull=True, text="")
        if v == "cp_cf":
            return queryset.filter(cp__isnull=False, cf_item__isnull=False)
        if v == "text":
            return queryset.exclude(text="")
        if v == "nocp":
            return queryset.filter(cp__isnull=True)
        return queryset


@admin.register(DeptRule)
class DeptRuleAdmin(RebuildMixin, AppModelAdmin):
    list_display = ("department", "cp_display", "cf_item", "text", "date_from", "date_to", "is_active", "note")
    list_editable = ("is_active",)
    list_filter = (CPTextFilter, ("department", RelatedDropdownFilter),
                   ("cf_item", RelatedDropdownFilter), RuleKindFilter, "is_active")
    list_filter_submit = True
    search_fields = ("cp__name", "cp__title", "cp__inn", "cf_item__code", "cf_item__name", "text", "note",
                     "department__name")
    search_help_text = "Контрагент, ИНН, подразделение, статья, текст"
    autocomplete_fields = ("cp", "cf_item")
    fields = ("department", "cp", "cf_item", "text", ("date_from", "date_to"), "is_active", "note")
    list_select_related = ("department", "cp", "cf_item")
    list_per_page = 200
    actions_list = ["unassigned_link", "rebuild_pl"]

    @admin.display(description="Контрагент", ordering="cp__name")
    def cp_display(self, obj):
        if not obj.cp_id:
            return "—"
        return format_html('{}<div class="pk-mini-note">ИНН {}</div>', obj.cp.title or obj.cp.name, obj.cp.inn or "—")

    def get_urls(self):
        return [
            path("unassigned/", self.admin_site.admin_view(self.unassigned_view), name="pl_deptrule_unassigned"),
            path("assign/", self.admin_site.admin_view(self.assign_view), name="pl_deptrule_assign"),
            path("assign-xlsx/", self.admin_site.admin_view(self.assign_upload_view), name="pl_deptrule_assign_xlsx"),
            *super().get_urls(),
        ]

    @action(description="Что не распределено", url_path="unassigned-link", icon="call_split")
    def unassigned_link(self, request):
        from django.shortcuts import redirect

        return redirect(reverse("admin:pl_deptrule_unassigned"))

    def unassigned_view(self, request):
        """Контроль: платежи ДДС, у которых подразделение не определилось. Разнести можно прямо здесь."""
        from cp.models.cp_model import CP

        from ..models import Department
        from .report_admin import _can_edit, _colors, _decorate, _departments

        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        year = request.GET.get("y", "")
        mode = "pay" if request.GET.get("m") == "pay" else "cp"
        acc = request.GET.get("acc", "")
        every = request.GET.get("all") == "1" and bool(acc)
        # только то, что ушло в «Общие» по умолчанию; отнесённое в «Общие» правилом / вручную — осознанно
        qs = _unassigned()
        years = sorted(qs.order_by().values_list("year", flat=True).distinct())
        if year.isdigit():
            qs = qs.filter(year=int(year))
        accounts = list(qs.values("account_code", "account_name").annotate(s=Sum("amount"), n=Count("id"))
                        .order_by("account_code"))
        if acc:
            qs = (PLLine.objects.filter(source=PLSource.BANK) if every else qs).filter(account_code=acc)
            if year.isdigit():
                qs = qs.filter(year=int(year))
        if request.GET.get("export") == "xlsx":
            return _unassigned_xlsx(qs, year)
        if request.GET.get("export") == "assign":
            from core.reports.http import xlsx_response

            from ..services.dept_assign import workbook

            name = next((a["account_name"] for a in accounts if a["account_code"] == acc), "") or (
                PLLine.objects.filter(account_code=acc).values_list("account_name", flat=True).first() or "")
            title = f"Разноска: {name}" if acc else "Не распределено по подразделениям"
            sub = (f"{year} год" if year else "весь период") + (" · все платежи статьи" if every else
                                                                 " · без подразделения")
            return xlsx_response(workbook(qs.order_by("date"), title, sub), f"{title} {sub}")
        total = qs.aggregate(s=Sum("amount"), n=Count("id"))
        ctx = {
            **self.admin_site.each_context(request),
            "title": "Не распределено по подразделениям",
            "opts": self.model._meta,
            "years": years,
            "year": year,
            "mode": mode,
            "total": money_cell(total["s"] or 0, signed=True),
            "count": total["n"] or 0,
            "limit": LIMIT,
            "departments": _departments(),
            "can_edit": _can_edit(request),
            "xlsx_url": "?" + urlencode({**({"y": year} if year else {}), **({"acc": acc} if acc else {}),
                                         **({"all": "1"} if every else {}), "export": "xlsx"}),
            "assign_xlsx_url": "?" + urlencode({**({"y": year} if year else {}), **({"acc": acc} if acc else {}),
                                                **({"all": "1"} if every else {}), "export": "assign"}),
            "assign_upload_url": reverse("admin:pl_deptrule_assign_xlsx"),
            "accounts": [{**a, "cell": money_cell(a["s"], signed=True)} for a in accounts],
            "acc": acc, "every": every,
            "rules_url": reverse("admin:pl_deptrule_changelist"),
            "assign_url": reverse("admin:pl_deptrule_assign"),
            "set_dept_url": reverse("admin:pl_plline_set_dept"),
            "q_year": urlencode({**({"y": year} if year else {}), **({"acc": acc} if acc else {}),
                                 **({"all": "1"} if every else {})}),
        }
        if mode == "pay":
            rows = list(qs.order_by("amount")[:LIMIT])
            colors = _colors()
            for r in rows:
                _decorate(r, ctx["can_edit"], colors)
            ctx["rows"] = rows
        else:
            groups = list(
                qs.values("cf_code", "group_name", "cp_inn", "cp_name")
                .annotate(s=Sum("amount"), n=Count("id"), last=Max("period"))
                .order_by("s")[:LIMIT]
            )
            cps = set(CP.objects.filter(inn__in={g["cp_inn"] for g in groups if g["cp_inn"]})
                      .values_list("inn", flat=True))
            for i, g in enumerate(groups):
                g["rid"] = f"g{i}"
                g["has_cp"] = g["cp_inn"] in cps
                g["cell"] = money_cell(g["s"], signed=True)
            ctx["groups"] = groups
        return TemplateResponse(request, "pl/unassigned.html", ctx)

    def assign_upload_view(self, request):
        """Заполненный «Excel для разноски» → ручной выбор подразделения для платежей."""
        from django.contrib import messages
        from django.shortcuts import redirect

        from ..services.dept_assign import load
        from .report_admin import _can_edit

        if request.method != "POST" or not _can_edit(request):
            raise PermissionDenied
        back = redirect(request.META.get("HTTP_REFERER") or reverse("admin:pl_deptrule_unassigned"))
        f = request.FILES.get("file")
        if not f:
            messages.warning(request, "Выберите файл")
            return back
        try:
            st = load(f.read())
        except ValueError as e:
            messages.error(request, str(e))
            return back
        except Exception:  # noqa: BLE001 — битый файл
            messages.error(request, "Не удалось прочитать файл — сохраните его как .xlsx и загрузите снова")
            return back
        if st["groups"]:
            messages.success(request, f"Разнесено строк: {st['groups']}, платежей: {st['payments']}; "
                                      f"в P&L обновлено строк: {st['changed']}. Подразделения в отчёте ДДС тоже обновлены.")
        else:
            messages.info(request, "В файле не выбрано ни одного подразделения")
        if st["unknown"]:
            messages.warning(request, "Не найдены подразделения: " + ", ".join(st["unknown"]))
        return back

    def assign_view(self, request):
        """Строка контроля «статья × контрагент» → правило подразделения; строка исчезает."""
        from django.http import HttpResponse, HttpResponseBadRequest

        from cp.models.cp_model import CP
        from treasury.models.cf_item_model import CFItem

        from ..models import Department
        from ..services.build import refresh_departments
        from .report_admin import _can_edit

        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        if not _can_edit(request):
            raise PermissionDenied
        p = request.POST
        dept = Department.objects.filter(pk=int(p["dept"])).first() if p.get("dept", "").isdigit() else None
        cp = CP.objects.filter(inn=p.get("inn", "")).first()
        if not dept or not cp:
            return HttpResponse('<tr><td colspan="7" class="pk-mini-note">Не сохранено: нет подразделения '
                                'или контрагента в справочнике</td></tr>')
        item = None if p.get("all") == "1" else CFItem.objects.filter(code=p.get("cf", "")).first()
        rule = DeptRule.objects.filter(cp=cp, cf_item=item, text="",
                                       date_from__isnull=True, date_to__isnull=True).first()
        if rule:
            rule.department, rule.is_active = dept, True
            rule.save(update_fields=["department", "is_active"])
        else:
            DeptRule.objects.create(cp=cp, cf_item=item, department=dept, note="из контроля подразделений")
        scope = PLLine.objects.filter(source=PLSource.BANK, cp_inn=cp.inn)
        if item:
            scope = scope.filter(cf_code=p.get("cf", ""))
        n = refresh_departments(list(scope))
        what = (cp.title or cp.name) + ("" if item is None else f" · {item.code}")
        return HttpResponse(
            f'<tr class="pk-pl-done"><td colspan="7" class="pk-mini-note pk-pl-flash">✓ {what} → {dept.name}'
            f' (строк: {n})</td></tr>'
        )


LIMIT = 400


def _unassigned():
    return PLLine.objects.filter(department=COMMON, source=PLSource.BANK, dept_how="common")


def _unassigned_xlsx(qs, year):
    from core.reports.http import xlsx_response
    from core.reports.xlsx import Book, Col, Row

    period = f"{year} год" if year else "весь период"
    agg = qs.aggregate(s=Sum("amount"), n=Count("id"))
    book = Book("Не распределено по подразделениям", subtitle=period, params="₽ без НДС")
    book.kpi("Сумма без НДС", agg["s"] or 0, period)
    book.kpi("Платежей", agg["n"] or 0, period, fmt="#,##0")
    groups = list(qs.values("cf_code", "group_name", "cp_inn", "cp_name")
                  .annotate(s=Sum("amount"), n=Count("id"), last=Max("period")).order_by("s"))
    book.sheet("Контрагенты", "Не распределено: по контрагентам и статьям", subtitle=period,
               description="Платежи ДДС, для которых нет правила, ручного выбора, названия магазина в назначении "
                           "и подразделения у статьи").table(
        [Col("Статья ДДС", kind="code", width=10), Col("Счёт P&L", width=30), Col("Контрагент", width=40),
         Col("ИНН", kind="code", width=14), Col("Платежей", kind="int", width=10), Col("Последний", kind="date", width=12),
         Col("Сумма без НДС, ₽", kind="money", width=17, total=True)],
        [Row([g["cf_code"], g["group_name"], g["cp_name"], g["cp_inn"], g["n"], g["last"], g["s"]]) for g in groups],
        total=Row(["", "ИТОГО", "", "", agg["n"] or 0, None, agg["s"] or 0], level="total"),
        autofilter=True,
    )
    book.sheet("Платежи", "Не распределено: платежи", subtitle=period).table(
        [Col("Дата", kind="date", width=11), Col("Статья ДДС", kind="code", width=10), Col("Счёт P&L", width=28),
         Col("Контрагент", width=36), Col("ИНН", kind="code", width=14), Col("Назначение", width=80, wrap=True),
         Col("Сумма без НДС, ₽", kind="money", width=16, total=True)],
        [Row([o.date or o.period, o.cf_code, o.group_name, o.cp_name, o.cp_inn, o.text or o.ref, o.amount])
         for o in qs.order_by("date").iterator(chunk_size=2000)],
        total=Row(["", "", "ИТОГО", "", "", "", agg["s"] or 0], level="total"),
        freeze_cols=1, autofilter=True,
    )
    return xlsx_response(book, f"Не распределено по подразделениям {period}")
