"""План-факт: бюджет того же разреза, что и отчёт P&L, и справка об отклонениях."""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Sum

from core.reports.xlsx import Book, Col, Row
from dashboard.admin.common import money

from ..models import BudgetLine, BudgetMethod, BudgetStatus, BudgetValue, BudgetVersion, Department, PLLine, PLSource
from .budget import MONTHS

VARIABLE = {BudgetMethod.PCT_REV, BudgetMethod.PCT_COGS}


def main_version(year: int) -> BudgetVersion | None:
    qs = BudgetVersion.objects.filter(year=year, computed_at__isnull=False)
    return (qs.filter(is_main=True).first() or qs.filter(status=BudgetStatus.APPROVED).order_by("-approved_at").first()
            or qs.order_by("-computed_at").first())


def fact_months(year: int, months: set[int]) -> list[int]:
    """Месяцы с продажами 1С — с ними и сравниваем (незакрытый месяц не портит план-факт)."""
    from .budget import default_window

    sales = set(PLLine.objects.filter(year=year, source=PLSource.SALES).order_by()
                .values_list("month", flat=True).distinct())
    use = (sales & months) or months
    last = default_window()[1]
    if year == last.year:
        use = {m for m in use if m <= last.month} or use
    return sorted(use)


def _scope(qs, scope_q: dict):
    if scope_q.get("alloc") == "0":
        qs = qs.exclude(source="ALLOC")
    if scope_q.get("dept"):
        qs = qs.filter(department=scope_q["dept"])
    if scope_q.get("city"):
        from ..admin.report_admin import NO_CITY

        city = scope_q["city"]
        names = (Department.objects.filter(city__name=city) if city != NO_CITY
                 else Department.objects.filter(city__isnull=True))
        qs = qs.filter(department__in=list(names.values_list("name", flat=True)))
    return qs


def _months_text(months: list[int]) -> str:
    if not months:
        return ""
    if months == list(range(months[0], months[-1] + 1)):
        return MONTHS[months[0] - 1] + (f"–{MONTHS[months[-1] - 1]}" if len(months) > 1 else "")
    return ", ".join(MONTHS[m - 1] for m in months)


def plan_data(year: int, scope_q: dict, part: str, months: set[int]) -> dict | None:
    v = main_version(year)
    if v is None:
        return None
    from ..admin.report_admin import _bucket_filter

    use = fact_months(year, months)
    qs = _scope(BudgetValue.objects.filter(version=v, year=year, month__in=use), scope_q)
    if part:
        qs = qs.filter(**_bucket_filter(part))
    rows = list(qs.values("month", "department", "section", "group_code", "account_code")
                .annotate(s=Sum("amount")).order_by())
    return {"version": v, "rows": rows, "months": use, "months_text": _months_text(use)}


# ----------------------------------------------------------------------
# справка об отклонениях


