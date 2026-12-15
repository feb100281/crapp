"""Справочники P&L и загруженные данные 1С."""

from __future__ import annotations

from django.contrib import admin
from django.db.models import Count, Q, Sum
from unfold.contrib.filters.admin import DropdownFilter, RelatedDropdownFilter
from unfold.decorators import action
from unfold.enums import ActionVariant

from django.utils.html import format_html

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money_cell

from ..models import (
    CFPLMap, Committent, Department, Employee, ImportedFile, IncomeLine, Intermediary, PayrollLine, SaleLine, VatRate,
)


@admin.register(Department)
class DepartmentAdmin(AppModelAdmin):
    list_display = ("name", "is_store", "sort", "employees_n", "is_active")
    list_editable = ("is_store", "sort", "is_active")
    search_fields = ("name", "aliases")
    fields = ("name", "is_store", "sort", "is_active", "aliases")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_emp=Count("employees"))

    @admin.display(description="Сотрудников", ordering="_emp")
    def employees_n(self, obj):
        return obj._emp or ""


@admin.register(VatRate)
class VatRateAdmin(AppModelAdmin):
    list_display = ("date_from", "rate", "note")


class ModeFilter(admin.SimpleListFilter):
    title = "Как в P&L"
    parameter_name = "mode"

    def lookups(self, request, model_admin):
        from ..models import PLMode

        return PLMode.choices

    def queryset(self, request, queryset):
        return queryset.filter(mode=self.value()) if self.value() else queryset


@admin.register(CFPLMap)
class CFPLMapAdmin(AppModelAdmin):
    list_display = ("cf_code", "cf_name", "mode", "account", "fallback_account", "with_vat", "department", "note")
    list_editable = ("mode", "account", "fallback_account", "with_vat", "department")
    list_filter = (ModeFilter, ("account", RelatedDropdownFilter))
    search_fields = ("cf_item__code", "cf_item__name", "note")
    list_per_page = 200
    ordering = ("cf_item__code",)

    def has_add_permission(self, request):
        return False        # строки создаются сами под каждую статью ДДС (при пересчёте P&L)

    @admin.display(description="Код", ordering="cf_item__code")
    def cf_code(self, obj):
        return obj.cf_item.code

    @admin.display(description="Статья ДДС", ordering="cf_item__name")
    def cf_name(self, obj):
        return obj.cf_item.name

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        from django.contrib.admin.widgets import RelatedFieldWidgetWrapper

        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        # в списке — простой выпадающий список, без кнопок «добавить / изменить»
        if field is not None and isinstance(field.widget, RelatedFieldWidgetWrapper):
            field.widget = field.widget.widget
        return field

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name in ("account", "fallback_account"):
            from gl.models import GLAccount

            kwargs["queryset"] = GLAccount.objects.filter(section__gte=20).exclude(children__isnull=False)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Intermediary)
class IntermediaryAdmin(AppModelAdmin):
    list_display = ("name", "match_field", "pattern", "percent", "date_from", "date_to", "sales_n", "is_active", "note")
    list_editable = ("percent", "is_active")
    fields = ("name", "match_field", "pattern", "percent", "date_from", "date_to", "is_active", "note")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_n=Count("saleline"))

    @admin.display(description="Строк продаж", ordering="_n")
    def sales_n(self, obj):
        return obj._n or ""


class NoPctFilter(admin.SimpleListFilter):
    title = "Процент"
    parameter_name = "nopct"

    def lookups(self, request, model_admin):
        return [("1", "Не проставлен, есть продажи"), ("all", "Не проставлен")]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(percent__isnull=True, _n__gt=0)
        if self.value() == "all":
            return queryset.filter(percent__isnull=True)
        return queryset


