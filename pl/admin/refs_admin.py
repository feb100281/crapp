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
    Accrual, AllocRule, CFPLMap, City, Committent, PLSettings, Department, Employee, ImportedFile, IncomeLine, Intermediary, PayrollLine, SaleLine, VatRate,
)


def rebuild_pl(request):
    """Кнопка «Пересчитать P&L» на страницах настроек: пересобрать витрину сразу."""
    from django.contrib import messages
    from django.shortcuts import redirect

    from ..services.build import build

    try:
        st = build(lambda *a: None)
        messages.success(request, f"P&L пересчитан: строк {st['rows']}. "
                                  f"Подразделения и привязки применены.")
    except Exception as e:  # noqa: BLE001 — показать причину на странице
        messages.error(request, f"P&L не пересчитан: {e}")
    return redirect(request.META.get("HTTP_REFERER") or "admin:pl_plline_changelist")


class RebuildMixin:
    @action(description="Пересчитать P&L", url_path="rebuild-pl", icon="refresh",
            variant=ActionVariant.PRIMARY)
    def rebuild_pl(self, request):
        return rebuild_pl(request)


@admin.register(Department)
class DepartmentAdmin(RebuildMixin, AppModelAdmin):
    actions_list = ["match_1c_link", "rebuild_pl"]

    def get_urls(self):
        from django.urls import path

        return [
            path("match-1c/", self.admin_site.admin_view(self.match_1c_view), name="pl_department_match_1c"),
            *super().get_urls(),
        ]

    @action(description="Подразделения из 1С", url_path="match-1c-link", icon="sync_alt")
    def match_1c_link(self, request):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(reverse("admin:pl_department_match_1c"))

    def match_1c_view(self, request):
        """Подразделения из ведомостей 1С → наши. Выбор дописывает название 1С в «Другие написания»."""
        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.db.models import Sum
        from django.shortcuts import redirect
        from django.template.response import TemplateResponse

        from ..models import FileKind, PayrollLine, split_aliases
        from ..services.build import Depts1C, rebuild_safe

        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            from ..services.build import _squash, clean_dept_1c

            done = []
            known = Depts1C()
            for key, value in request.POST.items():
                if not key.startswith("map_") or not value:
                    continue
                name = request.POST.get("name_" + key[4:], "")
                if not name:
                    continue
                old = known.find(name)
                if value == "new":
                    dept, _ = Department.objects.get_or_create(name=clean_dept_1c(name)[:100] or name[:100])
                else:
                    dept = Department.objects.filter(pk=int(value)).first() if value.isdigit() else None
                    if not dept:
                        continue
                if old and old.pk == dept.pk:
                    continue
                if old:
                    # убрать написание у прежнего подразделения (своё название подразделения не трогаем)
                    key_old = _squash(clean_dept_1c(name))
                    keep = [a for a in split_aliases(old.aliases) if _squash(clean_dept_1c(a)) != key_old]
                    if len(keep) != len(split_aliases(old.aliases)):
                        old.aliases = "\n".join(keep)
                        old.save(update_fields=["aliases"])
                    elif _squash(clean_dept_1c(old.name)) == key_old:
                        messages.warning(request, f"«{name}» совпадает с названием подразделения «{old.name}» — "
                                                  f"сначала переименуйте его")
                        continue
                if name not in split_aliases(dept.aliases) and name != dept.name:
                    dept.aliases = "\n".join([*split_aliases(dept.aliases), name])
                    dept.save(update_fields=["aliases"])
                done.append(f"{name} → {dept.name}")
            if done:
                msg = rebuild_safe()
                messages.success(request, "Сопоставлено: " + "; ".join(done) + ". " + msg)
            return redirect(request.path)

        known = Depts1C()
        rows = []
        qs = (PayrollLine.objects.exclude(dept_1c="").filter(kind=FileKind.PAYROLL)
              .values_list("dept_1c").annotate(s=Sum("amount")).order_by("-s"))
        for i, (name, total) in enumerate(qs):
            d = known.find(name)
            rows.append({"i": i, "name": name, "total": total or 0, "dept": d,
                         "total_txt": f"{total or 0:,.0f}".replace(",", "\u00a0")})
        rows.sort(key=lambda r: (r["dept"] is not None, -r["total"]))
        return TemplateResponse(request, "pl/match_1c.html", {
            **self.admin_site.each_context(request),
            "title": "Подразделения из 1С",
            "opts": self.model._meta,
            "rows": rows,
            "departments": list(Department.objects.filter(is_active=True).values_list("pk", "name")),
            "unknown": sum(1 for r in rows if not r["dept"]),
        })
    list_display = ("swatch", "name", "city", "color", "aliases_list", "match_in_text", "is_store", "area", "lease_end", "closed_on", "alloc_out", "alloc_base", "sort",
                    "employees_n", "is_active")
    list_display_links = ("name",)
    list_editable = ("city", "color", "match_in_text", "is_store", "area", "lease_end", "closed_on", "alloc_out", "alloc_base", "sort", "is_active")
    list_filter = (("city", RelatedDropdownFilter), "is_store", "is_active")
    search_fields = ("name", "aliases", "city__name")
    fields = ("name", "city", "color", "aliases", "match_in_text", ("is_store", "area"), ("lease_end", "closed_on"), ("alloc_out", "alloc_base"),
              "sort", "is_active")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # написания — простой текст по строкам, без редактора с HTML
        if db_field.name == "aliases":
            from unfold.widgets import UnfoldAdminTextareaWidget

            kwargs["widget"] = UnfoldAdminTextareaWidget(attrs={"rows": 5})
            return db_field.formfield(**kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description="")
    def swatch(self, obj):
        if not obj.color:
            return ""
        return format_html('<span class="pk-dept-dot" style="background:{}"></span>', obj.color)

    @admin.display(description="Другие написания")
    def aliases_list(self, obj):
        from ..models import split_aliases

        return ", ".join(split_aliases(obj.aliases))

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_emp=Count("employees"))

    @admin.display(description="Сотрудников", ordering="_emp")
    def employees_n(self, obj):
        return obj._emp or ""


