"""
P&L в Excel (зелёный стиль core.reports.xlsx):

    ops_book(qs, …)        окно строк: листы «Строки», «Контрагенты», «Подразделения»
    report_book(report, …) сводный отчёт: статьи × периоды, итоги и рентабельность
"""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Count, Sum

from core.reports.xlsx import Book, Col, Row

from ..models import Department, PLSource

LABELS = dict(PLSource.choices)


def _groups(qs, field_names):
    return list(qs.values(*field_names).annotate(s=Sum("amount"), v=Sum("vat"), n=Count("id")).order_by())


def ops_book(qs, title: str, period: str, scope: str) -> Book:
    book = Book(f"P&L · {title}", subtitle=f"{period} · {scope}", params="₽ без НДС")
    agg = qs.aggregate(s=Sum("amount"), v=Sum("vat"), n=Count("id"))
    book.kpi("Сумма без НДС", agg["s"] or 0, period)
    book.kpi("НДС выделен", agg["v"] or 0, period)
    book.kpi("Строк", agg["n"] or 0, scope, fmt="#,##0")

    # --- строки
    rows = []
    for o in qs.order_by("period", "account_code", "department", "-amount").iterator(chunk_size=2000):
        rows.append(Row([
            o.period, o.department, o.group_name, o.account_name, o.get_source_display(),
            "оценка" if o.is_estimate else "", o.cf_code, o.cp_name, o.cp_inn, o.text or o.ref,
            o.rows, o.vat or 0, o.amount,
        ], level="warn" if o.is_estimate else None))
    book.sheet("Строки", "Строки P&L", subtitle=f"{title} · {period} · {scope}",
               description="Каждая строка витрины: платёж ДДС или итог продаж / зарплаты по группе").table(
        [Col("Месяц", kind="date", width=11), Col("Подразделение", width=22), Col("Счёт", width=30),
         Col("Субсчёт", width=30), Col("Источник", width=16), Col("Оценка", width=9),
         Col("Статья ДДС", kind="code", width=10), Col("Контрагент", width=34), Col("ИНН", kind="code", width=14),
         Col("Назначение / основание", width=70, wrap=True), Col("Строк", kind="int", width=8),
         Col("НДС, ₽", kind="money", width=14), Col("Сумма без НДС, ₽", kind="money", width=16, total=True)],
        rows,
        total=Row(["", "ИТОГО", "", "", "", "", "", "", "", "", agg["n"] or 0, agg["v"] or 0, agg["s"] or 0],
                  level="total"),
        freeze_cols=2, autofilter=True,
    )

    # --- контрагенты
    merged: dict[tuple, list] = {}
    for x in _groups(qs, ["cp_inn", "cp_name", "source"]):
        key = (x["cp_inn"], x["cp_name"]) if x["cp_name"] else ("", LABELS.get(x["source"], x["source"]))
        cell = merged.setdefault(key, [0.0, 0.0, 0])
        cell[0] += x["s"] or 0
        cell[1] += x["v"] or 0
        cell[2] += x["n"]
    total = sum(c[0] for c in merged.values()) or 0
    cps = sorted(merged.items(), key=lambda kv: -abs(kv[1][0]))
    book.sheet("Контрагенты", "По контрагентам", subtitle=f"{title} · {period} · {scope}",
               description="Строки без контрагента собраны по источнику: продажи 1С, ведомости").table(
        [Col("Контрагент", width=44), Col("ИНН", kind="code", width=14), Col("Строк", kind="int", width=9),
         Col("НДС, ₽", kind="money", width=14), Col("Сумма без НДС, ₽", kind="money", width=17, total=True),
         Col("Доля", kind="pct", width=9)],
        [Row([name, inn, n, v, s, (100 * s / total) if total else 0]) for (inn, name), (s, v, n) in cps],
        total=Row(["ИТОГО", "", agg["n"] or 0, agg["v"] or 0, agg["s"] or 0, 100 if total else 0], level="total"),
        autofilter=True,
    )

    # --- подразделения × месяцы
    order = {d.name: (d.city.name if d.city_id else "я", d.sort, d.name)
             for d in Department.objects.select_related("city")}
    city = {n: c or "" for n, c in Department.objects.values_list("name", "city__name")}
    cells = defaultdict(lambda: defaultdict(float))
    months = set()
    for x in qs.values("department", "period").annotate(s=Sum("amount")).order_by():
        cells[x["department"]][x["period"]] += x["s"] or 0
        months.add(x["period"])
    months = sorted(months)
    depts = sorted(cells, key=lambda d: order.get(d, ("я", 500, d)))
    book.sheet("Подразделения", "По подразделениям", subtitle=f"{title} · {period} · {scope}",
               description="Сумма без НДС по подразделениям и месяцам").table(
        [Col("Город", width=16), Col("Подразделение", width=28),
         *[Col(m.strftime("%m.%Y"), kind="money", width=14) for m in months],
         Col("Итого", kind="money", width=16, total=True)],
        [Row([city.get(d, ""), d, *[cells[d].get(m, 0) for m in months], sum(cells[d].values())]) for d in depts],
        total=Row(["", "ИТОГО", *[sum(cells[d].get(m, 0) for d in depts) for m in months], agg["s"] or 0],
                  level="total"),
    )
    return book