def variance_book(year: int, scope_q: dict, part: str = "") -> Book | None:
    from ..admin.report_admin import _bucket_filter

    v = main_version(year)
    if v is None:
        return None
    fq = _scope(PLLine.objects.filter(year=year), scope_q)
    if part:
        fq = fq.filter(**_bucket_filter(part))
    months = fact_months(year, set(fq.values_list("month", flat=True).distinct()))
    fq = fq.filter(month__in=months)
    pq = _scope(BudgetValue.objects.filter(version=v, year=year, month__in=months), scope_q)
    if part:
        pq = pq.filter(**_bucket_filter(part))

    def agg(qs):
        out, names = defaultdict(float), {}
        for code, name, sec, grp, s in qs.values_list("account_code", "account_name", "section", "group_name") \
                .annotate(s=Sum("amount")).order_by():
            out[code] += s or 0
            names[code] = (name, sec, grp)
        return out, names

    fact, fn = agg(fq)
    plan, pn = agg(pq)
    names = {**pn, **fn}
    rev_f = sum(x for c, x in fact.items() if names[c][1] == 21)
    rev_p = sum(x for c, x in plan.items() if names[c][1] == 21)
    variable = defaultdict(int)
    for code, meth in BudgetLine.objects.filter(version=v).values_list("account__code", "method"):
        variable[code] += 1 if meth in VARIABLE else -1

    rows, notes = [], []
    for code in sorted(set(fact) | set(plan)):
        name, sec, grp = names[code]
        f, p = fact.get(code, 0.0), plan.get(code, 0.0)
        d = f - p
        if not round(f) and not round(p):
            continue
        vol = rate = None
        why = ""
        if sec == 21:
            why = "выручка " + ("выше" if d >= 0 else "ниже") + " плана"
        elif variable[code] > 0 and rev_p:
            expected = p * rev_f / rev_p            # план при фактической выручке
            vol, rate = expected - p, f - expected
            why = (f"объём продаж {money(vol, True)}, доля в выручке {money(rate, True)}")
        else:
            rate = d
            why = "постоянный расход: отклонение по сумме"
        hot = abs(d) >= float(v.dev_abs) and (not round(p) or abs(d) / abs(p) * 100 >= float(v.dev_pct))
        rows.append((abs(d) if hot else 0, Row([
            code, grp, name, p, f, d, (d / abs(p)) if round(p) else None, vol, rate, why,
        ], level="warn" if hot and d < 0 else None)))
        if hot:
            notes.append((d, name, p, f, why))
    rows.sort(key=lambda x: -x[0])

    scope = " · ".join(x for x in (scope_q.get("dept"), scope_q.get("city")) if x) or "вся компания"
    if scope_q.get("alloc") == "0":
        scope += " · до распределения общих расходов"
    period = f"{_months_text(months)} {year}"
    book = Book(f"План-факт · {year}", subtitle=f"{period} · {scope}", params=f"₽ без НДС · бюджет «{v.name}»")
    tf, tp = sum(fact.values()), sum(plan.values())
    book.kpi("Выручка факт", rev_f, f"план {money(rev_p)}")
    book.kpi("Отклонение выручки", rev_f - rev_p,
             f"{(rev_f / rev_p - 1) * 100:+.1f}%".replace(".", ",") if rev_p else "")
    book.kpi("Прибыль факт", tf, f"план {money(tp)}")
    book.kpi("Отклонение прибыли", tf - tp, "плюс — лучше плана")

    worst = sorted(notes)[:7]
    best = sorted(notes, reverse=True)[:3]
    memo = [Row(["Итог", f"Чистая прибыль {money(tf)} при плане {money(tp)}: "
                         f"{'лучше' if tf >= tp else 'хуже'} на {money(abs(tf - tp))} ₽."], bold=True)]
    if rev_p:
        memo.append(Row(["Выручка", f"{money(rev_f)} при плане {money(rev_p)} "
                                     f"({(rev_f / rev_p - 1) * 100:+.1f}%).".replace(".", ",", 1)]))
    for d, name, p, f, why in worst:
        if d >= 0:
            break
        memo.append(Row(["Хуже плана", f"{name}: факт {money(f)}, план {money(p)}, {money(d, True)} — {why}."],
                        level="warn"))
    for d, name, p, f, why in best:
        if d <= 0:
            break
        memo.append(Row(["Лучше плана", f"{name}: факт {money(f)}, план {money(p)}, {money(d, True)} — {why}."]))
    memo.append(Row(["Порог", f"Подсвечены отклонения больше {float(v.dev_pct):g}% и {money(v.dev_abs)} ₽ "
                              f"(настройка бюджета «{v.name}»)."]))
    book.sheet("Записка", "Справка об отклонениях", subtitle=f"{period} · {scope}",
               description="Главное: что и почему разошлось с бюджетом").table(
        [Col("", width=16), Col("Комментарий", width=120, wrap=True)], memo)
    book.sheet("Отклонения", "План-факт по статьям", subtitle=f"{period} · {scope}",
               description="Отклонение = факт − план; минус — хуже плана. Для переменных расходов: "
                           "«объём» — из-за выручки, «доля» — из-за цены / эффективности").table(
        [Col("Счёт", kind="code", width=10), Col("Группа", width=26), Col("Статья", width=36),
         Col("План", kind="money", width=15), Col("Факт", kind="money", width=15),
         Col("Отклонение", kind="money", width=15, total=True), Col("%", kind="pct", width=9),
         Col("Объём", kind="money", width=14), Col("Доля / сумма", kind="money", width=14),
         Col("Почему", width=50, wrap=True)],
        [r for _, r in rows],
        total=Row(["", "ИТОГО", "", tp, tf, tf - tp, ((tf - tp) / abs(tp)) if tp else None, None, None, ""],
                  level="total"),
        freeze_cols=3, autofilter=True)
    return book
