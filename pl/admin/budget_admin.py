"""Бюджет: сценарии, редактор по правилам, бюджет денег, календарь маркетинга."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Sum
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from core.admins.base_admin import AppModelAdmin
from dashboard.admin.common import money, money_cell
from gl.models import GLAccount

from ..models import (
    BudgetCell, BudgetLine, BudgetMethod, BudgetStatus, BudgetValue, BudgetVersion, CampaignChannel, CampaignStatus,
    CashBudgetLine, CashTerm, Department, MarketingCampaign,
)
from ..services import budget as eng
from ..services.seed import COMMON, COMPANY

MONTHS = eng.MONTHS
MONTHS_FULL = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
               "ноябрь", "декабрь"]
KNOBS = ["revenue_growth", "cost_inflation", "rent_index", "rent_index_month", "payroll_index", "payroll_index_month",
         "contrib_rate", "dev_pct", "dev_abs", "cash_opening"]

METHOD_HELP = {
    BudgetMethod.LY: "Факт того же месяца базы × (1 + %). Сохраняет сезонность. Пусто — рост из допущений сценария.",
    BudgetMethod.AVG: "Среднее за месяц базы × (1 + %), одинаково во все месяцы. Для нерегулярных расходов.",
    BudgetMethod.PCT_REV: "Доля от выручки этого подразделения в бюджете. Пусто — доля как в базе.",
    BudgetMethod.PCT_COGS: "Доля от себестоимости товаров подразделения (доставка, таможня, упаковка). Пусто — как в базе.",
    BudgetMethod.PCT_ACC: "Доля от другой статьи бюджета (взносы от ФОТ). Пусто — как в базе / ставка сценария.",
    BudgetMethod.FIXED: "Сумма в месяц (пусто — среднее последних 3 мес. базы) + индексация с указанного месяца.",
    BudgetMethod.ANNUAL: "Сумма на год, разложенная по сезонности выручки компании.",
    BudgetMethod.NEW: "Новый магазин: площадь × выручка на м² (пусто — средняя по магазинам), с месяца открытия, "
                      "выход на полную выручку за N месяцев.",
    BudgetMethod.MKT: "Постоянная часть в месяц (пусто — среднее базы) + кампании календаря маркетинга.",
    BudgetMethod.MANUAL: "Только ручные суммы в ячейках (двойной клик по ячейке).",
    BudgetMethod.ZERO: "Строка не планируется.",
}
METHOD_FIELDS = {          # какие параметры нужны правилу
    BudgetMethod.LY: ["pct"], BudgetMethod.AVG: ["pct"], BudgetMethod.PCT_REV: ["pct"],
    BudgetMethod.PCT_COGS: ["pct"], BudgetMethod.PCT_ACC: ["pct", "ref_account"],
    BudgetMethod.FIXED: ["amount", "pct", "from_month"], BudgetMethod.ANNUAL: ["amount"],
    BudgetMethod.NEW: ["area", "amount", "from_month", "ramp"], BudgetMethod.MKT: ["amount"],
    BudgetMethod.MANUAL: [], BudgetMethod.ZERO: [],
}
FIELD_LABEL = {
    "pct": "Процент", "amount": "Сумма, ₽", "from_month": "С месяца", "ref_account": "От статьи",
    "area": "Площадь, м²", "ramp": "Выход на полную, мес.",
}
METHOD_PCT_LABEL = {BudgetMethod.LY: "Рост к базе, %", BudgetMethod.AVG: "Рост к среднему, %",
                    BudgetMethod.FIXED: "Индексация, %"}
METHOD_AMOUNT_LABEL = {BudgetMethod.FIXED: "Сумма в месяц, ₽", BudgetMethod.ANNUAL: "Сумма на год, ₽",
                       BudgetMethod.NEW: "Выручка на м² в месяц, ₽", BudgetMethod.MKT: "Постоянная часть в месяц, ₽"}


def _js(d) -> str:
    """JSON для атрибута x-data в одинарных кавычках."""
    return json.dumps({str(k): v for k, v in d.items()}, ensure_ascii=False).replace("'", "\\u0027")


LINE_FIELDS = ["method", "pct", "amount", "from_month", "area", "ramp", "note"]


def _line_json(l) -> dict | None:
    if l is None:
        return None
    d = {f: (str(getattr(l, f)) if getattr(l, f) is not None else None) for f in LINE_FIELDS}
    d["ref_account"] = l.ref_account.code if l.ref_account_id else None
    d["chip"] = l.chip
    return d


def _log(request, v, kind, **kw):
    from ..models import BudgetEdit

    BudgetEdit.objects.create(version=v, kind=kind, user=request.user.get_username()[:150], **kw)


def _amt(x):
    return None if x is None else float(x)


def _dec(v):
    v = (v or "").replace(" ", "").replace("\u00a0", "").replace(",", ".").strip()
    if not v:
        return None
    try:
        return Decimal(v)
    except InvalidOperation:
        raise ValueError(f"не число: {v}")


class BudgetVersionForm(forms.ModelForm):
    class Meta:
        model = BudgetVersion
        fields = ["year", "name", *KNOBS, "base_from", "base_to", "note"]


@admin.register(BudgetVersion)
class BudgetVersionAdmin(AppModelAdmin):
    list_display = ("title_display", "status_display", "is_main", "revenue_display", "ebitda_display",
                    "base_display", "computed_at")
    list_filter = ("year", "status")
    actions_list = ["new_budget_link"]
    form = BudgetVersionForm
    fieldsets = (
        (None, {"fields": (("year", "name"), "note")}),
        ("Допущения", {"fields": (("revenue_growth", "cost_inflation"), ("rent_index", "rent_index_month"),
                                  ("payroll_index", "payroll_index_month"), "contrib_rate")}),
        ("База и подсветка", {"fields": (("base_from", "base_to"), ("dev_pct", "dev_abs"), "cash_opening")}),
    )

    def get_urls(self):
        v = self.admin_site.admin_view
        return [
            path("new/", v(self.new_view), name="pl_budget_new"),
            path("<int:pk>/edit/", v(self.editor_view), name="pl_budget_edit"),
            path("<int:pk>/rule/", v(self.rule_view), name="pl_budget_rule"),
            path("<int:pk>/cell/", v(self.cell_view), name="pl_budget_cell"),
            path("<int:pk>/cellform/", v(self.cell_form_view), name="pl_budget_cellform"),
            path("<int:pk>/history/", v(self.history_view), name="pl_budget_history"),
            path("<int:pk>/revert/<int:eid>/", v(self.revert_view), name="pl_budget_revert"),
            path("<int:pk>/knobs/", v(self.knobs_view), name="pl_budget_knobs"),
            path("<int:pk>/do/<str:what>/", v(self.do_view), name="pl_budget_do"),
            path("<int:pk>/compare/", v(self.compare_view), name="pl_budget_compare"),
            path("<int:pk>/cash/", v(self.cash_view), name="pl_budget_cash"),
            path("<int:pk>/cash/cell/", v(self.cash_cell_view), name="pl_budget_cash_cell"),
            path("<int:pk>/book/", v(self.book_view), name="pl_budget_book"),
            path("<int:pk>/xlsx-template/", v(self.xlsx_template_view), name="pl_budget_xlsx_template"),
            path("<int:pk>/xlsx-upload/", v(self.xlsx_upload_view), name="pl_budget_xlsx_upload"),
            path("<int:pk>/cash/xlsx-template/", v(self.cash_xlsx_template_view), name="pl_budget_cash_xlsx_template"),
            path("<int:pk>/cash/xlsx-upload/", v(self.cash_xlsx_upload_view), name="pl_budget_cash_xlsx_upload"),
            *super().get_urls(),
        ]

    # --- список

    @action(description="Новый бюджет", url_path="new-budget-link", icon="add", variant=ActionVariant.PRIMARY)
    def new_budget_link(self, request):
        return redirect(reverse("admin:pl_budget_new"))

    def get_queryset(self, request):
        return super().get_queryset(request)

    @display(description="Бюджет", ordering="year")
    def title_display(self, obj):
        return format_html('<a href="{}" class="font-semibold">{} · {}</a>',
                           reverse("admin:pl_budget_edit", args=[obj.pk]), obj.year, obj.name)

    @display(description="Статус", label={"Черновик": "info", "Утверждён": "success", "Архив": "gray"})
    def status_display(self, obj):
        return obj.get_status_display()

    def _total(self, obj, sections):
        return BudgetValue.objects.filter(version=obj, section__in=sections).exclude(source="ALLOC") \
                   .aggregate(s=Sum("amount"))["s"] or 0

    @display(description="Выручка, ₽")
    def revenue_display(self, obj):
        return money_cell(self._total(obj, [21]))

    @display(description="EBITDA, ₽")
    def ebitda_display(self, obj):
        return money_cell(self._total(obj, [21, 22, 23, 24]), signed=True)

    @display(description="База")
    def base_display(self, obj):
        return f"{obj.base_from:%m.%Y} – {obj.base_to:%m.%Y}"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return redirect(reverse("admin:pl_budget_edit", args=[object_id]))

    def add_view(self, request, form_url="", extra_context=None):
        return redirect(reverse("admin:pl_budget_new"))

    # --- новый

    def new_view(self, request):
        if not self.has_add_permission(request):
            raise PermissionDenied
        if request.method == "POST":
            try:
                year = int(request.POST.get("year"))
            except (TypeError, ValueError):
                messages.error(request, "Укажите год")
                return redirect(reverse("admin:pl_budget_new"))
            name = (request.POST.get("name") or "Базовый").strip()[:100]
            v = eng.create_version(year, name)
            messages.success(request, f"Бюджет {v} собран из факта {eng.base_window_text(v)}: "
                                      f"{v.lines.count()} правил. Поправьте допущения и правила — цифры пересчитаются.")
            return redirect(reverse("admin:pl_budget_edit", args=[v.pk]))
        lo, hi = eng.default_window()
        return TemplateResponse(request, "pl/budget/new.html", {
            **self.admin_site.each_context(request), "title": "Новый бюджет", "opts": self.model._meta,
            "year": date.today().year + 1, "base_from": lo, "base_to": hi,
        })

    # --- редактор

    def editor_view(self, request, pk):
        from ..services.budget_view import grid

        v = get_object_or_404(BudgetVersion, pk=pk)
        dept = request.GET.get("dept", "")
        alloc = request.GET.get("alloc") == "1"
        unit = "pct" if request.GET.get("unit") == "pct" else "rub"
        g = grid(v, dept, alloc, unit)
        used = set(BudgetLine.objects.filter(version=v).values_list("department__name", flat=True))
        depts = [d for d in Department.objects.order_by("sort", "name").values_list("name", flat=True) if d in used]
        base_window = eng.base_window_text(v)

        def kpi(label, plan, base_v, pct_of=None):
            d = (plan - base_v) / abs(base_v) * 100 if base_v else None
            sub = (f"{'+' if d >= 0 else '−'}{abs(d):.1f}% к базе".replace(".", ",") if d is not None else "")
            if pct_of:
                sub = (f"{plan / pct_of * 100:.1f}% выручки".replace(".", ",") + (f" · {sub}" if sub else ""))
            return {"label": label, "value": money(plan), "sub": sub,
                    "tone": "plain" if plan >= 0 else "neg"}

        kpis = [kpi("Выручка", g["revenue"], g["revenue_base"]),
                kpi("Валовая прибыль", g["gross"], g["gross_base"], g["revenue"] or None),
                kpi("EBITDA", g["ebitda"], g["ebitda_base"], g["revenue"] or None),
                kpi("Чистая прибыль", g["net"], g["net_base"], g["revenue"] or None)]
        q = {k: val for k, val in (("dept", dept), ("alloc", "1" if alloc else ""), ("unit", "pct" if unit == "pct"
                                                                                       else "")) if val}
        from urllib.parse import urlencode

        return TemplateResponse(request, "pl/budget/editor.html", {
            **self.admin_site.each_context(request),
            "title": f"Бюджет {v}", "opts": self.model._meta, "v": v, "g": g, "rows": g["rows"],
            "open_state": json.dumps(g["open_state"]), "kpis": kpis, "months": MONTHS,
            "dept": dept, "depts": depts, "alloc": alloc, "unit": unit, "base_window": base_window,
            "base_mode": ("year" if (v.base_from, v.base_to) == (date(v.year - 1, 1, 1), date(v.year - 1, 12, 1))
                          else "rolling" if (v.base_from, v.base_to) == eng.default_window() else "custom"),
            "prev_year": v.year - 1,
            "versions": BudgetVersion.objects.filter(year=v.year), "locked": v.locked,
            "q_dept": urlencode({k: x for k, x in q.items() if k != "dept"}),
            "q_alloc": urlencode({k: x for k, x in q.items() if k != "alloc"}),
            "q_unit": urlencode({k: x for k, x in q.items() if k != "unit"}),
            "q_all": urlencode(q), "n_cells": v.cells.count(),
            "knobs": self._knobs(v), "month_choices": list(enumerate(MONTHS, start=1)),
            "accounts": GLAccount.objects.filter(section__gte=20, children__isnull=True).order_by("code"),
            "campaigns": MarketingCampaign.objects.exclude(status=CampaignStatus.CANCEL)
                         .filter(date_from__year__lte=v.year, date_to__year__gte=v.year).count(),
        })

    @staticmethod
    def _knobs(v):
        return [
            ("revenue_growth", "Рост выручки, %", v.revenue_growth, "к тому же месяцу базы"),
            ("cost_inflation", "Рост прочих расходов, %", v.cost_inflation, "для «как в базе ± %»"),
            ("rent_index", "Индексация аренды, %", v.rent_index, None),
            ("rent_index_month", "с месяца", v.rent_index_month, "month"),
            ("payroll_index", "Индексация ФОТ, %", v.payroll_index, None),
            ("payroll_index_month", "с месяца", v.payroll_index_month, "month"),
            ("contrib_rate", "Взносы, % от ФОТ", v.contrib_rate, "пусто — как в базе"),
        ]

    def _guard(self, request, v):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if v.locked:
            raise PermissionDenied("Бюджет утверждён — верните в черновик, чтобы менять")

    def knobs_view(self, request, pk):
        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        try:
            for f in KNOBS:
                if f not in request.POST:
                    continue
                raw = request.POST.get(f, "")
                if f.endswith("_month"):
                    setattr(v, f, int(raw or 1))
                elif f in ("contrib_rate", "cash_opening"):
                    setattr(v, f, _dec(raw))
                else:
                    setattr(v, f, _dec(raw) or 0)
            v.save()
        except ValueError as e:
            messages.error(request, str(e))
            return redirect(request.META.get("HTTP_REFERER") or reverse("admin:pl_budget_edit", args=[pk]))
        eng.compute(v)
        messages.success(request, "Допущения сохранены, бюджет пересчитан")
        return redirect(request.META.get("HTTP_REFERER") or reverse("admin:pl_budget_edit", args=[pk]))

    def xlsx_template_view(self, request, pk):
        """Шаблон P&L: одной книгой или архивом — файл на каждое подразделение."""
        import zipfile
        from io import BytesIO

        from django.utils.http import content_disposition_header

        from core.reports.http import xlsx_response

        from ..services import budget_pl_io

        v = get_object_or_404(BudgetVersion, pk=pk)
        vat = request.GET.get("vat") != "0"
        dept = request.GET.get("dept") or None
        mode = "с НДС" if vat else "без НДС"
        if request.GET.get("zip") and not dept:
            buf = BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for d in budget_pl_io.depts(v):
                    safe = "".join(ch if ch not in '\\/:*?"<>|' else " " for ch in d)
                    z.writestr(f"Бюджет P&L {v.year} — {safe} ({mode}).xlsx", budget_pl_io.template(v, vat, d))
            resp = HttpResponse(buf.getvalue(), content_type="application/zip")
            resp["Content-Disposition"] = content_disposition_header(
                True, f"Бюджет P&L {v.year} {v.name} — по подразделениям ({mode}).zip")
            return resp
        name = f"Бюджет P&L {v.year} {v.name} — {dept or 'шаблон'} ({mode})"
        return xlsx_response(budget_pl_io.template(v, vat, dept), name)

    def xlsx_upload_view(self, request, pk):
        """Загрузка шаблонов: один или несколько .xlsx, или .zip с файлами подразделений."""
        import zipfile
        from io import BytesIO

        from django.contrib import messages

        from ..services import budget_io
        from ..services.pulse import plural

        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        back = redirect(reverse("admin:pl_budget_edit", args=[v.pk]))
        files = request.FILES.getlist("file")
        if request.method != "POST" or not files:
            messages.warning(request, "Выберите файл шаблона")
            return back
        books = []                                   # (имя, байты)
        for f in files:
            data = f.read()
            if f.name.lower().endswith(".zip"):
                try:
                    with zipfile.ZipFile(BytesIO(data)) as z:
                        books += [(n.rsplit("/", 1)[-1], z.read(n)) for n in z.namelist()
                                  if n.lower().endswith(".xlsx") and not n.rsplit("/", 1)[-1].startswith(("~$", "."))]
                except zipfile.BadZipFile:
                    messages.error(request, f"{f.name}: архив не открывается")
            else:
                books.append((f.name, data))
        total, by_dept, vat_modes, errors = 0, {}, set(), []
        for name, data in books:
            try:
                st = budget_io.load(v, data, request.user.get_username())
            except ValueError as e:
                errors.append(f"{name}: {e}")
                continue
            except Exception:  # noqa: BLE001 — битый файл
                errors.append(f"{name}: не удалось прочитать — сохраните как .xlsx")
                continue
            total += st["changed"]
            for d, c in (st.get("by_dept") or {}).items():
                by_dept[d] = by_dept.get(d, 0) + c
            if "vat" in st:
                vat_modes.add(st["vat"])
        for e in errors:
            messages.error(request, e)
        if total:
            eng.compute(v)
            parts = ", ".join(f"{d} — {c}" for d, c in by_dept.items() if c)
            note = "суммы с НДС пересчитаны без НДС" if True in vat_modes else "без НДС"
            messages.success(request, f"Загружено: {total} {plural(total, 'сумма', 'суммы', 'сумм')} "
                                      f"из {len(books)} {plural(len(books), 'файла', 'файлов', 'файлов')}"
                                      + (f" ({parts}; {note})" if parts else "")
                                      + ". Все изменения — в «Истории правок», их можно откатить.")
            untouched = [d for d, c in by_dept.items() if not c]
            if untouched:
                messages.info(request, "Без изменений: " + ", ".join(untouched))
        elif not errors:
            messages.info(request, "Изменений нет: суммы в файлах совпадают с бюджетом")
        return back

    def cash_xlsx_template_view(self, request, pk):
        from core.reports.http import xlsx_response

        from ..services import budget_io

        v = get_object_or_404(BudgetVersion, pk=pk)
        dept = request.GET.get("dept") or None
        name = f"Бюджет денег {v.year} {v.name} — " + (dept or "шаблон для подразделений")
        return xlsx_response(budget_io.cash_template(v, dept), name)

    def cash_xlsx_upload_view(self, request, pk):
        from django.contrib import messages

        from ..services import budget_io
        from ..services.pulse import plural

        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        back = redirect(reverse("admin:pl_budget_cash", args=[v.pk]))
        f = request.FILES.get("file")
        if request.method != "POST" or not f:
            messages.warning(request, "Выберите файл шаблона")
            return back
        try:
            st = budget_io.cash_load(v, f.read(), request.user.get_username())
        except ValueError as e:
            messages.error(request, str(e))
            return back
        except Exception:  # noqa: BLE001
            messages.error(request, "Не удалось прочитать файл — сохраните его как .xlsx и загрузите снова")
            return back
        n = st["changed"]
        if n:
            parts = ", ".join(f"{d} — {k}" for d, k in st.get("by_dept", {}).items() if k)
            messages.success(request, f"Загружено: {n} {plural(n, 'сумма', 'суммы', 'сумм')} ({parts}). "
                                      "Все изменения — в «Истории правок», их можно откатить.")
        else:
            messages.info(request, "Изменений нет: суммы в файле совпадают с бюджетом денег")
        return back

    def cell_view(self, request, pk):
        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        p = request.POST
        dept = Department.objects.filter(name=p.get("dept", "")).first()
        if dept is None:
            return HttpResponse("Выберите подразделение", status=400)
        acc = get_object_or_404(GLAccount, code=p.get("acc", ""))
        raw = p.get("month", "")
        months = list(range(1, 13)) if raw == "all" or p.get("all") else \
            [int(m) for m in raw.split(",") if m.strip().isdigit()]
        try:
            amount = _dec(p.get("amount"))
        except ValueError as e:
            return HttpResponse(str(e), status=400)
        # расходы вводятся положительным числом — знак по разделу P&L
        signed = None if amount is None else (amount if acc.section == 21 or amount < 0 else -amount)
        for m in months:
            cur = BudgetCell.objects.filter(version=v, department=dept, account=acc, month=m).first()
            old = _amt(cur.amount) if cur else None
            if signed is None:
                if cur:
                    cur.delete()
            else:
                BudgetCell.objects.update_or_create(version=v, department=dept, account=acc, month=m,
                                                    defaults={"amount": signed})
            if old != _amt(signed):
                _log(request, v, "CELL", department=dept.name, code=acc.code, label=acc.name, month=m,
                     old={"amount": old}, new={"amount": _amt(signed)})
        eng.compute(v)
        resp = HttpResponse("ok")
        resp["HX-Refresh"] = "true"
        return resp

    def cell_form_view(self, request, pk):
        """Ручная сумма с уровня «Вся компания»: выбрать подразделение."""
        v = get_object_or_404(BudgetVersion, pk=pk)
        acc = get_object_or_404(GLAccount, code=request.GET.get("acc", ""))
        m = int(request.GET.get("m") or 1)
        cur = {d: a for d, a in BudgetValue.objects.filter(version=v, account_code=acc.code, month=m, source="PLAN")
               .values_list("department").annotate(s=Sum("amount"))}
        names = list(BudgetLine.objects.filter(version=v, account=acc).values_list("department__name", flat=True))
        names += [d for d in cur if d not in names]
        names.sort(key=lambda d: -abs(cur.get(d, 0)))
        manual = set(BudgetCell.objects.filter(version=v, account=acc, month=m)
                     .values_list("department__name", flat=True))
        rows = [{"d": d, "v": money(cur.get(d, 0)), "manual": d in manual} for d in names]
        all_depts = [d for d in Department.objects.filter(is_active=True).order_by("sort", "name")
                     .values_list("name", flat=True) if d not in names]
        return TemplateResponse(request, "pl/budget/cell_form.html", {
            "v": v, "acc": acc, "m": m, "month": MONTHS_FULL[m - 1], "rows": rows, "all_depts": all_depts, "locked": v.locked,
            "expense": acc.section != 21,
        })

    def rule_view(self, request, pk):
        v = get_object_or_404(BudgetVersion, pk=pk)
        dept_name = request.GET.get("dept") or request.POST.get("dept", "")
        code = request.GET.get("acc") or request.POST.get("acc", "")
        acc = GLAccount.objects.filter(code=code).first() if code else None
        dept = Department.objects.filter(name=dept_name).first() if dept_name else None
        line = (BudgetLine.objects.filter(version=v, department=dept, account=acc).first()
                if dept and acc else None)
        siblings = BudgetLine.objects.filter(version=v, account=acc).select_related("department") if acc else []

        if request.method == "POST":
            self._guard(request, v)
            p = request.POST
            if not acc:
                acc = GLAccount.objects.filter(code=p.get("new_acc", "")).first()
            meth = p.get("method")
            if not acc or meth not in BudgetMethod.values:
                return HttpResponse('<div class="pk-dd-empty">Выберите счёт и правило</div>')
            try:
                vals = {
                    "method": meth, "pct": _dec(p.get("pct")), "amount": _dec(p.get("amount")),
                    "from_month": int(p["from_month"]) if p.get("from_month") else None,
                    "ref_account": GLAccount.objects.filter(code=p.get("ref_account", "")).first(),
                    "area": _dec(p.get("area")), "ramp": int(p["ramp"]) if p.get("ramp") else None,
                    "note": (p.get("note") or "")[:300],
                }
            except ValueError as e:
                return HttpResponse(f'<div class="pk-dd-empty">{e}</div>')
            if p.get("scope") == "all" or not dept:
                targets = list(Department.objects.filter(pk__in=BudgetLine.objects.filter(version=v, account=acc)
                                                        .values("department")))
                if dept and dept not in targets:
                    targets.append(dept)
            else:
                targets = [dept]
            before = {d.name: _line_json(BudgetLine.objects.filter(version=v, department=d, account=acc)
                                         .select_related("ref_account").first()) for d in targets}
            for d in targets:
                BudgetLine.objects.update_or_create(version=v, department=d, account=acc, defaults=vals)
            cleared = []
            if p.get("clear_cells"):
                qs = BudgetCell.objects.filter(version=v, account=acc, department__in=targets)
                cleared = [{"dept": c.department.name, "acc": acc.code, "month": c.month, "amount": _amt(c.amount)}
                           for c in qs.select_related("department")]
                qs.delete()
            eng.compute(v)
            after = {d.name: _line_json(BudgetLine.objects.filter(version=v, department=d, account=acc)
                                        .select_related("ref_account").first()) for d in targets}
            _log(request, v, "RULE", department=dept.name if len(targets) == 1 else f"{len(targets)} подразделений",
                 code=acc.code, label=acc.name, old={"lines": before, "cells": cleared}, new={"lines": after})
            resp = HttpResponse("ok")
            resp["HX-Refresh"] = "true"
            return resp

        cur = line or (siblings[0] if siblings else None)
        return TemplateResponse(request, "pl/budget/rule_form.html", {
            "v": v, "dept": dept_name, "acc": acc, "line": cur, "own": line is not None,
            "siblings": siblings, "methods": BudgetMethod.choices, "help": _js({k: str(x) for k, x in METHOD_HELP.items()}),
            "fields": _js(METHOD_FIELDS), "pct_labels": _js(METHOD_PCT_LABEL), "amount_labels": _js(METHOD_AMOUNT_LABEL),
            "months": list(enumerate(MONTHS, start=1)), "locked": v.locked,
            "accounts": GLAccount.objects.filter(section__gte=20, children__isnull=True).order_by("code"),
            "cells_n": BudgetCell.objects.filter(version=v, account=acc, **({"department": dept} if dept else {}))
                       .count() if acc else 0,
        })

    def do_view(self, request, pk, what):
        v = get_object_or_404(BudgetVersion, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request):
            raise PermissionDenied
        back = request.META.get("HTTP_REFERER") or reverse("admin:pl_budget_edit", args=[pk])
        if what == "recalc":
            eng.compute(v)
            messages.success(request, "Бюджет пересчитан по свежему факту и календарю маркетинга")
        elif what in ("base_rolling", "base_year"):
            self._guard(request, v)
            if what == "base_year":
                lo, hi = date(v.year - 1, 1, 1), date(v.year - 1, 12, 1)
            else:
                lo, hi = eng.default_window()
            v.base_from, v.base_to = lo, hi
            v.save(update_fields=["base_from", "base_to"])
            added, fixed = eng.generate_lines(v), eng.fix_oneoffs(v)
            eng.compute(v)
            msg = f"База — {eng.base_window_text(v)}, бюджет пересчитан. Ручные суммы не тронуты."
            if added:
                msg += f" Новых статей из факта: {added}."
            if fixed:
                msg += f" Разовых статей переведено на «как в базе по месяцам»: {fixed}."
            last = eng.default_window()[1]
            if hi > last:
                msg += f" Внимание: месяцы после {MONTHS[last.month - 1].lower()} {last.year} ещё не закрыты — в базе они неполные."
            messages.success(request, msg)
        elif what == "regen":
            self._guard(request, v)
            n, fixed = eng.generate_lines(v), eng.fix_oneoffs(v)
            eng.compute(v)
            messages.success(request, f"Добавлено правил для новых строк факта: {n}"
                                      + (f"; разовых статей — по месяцам как в базе: {fixed}" if fixed else ""))
        elif what == "approve":
            v.status, v.approved_at = BudgetStatus.APPROVED, timezone.now()
            if request.POST.get("main") or not BudgetVersion.objects.filter(year=v.year, is_main=True).exclude(pk=v.pk):
                BudgetVersion.objects.filter(year=v.year).update(is_main=False)
                v.is_main = True
            v.save()
            eng.compute(v)
            messages.success(request, f"Бюджет {v} утверждён" + (" и стал основным для план-факта" if v.is_main else ""))
        elif what == "draft":
            v.status = BudgetStatus.DRAFT
            v.save(update_fields=["status"])
            messages.info(request, "Бюджет снова черновик — можно менять")
        elif what == "main":
            BudgetVersion.objects.filter(year=v.year).update(is_main=False)
            v.is_main = True
            v.save(update_fields=["is_main"])
            messages.success(request, f"{v} — основной для план-факта")
        elif what == "copy":
            name = (request.POST.get("name") or f"{v.name} — копия").strip()[:100]
            nv = eng.copy_version(v, name)
            messages.success(request, f"Создан сценарий «{nv.name}» — меняйте допущения и сравнивайте")
            return redirect(reverse("admin:pl_budget_edit", args=[nv.pk]))
        elif what == "delete_cash_cells":
            self._guard(request, v)
            gone = [{"cf": c.cf_item.code, "month": c.month, "amount": _amt(c.amount),
                     "dept": c.department.name if c.department_id else ""}
                    for c in v.cash_cells.select_related("cf_item", "department")]
            n = len(gone)
            v.cash_cells.all().delete()
            if n:
                _log(request, v, "RESET", label=f"Бюджет денег: сброшено ручных сумм — {n}", old={"cash": gone})
            messages.info(request, f"Ручные суммы бюджета денег сброшены: {n}")
        elif what == "delete_cells":
            self._guard(request, v)
            gone = [{"dept": c.department.name, "acc": c.account.code, "month": c.month, "amount": _amt(c.amount)}
                    for c in v.cells.select_related("department", "account")]
            n = len(gone)
            v.cells.all().delete()
            if n:
                _log(request, v, "RESET", label=f"P&L: сброшено ручных сумм — {n}", old={"cells": gone})
            eng.compute(v)
            messages.info(request, f"Ручные правки сброшены: {n}")
        return redirect(back)

    # --- сравнение сценариев

    def compare_view(self, request, pk):
        from ..services.budget_view import grid

        v = get_object_or_404(BudgetVersion, pk=pk)
        dept = request.GET.get("dept", "")
        versions = list(BudgetVersion.objects.filter(year=v.year).order_by("-is_main", "name"))
        grids = [(x, grid(x, dept)) for x in versions]
        base_rows = grids[0][1]["rows"]
        rows = []
        for i, r in enumerate(base_rows):
            if r["kind"] in ("sub", "pctrow"):
                continue
            vals = []
            for x, gg in grids:
                rr = next((y for y in gg["rows"] if y["kind"] == r["kind"] and y["label"] == r["label"]), None)
                vals.append(rr["raw"][12] if rr and isinstance(rr["raw"][12], (int, float)) else None)
            base_v = r["raw"][13] if isinstance(r["raw"][13], (int, float)) else None
            rows.append({"kind": r["kind"], "label": r["label"], "code": r.get("code_short", ""),
                         "base": money(base_v) if base_v else "",
                         "vals": [{"v": money(x) if x else "", "neg": (x or 0) < 0} for x in vals]})
        return TemplateResponse(request, "pl/budget/compare.html", {
            **self.admin_site.each_context(request), "title": f"Сценарии бюджета {v.year}",
            "opts": self.model._meta, "v": v, "versions": versions, "rows": rows, "dept": dept,
            "depts": list(Department.objects.filter(is_active=True).exclude(name=COMMON).order_by("sort", "name")
                          .values_list("name", flat=True)),
            "base_window": eng.base_window_text(v),
        })

    # --- бюджет денег и книга

    def cash_view(self, request, pk):
        from ..services.budget_cash import cash_budget

        from ..services.budget_cash import cash_depts

        v = get_object_or_404(BudgetVersion, pk=pk)
        depts = cash_depts(v)
        dept = request.GET.get("dept") or ""
        if dept not in depts:
            dept = ""
        cb = cash_budget(v, dept or None)

        def fmt(vals):
            return [{"v": money(x) if round(x) else "", "neg": round(x) < 0} for x in vals]

        manual = cb["manual"]
        rows = []
        for r in cb["rows"]:
            cells = []
            for i, x in enumerate(r["vals"]):
                key = (r.get("cf"), i + 1)
                cells.append({"v": money(x) if round(x) else "", "neg": round(x) < 0, "m": i + 1,
                              "manual": key in manual,
                              "tip": f"Ручная сумма. По расчёту было {money(manual[key])}" if key in manual else ""})
            rows.append({**r, "cells": cells, "total": money(sum(r["vals"])) if round(sum(r["vals"])) else "",
                         "neg": round(sum(r["vals"])) < 0, "base_v": money(r["base"]) if round(r["base"]) else "",
                         "show": " && ".join(f"open['{p}']" for p in r["parents"]) or "true",
                         "level": len(r["parents"]), "editable": bool(r.get("cf")) and not v.locked})
        from treasury.models.cf_item_model import CFItem

        used = {r.get("cf") for r in cb["rows"]}
        free = [(c.code, c.name) for c in CFItem.objects.filter(children__isnull=True).order_by("code")
                if c.code not in used]
        bal = [{"v": money(x), "neg": x < 0, "low": i == cb["low"]} for i, x in enumerate(cb["balance"])]
        bal_open = [{"v": money(x), "neg": x < 0} for x in [cb["opening"], *cb["balance"][:11]]]
        kpis = [
            {"label": "Остаток на 1 января", "value": money(cb["opening"]), "sub": cb["opening_src"], "tone": "plain"},
            {"label": "Чистый поток за год", "value": money(sum(cb["net"]), True),
             "sub": f"поступления {money(cb['inflow'])} · платежи {money(-cb['outflow'])}",
             "tone": "plain" if sum(cb["net"]) >= 0 else "neg"},
            {"label": "Остаток на 31 декабря", "value": money(cb["balance"][-1]), "sub": "",
             "tone": "plain" if cb["balance"][-1] >= 0 else "neg"},
            {"label": "Минимальный остаток", "value": money(cb["low_value"]),
             "sub": f"конец {MONTHS[cb['low']]} — {'кассовый разрыв' if cb['low_value'] < 0 else 'запас прочности'}",
             "tone": "plain" if cb["low_value"] >= 0 else "neg"},
        ]
        if dept:                                 # у подразделения нет своего остатка денег
            kpis = [kpis[1],
                    {"label": "Поступления", "value": money(cb["inflow"]), "sub": "за год", "tone": "plain"},
                    {"label": "Платежи", "value": money(-cb["outflow"]), "sub": "за год", "tone": "plain"},
                    {"label": "Ручных сумм", "value": str(len(manual)), "sub": "из Excel или вручную", "tone": "plain"}]
        explain = [{**e, "total_v": money(e["total"])} for e in cb["explain"]]
        return TemplateResponse(request, "pl/budget/cash.html", {
            "depts": depts, "dept": dept,
            **self.admin_site.each_context(request), "title": f"Бюджет денег {v}", "opts": self.model._meta,
            "v": v, "cb": cb, "rows": rows, "bal": bal, "bal_open": bal_open, "free": free,
            "open_state": json.dumps(cb["open_state"]), "n_manual": len(manual), "net": fmt(cb["net"]), "net_total": money(sum(cb["net"])),
            "vat": fmt(cb["vat_pay"]), "kpis": kpis, "months": MONTHS, "explain": explain,
            "versions": BudgetVersion.objects.filter(year=v.year), "base_window": eng.base_window_text(v),
            "terms_url": reverse("admin:pl_cashterm_changelist"),
            "lines_url": reverse("admin:pl_cashbudgetline_changelist") + f"?version__id__exact={v.pk}",
            "add_line_url": reverse("admin:pl_cashbudgetline_add") + f"?version={v.pk}",
            "map_url": reverse("admin:pl_cfplmap_changelist"),
        })

    def cash_cell_view(self, request, pk):
        """Ручная сумма в бюджете денег; пусто — вернуть расчёт. «all» — все 12 месяцев."""
        from treasury.models.cf_item_model import CFItem

        from ..models import CashBudgetCell

        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        p = request.POST
        cf = get_object_or_404(CFItem, code=p.get("cf", ""))
        dept = get_object_or_404(Department, name=p["dept"]) if p.get("dept") else None
        raw = p.get("month", "")
        months = list(range(1, 13)) if raw == "all" else [int(m) for m in raw.split(",") if m.strip().isdigit()]
        try:
            amount = _dec(p.get("amount"))
        except ValueError as e:
            return HttpResponse(str(e), status=400)
        # выплаты вводятся положительным числом — знак по направлению статьи
        signed = None if amount is None else (-abs(amount) if cf.direction == 2 and amount > 0 else amount)
        for m in months:
            cur = CashBudgetCell.objects.filter(version=v, department=dept, cf_item=cf, month=m).first()
            old = _amt(cur.amount) if cur else None
            if signed is None:
                if cur:
                    cur.delete()
            else:
                CashBudgetCell.objects.update_or_create(version=v, department=dept, cf_item=cf, month=m,
                                                        defaults={"amount": signed})
            if old != _amt(signed) and not p.get("back"):
                _log(request, v, "CASH", department=dept.name if dept else "", code=cf.code, label=cf.name, month=m,
                     old={"amount": old}, new={"amount": _amt(signed)})
        if p.get("back"):
            from urllib.parse import urlencode

            return redirect(reverse("admin:pl_budget_cash", args=[pk]) + (f"?{urlencode({'dept': dept.name})}" if dept else ""))
        resp = HttpResponse("ok")
        resp["HX-Refresh"] = "true"
        return resp

    def history_view(self, request, pk):
        from ..models import BudgetEdit

        v = get_object_or_404(BudgetVersion, pk=pk)
        rows = []
        for e in BudgetEdit.objects.filter(version=v)[:500]:
            if e.kind in ("CELL", "CASH"):
                o, n = (e.old or {}).get("amount"), (e.new or {}).get("amount")
                was = money(o) if o is not None else "расчёт"
                now = money(n) if n is not None else "расчёт"
            elif e.kind == "RULE":
                lines_o = list(((e.old or {}).get("lines") or {}).values())
                lines_n = list(((e.new or {}).get("lines") or {}).values())
                was = ", ".join(sorted({(x or {}).get("chip") or (x or {}).get("method") or "нет" for x in lines_o}))
                now = ", ".join(sorted({(x or {}).get("chip") or (x or {}).get("method") or "нет" for x in lines_n}))
                if (e.old or {}).get("cells"):
                    now += f" · сброшено ручных: {len(e.old['cells'])}"
            else:
                was, now = "", ""
            rows.append({"e": e, "was": was, "now": now, "month": MONTHS[e.month - 1] if e.month else "",
                         "kind": e.get_kind_display()})
        return TemplateResponse(request, "pl/budget/history.html", {
            **self.admin_site.each_context(request), "title": f"История правок {v}", "opts": self.model._meta,
            "v": v, "rows": rows, "versions": BudgetVersion.objects.filter(year=v.year), "locked": v.locked,
        })

    def revert_view(self, request, pk, eid):
        from treasury.models.cf_item_model import CFItem

        from ..models import BudgetEdit, CashBudgetCell

        v = get_object_or_404(BudgetVersion, pk=pk)
        self._guard(request, v)
        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        e = get_object_or_404(BudgetEdit, pk=eid, version=v)
        old = e.old or {}

        def put_cell(dept, acc, m, amount):
            d = Department.objects.filter(name=dept).first()
            a = GLAccount.objects.filter(code=acc).first()
            if not d or not a:
                return
            if amount is None:
                BudgetCell.objects.filter(version=v, department=d, account=a, month=m).delete()
            else:
                BudgetCell.objects.update_or_create(version=v, department=d, account=a, month=m,
                                                    defaults={"amount": amount})

        def put_cash(cf, m, amount, dept=""):
            item = CFItem.objects.filter(code=cf).first()
            d = Department.objects.filter(name=dept).first() if dept else None
            if not item or (dept and not d):
                return
            if amount is None:
                CashBudgetCell.objects.filter(version=v, department=d, cf_item=item, month=m).delete()
            else:
                CashBudgetCell.objects.update_or_create(version=v, department=d, cf_item=item, month=m,
                                                        defaults={"amount": amount})

        if e.kind == "CELL":
            put_cell(e.department, e.code, e.month, old.get("amount"))
        elif e.kind == "CASH":
            put_cash(e.code, e.month, old.get("amount"), e.department)
        elif e.kind == "RULE":
            acc = GLAccount.objects.filter(code=e.code).first()
            for dname, line in (old.get("lines") or {}).items():
                d = Department.objects.filter(name=dname).first()
                if not d or not acc:
                    continue
                if line is None:
                    BudgetLine.objects.filter(version=v, department=d, account=acc).delete()
                    continue
                vals = {f: line.get(f) for f in LINE_FIELDS}
                for f in ("pct", "amount", "area"):
                    vals[f] = Decimal(vals[f]) if vals[f] is not None else None
                for f in ("from_month", "ramp"):
                    vals[f] = int(vals[f]) if vals[f] is not None else None
                vals["note"] = vals["note"] or ""
                vals["ref_account"] = GLAccount.objects.filter(code=line.get("ref_account") or "").first()
                BudgetLine.objects.update_or_create(version=v, department=d, account=acc, defaults=vals)
            for c in old.get("cells") or []:
                put_cell(c["dept"], c["acc"], c["month"], c["amount"])
        elif e.kind == "RESET":
            for c in old.get("cells") or []:
                put_cell(c["dept"], c["acc"], c["month"], c["amount"])
            for c in old.get("cash") or []:
                put_cash(c["cf"], c["month"], c["amount"], c.get("dept") or "")
        e.reverted = True
        e.save(update_fields=["reverted"])
        eng.compute(v)
        messages.success(request, f"Возвращено: {e.label}{' · ' + MONTHS[e.month - 1] if e.month else ''}")
        return redirect(reverse("admin:pl_budget_history", args=[pk]))

    def book_view(self, request, pk):
        from core.reports.http import xlsx_response

        from ..services.budget_xlsx import budget_book

        v = get_object_or_404(BudgetVersion, pk=pk)
        return xlsx_response(budget_book(v), f"Бюджет {v.year} {v.name}")


# ----------------------------------------------------------------------
# Бюджет денег: условия оплат и строки вне P&L


@admin.register(CashTerm)
class CashTermAdmin(AppModelAdmin):
    list_display = ("account", "lag", "with_vat", "note")
    list_editable = ("lag", "with_vat")
    fields = ("account", "lag", "with_vat", "note")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "account":
            kwargs["queryset"] = GLAccount.objects.filter(section__gte=20).order_by("code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def changelist_view(self, request, extra_context=None):
        messages.info(request, "Как статьи P&L превращаются в деньги в бюджете денег. Без строки здесь — оплата в том "
                               "же месяце, НДС — как в привязке статьи ДДС. Правило группы действует на подсчета.")
        return super().changelist_view(request, extra_context)


@admin.register(CashBudgetLine)
class CashBudgetLineAdmin(AppModelAdmin):
    list_display = ("cf_item", "version", *[f"m{i}" for i in range(1, 13)], "note")
    list_editable = tuple(f"m{i}" for i in range(1, 13))
    list_filter = ("version",)
    fields = ("version", "cf_item", "note", ("m1", "m2", "m3", "m4"), ("m5", "m6", "m7", "m8"),
              ("m9", "m10", "m11", "m12"))
    autocomplete_fields = ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "cf_item":
            from treasury.models.cf_item_model import CFItem

            kwargs["queryset"] = CFItem.objects.filter(children__isnull=True).order_by("code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def changelist_view(self, request, extra_context=None):
        messages.info(request, "Платежи, которых нет в P&L: налоги (ЕНП сверх НДС и взносов), кредиты и займы, "
                               "вложения, дивиденды. Поступления — плюсом, платежи — минусом.")
        return super().changelist_view(request, extra_context)


# ----------------------------------------------------------------------
# Календарь маркетинга

PALETTE = ["#2563eb", "#db2777", "#0d9488", "#d97706", "#7c3aed", "#dc2626", "#0891b2", "#65a30d", "#c026d3",
           "#ea580c", "#4f46e5", "#64748b"]


def marketing_items():
    """Подстатьи маркетинга из справочника статей ДДС — это и есть каналы кампаний."""
    from treasury.models.cf_item_model import CFItem

    qs = CFItem.objects.filter(children__isnull=True, is_active=True).select_related("parent")
    items = [c for c in qs if c.parent and "маркетинг" in c.parent.name.lower()] or \
        [c for c in qs if c.code.startswith("1205")]
    return sorted(items, key=lambda c: c.code)


def channel_colors() -> dict[str, str]:
    return {c.code: PALETTE[i % len(PALETTE)] for i, c in enumerate(marketing_items())}


def cf_account(cf_item):
    """Счёт P&L статьи ДДС по «Привязке статей ДДС»."""
    from ..models import CFPLMap, PLMode

    if cf_item is None:
        return None
    m = CFPLMap.objects.filter(cf_item=cf_item, mode=PLMode.PL, account__isnull=False).select_related("account") \
        .first()
    return m.account if m else None


def recompute_years(request, years: set[int]) -> None:
    """Пересчитать черновики бюджетов затронутых лет; утверждённые не трогаем."""
    done, locked = [], []
    for v in BudgetVersion.objects.filter(year__in=years):
        if v.locked:
            locked.append(str(v))
            continue
        eng.compute(v)
        done.append(str(v))
    if done:
        messages.success(request, "Бюджет пересчитан с учётом кампании: " + ", ".join(done))
    if locked:
        messages.warning(request, "Утверждённые бюджеты не изменены: " + ", ".join(locked)
                         + ". Верните в черновик и пересчитайте, если кампания должна в них войти")
    if not done and not locked:
        messages.info(request, f"Бюджета на {', '.join(map(str, sorted(years)))} год пока нет — кампания войдёт "
                               "в него при создании")


class CampaignForm(forms.ModelForm):
    class Meta:
        model = MarketingCampaign
        fields = ["name", "cf_item", "status", "department", "date_from", "date_to", "goal", "budget", "uplift",
                  "cp_inns"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from treasury.models.cf_item_model import CFItem

        f = self.fields["cf_item"]
        f.required = True
        f.queryset = CFItem.objects.filter(pk__in=[c.pk for c in marketing_items()]).order_by("code")
        f.label_from_instance = lambda c: f"{c.code} {c.name}"

    def clean(self):
        d = super().clean()
        if d.get("date_from") and d.get("date_to") and d["date_to"] < d["date_from"]:
            raise forms.ValidationError("Дата окончания раньше начала")
        return d


@admin.register(MarketingCampaign)
class MarketingCampaignAdmin(AppModelAdmin):
    form = CampaignForm
    list_display = ("name", "channel_display", "department", "date_from", "date_to", "budget_display",
                    "account_display", "uplift", "status_display")
    list_filter = ("status", "cf_item", "department")
    search_fields = ("name", "goal", "cp_inns")
    date_hierarchy = "date_from"
    actions_list = ["calendar_link"]
    readonly_fields = ("account_display",)
    fieldsets = (
        (None, {"fields": ("name", ("cf_item", "status"), "department", ("date_from", "date_to"), "goal")}),
        ("Деньги", {"fields": (("budget", "account_display"), "uplift", "cp_inns")}),
    )

    def get_urls(self):
        return [path("calendar/", self.admin_site.admin_view(self.calendar_view),
                     name="pl_marketingcampaign_calendar"), *super().get_urls()]

    @action(description="Календарь", url_path="calendar-link", icon="calendar_month", variant=ActionVariant.PRIMARY)
    def calendar_link(self, request):
        return redirect(reverse("admin:pl_marketingcampaign_calendar"))

    @display(description="Канал")
    def channel_display(self, obj):
        if not obj.cf_item_id:
            return "—"
        return format_html('<span class="pk-mk-dot" style="--c:{}"></span>{}',
                           channel_colors().get(obj.cf_item.code, "#888"), obj.cf_item.name)

    @display(description="Счёт P&L")
    def account_display(self, obj):
        if obj is None or not obj.pk:
            return "определится по статье ДДС"
        if obj.account_id:
            return f"{obj.account.code} {obj.account.name}"
        return "основной счёт маркетинга подразделения (у статьи ДДС нет привязки к P&L)"

    @display(description="Бюджет, ₽")
    def budget_display(self, obj):
        return money_cell(obj.budget)

    @display(description="Статус", label={"Запланирована": "info", "Идёт": "warning", "Завершена": "success",
                                          "Отменена": "gray"})
    def status_display(self, obj):
        return obj.get_status_display()

    def _years(self, obj, old=None) -> set[int]:
        ys = set(range(obj.date_from.year, obj.date_to.year + 1))
        if old:
            ys |= set(range(old[0].year, old[1].year + 1))
        return ys

    def save_model(self, request, obj, form, change):
        old = None
        if change and obj.pk:
            prev = MarketingCampaign.objects.filter(pk=obj.pk).values_list("date_from", "date_to").first()
            old = prev
        obj.account = cf_account(obj.cf_item)
        super().save_model(request, obj, form, change)
        recompute_years(request, self._years(obj, old))

    def delete_model(self, request, obj):
        ys = self._years(obj)
        super().delete_model(request, obj)
        recompute_years(request, ys)

    def response_post_save_add(self, request, obj):
        return redirect(reverse("admin:pl_marketingcampaign_calendar") + f"?y={obj.date_from.year}")

    def response_post_save_change(self, request, obj):
        if "_continue" in request.POST:
            return super().response_post_save_change(request, obj)
        return redirect(reverse("admin:pl_marketingcampaign_calendar") + f"?y={obj.date_from.year}")

    def calendar_view(self, request):
        import calendar as cal

        from dashboard.models.cash_flow_model import CashFlow

        from ..models import PLLine
        from ..services.budget import _campaign_share, _is_marketing

        today = date.today()
        try:
            year = int(request.GET.get("y") or today.year)
        except ValueError:
            year = today.year
        y0, y1 = date(year, 1, 1), date(year, 12, 31)
        ndays = (y1 - y0).days + 1
        qs = MarketingCampaign.objects.filter(date_to__gte=y0, date_from__lte=y1).select_related(
            "department", "account", "cf_item")
        colors = channel_colors()
        chan = request.GET.get("ch", "")
        if chan:
            qs = qs.filter(cf_item__code=chan)

        plan_m = [0.0] * 12
        groups = []
        by_ch = defaultdict(list)
        for c in qs:
            a, b = max(c.date_from, y0), min(c.date_to, y1)
            left = (a - y0).days / ndays * 100
            width = max(((b - a).days + 1) / ndays * 100, 0.6)
            fact = 0.0
            inns = [x.strip() for x in c.cp_inns.split(",") if x.strip()]
            if c.cf_item_id:
                fq = CashFlow.objects.filter(cf_code=c.cf_item.code, date__gte=c.date_from, date__lte=c.date_to,
                                             amount_rub__lt=0)
                if inns:
                    fq = fq.filter(inn__in=inns)
                fact = -(fq.aggregate(s=Sum("amount_rub"))["s"] or 0) / 1.2
            if c.status != CampaignStatus.CANCEL:
                for i, sh in enumerate(_campaign_share(c, year)):
                    plan_m[i] += float(c.budget) * sh
            key = c.cf_item.code if c.cf_item_id else ""
            by_ch[key].append({
                "c": c, "left": f"{left:.3f}", "width": f"{width:.3f}", "color": colors.get(key, "#888"),
                "fact_tip": "платежи по статье и ИНН за даты кампании" if inns else
                            "все платежи по статье за даты кампании — укажите ИНН подрядчиков, чтобы точнее",
                "budget": money(c.budget), "fact": money(fact) if fact else "",
                "over": bool(fact and fact > float(c.budget)),
                "dates": f"{c.date_from:%d.%m} – {c.date_to:%d.%m.%Y}",
                "url": reverse("admin:pl_marketingcampaign_change", args=[c.pk]),
            })
        names = {c.code: c.name for c in marketing_items()}
        for code in sorted(by_ch):
            groups.append({"label": names.get(code, by_ch[code][0]["c"].cf_item.name if code else "Без статьи"),
                           "code": code, "color": colors.get(code, "#888"), "items": by_ch[code],
                           "total": money(sum(float(x["c"].budget) for x in by_ch[code]
                                              if x["c"].status != CampaignStatus.CANCEL))})

        # маркетинг по бюджету (основной сценарий) и по факту P&L
        mk_codes = [a.code for a in GLAccount.objects.filter(section__gte=20).select_related("parent")
                    if _is_marketing(a)]
        main = BudgetVersion.objects.filter(year=year, is_main=True).first() or \
            BudgetVersion.objects.filter(year=year).order_by("-computed_at").first()
        bud_m = [0.0] * 12
        if main:
            for m, s in (BudgetValue.objects.filter(version=main, account_code__in=mk_codes).exclude(source="ALLOC")
                         .values_list("month").annotate(s=Sum("amount"))):
                bud_m[m - 1] = -(s or 0)
        fact_m = [0.0] * 12
        for m, s in (PLLine.objects.filter(year=year, account_code__in=mk_codes).exclude(source="ALLOC")
                     .values_list("month").annotate(s=Sum("amount"))):
            fact_m[m - 1] = -(s or 0)
        peak = max([*plan_m, *bud_m, *fact_m, 1])
        months = []
        for i in range(12):
            n = cal.monthrange(year, i + 1)[1]
            months.append({
                "label": MONTHS[i], "w": f"{n / ndays * 100:.3f}",
                "plan": money(plan_m[i]) if round(plan_m[i]) else "", "bud": money(bud_m[i]) if round(bud_m[i]) else "",
                "fact": money(fact_m[i]) if round(fact_m[i]) else "",
                "h_bud": f"{bud_m[i] / peak * 100:.1f}", "h_fact": f"{fact_m[i] / peak * 100:.1f}",
                "h_plan": f"{plan_m[i] / peak * 100:.1f}",
                "over": fact_m[i] > bud_m[i] * 1.05 and bud_m[i] > 0,
            })
        today_left = f"{(today - y0).days / ndays * 100:.3f}" if y0 <= today <= y1 else ""
        years = sorted({*MarketingCampaign.objects.dates("date_from", "year").values_list("date_from__year",
                                                                                          flat=True),
                        today.year, today.year + 1, year})
        return TemplateResponse(request, "pl/budget/calendar.html", {
            **self.admin_site.each_context(request), "title": f"Календарь маркетинга {year}",
            "opts": self.model._meta, "year": year, "years": years, "groups": groups, "months": months,
            "today_left": today_left, "chan": chan,
            "channels": [(c.code, c.name, colors[c.code]) for c in marketing_items()], "main": main,
            "tot_plan": money(sum(plan_m)), "tot_bud": money(sum(bud_m)), "tot_fact": money(sum(fact_m)),
            "add_url": reverse("admin:pl_marketingcampaign_add"),
            "list_url": reverse("admin:pl_marketingcampaign_changelist"),
            "n": qs.count(),
        })