LEVELS = {"activity": 1, "article": 2, "sub": 3, "net": "band"}


def report_book(report: dict, period_name: str, coverage: str) -> Book:
    book = Book("Отчёт о прибылях и убытках", subtitle=period_name, params="₽ без НДС")
    for label, value, *_ in report["kpi_values"][:4]:
        book.kpi(label, value, period_name)
    rows = []
    for r in report["table"]:
        if r["kind"] == "pctrow":
            continue
        rows.append(Row([r["code"], r["label"].upper() if r["kind"] == "net" else r["label"], *r["raw"]],
                        level=LEVELS.get(r["kind"]), indent={"article": 2, "sub": 4}.get(r["kind"], 0),
                        bold=r["kind"] in ("activity", "net")))
    book.sheet("P&L", "Отчёт о прибылях и убытках", subtitle=period_name, description=coverage).table(
        [Col("Код", kind="code", width=10), Col("Статья", width=46, indent=True),
         *[Col(c["label"], kind="money", width=14) for c in report["columns"]],
         Col("Итого", kind="money", width=16, total=True)],
        rows, freeze_cols=2,
    )
    return book


def excluded_book(rows: list[dict], year) -> Book:
    from .build import EXCLUDED_REASONS

    period = f"{year} год" if year else "весь период"
    book = Book("Не попало в P&L", subtitle=period, params="₽, суммы как в ДДС")
    book.kpi("Поступления", sum(x["amount"] for x in rows if x["amount"] > 0), period)
    book.kpi("Выплаты", sum(x["amount"] for x in rows if x["amount"] < 0), period)
    book.kpi("Платежей", len(rows), period, fmt="#,##0")

    groups: dict = {}
    for x in rows:
        k = (x["reason"], x["cf_code"])
        g = groups.setdefault(k, [EXCLUDED_REASONS[x["reason"]], x["cf_code"], x["cf_name"], x["note"], 0, 0.0, 0.0])
        g[4] += 1
        g[5 if x["amount"] > 0 else 6] += x["amount"]
    book.sheet("По статьям", "Не попало в P&L — по статьям ДДС", subtitle=period,
               description="Почему платёж не в P&L: статья «не в P&L», из начислений, без привязки, не разнесено").table(
        [Col("Причина", width=40), Col("Статья ДДС", kind="code", width=10), Col("Название", width=36),
         Col("Комментарий к привязке", width=36), Col("Платежей", kind="int", width=10),
         Col("Поступления, ₽", kind="money", width=16), Col("Выплаты, ₽", kind="money", width=16)],
        [Row(v) for v in sorted(groups.values(), key=lambda v: (v[0], v[1]))],
        autofilter=True,
    )
    book.sheet("Платежи", "Не попало в P&L — платежи", subtitle=period).table(
        [Col("Дата", kind="date", width=11), Col("Причина", width=30), Col("Статья ДДС", kind="code", width=10),
         Col("Название", width=30), Col("Счёт / касса", width=26), Col("Контрагент", width=34),
         Col("ИНН", kind="code", width=14), Col("Назначение", width=80, wrap=True), Col("Сумма, ₽", kind="money", width=16)],
        [Row([x["date"], EXCLUDED_REASONS[x["reason"]], x["cf_code"], x["cf_name"], x["account"], x["cp_name"],
              x["inn"], x["text"], x["amount"]]) for x in sorted(rows, key=lambda x: x["date"])],
        freeze_cols=1, autofilter=True,
    )
    return book
