"""Капвложения: платежи из ДДС → объекты реестра → амортизация в P&L, окупаемость магазинов."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date

from django.db import transaction
from django.db.models import Min, Sum

from dashboard.models.cash_flow_model import CashFlow

from ..models import Asset, AssetPayment, Department, PLLine, PLSource
from ..models_capex import DEPR_CODE, months_between
from . import vat as vatmod
from .build import DeptNames, src_key
from .seed import COMMON, COMPANY

NO_VAT = re.compile(r"ндс\s+не\s+облага|без\s+ндс|ндс\s+нет|не\s+облагается\s+ндс", re.I)


def _net(gross: float, d: date, text: str) -> float:
    if NO_VAT.search(text or ""):
        return gross
    rate = vatmod.rate_on(d) / 100
    return gross / (1 + rate)


@transaction.atomic
def sync_payments() -> dict:
    """Платежи по инвестиционным статьям (выплаты) → кандидаты.

    Платёж, который в ДДС перенесли на другую (не инвестиционную) статью, убирается из разбора и из объекта.
    """
    common = Department.objects.get(name=COMMON)
    company = Department.objects.filter(name=COMPANY).first()
    names = DeptNames(common, company)
    have = {k: (pk, cf) for k, pk, cf in AssetPayment.objects.values_list("key", "pk", "cf_code")}
    seen, new, moved = set(), [], []
    for o in (CashFlow.objects.filter(activity=2, amount_rub__lt=0, is_conversion=False)
              .only("source", "line_id", "journal_line_id", "date", "ba_id", "amount_rub", "cp_name", "inn",
                    "description", "cf_code", "cf_name").iterator(chunk_size=2000)):
        key = src_key(o.source, o.line_id, o.journal_line_id, o.date, o.ba_id, o.amount_rub, o.cp_name,
                      o.description)
        if key in seen:
            continue
        seen.add(key)
        if key in have:
            pk, cf = have[key]
            if cf != (o.cf_code or ""):
                moved.append((pk, o.cf_code or "", o.cf_name or ""))
            continue
        gross = -float(o.amount_rub)
        d = names.find(o.description or "")
        new.append(AssetPayment(key=key, date=o.date, cf_code=o.cf_code or "", cf_name=o.cf_name or "",
                                cp_name=o.cp_name or "", inn=o.inn or "", text=o.description or "",
                                gross=round(gross, 2), net=round(_net(gross, o.date, o.description), 2),
                                dept_guess=d.name if d else ""))
    AssetPayment.objects.bulk_create(new, batch_size=1000)
    for pk, code, name in moved:                 # другая инвестиционная статья — обновляем
        AssetPayment.objects.filter(pk=pk).update(cf_code=code, cf_name=name)
    gone = AssetPayment.objects.exclude(key__in=seen) if seen else AssetPayment.objects.none()
    hit = list(Asset.objects.filter(payments__in=gone).distinct())
    out = {"new": len(new), "gone": gone.count(), "assets": [a.name for a in hit]}
    gone.delete()
    for a in hit:                                # стоимость объекта без убранных платежей
        if a.payments.exists() or a.amount_manual:
            a.recalc_amount()
            a.save(update_fields=["amount"])
        else:
            a.amount = 0
            a.save(update_fields=["amount"])
    return out


def suggestions() -> list[dict]:
    """Нераспределённые платежи, сгруппированные: подразделение по тексту × статья × контрагент."""
    groups = defaultdict(list)
    for p in AssetPayment.objects.filter(asset__isnull=True, ignored=False).order_by("date"):
        groups[(p.dept_guess, p.cf_code, p.cf_name, p.inn or p.cp_name)].append(p)
    out = []
    for (dept, cf, cf_name, _), items in groups.items():
        out.append({
            "dept": dept, "cf": cf, "cf_name": cf_name, "cp": items[0].cp_name, "items": items,
            "ids": ",".join(str(p.pk) for p in items), "net": sum(p.net for p in items),
            "gross": sum(p.gross for p in items), "first": items[0].date, "last": items[-1].date,
        })
    out.sort(key=lambda g: (g["dept"] == "", -g["net"]))
    return out


def build_depreciation(mart, depts) -> dict:
    """Амортизация объектов реестра — в P&L ниже EBITDA, по подразделению объекта."""
    stats = defaultdict(float)
    now = date.today().replace(day=1)              # факт — по текущий месяц; будущее — в бюджете
    for a in Asset.objects.select_related("department"):
        dept = a.department.name if a.department_id else depts.company.name
        for period, amt in a.schedule().items():
            if period > now:
                continue
            mart.add(period, dept, DEPR_CODE, PLSource.DEPR, -amt, ref=a.name)
            stats["depr"] -= amt
    return stats


# ----------------------------------------------------------------------
# окупаемость магазинов


def payback(on: date | None = None, alloc: bool = True) -> list[dict]:
    """По подразделению: вложено, заработано с первого месяца продаж (EBITDA после общих), когда окупится."""
    on = on or date.today()
    invested = defaultdict(float)
    for a in Asset.objects.select_related("department"):
        if a.department_id:
            invested[a.department.name] += float(a.amount or 0)
    if not invested:
        return []
    ebitda = defaultdict(lambda: defaultdict(float))
    pq = PLLine.objects.filter(department__in=list(invested), section__in=(21, 22, 23, 24))
    if not alloc:
        pq = pq.exclude(source=PLSource.ALLOC)
    for d, period, s in pq.values_list("department", "period").annotate(s=Sum("amount")):
        ebitda[d][period] += s or 0
    first_sale = dict(PLLine.objects.filter(source=PLSource.SALES, department__in=list(invested))
                      .values_list("department").annotate(f=Min("period")))
    service = {d.name: d for d in Department.objects.filter(alloc_out=True)}
    rows = []
    for dept, inv in sorted(invested.items(), key=lambda x: -x[1]):
        if dept in service:
            continue
        start = first_sale.get(dept)
        series = sorted((p, v) for p, v in ebitda[dept].items() if not start or p >= start)
        earned, cum = 0.0, []
        for p, v in series:
            earned += v
            cum.append((p, earned))
        recent = [v for p, v in series[-6:]]
        avg = sum(recent) / len(recent) if recent else 0.0
        left = inv - earned
        if left <= 0:
            status, months_left = "окупился", 0
            paid_at = next((p for p, c in cum if c >= inv), None)
        elif avg > 0:
            status, months_left, paid_at = "окупается", int(-(-left // avg)), None
        else:
            status, months_left, paid_at = "не окупается при текущей прибыли", None, None
        rows.append({
            "dept": dept, "invested": inv, "earned": earned, "left": max(left, 0.0), "avg": avg,
            "start": start, "months_open": months_between(start, on) if start else 0,
            "status": status, "months_left": months_left, "paid_at": paid_at,
            "pct": min(earned / inv * 100, 100) if inv else 0, "cum": cum,
        })
    return rows


# ----------------------------------------------------------------------
# ведомость амортизации


def statement(d1: date, d2: date, dept: str = "") -> dict:
    """По объектам: стоимость, накоплено на начало, амортизация за период, накоплено и остаток на конец."""
    d1, d2 = d1.replace(day=1), d2.replace(day=1)
    qs = Asset.objects.select_related("department").order_by("department__sort", "department__name", "start")
    if dept:
        qs = qs.filter(department__name=dept) if dept != COMPANY else qs.filter(department__isnull=True)
    groups, total = {}, defaultdict(float)
    for a in qs:
        sch = a.schedule()
        before = sum(v for k, v in sch.items() if k < d1)
        period = sum(v for k, v in sch.items() if d1 <= k <= d2)
        if a.start.replace(day=1) > d2 and not period:
            continue                                   # ещё не введён
        cost = float(a.amount or 0)
        end_acc = before + period
        row = {
            "a": a, "cost": cost, "before": before, "period": period, "acc": end_acc, "left": cost - end_acc,
            "months_left": sum(1 for k in sch if k > d2),
        }
        name = a.department.name if a.department_id else COMPANY
        g = groups.setdefault(name, {"name": name, "rows": [], "sum": defaultdict(float)})
        g["rows"].append(row)
        for f in ("cost", "before", "period", "acc", "left"):
            g["sum"][f] += row[f]
            total[f] += row[f]
    return {"groups": list(groups.values()), "total": total, "d1": d1, "d2": d2}


def statement_book(st: dict, title: str):
    from core.reports.xlsx import Book, Col, Row

    from .budget import MONTHS

    book = Book("Ведомость амортизации", subtitle=title, params="₽ без НДС")
    book.kpi("Стоимость объектов", st["total"]["cost"], "")
    book.kpi("Амортизация за период", st["total"]["period"], "")
    book.kpi("Остаток на конец", st["total"]["left"], "")
    rows = []
    for g in st["groups"]:
        rows.append(Row(["", g["name"], "", "", "", g["sum"]["cost"], g["sum"]["before"], g["sum"]["period"],
                         g["sum"]["acc"], g["sum"]["left"], None], level=1, bold=True))
        for r in g["rows"]:
            a = r["a"]
            rows.append(Row(["", a.name, a.get_category_display(), f"{MONTHS[a.start.month - 1]} {a.start.year}",
                             a.term(), r["cost"], r["before"], r["period"], r["acc"], r["left"], r["months_left"]],
                            indent=2))
    t = st["total"]
    book.sheet("Ведомость", "Ведомость амортизации капвложений", subtitle=title,
               description="Амортизация — равными долями от стоимости без НДС за срок объекта").table(
        [Col("", width=2), Col("Объект", width=40, indent=True), Col("Категория", width=26), Col("Ввод", width=11),
         Col("Срок, мес.", kind="int", width=9), Col("Стоимость", kind="money", width=14),
         Col("Накоплено на начало", kind="money", width=15), Col("За период", kind="money", width=14),
         Col("Накоплено на конец", kind="money", width=15), Col("Остаток", kind="money", width=14),
         Col("Осталось мес.", kind="int", width=10)],
        rows, total=Row(["", "ИТОГО", "", "", None, t["cost"], t["before"], t["period"], t["acc"], t["left"], None],
                        level="total"), freeze_cols=2)
    return book


def service_cards(on: date | None = None) -> list[dict]:
    """Обслуживающие подразделения (офис, склад): вложения не окупаются сами — их амортизация делится на магазины."""
    on = (on or date.today()).replace(day=1)
    out = []
    for d in Department.objects.filter(alloc_out=True).order_by("sort", "name"):
        assets = list(Asset.objects.filter(department=d))
        if not assets:
            continue
        out.append({
            "dept": d.name, "base": d.get_alloc_base_display() if hasattr(d, "get_alloc_base_display") else "",
            "invested": sum(float(a.amount or 0) for a in assets),
            "monthly": sum(a.schedule().get(on, 0.0) for a in assets),
            "left": sum(a.book_value(on) for a in assets), "n": len(assets),
        })
    return out


def dept_card(dept: str, alloc: bool = True) -> dict:
    """Подразделение помесячно: выручка, валовая, свои расходы, доля общих, EBITDA, накопленная, амортизация."""
    qs = PLLine.objects.filter(department=dept)
    months = defaultdict(lambda: defaultdict(float))
    for period, sec, src, acc, s in qs.values_list("period", "section", "source", "account_code") \
            .annotate(s=Sum("amount")).order_by():
        m = months[period]
        if sec == 21:
            m["rev"] += s or 0
        if sec in (21, 22):
            m["gross"] += s or 0
        if sec in (21, 22, 23, 24):
            if src == PLSource.ALLOC:
                m["alloc"] += s or 0
            else:
                m["own"] += s or 0
        if src == PLSource.DEPR:
            m["depr"] += s or 0
    first = PLLine.objects.filter(department=dept, source=PLSource.SALES).aggregate(f=Min("period"))["f"]
    rows, cum = [], 0.0
    for p in sorted(months):
        if first and p < first:
            continue
        m = months[p]
        ebitda = m["own"] + (m["alloc"] if alloc else 0.0)
        cum += ebitda
        rows.append({"p": p, "rev": m["rev"], "gross": m["gross"], "own_cost": m["own"] - m["gross"],
                     "alloc": m["alloc"] if alloc else 0.0, "ebitda": ebitda, "cum": cum,
                     "depr": m["depr"], "after": ebitda + m["depr"]})
    assets = list(Asset.objects.filter(department__name=dept).order_by("start"))
    return {"rows": rows, "assets": assets, "first": first}


def inbox_book() -> bytes:
    """Неразобранные платежи — таблица для коллег: что это и какое подразделение."""
    from openpyxl.worksheet.datavalidation import DataValidation

    from core.reports.xlsx import Book, Col, Row

    pays = list(AssetPayment.objects.filter(asset__isnull=True, ignored=False).order_by("cp_name", "date"))
    depts = list(Department.objects.filter(is_active=True).exclude(name=COMMON).order_by("sort", "name")
                 .values_list("name", flat=True))
    book = Book("Разбор капвложений", subtitle="Платежи по инвестиционным статьям ДДС",
                params="₽ · заполните колонки справа")
    book.kpi("Платежей", len(pays), "не разобрано", fmt="0")
    book.kpi("Сумма без НДС", sum(float(p.net) for p in pays), "")

    note = [
        ("Что это", "Платежи, которые в ДДС отнесены к инвестиционной деятельности: ремонт, мебель, оборудование, "
                    "вывески и т.п. Их нужно разнести по объектам — тогда они спишутся в P&L равными частями."),
        ("Что заполнить", "На листе «Платежи» — колонки справа (выделены цветом):\n"
                          "• Что это — объект: «Ремонт шоурума», «Кофемашина», «Вывеска»…\n"
                          "• Подразделение — выберите из списка; если касается всей компании — «Общие расходы».\n"
                          "• Срок, мес — сколько примерно прослужит (ремонт — на срок аренды, мебель 36–60, техника 24–36).\n"
                          "• Не капвложение — поставьте «да», если это обычный расход, а не вложение.\n"
                          "• Комментарий — всё, что поможет."),
        ("Подсказка", "«Подразделение (найдено)» — что программа нашла в назначении платежа. Если верно, можно оставить пустым."),
    ]
    book.sheet("Записка", "Как заполнить").table(
        [Col("Раздел", width=20), Col("Пояснение", width=110, wrap=True)], [Row([a, b]) for a, b in note])

    sheet = book.sheet("Платежи", "Неразобранные платежи", description="Заполните колонки справа")
    last = sheet.table(
        [Col("Дата", kind="date", width=11), Col("Контрагент", width=30, wrap=True), Col("ИНН", width=13),
         Col("Статья ДДС", width=26, wrap=True), Col("Назначение платежа", width=60, wrap=True),
         Col("Сумма с НДС", kind="money", width=13), Col("Без НДС", kind="money", width=13),
         Col("Подразделение (найдено)", width=18),
         Col("Что это (объект)", width=28, total=True), Col("Подразделение", width=20, total=True),
         Col("Срок, мес", kind="int", width=9, total=True), Col("Не капвложение", width=12, total=True),
         Col("Комментарий", width=30, total=True)],
        [Row([p.date, p.cp_name, p.inn, p.cf_name, p.text, float(p.gross), float(p.net), p.dept_guess,
              None, None, None, None, None]) for p in pays],
        total=Row([None, "ИТОГО", "", "", "", sum(float(p.gross) for p in pays),
                   sum(float(p.net) for p in pays), "", None, None, None, None, None]),
        freeze_cols=2, autofilter=True)
    ws = sheet.ws
    first = 7                                   # шапка листа + строка заголовков таблицы
    end = max(first, last - 1)
    lists = book.wb.create_sheet("Списки")
    for i, name in enumerate(["Общие расходы"] + [d for d in depts if d != "Общие расходы"], 1):
        lists.cell(i, 1, name)
    lists.sheet_state = "hidden"
    dv = DataValidation(type="list", formula1=f"=Списки!$A$1:$A${len(depts) + 1}", allow_blank=True)
    dv.add(f"J{first}:J{end}")
    yes = DataValidation(type="list", formula1='"да"', allow_blank=True)
    yes.add(f"L{first}:L{end}")
    ws.add_data_validation(dv)
    ws.add_data_validation(yes)
    return book.save()
