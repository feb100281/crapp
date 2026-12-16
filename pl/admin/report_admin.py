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

from django.contrib import admin
from django.db.models import Count, Q, Sum
from django.db.models.functions import Abs
from django.shortcuts import render
from django.template.response import TemplateResponse
from django.urls import path, reverse

from core.reports.http import csv_response
from dashboard.admin.common import DashboardAdmin, kpi, money, money_cell
from gl.models import Section

from ..models import Department, PLLine, PLSource

MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
QUARTERS = ["I кв.", "II кв.", "III кв.", "IV кв."]
MODES = [("m", "Месяцы"), ("q", "Кварталы"), ("y", "Годы")]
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


@admin.register(PLLine)
class PLReportAdmin(DashboardAdmin):
    """Вместо списка строк — отчёт о прибылях и убытках."""

    def get_urls(self):
        return [
            path("ops/", self.guard(self.ops_view), name="pl_plline_ops"),
            path("set-dept/", self.admin_site.admin_view(self.set_dept_view), name="pl_plline_set_dept"),
            path("excluded/", self.guard(self.excluded_view), name="pl_plline_excluded"),
            *super().get_urls(),
        ]

    def changelist_view(self, request, extra_context=None):
        dept = request.GET.get("dept", "")
        city = request.GET.get("city", "")
        alloc = request.GET.get("alloc") != "0"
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
        mode = request.GET.get("mode")
        if mode not in dict(MODES):
            mode = "y" if year is None else "m"

        report = self._report(base, year, mode, scope_q)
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
        ctx = {
            **self.admin_site.each_context(request),
            "title": "Отчёт о прибылях и убытках",
            "opts": self.model._meta,
            "years": years, "year": year, "all_years": year is None, "y_param": y_param,
            "mode": mode, "modes": MODES,
            "departments": depts, "dept": dept, "alloc": alloc,
            "query_noalloc": urlencode({k: v for k, v in {**scope_q, "y": y_param, "mode": mode}.items()
                                        if k != "alloc"}),
            "cities": _cities(), "city": city,
            "query": urlencode({**q, "mode": mode}),
            "query_y": urlencode({**q, "y": y_param}),
            "query_full": urlencode({**q, "y": y_param, "mode": mode}),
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

    def _report(self, base, year, mode, scope_q) -> dict:
        dept = " · ".join(v for k, v in scope_q.items() if k in ("dept", "city"))
        if scope_q.get("alloc") == "0":
            dept = (dept + " · " if dept else "") + "до распределения общих расходов"
        qs = base if year is None else base.filter(year=year)
        data = list(
            qs.values("year", "month", "section", "group_code", "group_name", "account_code", "account_name")
            .annotate(s=Sum("amount")).order_by()
        )
        period_name = "весь период" if year is None else f"{year} год"
        if not data:
            return {"empty": True, "period_name": period_name}

        buckets = sorted({_bucket(mode, r["year"], r["month"]) for r in data})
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
        for r in data:
            i = index[_bucket(mode, r["year"], r["month"])]
            v = r["s"] or 0.0
            by_section[r["section"]][i] += v
            by_group[r["group_code"]][i] += v
            groups[r["section"]][r["group_code"]] = r["group_name"]
            if r["account_code"] != r["group_code"]:
                by_acc[r["account_code"]][i] += v
                subs[r["group_code"]][r["account_code"]] = r["account_name"]

        # строки прямо на счёте-группе, у которой есть подсчета, — отдельной строкой «прочее»
        direct: dict[str, list] = defaultdict(vec)
        for r in data:
            if r["account_code"] == r["group_code"]:
                direct[r["group_code"]][index[_bucket(mode, r["year"], r["month"])]] += r["s"] or 0.0
        for gcode, values in direct.items():
            if subs.get(gcode) and any(round(v) for v in values):
                by_acc[gcode] = values
                gname = next(n for g in groups.values() for c, n in g.items() if c == gcode)
                subs[gcode][gcode] = f"{gname} — прочее (без подсчёта)"

        cols = [{"label": _label(mode, b, with_year), "code": _code(mode, b)} for b in buckets]
        y_param = ALL if year is None else year
        ops = reverse("admin:pl_plline_ops")
        table = []

        def cells(values, drill=None):
            out = []
            for c, v in zip(cols, values):
                url = ""
                if drill is not None and round(v):
                    url = ops + "?" + urlencode({**drill, "b": c["code"], **scope_q})
                out.append({"v": money(v) if round(v) else "", "neg": round(v) < 0, "url": url})
            return out

        def add(kind, label, values, *, code="", rid="", parent="", drill=None, children=False, pct=None):
            total = sum(values)
            turl = ""
            if drill is not None and round(total):
                turl = ops + "?" + urlencode({**drill, "y": y_param, **scope_q})
            row = {
                "kind": kind, "label": label, "code": code, "id": rid, "children": children,
                "show": f"open['{parent}']" if parent else "true",
                "cells": pct if pct is not None else cells(values, drill),
                "total": {"v": money(total) if round(total) else "", "neg": round(total) < 0, "url": turl},
                "raw": [round(v, 2) for v in values] + [round(total, 2)],
            }
            table.append(row)
            return row

        revenue = by_section.get(Section.REVENUE, vec())
        open_state = {}
        for key, title in SECTIONS:
            if key in TOTALS:
                values = [sum(by_section.get(s, vec())[i] for s in TOTALS[key]) for i in range(n)]
                add("net", title, values)
                if key in MARGINS:
                    pct = [{"v": _pct(v, r), "neg": v < 0, "url": ""} for v, r in zip(values, revenue)]
                    row = add("pctrow", MARGINS[key], values, pct=pct)
                    row["total"] = {"v": _pct(sum(values), sum(revenue)), "neg": sum(values) < 0, "url": ""}
                    row["raw"] = [_pct(v, r) for v, r in zip(values, revenue)] + [_pct(sum(values), sum(revenue))]
                continue
            if key not in by_section:
                continue
            sid = f"s{key}"
            open_state[sid] = True
            add("activity", title, by_section[key], code=str(int(key)), rid=sid, children=True,
                drill={"sec": int(key)})
            for gcode, gname in sorted(groups[key].items()):
                gid = f"g{gcode}"
                has = bool(subs.get(gcode))
                open_state[gid] = gcode.startswith("2201")
                add("article", gname, by_group[gcode], code=gcode[:4], rid=gid, parent=sid, children=has,
                    drill={"grp": gcode})
                for acode, aname in sorted(subs.get(gcode, {}).items()):
                    add("sub", aname, by_acc[acode], code=f"{acode[:4]}.{int(acode[4:])}", parent=gid,
                        drill={"acc": acode})

        est = qs.filter(is_estimate=True).aggregate(s=Sum("amount"))["s"] or 0
        kpi_values = [
            ("Выручка без НДС", sum(revenue), "plain"),
            ("Валовая прибыль", sum(sum(by_section.get(s, vec())) for s in TOTALS["GROSS"]), None),
            ("EBITDA", sum(sum(by_section.get(s, vec())) for s in TOTALS["EBITDA"]), None),
            ("Чистая прибыль", sum(sum(by_section.get(s, vec())) for s in TOTALS["NET"]), None),
            ("в т.ч. оценка себестоимости", est, "plain"),
        ]
        unalloc_note = ""
        return {
            "empty": False,
            "period_name": period_name + (f" · {dept}" if dept else ""),
            "columns": cols,
            "table": table,
            "open_state": json.dumps(open_state),
            "kpis": [kpi(label, v, tone=tone) for label, v, tone in kpi_values],
            "kpi_values": kpi_values,
            "note": unalloc_note,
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

        title = "Строки P&L"
        first = qs.order_by().first()
        if first and g.get("acc"):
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
                                                   "can_edit": True, "flash": msg or ("" if n <= 1 else f"обновлено строк: {n}")})
        resp["HX-Trigger"] = "pl-changed"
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
