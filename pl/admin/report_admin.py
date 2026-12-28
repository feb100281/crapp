"""
Отчёт о прибылях и убытках — сводная таблица из витрины pl_plline.

Строки: разделы плана счетов (21 Выручка … 27 Налог) → счёт → субсчёт,
между ними промежуточные итоги: валовая прибыль, EBITDA, прибыль до
налога, чистая прибыль и рентабельность в %.
Колонки: месяцы, кварталы или годы — за выбранный год или весь период.
Фильтр по подразделению. Клик по сумме — строки витрины за этот период.
"""

from __future__ import annotations

import json
from collections import defaultdict
from urllib.parse import urlencode

from django.contrib import admin, messages
from django.db.models import Count, Q, Sum
from django.db.models.functions import Abs
from django.shortcuts import render
from django.template.response import TemplateResponse
from django.urls import path, reverse

from core.reports.http import csv_response
from dashboard.admin.common import DashboardAdmin, kpi, money, money_cell
from gl.models import Section

from ..models_capex import DEPR_CODE
from ..models import Department, PLLine, PLSource

MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
QUARTERS = ["I кв.", "II кв.", "III кв.", "IV кв."]
MONTHS_FULL = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
               "Ноябрь", "Декабрь"]
MODES = [("m", "Месяцы"), ("q", "Кварталы"), ("y", "Годы"), ("d", "Подразделения")]
UNITS = [("rub", "₽"), ("pct", "% выручки")]
EST_FLAG = 0.10          # доля оценки в себестоимости, выше которой месяц помечается
ALL = "all"
OPS_LIMIT = 500

SECTIONS = [
    (Section.REVENUE, "Выручка"),
    (Section.DIRECT, "Прямые расходы"),
    ("GROSS", "Валовая прибыль"),
    (Section.OVERHEADS, "Помещения и офис"),
    (Section.SGA, "Коммерческие и управленческие расходы"),
    ("EBITDA", "EBITDA"),
    (Section.OTHER, "Прочие доходы и расходы"),
    (Section.FINANCE, "Финансовые доходы и расходы"),
    ("EBT", "Прибыль до налога"),
    (Section.TAX, "Налог на прибыль"),
    ("NET", "Чистая прибыль"),
]
TOTALS = {
    "GROSS": (Section.REVENUE, Section.DIRECT),
    "EBITDA": (Section.REVENUE, Section.DIRECT, Section.OVERHEADS, Section.SGA),
    "EBT": (Section.REVENUE, Section.DIRECT, Section.OVERHEADS, Section.SGA, Section.OTHER, Section.FINANCE),
    "NET": tuple(s for s in Section if s >= 20),
}
MARGINS = {"GROSS": "Валовая маржа", "EBITDA": "Рентабельность EBITDA", "NET": "Чистая рентабельность"}
MARGIN_HINTS = {
    "GROSS": "Валовая прибыль / выручка без НДС. Сколько остаётся с каждого рубля продаж после прямых расходов "
             "(себестоимость, доставка, таможня, упаковка).",
    "EBITDA": "EBITDA / выручка без НДС. Операционная прибыль до амортизации, процентов и налогов "
              "в процентах от выручки.",
    "NET": "Чистая прибыль / выручка без НДС.",
}
BE_HINTS = {
    "cm": "Сколько остаётся с каждого рубля выручки после переменных расходов — тех, что растут вместе с продажами "
          "(себестоимость, доставка, таможня, эквайринг, посредники). Эти деньги идут на покрытие постоянных расходов.\n"
          "Формула: (выручка − переменные расходы) / выручка.\n"
          "Чем выше процент, тем меньше выручки нужно, чтобы выйти в ноль. "
          "Переменные расходы отмечены галочкой в «Плане счетов».",
    "be": "Выручка без НДС, при которой EBITDA = 0: маржинальный доход ровно покрывает постоянные расходы "
          "(аренда, ФОТ, маркетинг, офис…).\n"
          "Формула: постоянные расходы / маржинальный доход в %.\n"
          "Факт выше точки — прибыль, ниже — убыток.",
    "be_vat": "Та же точка безубыточности, пересчитанная с НДС — для сравнения с выручкой с НДС "
              "(касса, 1С, отчёты магазинов).",
    "safe": "На сколько процентов факт выручки выше или ниже точки безубыточности.\n"
            "Формула: (факт выручки − точка) / факт.\n"
            "+20% — выручка может упасть на 20%, прежде чем EBITDA уйдёт в минус.\n"
            "−50% — выручки не хватает: точка в 1,5 раза больше факта, чтобы выйти в ноль, "
            "продажи нужно поднять на 50% (или снизить постоянные расходы).",
    "memo_vat": "Выручка из строки «Выручка» вместе с НДС. Справочно, в итоги не входит. "
                "По товарам комитентов — наше вознаграждение с НДС, а не вся цена продажи.",
}

SOURCE_STYLE = {
    PLSource.SALES: "success", PLSource.COGS: "info", PLSource.EST: "warning", PLSource.FEE: "info",
    PLSource.BANK: "primary", PLSource.PAYROLL: "primary", PLSource.FX: "gray",
    PLSource.ACCR: "warning", PLSource.ALLOC: "gray",
}