@admin.register(Committent)
class CommittentAdmin(AppModelAdmin):
    list_filter = (NoPctFilter, "is_active")
    list_display = ("title_display", "inn", "pct_status", "percent", "date_from", "date_to", "sales_n", "revenue",
                    "commission_cell", "is_active", "note")
    list_display_links = ("title_display",)
    list_editable = ("percent", "date_from", "date_to", "is_active", "note")
    search_fields = ("name", "note", "cp__name", "cp__title", "cp__inn")
    fields = ("cp", "name", "percent", "date_from", "date_to", "is_active", "note")
    readonly_fields = ("name",)
    autocomplete_fields = ("cp",)
    list_per_page = 200
    actions_list = ["export_xlsx", "upload_xlsx"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("cp").annotate(
            _n=Count("sales"), _rev=Sum("sales__revenue"), _com=Sum("sales__commission"),
        )

    def has_add_permission(self, request):
        return False        # заводятся сами из приходов «Приём на комиссию»

    def changelist_view(self, request, extra_context=None):
        from .report_admin import committents_hint

        if request.method == "GET" and not request.GET.get("nopct"):
            committents_hint(request)
        return super().changelist_view(request, extra_context)

    @admin.display(description="")
    def pct_status(self, obj):
        if obj.percent is None and obj._n:
            return format_html('<span class="pk-chip pk-chip-bad" title="{}">нет %</span>',
                               "Есть продажи, а % не проставлен — вознаграждение оценено")
        return ""

    @admin.display(description="Комитент", ordering="name")
    def title_display(self, obj):
        if obj.cp_id:
            return obj.title
        return format_html('{} <span class="pk-chip pk-chip-warn" title="Не найден в контрагентах — '
                           'откройте и выберите контрагента">нет в контрагентах</span>', obj.name)

    @admin.display(description="ИНН", ordering="cp__inn")
    def inn(self, obj):
        return obj.cp.inn if obj.cp_id else ""

    @admin.display(description="Строк продаж", ordering="_n")
    def sales_n(self, obj):
        return obj._n or ""

    @admin.display(description="Продажи с НДС, ₽", ordering="_rev")
    def revenue(self, obj):
        return money_cell(obj._rev) if obj._rev else ""

    @admin.display(description="Вознаграждение без НДС, ₽", ordering="_com")
    def commission_cell(self, obj):
        if not obj._n:
            return ""
        return money_cell(obj._com or 0) if obj.percent is not None else format_html(
            '<span title="% не задан — оценка: выручка минус себестоимость 1С">{} *</span>', money_cell(obj._com or 0))

    # --- Excel: выгрузить на заполнение и загрузить обратно

    def get_urls(self):
        from django.urls import path

        return [
            path("upload/", self.admin_site.admin_view(self.upload_view), name="pl_committent_upload"),
            *super().get_urls(),
        ]

    @action(description="Скачать для заполнения", url_path="export-xlsx", icon="download")
    def export_xlsx(self, request):
        from core.reports.http import xlsx_response

        from ..services.committents_xlsx import export

        return xlsx_response(export(), "Комитенты — вознаграждение")

    @action(description="Загрузить заполненный", url_path="upload-xlsx", icon="upload_file",
            variant=ActionVariant.PRIMARY)
    def upload_xlsx(self, request):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(reverse("admin:pl_committent_upload"))

    def upload_view(self, request):
        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import redirect
        from django.template.response import TemplateResponse
        from django.urls import reverse

        from ..services.committents_xlsx import load

        if not self.has_change_permission(request):
            raise PermissionDenied
        back = reverse("admin:pl_committent_changelist")
        if request.method == "POST" and request.FILES.get("file"):
            try:
                st = load(request.FILES["file"])
            except Exception as e:  # noqa: BLE001 — показать причину, а не 500
                messages.error(request, f"Файл не загружен: {e}")
                return redirect(request.path)
            msg = f"Обновлено комитентов: {st['updated']}, без изменений: {st['skipped']}."
            if st["errors"]:
                messages.warning(request, msg + " Ошибки: " + "; ".join(st["errors"][:10]))
            else:
                messages.success(request, msg + " Запустите «P&L: пересчитать».")
            return redirect(back)
        return TemplateResponse(request, "pl/committent_upload.html", {
            **self.admin_site.each_context(request),
            "title": "Загрузить комитентов из Excel",
            "opts": self.model._meta,
            "back": back,
        })


class NoDeptFilter(admin.SimpleListFilter):
    title = "Подразделение"
    parameter_name = "nodept"

    def lookups(self, request, model_admin):
        return [("1", "Не указано")]

    def queryset(self, request, queryset):
        return queryset.filter(department__isnull=True) if self.value() else queryset


@admin.register(Employee)
class EmployeeAdmin(AppModelAdmin):
    list_display = ("name", "position", "department", "last_period", "accrued")
    list_editable = ("department",)
    list_filter = (NoDeptFilter, ("department", RelatedDropdownFilter))
    search_fields = ("name", "full_name", "position")
    list_per_page = 200

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _sum=Sum("payroll__amount", filter=Q(payroll__kind="PAYROLL")),
            _last=Count("payroll"),
        )

    @admin.display(description="Последний месяц")
    def last_period(self, obj):
        p = obj.payroll.order_by("-period").values_list("period", flat=True).first()
        return f"{p:%m.%Y}" if p else ""

    @admin.display(description="Начислено всего, ₽", ordering="_sum")
    def accrued(self, obj):
        return money_cell(obj._sum or 0)