@admin.register(PLSettings)
class PLSettingsAdmin(RebuildMixin, AppModelAdmin):
    """Одна запись: из списка сразу в карточку."""

    actions_list = ["rebuild_pl"]
    fields = ("cost_source", "cost_method", "alloc_base", "unalloc_to_common", "capex_small_limit")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(reverse("admin:pl_plsettings_change", args=[PLSettings.get().pk]))

    def response_change(self, request, obj):
        from django.contrib import messages
        from django.shortcuts import redirect

        from ..services.build import rebuild_safe

        messages.success(request, "Настройки сохранены. " + rebuild_safe())
        return redirect(request.path)


def _pl_accounts():
    from gl.models import GLAccount

    return GLAccount.objects.filter(section__gte=20)


@admin.register(AllocRule)
class AllocRuleAdmin(RebuildMixin, AppModelAdmin):
    """Исключения из общей базы распределения (общая база — в «Настройках P&L»)."""

    actions_list = ["rebuild_pl"]
    list_display = ("account", "base", "base_account", "note")
    list_editable = ("base", "base_account")
    fields = ("account", "base", "base_account", "note")
    autocomplete_fields = ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "account":
            kwargs["queryset"] = _pl_accounts()
        if db_field.name == "base_account":
            kwargs["queryset"] = _pl_accounts().filter(section=21).order_by("code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def changelist_view(self, request, extra_context=None):
        from django.contrib import messages

        messages.info(request, f"Общие расходы распределяются «{PLSettings.get().get_alloc_base_display().lower()}» "
                               f"(Настройки P&L). Здесь — исключения для отдельных счетов или групп: правило группы "
                               f"действует на все её подсчета. После изменений — «Пересчитать P&L».")
        return super().changelist_view(request, extra_context)


@admin.register(Accrual)
class AccrualAdmin(RebuildMixin, AppModelAdmin):
    actions_list = ["rebuild_pl"]
    list_display = ("name", "account", "department", "amount_display", "period_display", "monthly_display",
                    "cf_item", "is_active")
    list_editable = ("is_active",)
    list_filter = ("is_active",)
    search_fields = ("name", "note")
    actions = ["copy_next_year"]
    fieldsets = (
        (None, {"fields": ("name", ("amount", "is_income"), ("date_from", "date_to"), "account", "department")}),
        ("Чтобы не задвоить", {"fields": ("cf_item",),
                               "description": "Статья ДДС, по которой идут фактические оплаты. Её режим станет "
                                              "«Из начислений»: оплаты останутся в ДДС, а в P&L — только начисление."}),
        (None, {"fields": ("is_active", "note")}),
    )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "account":
            kwargs["queryset"] = _pl_accounts().order_by("code")
        if db_field.name == "cf_item":
            from treasury.models.cf_item_model import CFItem

            kwargs["queryset"] = CFItem.objects.filter(children__isnull=True).order_by("code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from django.contrib import messages

        super().save_model(request, obj, form, change)
        if obj.cf_item_id:
            m = CFPLMap.objects.filter(cf_item_id=obj.cf_item_id).first()
            if m and m.mode != "ACCRUAL":
                m.mode, m.fallback_account = "ACCRUAL", None
                m.note = f"Равномерное начисление: {obj.name}"[:300]
                m.save()
                messages.info(request, f"Статья {obj.cf_item.code} «{obj.cf_item.name}» переведена в режим "
                                       f"«Из начислений» — её оплаты в P&L больше не попадают.")
        messages.warning(request, "Чтобы начисление появилось в отчёте — «Пересчитать P&L».")

    @admin.action(description="Копировать на следующий год")
    def copy_next_year(self, request, queryset):
        import calendar
        import re

        from django.contrib import messages

        def shift(d):
            y = d.year + 1
            return d.replace(year=y, day=min(d.day, calendar.monthrange(y, d.month)[1]))

        made, skipped = [], 0
        for a in queryset:
            d1, d2 = shift(a.date_from), shift(a.date_to)
            if Accrual.objects.filter(account=a.account, department=a.department, date_from=d1,
                                      name__iregex=re.escape(re.sub(r"\b(19|20)\d{2}\b", "", a.name).strip())
                                      ).exists():
                skipped += 1
                continue
            name = re.sub(r"\b((?:19|20)\d{2})\b", lambda m: str(int(m.group(1)) + 1), a.name)
            if name == a.name:
                name = f"{a.name} {d1.year}"
            made.append(Accrual.objects.create(
                name=name[:200], account=a.account, department=a.department, amount=a.amount,
                is_income=a.is_income, date_from=d1, date_to=d2, cf_item=a.cf_item, is_active=a.is_active,
                note=a.note,
            ))
        if made:
            messages.success(request, f"Скопировано: {len(made)} — {', '.join(m.name for m in made)}. "
                                      f"Суммы взяты прежние: исправьте, где сбор за год другой, "
                                      f"и нажмите «Пересчитать P&L».")
        if skipped:
            messages.warning(request, f"Пропущено {skipped}: на следующий год такое начисление уже есть.")

    @admin.display(description="Сумма", ordering="amount")
    def amount_display(self, obj):
        return money_cell(float(obj.amount) * (1 if obj.is_income else -1))

    @admin.display(description="Период", ordering="date_from")
    def period_display(self, obj):
        return f"{obj.date_from:%m.%Y} – {obj.date_to:%m.%Y} · {len(obj.months())} мес."

    @admin.display(description="В месяц")
    def monthly_display(self, obj):
        return money_cell(obj.monthly() * (1 if obj.is_income else -1))


@admin.register(City)
class CityAdmin(AppModelAdmin):
    list_display = ("name", "sort", "departments_list")
    list_editable = ("sort",)
    search_fields = ("name",)

    @admin.display(description="Подразделения")
    def departments_list(self, obj):
        return ", ".join(obj.departments.values_list("name", flat=True))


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


SKIP_NOTE = "Проверено: не в P&L"
NEW_NOTE = "Новая статья"      # ставит seed.ensure_maps для статьи без привязки


def _cf_turnover() -> dict[str, float]:
    """Оборот ДДС по подстатьям за 12 месяцев (витрина ДДС, без остатков и переоценки)."""
    from datetime import date, timedelta

    from dashboard.models import CashFlow

    since = date.today() - timedelta(days=365)
    try:
        rows = (CashFlow.objects.filter(date__gte=since).exclude(source__in=("OPENING", "FX"))
                .exclude(cf_code__isnull=True).values("cf_code").annotate(s=Sum("amount_rub")))
        return {r["cf_code"]: r["s"] or 0.0 for r in rows}
    except Exception:  # noqa: BLE001 — витрина ещё не собрана
        return {}


def _group_ids() -> set:
    from gl.models import GLAccount

    return set(GLAccount.objects.filter(section__gte=20, children__isnull=False).values_list("pk", flat=True))


def _map_state(obj, turnover: float, groups: set | None = None) -> str:
    """ok / accrual / none / idle / noacc / new — как статья попадает в P&L."""
    if obj.mode == "NONE":
        # вне P&L по смыслу — инвестиционные, финансовые и технические статьи; проверяем только операционные
        if not (turnover and (obj.cf_item.code or "").startswith("1")):
            return "idle"
        note = obj.note or ""
        return "skip" if note and not note.startswith(NEW_NOTE) else "none"
    if obj.mode == "PL" and not obj.account_id:
        return "noacc"
    if (obj.note or "").startswith(NEW_NOTE):
        return "new"
    if obj.mode == "PL" and obj.account_id in (groups if groups is not None else _group_ids()):
        return "group"
    return "accrual" if obj.mode == "ACCRUAL" else "ok"


STATE_BADGE = {
    "ok": ("в P&L", "success", "check"),
    "accrual": ("из начислений 1С", "info", "description"),
    "idle": ("не в P&L", "gray", None),
    "none": ("не в P&L · есть оплаты", "danger", "error"),
    "skip": ("не в P&L · проверено", "gray", "check"),
    "noacc": ("не выбран счёт", "danger", "error"),
    "new": ("новая — проверьте счёт", "warning", "fiber_new"),
    "group": ("в P&L · «прочее» группы", "info", "subdirectory_arrow_right"),
}


class MapStateFilter(admin.SimpleListFilter):
    title = "Проверить"
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return [("problem", "Требует внимания"), ("group", "На счёте-группе («прочее»)"), ("none", "Не в P&L, но есть оплаты"),
                ("noacc", "Не выбран счёт"), ("new", "Новые статьи"), ("skip", "Не в P&L — проверено"), ("idle", "Не в P&L, оплат нет")]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        want = {"none", "noacc", "new"} if self.value() == "problem" else {self.value()}
        turnover, groups = _cf_turnover(), _group_ids()
        ids = [m.pk for m in queryset.select_related("cf_item")
               if _map_state(m, turnover.get(m.cf_item.code, 0.0), groups) in want]
        return queryset.filter(pk__in=ids)


@admin.register(CFPLMap)
class CFPLMapAdmin(RebuildMixin, AppModelAdmin):
    actions_list = ["rebuild_pl"]
    list_display = ("cf_code", "cf_name", "state_display", "turnover_display", "mode", "account",
                    "fallback_account", "with_vat", "department", "note")
    list_editable = ("mode", "account", "fallback_account", "with_vat", "department")
    list_filter = (MapStateFilter, ModeFilter, ("account", RelatedDropdownFilter))
    actions = ["mark_checked"]

    @admin.action(description="Проверено — убрать из «Требует внимания»")
    def mark_checked(self, request, queryset):
        from django.contrib import messages

        n = queryset.filter(note__startswith=NEW_NOTE).update(note="")
        m = queryset.filter(mode="NONE", note="").update(note=SKIP_NOTE)
        messages.success(request, f"Отмечено как проверенное: {n + m}.")

    def changelist_view(self, request, extra_context=None):
        from django.contrib import messages

        from ..services.seed import ensure_maps

        created = ensure_maps()          # новые статьи ДДС появляются здесь сразу
        if created:
            messages.warning(request, f"Добавлены новые статьи ДДС: {created}. По умолчанию они в «Прочих "
                                      f"расходах / доходах» — выберите счёт P&L и сохраните.")
        self._turnover = _cf_turnover()
        self._groups = _group_ids()
        if request.method == "GET" and not request.GET.get("state"):
            bad = [m for m in self.get_queryset(request)
                   if _map_state(m, self._turnover.get(m.cf_item.code, 0.0), self._groups)
                   in ("none", "noacc", "new")]
            fresh = [m for m in bad if (m.note or "").startswith(NEW_NOTE)]
            if fresh:
                messages.warning(request, "Новые статьи ДДС: " + ", ".join(
                    f"{m.cf_item.code} {m.cf_item.name} → {m.account or 'счёт не выбран'}" for m in fresh[:8])
                    + ". Проверьте счёт, затем отметьте их и выберите действие «Проверено».")
            if bad:
                messages.warning(request, format_html(
                    "Требуют внимания {} операционных статей ДДС: есть оплаты за год, но в P&L они не попадают "
                    "или счёт не выбран / не проверен. Если так и задумано — отметьте строки и выберите действие "
                    "«Проверено». <a href=\"?state=problem\" class=\"underline\">Показать</a>", len(bad)))
        return super().changelist_view(request, extra_context)

    def _turn(self, obj) -> float:
        return getattr(self, "_turnover", {}).get(obj.cf_item.code, 0.0)

    @admin.display(description="В P&L")
    def state_display(self, obj):
        from core.admins.badges import Badge

        label, style, icon = STATE_BADGE[_map_state(obj, self._turn(obj), getattr(self, "_groups", None))]
        return Badge(label, icon, style).badge

    @admin.display(description="Оплаты за 12 мес, ₽")
    def turnover_display(self, obj):
        return money_cell(self._turn(obj)) if self._turn(obj) else ""
    search_fields = ("cf_item__code", "cf_item__name", "note")
    list_per_page = 200
    ordering = ("cf_item__code",)

    def has_add_permission(self, request):
        return False        # строки создаются сами под каждую статью ДДС (при пересчёте P&L)

    def get_queryset(self, request):
        # статьи с подстатьями не показываем: в ДДС разносится только на подстатьи
        return super().get_queryset(request).select_related("cf_item").filter(cf_item__children__isnull=True)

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

            # группы тоже: иначе у статьи на группе поле пустое и при сохранении счёт стирается
            kwargs["queryset"] = GLAccount.objects.filter(section__gte=20).order_by("code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Intermediary)
class IntermediaryAdmin(RebuildMixin, AppModelAdmin):
    actions_list = ["rebuild_pl"]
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
class CommittentAdmin(RebuildMixin, AppModelAdmin):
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
    actions_list = ["export_xlsx", "upload_xlsx", "rebuild_pl"]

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



class PlDeptFilter(admin.SimpleListFilter):
    """Где сейчас ФОТ сотрудника в P&L (последние 12 месяцев)."""

    title = "ФОТ в P&L — подразделение"
    parameter_name = "pl_dept"

    def lookups(self, request, model_admin):
        from ..models import PLLine, PLSource

        names = (PLLine.objects.filter(source=PLSource.PAYROLL).values_list("department", flat=True)
                 .distinct().order_by("department"))
        return [(n, n) for n in names]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        from datetime import date

        from ..models import PLLine, PLSource

        t = date.today()
        refs = (PLLine.objects.filter(source=PLSource.PAYROLL, department=self.value(),
                                      period__gte=date(t.year - 1, t.month, 1))
                .values_list("ref", flat=True).distinct())
        return queryset.filter(name__in=list(refs))


class NewStaffFilter(admin.SimpleListFilter):
    title = "Новые сотрудники"
    parameter_name = "new"

    def lookups(self, request, model_admin):
        return (("1", "офис, без подразделения P&L — последний месяц ведомости"),
                ("3", "офис, без подразделения P&L — за 3 месяца"))

    def queryset(self, request, queryset):
        from ..services.staff_new import new_ids

        if self.value() in ("1", "3"):
            return queryset.filter(pk__in=new_ids(int(self.value())))
        return queryset


@admin.register(Employee)
class EmployeeAdmin(RebuildMixin, AppModelAdmin):
    actions_list = ["staff_xlsx", "staff_upload", "rebuild_pl"]

    @action(description="Загрузить из Excel", icon="upload", url_path="staff-upload")
    def staff_upload(self, request):
        from django.contrib import messages
        from django.shortcuts import redirect
        from django.template.response import TemplateResponse
        from django.urls import reverse

        from ..services.staff_new import load

        back = reverse("admin:pl_employee_changelist")
        if request.method != "POST":
            return TemplateResponse(request, "pl/staff_upload.html", {
                **self.admin_site.each_context(request), "title": "Сотрудники: загрузить из Excel",
                "opts": self.model._meta, "back": back})
        f = request.FILES.get("file")
        if not f:
            messages.warning(request, "Выберите файл")
            return redirect(request.path)
        try:
            st = load(f.read())
        except ValueError as e:
            messages.error(request, str(e))
            return redirect(request.path)
        except Exception:  # noqa: BLE001 — битый файл
            messages.error(request, "Не удалось прочитать файл — сохраните его как .xlsx")
            return redirect(request.path)
        n = len(st["changed"])
        if n:
            messages.success(request, f"Закреплено сотрудников: {n} — " + "; ".join(st["changed"][:20])
                             + ("…" if n > 20 else "") + ". Нажмите «P&L: пересчитать», чтобы ФОТ переехал.")
        else:
            messages.info(request, "Изменений нет" + (f": уже закреплены {st['same']}" if st["same"] else ""))
        if st["unknown_emp"]:
            messages.warning(request, "Не найдены сотрудники: " + ", ".join(st["unknown_emp"][:15]))
        if st["unknown_dept"]:
            messages.warning(request, "Нет таких подразделений: " + ", ".join(st["unknown_dept"]))
        if st["twins"]:
            messages.warning(request, "Однофамильцы с одинаковыми инициалами — закреплены оба, проверьте: "
                             + ", ".join(st["twins"]))
        return redirect(back)

    @action(description="Excel: сотрудники по фильтру", icon="table_view", url_path="staff-xlsx")
    def staff_xlsx(self, request):
        from urllib.parse import urlparse

        from django.http import QueryDict

        from core.reports.http import xlsx_response

        from ..services.staff_xlsx import staff_book

        # фильтры и поиск — из списка, откуда нажали кнопку
        query = urlparse(request.META.get("HTTP_REFERER", "")).query
        request.GET = QueryDict(query, mutable=False)
        cl = self.get_changelist_instance(request)
        qs = cl.get_queryset(request)
        note = ""
        if request.GET.get("pl_dept"):
            note = f"ФОТ в P&L: {request.GET['pl_dept']}"
        elif request.GET.get("q"):
            note = f"поиск: {request.GET['q']}"
        return xlsx_response(staff_book(qs, note), "Сотрудники")

    list_display = ("name", "position", "dept_payroll", "department", "last_period", "accrued")
    list_editable = ("department",)
    list_filter = (NewStaffFilter, PlDeptFilter, ("department", RelatedDropdownFilter))
    search_fields = ("name", "full_name", "position")
    list_per_page = 200

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _sum=Sum("payroll__amount", filter=Q(payroll__kind="PAYROLL")),
            _last=Count("payroll"),
        )

    @admin.display(description="Подразделение по ведомости (последний месяц)")
    def dept_payroll(self, obj):
        from ..services.build import Depts1C, clean_dept_1c

        name = (obj.payroll.exclude(dept_1c="").order_by("-period")
                .values_list("dept_1c", flat=True).first())
        if not name:
            return "—"
        ours = Depts1C().find(name)
        if ours:
            return ours.name
        return format_html('{} <span class="pk-chip pk-chip-bad">не сопоставлено</span>', clean_dept_1c(name))

    @admin.display(description="Последний месяц")
    def last_period(self, obj):
        p = obj.payroll.order_by("-period").values_list("period", flat=True).first()
        return f"{p:%m.%Y}" if p else ""

    @admin.display(description="Начислено всего, ₽", ordering="_sum")
    def accrued(self, obj):
        from django.urls import reverse

        url = reverse("admin:pl_employee_payroll", args=[obj.pk])
        return format_html('<a href="{}" title="Начисления по месяцам">{}</a>', url, money_cell(obj._sum or 0))

    def get_urls(self):
        from django.urls import path

        return [path("<int:pk>/payroll/", self.admin_site.admin_view(self.payroll_view), name="pl_employee_payroll"),
                *super().get_urls()]

    def payroll_view(self, request, pk):
        """Начисления сотрудника по месяцам: зарплата, взносы, ГПХ, подразделение по ведомости."""
        from collections import defaultdict

        from django.shortcuts import get_object_or_404
        from django.template.response import TemplateResponse

        from ..services.build import Depts1C, clean_dept_1c

        emp = get_object_or_404(Employee, pk=pk)
        kinds = [("PAYROLL", "Зарплата"), ("CONTRIB", "Взносы"), ("GPH", "ГПХ"), ("GPH_FEE", "Взносы с ГПХ")]
        by = defaultdict(lambda: defaultdict(float))
        dept = {}
        for period, kind, amount, d1c in emp.payroll.order_by("period").values_list("period", "kind", "amount", "dept_1c"):
            by[period][kind] += amount or 0
            if d1c:
                dept[period] = d1c
        used = [k for k, _ in kinds if any(by[p].get(k) for p in by)]
        finder = Depts1C()
        years = defaultdict(list)
        for period in sorted(by, reverse=True):
            d1c = dept.get(period, "")
            ours = emp.department.name if emp.department_id else (finder.find(d1c).name if d1c and finder.find(d1c)
                                                                  else "Не распределено")
            vals = [by[period].get(k, 0) for k in used]
            years[period.year].append({"period": period, "cells": [money_cell(v) for v in vals],
                                       "total": money_cell(sum(vals)), "d1c": clean_dept_1c(d1c) if d1c else "—",
                                       "pl": ours})
        blocks = []
        for y in sorted(years, reverse=True):
            tot = [sum(by[p].get(k, 0) for p in by if p.year == y) for k in used]
            blocks.append({"year": y, "rows": years[y], "cells": [money_cell(v) for v in tot],
                           "total": money_cell(sum(tot))})
        return TemplateResponse(request, "pl/staff_payroll.html", {
            **self.admin_site.each_context(request), "title": f"{emp.name} — начисления по месяцам",
            "opts": self.model._meta, "emp": emp, "heads": [n for k, n in kinds if k in used], "blocks": blocks,
            "back": request.META.get("HTTP_REFERER") or ""})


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
            ("receipt", "По приходу"),
            ("ratio", "Оценка по доле группы (нет прихода)"),
            ("1", "Оценка или не найдена"),
            ("none", "Не найдена"),
            ("loss", "Продажи в убыток (себестоимость по приходу выше выручки)"),
        ]

    def queryset(self, request, queryset):
        from django.db.models import Q

        v = self.value()
        goods = Q(is_service=False) & ~Q(qty=0) & ~Q(doc_type__startswith="Корректировка")
        if v == "receipt":
            return queryset.filter(est_method="RECEIPT")
        if v == "ratio":
            return queryset.filter(est_method="RATIO")
        if v == "1":
            return queryset.filter(goods).exclude(est_method="RECEIPT")
        if v == "none":
            return queryset.filter(goods, est_method="", cost_total=0)
        if v == "loss":
            from django.db.models import F

            return queryset.filter(est_method="RECEIPT", qty__gt=0, rc_net__gt=F("revenue_net") - F("rc_duty"))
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
    list_display = ("date", "doc_type", "department", "item", "qty", "rev", "rev_net", "rc", "margin", "est", "cost",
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

    @admin.display(description="Для сверки: с/с 1С", ordering="cost_total")
    def cost(self, o):
        return money_cell(o.cost_total) if o.cost_total else ""

    @admin.display(description="С/с по приходу", ordering="rc_net")
    def rc(self, o):
        v = o.rc_net + o.rc_duty
        return money_cell(v) if v else ""

    @admin.display(description="Маржа по приходу")
    def margin(self, o):
        c = o.rc_net + o.rc_duty
        if not c or not o.revenue_net or o.qty <= 0:
            return ""
        return money_cell(o.revenue_net - c)

    @admin.display(description="Оценка по группе", ordering="cost_est")
    def est(self, o):
        return money_cell(o.cost_est) if o.cost_est else ""

    @admin.display(description="Посреднику", ordering="fee")
    def fee_cell(self, o):
        return money_cell(o.fee) if o.fee else ""


@admin.register(IncomeLine)
class IncomeLineAdmin(ReadOnly):
    list_display = ("date", "number", "supplier", "item", "warehouse", "qty", "amount", "duty_cell", "operation")
    actions_list = ["check_link"]

    @action(description="Проверка приходов", icon="rule", url_path="check-link")
    def check_link(self, request):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(reverse("admin:pl_incomeline_check"))

    def get_urls(self):
        from django.urls import path

        return [path("check/", self.admin_site.admin_view(self.check_view), name="pl_incomeline_check"),
                *super().get_urls()]

    def check_view(self, request):
        from django.template.response import TemplateResponse
        from django.urls import reverse

        from dashboard.admin.common import money

        from ..services import income_check

        show_old = request.GET.get("old") == "1"
        res = income_check.check(old=show_old)
        if request.GET.get("export") == "xlsx":
            from core.reports.http import xlsx_response

            return xlsx_response(income_check.workbook(res), "Проверка приходов")
        for d in res["docs"]:
            for k in ("amount", "amount_bad", "expected", "excess"):
                d[k + "_v"] = money(d[k])
            d["lines_url"] = reverse("admin:pl_incomeline_changelist") + "?q=" + d["number"]
            for x in d["items"]:
                x["amount_v"], x["unit_v"] = money(x["amount"]), money(x["unit"])
                x["ref_v"] = money(x["ref"]) if x["ref"] else ""
                x["ratio_v"] = f"×{x['ratio']:,.1f}".replace(",", " ") if x["ratio"] else ""
        return TemplateResponse(request, "pl/income_check.html", {
            **self.admin_site.each_context(request), "title": "Проверка приходов", "res": res,
            "excess_v": money(res["excess"]), "amount_v": money(res["amount"]), "show_old": show_old, "limit_1c": income_check.LIMIT_1C, "limit_sale": income_check.LIMIT_SALE,
        })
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
    list_display = ("period", "employee", "dept_1c", "dept", "kind", "amount_cell")
    list_filter = ("kind", "dept_1c", ("employee__department", RelatedDropdownFilter))
    search_fields = ("employee__name",)
    date_hierarchy = "period"
    list_select_related = ("employee__department",)

    @admin.display(description="Подразделение (наше)")
    def dept(self, o):
        from ..services.build import Depts1C

        if o.dept_1c:
            return Depts1C().find(o.dept_1c) or "не сопоставлено"
        return o.employee.department or "—"

    @admin.display(description="Сумма, ₽", ordering="amount")
    def amount_cell(self, o):
        return money_cell(o.amount)