def _bucket(mode: str, year: int, month: int) -> tuple:
    if mode == "m":
        return (year, month)
    if mode == "q":
        return (year, (month - 1) // 3 + 1)
    return (year,)


def _label(mode: str, b: tuple, with_year: bool) -> str:
    if mode == "m":
        return MONTHS[b[1] - 1] + (f" {b[0] % 100:02}" if with_year else "")
    if mode == "q":
        return QUARTERS[b[1] - 1] + (f" {b[0]}" if with_year else "")
    return str(b[0])


def _code(mode: str, b: tuple) -> str:
    return {"m": "{}-{:02}", "q": "{}-q{}", "y": "{}"}[mode].format(*b)


def _bucket_filter(code: str) -> dict:
    if "-q" in code:
        y, q = code.split("-q")
        return {"year": int(y), "month__gte": (int(q) - 1) * 3 + 1, "month__lte": int(q) * 3}
    if "-" in code:
        y, m = code.split("-")
        return {"year": int(y), "month": int(m)}
    return {"year": int(code)}


def _bucket_title(code: str) -> str:
    if "-q" in code:
        y, q = code.split("-q")
        return f"{QUARTERS[int(q) - 1]} {y}"
    if "-" in code:
        y, m = code.split("-")
        return f"{MONTHS[int(m) - 1]} {y}"
    return f"{code} год"


def _pct_cell(value, base) -> str:
    """Доля в выручке для ячейки: расходы в скобках, как суммы."""
    if not base or abs(base) < 1 or not round(value):
        return ""
    p = value / base * 100
    txt = f"{abs(p):.1f}%".replace(".", ",")
    return f"({txt})" if p < 0 else txt


def _month_flags(year: int | None) -> dict:
    """
    Полнота данных по месяцам (по витринам): {(год, месяц): [(коротко, подробно)]}.
    Без продаж 1С, зарплата без ведомости / без взносов, касса загружена не до конца месяца,
    большая доля оценки в себестоимости, текущий месяц.
    """
    import calendar
    from datetime import date

    qs = PLLine.objects.all() if year is None else PLLine.objects.filter(year=year)
    months = sorted(set(qs.order_by().values_list("year", "month").distinct()))
    if not months:
        return {}
    sales = set(qs.filter(source=PLSource.SALES).order_by().values_list("year", "month").distinct())
    pay = set(qs.filter(source=PLSource.PAYROLL, account_code="2401001").order_by()
              .values_list("year", "month").distinct())
    contrib = set(qs.filter(source=PLSource.PAYROLL, account_code="2401002").order_by()
                  .values_list("year", "month").distinct())
    cogs = defaultdict(float)
    est = defaultdict(float)
    for y, m, src, v in (qs.filter(account_code__startswith="2201").values_list("year", "month", "source")
                         .annotate(s=Sum("amount")).order_by()):
        cogs[(y, m)] += v or 0
        if src == PLSource.EST:
            est[(y, m)] += v or 0
    try:
        from treasury.services.cash_month_report import loaded_to

        cash_to = loaded_to()            # по карточке 50; в ДДС у кассы есть и зеркальные строки из банка
    except Exception:  # noqa: BLE001
        cash_to = None
    today = date.today()

    out: dict[tuple, list] = {}
    first_sales = min(sales) if sales else None
    for y, m in months:
        flags = []
        last = date(y, m, calendar.monthrange(y, m)[1])
        if (y, m) == (today.year, today.month):
            flags.append(("месяц идёт", "Текущий месяц — данные неполные"))
        if (y, m) not in sales:
            why = "продажи 1С за месяц не загружены — выручки и себестоимости нет"
            flags.append(("нет продаж 1С", why[0].upper() + why[1:]))
        if (y, m) not in pay:
            flags.append(("ЗП по оплатам", "Нет ведомости — зарплата взята по оплатам из ДДС, без подразделений"))
        elif (y, m) not in contrib:
            flags.append(("без взносов", "Есть только Т-51 — нет «Анализа взносов»: взносы и подразделения не видны"))
        if cash_to and date(y, m, 1) <= cash_to < last:
            flags.append((f"касса по {cash_to:%d.%m}", f"Карточка кассы загружена по {cash_to:%d.%m.%Y}"))
        if cogs.get((y, m)) and est.get((y, m)) and est[(y, m)] / cogs[(y, m)] > EST_FLAG:
            share = est[(y, m)] / cogs[(y, m)] * 100
            flags.append((f"оценка с/с {share:.0f}%",
                          f"Себестоимость на {share:.0f}% оценена по доле группы — нет прихода товара"))
        if flags:
            out[(y, m)] = flags
    return out


def _pct(value, base) -> str:
    if not base or abs(base) < 1:
        return ""
    return f"{value / base * 100:.1f}%".replace(".", ",")


def committents_hint(request) -> None:
    """Комитенты, у которых есть продажи, а % не проставлен — вознаграждение только оценено."""
    from django.contrib import messages
    from django.db.models import Count
    from django.utils.html import format_html

    from ..models import Committent

    qs = (Committent.objects.filter(percent__isnull=True, is_active=True)
          .annotate(n=Count("sales")).filter(n__gt=0))
    total = qs.aggregate(s=Sum("sales__revenue"))["s"] or 0
    n = qs.count()
    if n:
        messages.warning(request, format_html(
            'Комитенты без % вознаграждения: {} (продажи {} ₽ с НДС) — их вознаграждение в 2102 только оценено. '
            '<a href="{}" class="underline font-semibold">Проставить %</a>',
            n, f"{total:,.0f}".replace(",", " "), reverse("admin:pl_committent_changelist") + "?nopct=1",
        ))


def payroll_depts_hint(request) -> None:
    """Подразделения из ведомостей, которые не сопоставлены с нашими."""
    from django.contrib import messages
    from django.utils.html import format_html

    from ..services.build import unknown_payroll_depts

    unknown = unknown_payroll_depts()
    if unknown:
        messages.warning(request, format_html(
            'Не распознаны подразделения из ведомостей: {} — их зарплата пока в «Не распределено». '
            '<a href="{}" class="underline font-semibold">Сопоставить</a>',
            ", ".join(n for n, _ in unknown), reverse("admin:pl_department_match_1c"),
        ))


def _variable_codes() -> set[str]:
    """Коды счетов P&L, отмеченных переменными (с субсчетами отмеченных счетов)."""
    from django.db.models import Q

    from gl.models import GLAccount

    return set(GLAccount.objects.filter(Q(is_variable=True) | Q(parent__is_variable=True))
               .values_list("code", flat=True))


def _break_even(add, revenue, rev_vat, var_cost, ebitda):
    """Справочные строки после EBITDA: маржинальный доход, точка безубыточности, запас прочности."""

    def calc(rev, vat, var, eb):
        cm = rev + var                              # переменные расходы — с минусом
        fixed = cm - eb                             # постоянные: всё, что до EBITDA, кроме переменных
        if rev <= 0 or cm <= 0:
            return cm, None, None, None
        be = fixed / (cm / rev) if fixed > 0 else 0.0
        return cm, be, be * (1 + vat / rev), (rev - be) / rev

    cols = [calc(*x) for x in zip(revenue, rev_vat, var_cost, ebitda)]
    tot = calc(sum(revenue), sum(rev_vat), sum(var_cost), sum(ebitda))

    def money_row(label, idx, kind, hint):
        vals = [c[idx] or 0.0 for c in cols]
        cells = [{"v": money(c[idx]) if c[idx] is not None else "—", "neg": False, "url": ""} for c in cols]
        row = add(kind, label, vals, pct=cells)
        row["total"] = {"v": money(tot[idx]) if tot[idx] is not None else "—", "neg": False, "url": ""}
        row["hint"] = hint
        return row

    cm_pct = [{"v": _pct(c[0], r), "neg": c[0] < 0, "url": ""} for c, r in zip(cols, revenue)]
    row = add("be-first", "Маржинальный доход, % выручки", [c[0] for c in cols], pct=cm_pct)
    row["total"] = {"v": _pct(tot[0], sum(revenue)), "neg": tot[0] < 0, "url": ""}
    row["hint"], row["raw"] = BE_HINTS["cm"], [_pct(c[0], r) for c, r in zip(cols, revenue)] + [_pct(tot[0], sum(revenue))]
    money_row("Точка безубыточности, выручка без НДС", 1, "be-main", BE_HINTS["be"])
    money_row("Точка безубыточности, выручка с НДС", 2, "be", BE_HINTS["be_vat"])

    def sp(x):
        return "—" if x is None else f"{x * 100:+.0f}%".replace("-", "−")

    safe = [{"v": sp(c[3]), "neg": c[3] is not None and c[3] < 0, "url": "",
             "pf_css": "" if c[3] is None else ("pk-be-ok" if c[3] >= 0 else "pk-be-bad")} for c in cols]
    row = add("be-last", "Запас прочности", [c[3] or 0 for c in cols], pct=safe)
    row["total"] = {"v": sp(tot[3]), "neg": tot[3] is not None and tot[3] < 0, "url": "",
                    "pf_css": "" if tot[3] is None else ("pk-be-ok" if tot[3] >= 0 else "pk-be-bad")}
    row["hint"], row["raw"] = BE_HINTS["safe"], [sp(c[3]) for c in cols] + [sp(tot[3])]


def _asset_url(name: str | None) -> str:
    if not name:
        return ""
    from ..models_capex import Asset

    a = Asset.objects.filter(name=name).only("pk").first()
    return reverse("admin:pl_asset_change", args=[a.pk]) if a else ""


@admin.register(PLLine)
class PLReportAdmin(DashboardAdmin):
    """Вместо списка строк — отчёт о прибылях и убытках."""

    def get_urls(self):
        return [
            path("ops/", self.guard(self.ops_view), name="pl_plline_ops"),
            path("set-dept/", self.admin_site.admin_view(self.set_dept_view), name="pl_plline_set_dept"),
            path("split/", self.admin_site.admin_view(self.split_view), name="pl_plline_split"),
            path("excluded/", self.guard(self.excluded_view), name="pl_plline_excluded"),
            *super().get_urls(),
        ]

    def changelist_view(self, request, extra_context=None):
        dept = request.GET.get("dept", "")
        city = request.GET.get("city", "")
        alloc = request.GET.get("alloc") != "0"
        unit = "pct" if request.GET.get("unit") == "pct" else "rub"
        mode = request.GET.get("mode")
        if mode == "d":
            dept = ""                       # подразделения — в колонках
        base = _scope(PLLine.objects.all(), dept, city, alloc)
        scope_q = {k: v for k, v in (("dept", dept), ("city", city)) if v}
        if not alloc:
            scope_q["alloc"] = "0"

        years = sorted(PLLine.objects.order_by().values_list("year", flat=True).distinct())
        raw = request.GET.get("y")
        if raw == ALL:
            year = None
        else:
            try:
                year = int(raw or (years[-1] if years else 0))
            except ValueError:
                year = years[-1] if years else 0
        y_param = ALL if year is None else year
        if mode not in dict(MODES):
            mode = "y" if year is None else "m"

        # подразделения за один месяц / квартал года
        part = request.GET.get("p", "")
        part_options = []
        if mode == "d" and year is not None:
            months = sorted(set(PLLine.objects.filter(year=year).order_by().values_list("month", flat=True)))
            quarters = sorted({(m - 1) // 3 + 1 for m in months})
            part_options = ([(f"{year}-q{qn}", f"{QUARTERS[qn - 1]} {year}") for qn in quarters]
                            + [(f"{year}-{m:02}", f"{MONTHS_FULL[m - 1]} {year}") for m in months])
            if part in dict(part_options):
                scope_q["p"] = part
            else:
                part = ""
        else:
            part = ""

        if request.GET.get("export") == "alloc":
            from core.reports.http import xlsx_response

            from ..services.alloc_xlsx import alloc_book

            if part:
                f = _bucket_filter(part)
                lo, hi = f.get("month__gte", f.get("month")), f.get("month__lte", f.get("month"))
                months = [(year, m) for m in range(lo, hi + 1)]
                title = _bucket_title(part) if "-q" in part else f"{MONTHS_FULL[lo - 1]} {year}"
            elif year is not None:
                months, title = [(year, m) for m in range(1, 13)], f"{year} год"
            else:
                months, title = None, "весь период"
            return xlsx_response(alloc_book(title, months), f"Распределение общих расходов {title}")

        pf = request.GET.get("pf", "")
        if pf not in ("plan", "dev") or unit == "pct" or year is None:
            pf = ""
        if request.GET.get("export") == "variance" and year is not None:
            from core.reports.http import xlsx_response

            from ..services.budget_pf import variance_book

            book = variance_book(year, dict(scope_q), part)
            if book is None:
                messages.warning(request, f"Нет бюджета на {year} год")
            else:
                return xlsx_response(book, f"План-факт {year}")
        report = self._report(base, year, mode, scope_q, unit, pf)
        if request.GET.get("export") == "csv" and not report.get("empty"):
            head = ["Код", "Статья"] + [c["label"] for c in report["columns"]] + ["Итого"]
            body = [[r["code"], r["label"], *r["raw"]] for r in report["table"]]
            return csv_response(head, body, "P&L " + report["period_name"])
        if request.GET.get("export") == "xlsx" and not report.get("empty"):
            from core.reports.http import xlsx_response

            from ..services.pl_xlsx import report_book

            return xlsx_response(report_book(report, report["period_name"], self._coverage()),
                                 "P&L " + report["period_name"])

        depts = list(PLLine.objects.order_by().values_list("department", flat=True).distinct())
        order = {d.name: (d.sort, d.name) for d in Department.objects.all()}
        depts.sort(key=lambda d: order.get(d, (500, d)))

        q = dict(scope_q)
        if unit == "pct":
            q["unit"] = "pct"
        q_pf = {**q, "pf": pf} if pf else q
        ctx = {
            **self.admin_site.each_context(request),
            "title": "Отчёт о прибылях и убытках",
            "opts": self.model._meta,
            "years": years, "year": year, "all_years": year is None, "y_param": y_param,
            "mode": mode, "modes": MODES, "unit": unit, "units": UNITS,
            "query_nounit": urlencode({**scope_q, "y": y_param, "mode": mode}),
            "pf": pf, "query_nopf": urlencode({**q, "y": y_param, "mode": mode}),
            "departments": depts, "dept": dept, "alloc": alloc,
            "part": part, "part_options": part_options,
            "query_noalloc": urlencode({k: v for k, v in {**q_pf, "y": y_param, "mode": mode}.items()
                                        if k != "alloc"}),
            "cities": _cities(), "city": city,
            "query": urlencode({**q_pf, "mode": mode}),
            "query_y": urlencode({**q_pf, "y": y_param}),
            "query_full": urlencode({**q_pf, "y": y_param, "mode": mode}),
            "links": [
                ("Себестоимость: оценки", reverse("admin:pl_saleline_changelist") + "?est=1"),
                ("Привязка статей ДДС", reverse("admin:pl_cfplmap_changelist")),
                ("Не распределено по подразделениям", reverse("admin:pl_deptrule_unassigned")),
                ("Не попало в P&L", reverse("admin:pl_plline_excluded")),
                ("Сотрудники", reverse("admin:pl_employee_changelist")),
                ("Посредники", reverse("admin:pl_intermediary_changelist")),
            ],
        }
        ctx.update(report)
        ctx["coverage"] = self._coverage()
        committents_hint(request)
        payroll_depts_hint(request)
        return TemplateResponse(request, "pl/report.html", ctx)

    @staticmethod
    def _coverage() -> str:
        """Какие периоды покрыты данными 1С — иначе пустые месяцы читаются как убыток."""
        from django.db.models import Max, Min

        from ..models import PayrollLine, SaleLine

        parts = []
        s = SaleLine.objects.aggregate(a=Min("date"), b=Max("date"))
        parts.append(f"продажи 1С {s['a']:%d.%m.%Y}–{s['b']:%d.%m.%Y}" if s["a"] else "продажи 1С не загружены")
        months = sorted(PayrollLine.objects.order_by().values_list("period", flat=True).distinct())
        if months:
            parts.append(f"ведомости {months[0]:%m.%Y}–{months[-1]:%m.%Y} ({len(months)} мес.)")
        else:
            parts.append("ведомости не загружены")
        text = "Загружено: " + ", ".join(parts) + ". В месяцах без продаж и ведомостей видны только расходы по банку."
        un = PLLine.objects.filter(source=PLSource.BANK, dept_how="common").aggregate(s=Sum("amount"), n=Count("id"))
        if un["n"]:
            text += (f" Не распределено по подразделениям: {un['n']} платежей на "
                     f"{money(abs(un['s'] or 0))} ₽.")
        return text

    # ------------------------------------------------------------------

    @staticmethod
    def _store_metrics(table, data, index, n, mode, scope_q, revenue, by_group, gross, cols) -> None:
        """Показатели магазинов внизу таблицы: аренда и ФОТ к выручке, выручка и валовая прибыль на м² в месяц."""
        areas = {d.name: float(d.area) for d in Department.objects.filter(area__gt=0)}
        from ..services.seed import COMMON, COMPANY

        service = set(Department.objects.filter(alloc_out=True).values_list("name", flat=True))
        hide = {COMPANY, COMMON, *service}
        if mode == "d":
            col_area = [areas.get(c["code"]) for c in cols]
        else:
            one = scope_q.get("dept")
            col_area = [areas.get(one)] * n if one else [None] * n
        # месяцы с выручкой в каждой колонке — делитель «в месяц»
        rev_month: dict[tuple, float] = defaultdict(float)
        for r in data:
            if r["section"] == Section.REVENUE:
                col = (r["department"],) if mode == "d" else _bucket(mode, r["year"], r["month"])
                if col in index:
                    rev_month[(index[col], r["year"], r["month"])] += r["s"] or 0
        months = [0] * n
        for (i, _, _), v in rev_month.items():
            if v > 0:
                months[i] += 1

        def share(group, i=None):
            vals = by_group.get(group, [0.0] * n)
            if i is not None and mode == "d" and cols[i]["code"] in hide:
                return ""
            if i is None:
                v, r = sum(vals), sum(revenue)
            else:
                v, r = vals[i], revenue[i]
            return f"{abs(v) / r * 100:.1f}%".replace(".", ",") if r > 0 and round(v) else ""

        def per_m2(values, i):
            a, m = col_area[i], months[i]
            return values[i] / a / m if a and m and round(values[i]) else None

        def row(label, cells, total, raw=None):
            table.append({"kind": "pctrow", "label": label, "code": "", "id": "", "children": False, "show": "true",
                          "cells": [{"v": c, "neg": False, "url": ""} for c in cells],
                          "total": {"v": total, "neg": False, "url": ""},
                          "raw": raw if raw is not None else [*cells, total]})

        table.append({"kind": "net", "label": "Показатели подразделений", "code": "", "id": "", "children": False,
                      "show": "true", "cells": [{"v": "", "neg": False, "url": ""}] * n,
                      "total": {"v": "", "neg": False, "url": ""}, "raw": [""] * (n + 1)})
        row("Аренда к выручке", [share("2301000", i) for i in range(n)], share("2301000"))
        row("ФОТ и взносы к выручке", [share("2401000", i) for i in range(n)], share("2401000"))
        if not any(col_area):
            return
        fmt = lambda v: money(v) if v is not None else ""
        row("Торговая площадь, м²", [f"{a:,.0f}".replace(",", " ") if a else "" for a in col_area], "")
        row("Месяцев с выручкой", [str(m) if m and col_area[i] else "" for i, m in enumerate(months)], "")
        with_area = [i for i in range(n) if col_area[i] and months[i]]
        weight = sum(col_area[i] * months[i] for i in with_area)
        tot_rev = sum(revenue[i] for i in with_area) / weight if weight and mode == "d" else None
        tot_gross = sum(gross[i] for i in with_area) / weight if weight and mode == "d" else None
        row("Выручка на м² в месяц, ₽", [fmt(per_m2(revenue, i)) for i in range(n)], fmt(tot_rev))
        row("Валовая прибыль на м² в месяц, ₽", [fmt(per_m2(gross, i)) for i in range(n)], fmt(tot_gross))

    def _report(self, base, year, mode, scope_q, unit: str = "rub", pf: str = "") -> dict:
        dept = " · ".join(v for k, v in scope_q.items() if k in ("dept", "city"))
        if scope_q.get("alloc") == "0":
            dept = (dept + " · " if dept else "") + "до распределения общих расходов"
        qs = base if year is None else base.filter(year=year)
        part = scope_q.get("p", "")
        if part:
            qs = qs.filter(**_bucket_filter(part))
        fields = ["year", "month", "section", "group_code", "group_name", "account_code", "account_name"]
        if mode == "d":
            fields.append("department")
        data = list(qs.values(*fields).annotate(s=Sum("amount"), vat=Sum("vat")).order_by())
        period_name = "весь период" if year is None else f"{year} год"
        if part:
            period_name = _bucket_title(part)
        if not data:
            return {"empty": True, "period_name": period_name}

        def key(r):
            return (r["department"],) if mode == "d" else _bucket(mode, r["year"], r["month"])

        if mode == "d":
            from ..services.seed import COMMON, COMPANY

            order = {d.name: (d.sort, d.name) for d in Department.objects.all()}
            tail = {COMPANY: (9000, ""), COMMON: (9001, "")}
            buckets = sorted({key(r) for r in data},
                             key=lambda b: tail.get(b[0]) or order.get(b[0], (5000, b[0])))
        else:
            buckets = sorted({key(r) for r in data})
        if mode == "m" and year is not None:
            buckets = [(year, m) for m in range(1, 13) if (year, m) <= max(buckets)]
        index = {b: i for i, b in enumerate(buckets)}
        n = len(buckets)
        with_year = year is None and mode != "y"

        def vec():
            return [0.0] * n

        by_section: dict[int, list] = defaultdict(vec)
        by_group: dict[str, list] = defaultdict(vec)
        by_acc: dict[str, list] = defaultdict(vec)
        groups: dict[int, dict] = defaultdict(dict)       # section → {group_code: name}
        subs: dict[str, dict] = defaultdict(dict)         # group_code → {account_code: name}
        rev_vat = vec()                                   # НДС с выручки — для справочной строки
        var_cost = vec()                                  # переменные расходы — для точки безубыточности
        var_codes = _variable_codes()
        for r in data:
            i = index[key(r)]
            v = r["s"] or 0.0
            by_section[r["section"]][i] += v
            if r["section"] == Section.REVENUE:
                rev_vat[i] += r["vat"] or 0.0
            elif r["account_code"] in var_codes or r["group_code"] in var_codes:
                var_cost[i] += v
            by_group[r["group_code"]][i] += v
            groups[r["section"]][r["group_code"]] = r["group_name"]
            if r["account_code"] != r["group_code"]:
                by_acc[r["account_code"]][i] += v
                subs[r["group_code"]][r["account_code"]] = r["account_name"]

        # амортизация — по объектам реестра капвложений
        by_asset: dict[str, list] = defaultdict(vec)
        dfields = ["year", "month", "ref"] + (["department"] if mode == "d" else [])
        for r in qs.filter(source=PLSource.DEPR).values(*dfields).annotate(s=Sum("amount")).order_by():
            k = key(r)
            if k in index:
                by_asset[r["ref"] or "—"][index[k]] += r["s"] or 0.0

        # строки прямо на счёте-группе, у которой есть подсчета, — отдельной строкой «прочее»
        direct: dict[str, list] = defaultdict(vec)
        for r in data:
            if r["account_code"] == r["group_code"]:
                direct[r["group_code"]][index[key(r)]] += r["s"] or 0.0
        for gcode, values in direct.items():
            if subs.get(gcode) and any(round(v) for v in values):
                by_acc[gcode] = values
                gname = next(n for g in groups.values() for c, n in g.items() if c == gcode)
                subs[gcode][gcode] = f"{gname} — прочее (без подсчёта)"

        # бюджет того же разреза — за месяцы с фактом продаж
        from ..services.budget_pf import plan_data

        plan = plan_data(year, scope_q, part, {r["month"] for r in data}) if year is not None else None
        p_sec: dict[int, list] = defaultdict(vec)
        p_grp: dict[str, list] = defaultdict(vec)
        p_acc: dict[str, list] = defaultdict(vec)
        if plan:
            for r in plan["rows"]:
                k = (r["department"],) if mode == "d" else _bucket(mode, year, r["month"])
                if k not in index:
                    continue
                i, v = index[k], r["s"] or 0.0
                p_sec[r["section"]][i] += v
                p_grp[r["group_code"]][i] += v
                if r["account_code"] != r["group_code"]:
                    p_acc[r["account_code"]][i] += v
            for gcode in list(p_grp):
                if subs.get(gcode) and gcode in by_acc:      # строка «прочее» на группе
                    p_acc[gcode] = [p_grp[gcode][i] - sum(p_acc[a][i] for a in subs[gcode] if a != gcode)
                                    for i in range(n)]
        dev_pct = float(plan["version"].dev_pct) if plan else 5.0
        dev_abs = float(plan["version"].dev_abs) if plan else 30000.0
        show_pf = bool(pf and plan)

        def pf_cell(fact, pl):
            """→ (строка под фактом, класс ячейки, подсказка)"""
            if not round(pl) and not round(fact):
                return "", "", ""
            d = fact - pl
            rel = d / abs(pl) * 100 if round(pl) else None
            tip = f"План {money(pl)} · отклонение {money(d, True)}" + (f" ({rel:+.1f}%)".replace(".", ",")
                                                                    if rel is not None else "")
            hot = abs(d) >= dev_abs and (rel is None or abs(rel) >= dev_pct)
            css = ("pk-pf-hot" if d < 0 else "pk-pf-good") if hot else ""
            if pf == "plan":
                line = f"план {money(pl)}" if round(pl) else "без плана"
            else:
                line = (money(d, True) + (f" · {rel:+.0f}%" if rel is not None else "")) if round(d) else "0"
            return line, css, tip

        flags = _month_flags(year) if mode == "m" else {}
        if mode == "d":
            colors = _colors()
            cols = [{"label": b[0], "code": b[0], "color": colors.get(b[0], "")} for b in buckets]
        else:
            cols = [{"label": _label(mode, b, with_year), "code": _code(mode, b),
                     "flags": [{"short": f[0], "full": f[1]} for f in flags.get(b, [])],
                     "flag_title": "\n".join(f[1] for f in flags.get(b, []))} for b in buckets]
        y_param = ALL if year is None else year
        revenue = [0.0] * n
        ops = reverse("admin:pl_plline_ops")
        table = []

        def cells(values, drill=None, pv=None):
            out = []
            for i, (c, v) in enumerate(zip(cols, values)):
                url = ""
                if drill is not None and round(v):
                    if mode == "d":
                        where = {"b": part, "dept": c["code"]} if part else {"y": y_param, "dept": c["code"]}
                    else:
                        where = {"b": c["code"]}
                    url = ops + "?" + urlencode({**drill, **scope_q, **where})
                txt = _pct_cell(v, revenue[i]) if unit == "pct" else (money(v) if round(v) else "")
                cell = {"v": txt, "neg": round(v) < 0, "url": url}
                if show_pf and pv is not None:
                    cell["pf"], cell["pf_css"], cell["pf_tip"] = pf_cell(v, pv[i])
                    cell["pf_bad"] = "pk-pf-bad" if v - pv[i] < 0 else ""
                out.append(cell)
            return out

        def add(kind, label, values, *, code="", rid="", parent="", drill=None, children=False, pct=None, pv=None):
            total = sum(values)
            turl = ""
            if drill is not None and round(total):
                turl = ops + "?" + urlencode({**drill, "y": y_param, **scope_q})
            row = {
                "kind": kind, "label": label, "code": code, "id": rid, "children": children,
                "show": f"open['{parent}']" if parent else "true",
                "cells": pct if pct is not None else cells(values, drill, pv),
                "total": {"v": (_pct_cell(total, sum(revenue)) if unit == "pct"
                                else (money(total) if round(total) else "")),
                          "neg": round(total) < 0, "url": turl},
                "raw": [round(v, 2) for v in values] + [round(total, 2)],
            }
            if show_pf and pv is not None and pct is None:
                tp = sum(pv)
                row["total"]["pf"], row["total"]["pf_css"], row["total"]["pf_tip"] = pf_cell(total, tp)
                row["total"]["pf_bad"] = "pk-pf-bad" if total - tp < 0 else ""
            table.append(row)
            return row

        revenue[:] = by_section.get(Section.REVENUE, vec())
        open_state = {}
        for key, title in SECTIONS:
            if key in TOTALS:
                values = [sum(by_section.get(s, vec())[i] for s in TOTALS[key]) for i in range(n)]
                add("net", title, values, pv=[sum(p_sec.get(s, vec())[i] for s in TOTALS[key]) for i in range(n)])
                if key in MARGINS:
                    pct = [{"v": _pct(v, r), "neg": v < 0, "url": ""} for v, r in zip(values, revenue)]
                    row = add("pctrow", MARGINS[key], values, pct=pct)
                    row["hint"] = MARGIN_HINTS.get(key, "")
                    row["total"] = {"v": _pct(sum(values), sum(revenue)), "neg": sum(values) < 0, "url": ""}
                    row["raw"] = [_pct(v, r) for v, r in zip(values, revenue)] + [_pct(sum(values), sum(revenue))]
                if key == "EBITDA" and var_codes:
                    _break_even(add, revenue, rev_vat, var_cost, values)
                continue
            if key not in by_section:
                continue
            sid = f"s{key}"
            open_state[sid] = True
            add("activity", title, by_section[key], code=str(int(key)), rid=sid, children=True,
                drill={"sec": int(key)}, pv=p_sec.get(key, vec()))
            for gcode, gname in sorted(groups[key].items()):
                gid = f"g{gcode}"
                assets = by_asset if gcode == DEPR_CODE else {}
                has = bool(subs.get(gcode)) or bool(assets)
                open_state[gid] = gcode.startswith("2201")
                add("article", gname, by_group[gcode], code=gcode[:4], rid=gid, parent=sid, children=has,
                    drill={"grp": gcode}, pv=p_grp.get(gcode, vec()))
                for acode, aname in sorted(subs.get(gcode, {}).items()):
                    add("sub", aname, by_acc[acode], code=f"{acode[:4]}.{int(acode[4:])}", parent=gid,
                        drill={"acc": acode}, pv=p_acc.get(acode, vec()))
                for aname, values in sorted(assets.items(), key=lambda x: sum(x[1])):
                    add("sub", aname, values, parent=gid, drill={"grp": gcode, "ref": aname})
            if key == Section.REVENUE and any(round(v) for v in rev_vat):
                gross = [a + b for a, b in zip(by_section[key], rev_vat)]
                memo = [{"v": money(v) if round(v) else "", "neg": round(v) < 0, "url": ""} for v in gross]
                row = add("memo", "Справочно: выручка с НДС", gross, pct=memo)
                row["hint"] = BE_HINTS["memo_vat"]
                row["total"] = {"v": money(sum(gross)), "neg": sum(gross) < 0, "url": ""}

        self._store_metrics(table, data, index, n, mode, scope_q, revenue, by_group,
                            [sum(by_section.get(x, vec())[i] for x in TOTALS["GROSS"]) for i in range(n)], cols)

        est = qs.filter(is_estimate=True).aggregate(s=Sum("amount"))["s"] or 0
        rev = sum(revenue)
        now = {k: sum(sum(by_section.get(s, vec())) for s in TOTALS[k]) for k in ("GROSS", "EBITDA", "NET")}

        # сравнение с прошлым годом — только за месяцы, где продажи 1С есть в обоих годах
        prev, py, cmp_note, now_c, rev_c = None, None, "", now, rev
        if year is not None:
            py = year - 1
            with_sales = lambda y: set(PLLine.objects.filter(year=y, source=PLSource.SALES).order_by()
                                       .values_list("month", flat=True).distinct())
            common = sorted(with_sales(year) & with_sales(py) & {r["month"] for r in data})
            if common:
                def by_sec(y):
                    return dict(base.filter(year=y, month__in=common).values_list("section")
                                .annotate(s=Sum("amount")).order_by())
                cur_s, prev_s = by_sec(year), by_sec(py)
                if prev_s.get(Section.REVENUE) and cur_s.get(Section.REVENUE):
                    tot = lambda d, k: sum(d.get(x, 0) for x in TOTALS[k])
                    prev = {"REV": prev_s[Section.REVENUE], **{k: tot(prev_s, k) for k in now}}
                    rev_c = cur_s[Section.REVENUE]
                    now_c = {k: tot(cur_s, k) for k in now}
                    full = set(common) == {r["month"] for r in data}
                    cmp_note = f"к {py}" + ("" if full else f" за {len(common)} мес.")

        def num(x, digits=1):
            return f"{abs(x):.{digits}f}".replace(".", ",")

        def sign(x):
            return "+" if x >= 0 else "−"

        def sub(k):
            if not rev:
                return ""
            m = now[k] / rev * 100
            txt = f"{sign(m) if m < 0 else ''}{num(m)}% выручки"
            if prev:
                d = now_c[k] / rev_c * 100 - prev[k] / prev["REV"] * 100
                txt += f" · {sign(d)}{num(d)} п.п. {cmp_note}"
            return txt

        rev_sub = ""
        if prev:
            g = (rev_c / prev["REV"] - 1) * 100
            rev_sub = f"{sign(g)}{num(g)}% {cmp_note}"
        cogs = sum(by_group.get(c, [0])[i] for c in by_group if c.startswith("2201") for i in range(n))
        est_sub = f"{est / cogs * 100:.0f}% себестоимости" if cogs else ""
        if plan:
            p_rev = sum(p_sec.get(Section.REVENUE, vec()))
            p_now = {k: sum(sum(p_sec.get(x, vec())) for x in TOTALS[k]) for k in ("GROSS", "EBITDA", "NET")}

            def vs_plan(f, p):
                if not round(p):
                    return ""
                return f"план {money(p)} · {'+' if f - p >= 0 else '−'}{num((f - p) / abs(p) * 100)}%"
            rev_sub = " · ".join(x for x in (rev_sub, vs_plan(rev, p_rev)) if x)
            plan_subs = {k: vs_plan(now[k], p_now[k]) for k in p_now}
        else:
            plan_subs = {}

        def sub2(k):
            return " · ".join(x for x in (sub(k), plan_subs.get(k, "")) if x)

        kpi_values = [
            ("Выручка без НДС", rev, "plain", rev_sub),
            ("Валовая прибыль", now["GROSS"], None, sub2("GROSS")),
            ("EBITDA", now["EBITDA"], None, sub2("EBITDA")),
            ("Чистая прибыль", now["NET"], None, sub2("NET")),
            ("в т.ч. оценка себестоимости", est, "plain", est_sub),
        ]
        unalloc_note = ""
        return {
            "empty": False,
            "period_name": period_name + (f" · {dept}" if dept else ""),
            "columns": cols,
            "table": table,
            "open_state": json.dumps(open_state),
            "kpis": [kpi(label, v, sub=note, tone=tone) for label, v, tone, note in kpi_values],
            "has_flags": bool(flags),
            "kpi_values": kpi_values,
            "note": unalloc_note,
            "plan": plan and {"name": str(plan["version"]), "months": plan["months_text"],
                              "url": reverse("admin:pl_budget_edit", args=[plan["version"].pk]),
                              "dev": f"{num(dev_pct, 0)}% и {money(dev_abs)} ₽"},
            "show_pf": show_pf,
        }

    # ------------------------------------------------------------------

    def ops_view(self, request):
        """Окно строк: Строки / Контрагенты / Подразделения, фильтр по контрагенту и поиск, Excel."""
        g = request.GET
        qs = PLLine.objects.all()
        qs = _scope(qs, g.get("dept", ""), g.get("city", ""), g.get("alloc") != "0")
        if g.get("b"):
            qs = qs.filter(**_bucket_filter(g["b"]))
            period = _bucket_title(g["b"])
        elif g.get("y") and g["y"] != ALL:
            qs = qs.filter(year=int(g["y"]))
            period = f"{g['y']} год"
        else:
            period = "весь период"
        if g.get("sec"):
            qs = qs.filter(section=int(g["sec"]))
        if g.get("grp"):
            qs = qs.filter(group_code=g["grp"])
        if g.get("acc"):
            qs = qs.filter(account_code=g["acc"])
        if g.get("ref"):                         # амортизация одного объекта реестра
            qs = qs.filter(ref=g["ref"])

        title = "Строки P&L"
        first = qs.order_by().first()
        if first and g.get("ref"):
            title = f"{first.group_name} · {g['ref']}"
        if g.get("ref"):
            pass
        elif first and g.get("acc"):
            title = f"{first.group_name} · {first.account_name}"
        elif first and g.get("grp"):
            title = first.group_name
        elif g.get("sec"):
            title = dict((int(k), t) for k, t in SECTIONS if not isinstance(k, str)).get(int(g["sec"]), title)

        # панель: контрагент + поиск (по всей выборке окна, до фильтров)
        cp_groups = _cp_groups(qs)
        cp_key = g.get("cpk") or ""
        q_text = (g.get("q") or "").strip()
        if q_text:
            qs = qs.filter(Q(cp_name__icontains=q_text) | Q(cp_inn__icontains=q_text)
                           | Q(ref__icontains=q_text) | Q(text__icontains=q_text))
        if cp_key:
            qs = _cp_filter(qs, cp_key)
            title += " · " + next((x["label"] for x in cp_groups if x["key"] == cp_key), cp_key)
        view = g.get("v") if g.get("v") in ("cp", "dept") and not cp_key else "ops"
        scope = " · ".join(x for x in (g.get("city"), g.get("dept")) if x) or "все подразделения"

        def here(**changes):
            q = g.copy()
            for k in ("v", "export"):
                q.pop(k, None)
            for k, v in changes.items():
                if v is None:
                    q.pop(k, None)
                else:
                    q[k] = v
            return reverse("admin:pl_plline_ops") + "?" + q.urlencode()

        if g.get("export") == "xlsx":
            from core.reports.http import xlsx_response

            from ..services.pl_xlsx import ops_book

            return xlsx_response(ops_book(qs, title, period, scope), f"P&L {title} {period}")

        total = qs.aggregate(s=Sum("amount"), v=Sum("vat"), n=Count("id"))
        count = total["n"] or 0
        ctx = {
            "view": view,
            "ops_url": here(cpk=None),
            "cp_url": here(cpk=None, v="cp"),
            "dept_url": here(cpk=None, v="dept"),
            "back_url": here(cpk=None, v="cp") if cp_key else "",
            "asset_url": _asset_url(g.get("ref")),
            "all_depts_url": here(dept=None, city=None) if (g.get("dept") or g.get("city")) else "",
            "xlsx_url": here(export="xlsx"),
            "title": title,
            "period": period,
            "scope": scope,
            "q": q_text,
            "cp_key": cp_key,
            "cp_options": [(x["key"], f"{x['label']} · {money(x['s'])} ₽", x["key"] == cp_key)
                           for x in cp_groups[:CP_OPTIONS_LIMIT]],
            "cp_total": len(cp_groups),
            "form_url": reverse("admin:pl_plline_ops"),
            "form_params": [(k, v) for k, v in g.items() if k not in ("q", "cpk", "export")],
            "count": count,
            "limit": OPS_LIMIT,
            "kpis": [
                {"label": "Строк", "value": f"{count:,}".replace(",", " "), "tone": "plain"},
                kpi("Сумма без НДС", total["s"] or 0, signed=True),
                kpi("НДС выделен", total["v"] or 0, tone="plain"),
            ],
        }

        if view in ("cp", "dept"):
            groups = _cp_groups(qs) if view == "cp" else _dept_groups(qs)
            colors = _colors()
            whole = sum(x["s"] for x in groups) or 0
            for x in groups[:OPS_LIMIT]:
                x["cell"] = money_cell(x["s"], signed=True)
                x["vat_txt"] = money(x["v"]) if round(x["v"] or 0) else ""
                x["share"] = f"{100 * x['s'] / whole:.1f} %".replace(".", ",") if whole else ""
                x["url"] = here(cpk=x["key"], v=None) if view == "cp" else here(dept=x["key"], v=None)
                x["color"] = colors.get(x["key"], "") if view == "dept" else ""
            ctx.update(groups=groups[:OPS_LIMIT], groups_count=len(groups), limited=len(groups) > OPS_LIMIT)
            return render(request, "pl/ops_modal.html", ctx)

        rows = list(qs.annotate(a=Abs("amount")).order_by("-a")[:OPS_LIMIT])
        rows.sort(key=lambda r: (r.period, r.account_code, -abs(r.amount)))
        can_edit = _can_edit(request)
        colors = _colors()
        for r in rows:
            _decorate(r, can_edit, colors)
            r.sales_url = ""
            if r.source in (PLSource.SALES, PLSource.COGS, PLSource.EST, PLSource.FEE):
                sq = {"date__year": r.year, "date__month": r.month}
                if r.ref and r.source != PLSource.FEE:
                    sq["group__exact"] = r.ref
                if r.source == PLSource.EST:
                    sq["est"] = "1"
                r.sales_url = reverse("admin:pl_saleline_changelist") + "?" + urlencode(sq)
        ctx.update(
            rows=rows, limited=count > OPS_LIMIT, can_edit=can_edit,
            departments=_departments(), set_dept_url=reverse("admin:pl_plline_set_dept"),
            split_url=reverse("admin:pl_plline_split"),
        )
        return render(request, "pl/ops_modal.html", ctx)

    # ------------------------------------------------------------------

    def set_dept_view(self, request):
        """Сменить подразделение платежа из окна строк: только этот платёж или весь контрагент."""
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponseBadRequest

        from cp.models.cp_model import CP

        from ..models import DeptOverride, DeptRule
        from ..services.build import refresh_departments

        if request.method != "POST":
            return HttpResponseBadRequest("POST")
        if not _can_edit(request):
            raise PermissionDenied
        try:
            line = PLLine.objects.get(pk=int(request.POST["line"]), source=PLSource.BANK)
        except (PLLine.DoesNotExist, KeyError, ValueError):
            return HttpResponseBadRequest("строка не найдена — пересчитайте P&L и откройте окно заново")
        raw = request.POST.get("dept", "")
        dept = Department.objects.filter(pk=int(raw)).first() if raw.isdigit() else None
        whole_cp = request.POST.get("all") == "1"
        msg = ""

        if whole_cp and dept and line.cp_inn:
            cp = CP.objects.filter(inn=line.cp_inn).first()
            if cp:
                rule = DeptRule.objects.filter(cp=cp, cf_item__isnull=True, text="",
                                               date_from__isnull=True, date_to__isnull=True).first()
                if rule:
                    rule.department, rule.is_active = dept, True
                    rule.save(update_fields=["department", "is_active"])
                else:
                    DeptRule.objects.create(cp=cp, department=dept, note="из окна строк P&L")
                DeptOverride.objects.filter(inn=line.cp_inn).delete()      # пусть решает правило
                msg = f"Правило: {cp.title or cp.name} → {dept.name}"
            else:
                whole_cp = False
        from ..models import DeptSplit
        from ..services.build import apply_split

        if DeptSplit.objects.filter(key=line.src_key).exists():       # выбор одного подразделения снимает разделение
            DeptSplit.objects.filter(key=line.src_key).delete()
            line = apply_split(line.src_key)[0]
        if not whole_cp:
            if dept:
                DeptOverride.objects.update_or_create(key=line.src_key, defaults={
                    "department": dept, "inn": line.cp_inn, "date": line.date, "amount": line.amount,
                    "cp_name": line.cp_name, "text": line.text,
                })
            else:
                DeptOverride.objects.filter(key=line.src_key).delete()     # «авто»

        scope = PLLine.objects.filter(source=PLSource.BANK)
        scope = scope.filter(cp_inn=line.cp_inn) if whole_cp else scope.filter(src_key=line.src_key)
        n = refresh_departments(list(scope))
        line.refresh_from_db()
        _decorate(line, True)
        resp = render(request, "pl/ops_row.html", {"r": line, "departments": _departments(),
                                                   "set_dept_url": reverse("admin:pl_plline_set_dept"),
                                                   "split_url": reverse("admin:pl_plline_split"),
                                                   "can_edit": True, "flash": msg or ("" if n <= 1 else f"обновлено строк: {n}")})
        resp["HX-Trigger"] = "pl-changed"
        return resp

    def split_view(self, request):
        """Разделить платёж на несколько подразделений: GET — форма, POST — сохранить / убрать."""
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponse, HttpResponseBadRequest

        from ..models import DeptSplit
        from ..services.build import apply_split

        if not _can_edit(request):
            raise PermissionDenied
        src = request.POST if request.method == "POST" else request.GET
        try:
            line = PLLine.objects.get(pk=int(src["line"]), source=PLSource.BANK)
        except (PLLine.DoesNotExist, KeyError, ValueError):
            return HttpResponseBadRequest("строка не найдена — пересчитайте P&L и откройте окно заново")
        siblings = list(PLLine.objects.filter(source=PLSource.BANK, src_key=line.src_key).order_by("pk"))
        total = abs(sum(x.amount for x in siblings))
        ctx = {"departments": _departments(), "set_dept_url": reverse("admin:pl_plline_set_dept"),
               "split_url": reverse("admin:pl_plline_split"), "can_edit": True}

        def rows(lines, flash=""):
            html = ""
            for i, x in enumerate(lines):
                _decorate(x, True)
                html += render(request, "pl/ops_row.html",
                               {**ctx, "r": x, "flash": flash if i == 0 else ""}).content.decode()
            return HttpResponse(html)

        if request.method == "GET":
            if src.get("cancel"):
                return rows(siblings)
            # новое разделение — две пустые строки; текущее подразделение подставляем, если оно не «Не распределено»
            parts = [(x.department.pk, x.amount) for x in DeptSplit.objects.filter(key=line.src_key)
                     .select_related("department")] or [(None, None), (None, None)]
            depts_pk = {name: pk for pk, name, _ in _departments()}
            if parts[0] == (None, None) and line.department in depts_pk and line.dept_how not in ("common", ""):
                parts[0] = (depts_pk[line.department], None)
            return render(request, "pl/ops_split.html", {**ctx, "r": line, "total": total,
                                                         "total_txt": f"{total:,.2f}".replace(",", " ").replace(".", ","),
                                                         "parts": parts, "first_pk": siblings[0].pk,
                                                         "ids": [x.pk for x in siblings]})
        if src.get("clear"):
            DeptSplit.objects.filter(key=line.src_key).delete()
            resp = rows(apply_split(line.src_key), "разделение убрано")
            resp["HX-Trigger"] = "pl-changed"
            return resp
        depts = {d.pk: d for d in Department.objects.all()}
        parts = {}
        for dpk, raw in zip(src.getlist("dept"), src.getlist("amount")):
            raw = (raw or "").replace(" ", "").replace("\u00a0", "")
            raw = raw.replace(",", "") if "." in raw else raw.replace(",", ".")    # 24,000.00 и 24000,50
            if not dpk.isdigit() or not raw:
                continue
            try:
                a = abs(float(raw))
            except ValueError:
                continue
            if a and int(dpk) in depts:
                parts[int(dpk)] = parts.get(int(dpk), 0) + a
        if len(parts) < 2 or abs(sum(parts.values()) - total) > 1:
            err = ("Выберите хотя бы два подразделения" if len(parts) < 2 else
                   f"Сумма частей {sum(parts.values()):,.2f} не равна платежу {total:,.2f}".replace(",", " "))
            return render(request, "pl/ops_split.html", {
                **ctx, "r": line, "total": total, "error": err,
                "total_txt": f"{total:,.2f}".replace(",", " ").replace(".", ","),
                "parts": list(parts.items()) + [(None, None)], "first_pk": siblings[0].pk})
        DeptSplit.objects.filter(key=line.src_key).delete()
        for dpk, a in parts.items():
            DeptSplit.objects.create(key=line.src_key, department=depts[dpk], amount=a, cp_name=line.cp_name,
                                     date=line.date, text=line.text)
        resp = rows(apply_split(line.src_key), f"разделено на {len(parts)}")
        resp["HX-Trigger"] = "pl-changed"
        try:
            from ..services.cf_dept import refresh

            refresh()
        except Exception:  # noqa: BLE001 — витрины ДДС может не быть
            pass
        return resp


CP_OPTIONS_LIMIT = 300


def _cp_key(inn, name, source) -> str:
    return f"{inn or ''}|{name}" if name else f"~{source}"


def _cp_filter(qs, key: str):
    if key.startswith("~"):
        return qs.filter(cp_name="", source=key[1:])
    inn, _, name = key.partition("|")
    return qs.filter(cp_inn=inn, cp_name=name)


def _cp_groups(qs) -> list[dict]:
    """Контрагенты выборки; строки без контрагента — по источнику (продажи 1С, ведомости…)."""
    labels = dict(PLSource.choices)
    out: dict[str, dict] = {}
    for x in qs.values("cp_inn", "cp_name", "source").annotate(
            s=Sum("amount"), v=Sum("vat"), n=Count("id")).order_by():
        key = _cp_key(x["cp_inn"], x["cp_name"], x["source"])
        cell = out.setdefault(key, {"key": key, "inn": x["cp_inn"] if x["cp_name"] else "",
                                    "label": x["cp_name"] or labels.get(x["source"], x["source"]),
                                    "s": 0.0, "v": 0.0, "n": 0})
        cell["s"] += x["s"] or 0
        cell["v"] += x["v"] or 0
        cell["n"] += x["n"]
    return sorted(out.values(), key=lambda c: -abs(c["s"]))


def _scope(qs, dept: str = "", city: str = "", alloc: bool = True):
    """Фильтр витрины по подразделению и/или городу подразделения; alloc=False — без распределения общих расходов."""
    if not alloc:
        qs = qs.exclude(source=PLSource.ALLOC)
    if dept:
        qs = qs.filter(department=dept)
    if city:
        names = (Department.objects.filter(city__name=city) if city != NO_CITY
                 else Department.objects.filter(city__isnull=True))
        qs = qs.filter(department__in=list(names.values_list("name", flat=True)))
    return qs


NO_CITY = "Без города"


def _cities() -> list[str]:
    from ..models import City

    cities = list(City.objects.filter(departments__isnull=False).distinct().values_list("name", flat=True))
    if cities and Department.objects.filter(city__isnull=True).exists():
        cities.append(NO_CITY)
    return cities


def _dept_groups(qs) -> list[dict]:
    order = {d.name: (d.sort, d.name) for d in Department.objects.all()}
    city = {n: c or "" for n, c in Department.objects.values_list("name", "city__name")}
    rows = [{"key": x["department"], "label": x["department"], "inn": city.get(x["department"], ""),
             "s": x["s"] or 0, "v": x["v"] or 0, "n": x["n"]}
            for x in qs.values("department").annotate(s=Sum("amount"), v=Sum("vat"), n=Count("id")).order_by()]
    return sorted(rows, key=lambda c: order.get(c["key"], (500, c["key"])))


def _can_edit(request) -> bool:
    return request.user.has_perm("pl.add_deptoverride")


def _departments():
    return list(Department.objects.filter(is_active=True).values_list("pk", "name", "color"))


def _colors() -> dict:
    return dict(Department.objects.exclude(color="").values_list("name", "color"))


def _decorate(r, can_edit: bool, colors: dict | None = None) -> None:
    from core.admins.badges import Badge

    from ..services.build import HOW_LABEL

    r.badge = Badge(r.get_source_display(), None, SOURCE_STYLE.get(r.source, "gray")).badge
    r.cell = money_cell(r.amount, signed=True)
    r.vat_txt = money(r.vat) if round(r.vat or 0) else ""
    r.editable = can_edit and r.source == PLSource.BANK and bool(r.src_key)
    r.how_label = HOW_LABEL.get(r.dept_how, "")
    r.dept_color = (colors if colors is not None else _colors()).get(r.department, "")


def _excluded_view(admin_obj, request):
    from collections import defaultdict as dd

    from ..services.build import EXCLUDED_REASONS, excluded

    g = request.GET
    years = sorted(PLLine.objects.order_by().values_list("year", flat=True).distinct())
    year = int(g["y"]) if (g.get("y") or "").isdigit() else None
    reason = g.get("r") if g.get("r") in EXCLUDED_REASONS else ""
    cf = g.get("cf", "")
    rows = excluded(year)

    counts = dd(lambda: [0, 0.0, 0.0])
    for x in rows:
        c = counts[x["reason"]]
        c[0] += 1
        c[1 if x["amount"] > 0 else 2] += x["amount"]
    if reason:
        rows = [x for x in rows if x["reason"] == reason]
    if cf:
        rows = [x for x in rows if x["cf_code"] == cf]

    if g.get("export") == "xlsx":
        from core.reports.http import xlsx_response

        from ..services.pl_xlsx import excluded_book

        return xlsx_response(excluded_book(rows, year), "Не попало в P&L " + (str(year) if year else "весь период"))

    map_url = reverse("admin:pl_cfplmap_changelist")
    groups: dict = {}
    for x in rows:
        k = (x["reason"], x["cf_code"])
        grp = groups.setdefault(k, {"reason": EXCLUDED_REASONS[x["reason"]], "cf_code": x["cf_code"],
                                    "cf_name": x["cf_name"] or "—", "note": x["note"], "n": 0, "inflow": 0.0,
                                    "outflow": 0.0, "cps": set()})
        grp["n"] += 1
        grp["inflow" if x["amount"] > 0 else "outflow"] += x["amount"]
        grp["cps"].add(x["cp_name"])
    glist = sorted(groups.values(), key=lambda v: -(abs(v["inflow"]) + abs(v["outflow"])))
    base = {"y": year} if year else {}
    for v in glist:
        v["in_cell"] = money_cell(v["inflow"]) if v["inflow"] else ""
        v["out_cell"] = money_cell(v["outflow"], signed=True) if v["outflow"] else ""
        v["cps_n"] = len(v["cps"])
        v["open_url"] = "?" + urlencode({**base, **({"r": reason} if reason else {}), "cf": v["cf_code"]})
        v["map_url"] = f"{map_url}?q={v['cf_code']}" if v["cf_code"] else ""

    payments = []
    if cf or reason == "unalloc":
        payments = sorted(rows, key=lambda x: x["date"])[:OPS_LIMIT]
        for x in payments:
            x["cell"] = money_cell(x["amount"], signed=True)
            x["reason_label"] = EXCLUDED_REASONS[x["reason"]]
    tabs = [("", "Все", sum(c[0] for c in counts.values()))] + [
        (k, label, counts[k][0]) for k, label in EXCLUDED_REASONS.items() if counts[k][0]]
    return TemplateResponse(request, "pl/excluded.html", {
        **admin_obj.admin_site.each_context(request),
        "title": "Не попало в P&L",
        "opts": admin_obj.model._meta,
        "years": years, "year": year, "reason": reason, "cf": cf,
        "tabs": [(k, label, n, "?" + urlencode({**base, **({"r": k} if k else {})})) for k, label, n in tabs],
        "year_links": [(y, "?" + urlencode({"y": y, **({"r": reason} if reason else {})})) for y in years],
        "all_years_url": "?" + urlencode({"r": reason} if reason else {}),
        "groups": glist,
        "payments": payments,
        "count": len(rows),
        "limit": OPS_LIMIT,
        "total_in": money_cell(sum(x["amount"] for x in rows if x["amount"] > 0)),
        "total_out": money_cell(sum(x["amount"] for x in rows if x["amount"] < 0), signed=True),
        "back_url": "?" + urlencode({**base, **({"r": reason} if reason else {})}) if cf else "",
        "xlsx_url": "?" + urlencode({**base, **({"r": reason} if reason else {}), **({"cf": cf} if cf else {}),
                                     "export": "xlsx"}),
    })


PLReportAdmin.excluded_view = _excluded_view
