"""Книга бюджета: допущения, P&L компании и подразделений, бюджет денег, маркетинг."""

from __future__ import annotations

from core.reports.xlsx import Book, Col, Row

from ..models import BudgetLine, BudgetVersion, CampaignStatus, MarketingCampaign
from .budget import MONTHS, base_window_text
from .budget_view import grid

LEVELS = {"activity": 1, "article": 2, "sub": 3, "net": "band"}
INDENT = {"article": 2, "sub": 4}


def _pl_rows(g: dict) -> list[Row]:
    rows = []
    for r in g["rows"]:
        if r["kind"] == "pctrow":
            continue
        raw = r["raw"]
        delta = (raw[12] - raw[13]) if isinstance(raw[13], (int, float)) else None
        rows.append(Row([r.get("code_short", ""), r["label"].upper() if r["kind"] == "net" else r["label"],
                         *raw[:12], raw[12], raw[13] or None, delta, r.get("rule", "")],
                        level=LEVELS.get(r["kind"]), indent=INDENT.get(r["kind"], 0),
                        bold=r["kind"] in ("activity", "net")))
    return rows


def _pl_cols():
    return [Col("Код", kind="code", width=9), Col("Статья", width=42, indent=True),
            *[Col(m, kind="money", width=12) for m in MONTHS],
            Col("Бюджет", kind="money", width=15, total=True), Col("База", kind="money", width=14),
            Col("Δ к базе", kind="money", width=13), Col("Правило", width=24)]


def budget_book(v: BudgetVersion) -> Book:
    from .budget_cash import cash_budget

    base = base_window_text(v)
    book = Book(f"Бюджет {v.year} · {v.name}", subtitle=f"{v.get_status_display()} · база {base}",
                params="₽ без НДС")
    g = grid(v)
    book.kpi("Выручка", g["revenue"], f"база {round(g['revenue_base']):,}".replace(",", " "))
    book.kpi("Валовая прибыль", g["gross"], "")
    book.kpi("EBITDA", g["ebitda"], "")
    book.kpi("Чистая прибыль", g["net"], "")

    # --- допущения и правила
    knobs = [
        ("Рост выручки к базе, %", float(v.revenue_growth)),
        ("Рост прочих расходов, %", float(v.cost_inflation)),
        ("Индексация аренды, %", f"{v.rent_index}% с {MONTHS[v.rent_index_month - 1]}"),
        ("Индексация ФОТ, %", f"{v.payroll_index}% с {MONTHS[v.payroll_index_month - 1]}"),
        ("Взносы, % от ФОТ", float(v.contrib_rate) if v.contrib_rate is not None else "как в базе"),
        ("База для правил", base),
        ("Подсветка отклонений", f"больше {v.dev_pct}% и {round(v.dev_abs):,} ₽".replace(",", " ")),
    ]
    rows = [Row([k, str(x)]) for k, x in knobs]
    if v.note:
        rows.append(Row(["Комментарий", v.note]))
    book.sheet("Допущения", "Допущения бюджета", subtitle=f"{v.year} · {v.name}",
               description="Общие параметры; статьи без своего процента берут их").table(
        [Col("Параметр", width=34), Col("Значение", width=60, wrap=True)], rows)

    lines = BudgetLine.objects.filter(version=v).select_related("department", "account") \
        .order_by("account__code", "department__sort", "department__name")
    book.sheet("Правила", "Как посчитана каждая строка", subtitle=f"{v.year} · {v.name}",
               description="Подразделение × счёт P&L: правило, параметры и комментарий").table(
        [Col("Счёт", kind="code", width=10), Col("Статья", width=36), Col("Подразделение", width=24),
         Col("Правило", width=26), Col("Как считается", width=60, wrap=True), Col("Комментарий", width=40, wrap=True)],
        [Row([l.account.code, l.account.name, l.department.name, l.get_method_display(), l.summary, l.note])
         for l in lines], freeze_cols=2, autofilter=True)

    # --- P&L компании и подразделений
    book.sheet("Компания", "Бюджет доходов и расходов — компания", subtitle=f"{v.year} · {v.name}",
               description=f"Общие расходы до распределения. База — факт {base}").table(_pl_cols(), _pl_rows(g),
                                                                                          freeze_cols=2)
    depts = list(BudgetLine.objects.filter(version=v).values_list("department__name", flat=True).distinct()
                 .order_by("department__sort", "department__name"))
    for d in depts:
        gd = grid(v, d, alloc=True)
        if not any(r["raw"][12] for r in gd["rows"] if r["kind"] == "activity"):
            continue
        book.sheet(d, f"Бюджет — {d}", subtitle=f"{v.year} · {v.name}",
                   description="После распределения общих расходов").table(_pl_cols(), _pl_rows(gd), freeze_cols=2)

    # --- бюджет денег
    cb = cash_budget(v)
    rows = [Row(["", "Остаток на начало", cb["opening"], *cb["balance"][:11], None, None], level="band", bold=True)]
    lv = {"activity": (1, 0), "gap": (1, 0), "direction": (2, 2), "article": (3, 4), "sub": (None, 6),
          "gaprow": ("warn", 2)}
    for r in cb["rows"]:
        lvl, ind = lv.get(r["kind"], (None, 0))
        rows.append(Row([r["code"], r["label"], *r["vals"], sum(r["vals"]), r["base"] or None], level=lvl,
                        indent=ind, bold=r["kind"] in ("activity", "gap", "direction")))
    rows.append(Row(["", "Чистый поток", *cb["net"], sum(cb["net"]), None], level=1, bold=True))
    rows.append(Row(["", "Остаток на конец", *cb["balance"], None, None], level="band", bold=True))
    book.sheet("Деньги", "Бюджет движения денег", subtitle=f"{v.year} · {v.name}", params="₽ с НДС",
               description=f"Из бюджета P&L по долям оплат базы; остаток на начало — {cb['opening_src']}").table(
        [Col("Статья ДДС", kind="code", width=9), Col("Статья", width=42, indent=True),
         *[Col(m, kind="money", width=12) for m in MONTHS], Col("Год", kind="money", width=15, total=True),
         Col("База", kind="money", width=14)], rows, freeze_cols=2)

    # --- маркетинг
    camps = MarketingCampaign.objects.filter(date_from__year__lte=v.year, date_to__year__gte=v.year) \
        .exclude(status=CampaignStatus.CANCEL).select_related("department", "account", "cf_item")
    book.sheet("Маркетинг", "Календарь маркетинга", subtitle=str(v.year),
               description="Кампании, вошедшие в бюджет").table(
        [Col("Кампания", width=34), Col("Канал", width=20), Col("Подразделение", width=22),
         Col("С", kind="date", width=11), Col("По", kind="date", width=11),
         Col("Бюджет", kind="money", width=14, total=True), Col("Рост выручки, %", kind="money_dec", width=12),
         Col("Цель", width=40, wrap=True)],
        [Row([c.name, c.cf_item.name if c.cf_item_id else c.get_channel_display(), c.department.name if c.department else "вся компания", c.date_from,
              c.date_to, float(c.budget), float(c.uplift) if c.uplift else None, c.goal]) for c in camps])
    return book
