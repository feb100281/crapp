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
from django.db.models import Sum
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


@admin.register(PLLine)
class PLReportAdmin(DashboardAdmin):
    """Вместо списка строк — отчёт о прибылях и убытках."""

    def get_urls(self):
        return [path("ops/", self.guard(self.ops_view), name="pl_plline_ops"), *super().get_urls()]

    def changelist_view(self, request, extra_context=None):
        dept = request.GET.get("dept", "")
        base = PLLine.objects.all()
        if dept:
            base = base.filter(department=dept)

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

        report = self._report(base, year, mode, dept)
        if request.GET.get("export") == "csv" and not report.get("empty"):
            head = ["Код", "Статья"] + [c["label"] for c in report["columns"]] + ["Итого"]
            body = [[r["code"], r["label"], *r["raw"]] for r in report["table"]]
            return csv_response(head, body, "P&L " + report["period_name"])

        depts = list(PLLine.objects.order_by().values_list("department", flat=True).distinct())
        order = {d.name: (d.sort, d.name) for d in Department.objects.all()}
        depts.sort(key=lambda d: order.get(d, (500, d)))

        q = {"dept": dept} if dept else {}
        ctx = {
            **self.admin_site.each_context(request),
            "title": "Отчёт о прибылях и убытках",
            "opts": self.model._meta,
            "years": years, "year": year, "all_years": year is None, "y_param": y_param,
            "mode": mode, "modes": MODES,
            "departments": depts, "dept": dept,
            "query": urlencode({**q, "mode": mode}),
            "query_y": urlencode({**q, "y": y_param}),
            "query_full": urlencode({**q, "y": y_param, "mode": mode}),
            "links": [
                ("Без себестоимости в 1С", reverse("admin:pl_saleline_changelist") + "?est=1"),
                ("Привязка статей ДДС", reverse("admin:pl_cfplmap_changelist")),
                ("Не распределено по подразделениям", reverse("admin:pl_deptrule_unassigned")),
                ("Сотрудники", reverse("admin:pl_employee_changelist")),
                ("Посредники", reverse("admin:pl_intermediary_changelist")),
            ],
        }
        ctx.update(report)
        ctx["coverage"] = self._coverage()
        committents_hint(request)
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
        return "Загружено: " + ", ".join(parts) + ". В месяцах без продаж и ведомостей видны только расходы по банку."

    # ------------------------------------------------------------------

    def _report(self, base, year, mode, dept) -> dict:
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

        cols = [{"label": _label(mode, b, with_year), "code": _code(mode, b)} for b in buckets]
        y_param = ALL if year is None else year
        ops = reverse("admin:pl_plline_ops")
        table = []

        def cells(values, drill=None):
            out = []
            for c, v in zip(cols, values):
                url = ""
                if drill is not None and round(v):
                    url = ops + "?" + urlencode({**drill, "b": c["code"], **({"dept": dept} if dept else {})})
                out.append({"v": money(v) if round(v) else "", "neg": round(v) < 0, "url": url})
            return out

        def add(kind, label, values, *, code="", rid="", parent="", drill=None, children=False, pct=None):
            total = sum(values)
            turl = ""
            if drill is not None and round(total):
                turl = ops + "?" + urlencode({**drill, "y": y_param, **({"dept": dept} if dept else {})})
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
        unalloc_note = ""
        return {
            "empty": False,
            "period_name": period_name + (f" · {dept}" if dept else ""),
            "columns": cols,
            "table": table,
            "open_state": json.dumps(open_state),
            "kpis": [
                kpi("Выручка без НДС", sum(revenue), tone="plain"),
                kpi("Валовая прибыль", sum(sum(by_section.get(s, vec())) for s in TOTALS["GROSS"])),
                kpi("EBITDA", sum(sum(by_section.get(s, vec())) for s in TOTALS["EBITDA"])),
                kpi("Чистая прибыль", sum(sum(by_section.get(s, vec())) for s in TOTALS["NET"])),
                kpi("в т.ч. оценка себестоимости", est, tone="plain"),
            ],
            "note": unalloc_note,
        }

    # ------------------------------------------------------------------

    def ops_view(self, request):
        g = request.GET
        qs = PLLine.objects.all()
        if g.get("dept"):
            qs = qs.filter(department=g["dept"])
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

        if g.get("export") == "csv":
            return csv_response(
                ["Месяц", "Подразделение", "Счёт", "Субсчёт", "Источник", "Оценка", "Статья ДДС",
                 "Контрагент", "Основание", "Строк", "Сумма без НДС", "НДС"],
                ([o.period, o.department, o.group_name, o.account_name, o.get_source_display(),
                  "да" if o.is_estimate else "", o.cf_code, o.cp_name, o.ref, o.rows, o.amount, o.vat]
                 for o in qs.order_by("period", "account_code").iterator()),
                f"P&L строки {period}",
            )

        count = qs.count()
        total = qs.aggregate(s=Sum("amount"), v=Sum("vat"))
        rows = list(qs.annotate(a=Abs("amount")).order_by("-a")[:OPS_LIMIT])
        rows.sort(key=lambda r: (r.period, r.account_code, -abs(r.amount)))
        from core.admins.badges import Badge

        for r in rows:
            r.badge = Badge(r.get_source_display(), None, SOURCE_STYLE.get(r.source, "gray")).badge
            r.cell = money_cell(r.amount, signed=True)
            r.sales_url = ""
            if r.source in (PLSource.SALES, PLSource.COGS, PLSource.EST, PLSource.FEE):
                q = {"date__year": r.year, "date__month": r.month}
                if r.ref and r.source != PLSource.FEE:
                    q["group__exact"] = r.ref
                if r.source == PLSource.EST:
                    q["est"] = "1"
                r.sales_url = reverse("admin:pl_saleline_changelist") + "?" + urlencode(q)
        first = rows[0] if rows else None
        title = "Строки P&L"
        if first and g.get("acc"):
            title = f"{first.group_name} · {first.account_name}"
        elif first and g.get("grp"):
            title = first.group_name
        elif g.get("sec"):
            title = dict((int(k), t) for k, t in SECTIONS if not isinstance(k, str)).get(int(g["sec"]), title)
        query = g.copy()
        query["export"] = "csv"
        return render(request, "pl/ops_modal.html", {
            "title": title,
            "period": period,
            "scope": g.get("dept") or "все подразделения",
            "rows": rows,
            "count": count,
            "limited": count > OPS_LIMIT,
            "limit": OPS_LIMIT,
            "csv_url": reverse("admin:pl_plline_ops") + "?" + query.urlencode(),
            "kpis": [
                {"label": "Строк", "value": f"{count:,}".replace(",", " "), "tone": "plain"},
                kpi("Сумма без НДС", total["s"] or 0, signed=True),
                kpi("НДС выделен", total["v"] or 0, tone="plain"),
            ],
        })