# ----------------------------------------------------------------------
# Загруженное — только смотреть


class ReadOnly(AppModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ImportedFile)
class ImportedFileAdmin(ReadOnly):
    list_display = ("name", "kind", "date_from", "date_to", "rows", "loaded_at")
    list_filter = ("kind",)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


class EstFilter(admin.SimpleListFilter):
    title = "Себестоимость"
    parameter_name = "est"

    def lookups(self, request, model_admin):
        return [
            ("1", "Нет в 1С — оценена"),
            ("receipt", "… по приходу"),
            ("ratio", "… по доле группы"),
            ("none", "Нет и не оценена"),
        ]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "1":
            return queryset.exclude(est_method="")
        if v == "receipt":
            return queryset.filter(est_method="RECEIPT")
        if v == "ratio":
            return queryset.filter(est_method="RATIO")
        if v == "none":
            return queryset.filter(cost_total=0, est_method="", is_service=False).exclude(qty=0)
        return queryset


def _choices(field):
    class F(DropdownFilter):
        title = SaleLine._meta.get_field(field).verbose_name
        parameter_name = field

        def lookups(self, request, model_admin):
            vals = SaleLine.objects.order_by(field).values_list(field, flat=True).distinct()
            return [(v, v) for v in vals if v]

        def queryset(self, request, queryset):
            return queryset.filter(**{field: self.value()}) if self.value() else queryset

    F.__name__ = f"{field}Filter"
    return F


@admin.register(SaleLine)
class SaleLineAdmin(ReadOnly):
    list_display = ("date", "doc_type", "department", "item", "qty", "rev", "rev_net", "cost", "est",
                    "est_note", "fee_cell")
    list_filter = (EstFilter, ("department", RelatedDropdownFilter), _choices("doc_type"), _choices("group"),
                   "is_service", "is_consignment", ("intermediary", RelatedDropdownFilter))
    search_fields = ("item", "barcode", "article", "doc", "order")
    date_hierarchy = "date"
    list_select_related = ("department",)

    @admin.display(description="Выручка с НДС", ordering="revenue")
    def rev(self, o):
        return money_cell(o.revenue)

    @admin.display(description="без НДС", ordering="revenue_net")
    def rev_net(self, o):
        return money_cell(o.revenue_net or 0)

    @admin.display(description="Себестоимость 1С", ordering="cost_total")
    def cost(self, o):
        return money_cell(o.cost_total) if o.cost_total else ""

    @admin.display(description="Оценка", ordering="cost_est")
    def est(self, o):
        return money_cell(o.cost_est) if o.cost_est else ""

    @admin.display(description="Посреднику", ordering="fee")
    def fee_cell(self, o):
        return money_cell(o.fee) if o.fee else ""


@admin.register(IncomeLine)
class IncomeLineAdmin(ReadOnly):
    list_display = ("date", "number", "supplier", "item", "warehouse", "qty", "amount", "duty_cell", "operation")
    list_filter = ("operation",)
    search_fields = ("item", "barcode", "supplier", "number")
    date_hierarchy = "date"

    @admin.display(description="Без НДС", ordering="amount_net")
    def amount(self, o):
        return money_cell(o.amount_net)

    @admin.display(description="Пошлина", ordering="duty")
    def duty_cell(self, o):
        return money_cell(o.duty) if o.duty else ""


@admin.register(PayrollLine)
class PayrollLineAdmin(ReadOnly):
    list_display = ("period", "employee", "dept", "kind", "amount_cell")
    list_filter = ("kind", ("employee__department", RelatedDropdownFilter))
    search_fields = ("employee__name",)
    date_hierarchy = "period"
    list_select_related = ("employee__department",)

    @admin.display(description="Подразделение")
    def dept(self, o):
        return o.employee.department or "—"

    @admin.display(description="Сумма, ₽", ordering="amount")
    def amount_cell(self, o):
        return money_cell(o.amount)
