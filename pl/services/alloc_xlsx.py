"""
Записка о распределении общих расходов (Excel, с формулами):

    Записка         как считается: что распределяется, кому, по какой базе, что осталось
    Итог            сколько получило каждое подразделение (формулы по листу «Расчёт»)
    Котлы           что распределялось: месяц × источник × счёт; распределено и остаток — формулами
    Базы            выручка и себестоимость продающих подразделений по месяцам и их доли — формулами
    Расчёт          каждая доля: доля = база подразделения / база всех; сумма = котёл × доля — формулами
"""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Sum

from core.reports.xlsx import HEADER_ROW, Book, Col, Row
from gl.models import GLAccount, Section

from ..models import AllocBase, AllocRule, Department, PLLine, PLSettings, PLSource
from .build import alloc_detail
from .seed import COMMON, COMPANY

BASE_TEXT = {AllocBase.REVENUE: "по выручке", AllocBase.COGS: "по себестоимости продаж",
             AllocBase.ACCOUNT: "по выручке по счёту", "NONE": "не распределяется"}


def _rule_text(r) -> str:
    if r.base == AllocBase.ACCOUNT and r.base_account_id:
        return f"по выручке счёта {r.base_account.code} {r.base_account.name} (только тем, у кого она есть)"
    return BASE_TEXT.get(r.base, r.base)
FIRST = HEADER_ROW + 1          # первая строка данных на листах Book


def _month(p) -> str:
    return f"{p:%Y-%m}"


def _bases(months, service: set) -> dict:
    """{месяц: {подразделение: [выручка, себестоимость]}} — те же правила, что в распределении."""
    from datetime import date

    skip = {COMPANY, COMMON, *service}
    qs = PLLine.objects.exclude(source=PLSource.ALLOC).exclude(department__in=skip)
    if months is not None:
        qs = qs.filter(period__in=[date(y, m, 1) for y, m in months])
    out: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for p, d, v in qs.filter(section=Section.REVENUE).values_list("period", "department").annotate(s=Sum("amount")):
        out[_month(p)][d][0] += v or 0
    for p, d, v in (qs.filter(account_code__startswith="2201").values_list("period", "department")
                    .annotate(s=Sum("amount"))):
        out[_month(p)][d][1] -= v or 0
    return out


def alloc_book(period_name: str, months: list[tuple[int, int]] | None) -> Book:
    detail, _ = alloc_detail(months)
    names = dict(GLAccount.objects.values_list("code", "name"))
    service = {d.name: d.get_alloc_base_display().lower()
               for d in Department.objects.filter(alloc_out=True, is_active=True)}
    settings = PLSettings.get()
    rules = list(AllocRule.objects.select_related("account", "base_account").order_by("account__code"))

    calc = [x for x in detail if x["dept"]]
    left = [x for x in detail if not x["dept"]]
    pools: dict[tuple, dict] = {}
    for x in detail:
        key = (_month(x["period"]), x["src"], x["code"])
        pools.setdefault(key, {"pool": x["pool"], "base": x["base"], "why": x["why"]})

    total_pool = sum(v["pool"] for v in pools.values())
    total_left = sum(v["pool"] for v in pools.values() if v["why"])
    total_done = total_pool - total_left

    book = Book("Распределение общих расходов", subtitle=f"P&L · {period_name}", params="₽ без НДС")
    book.kpi("К распределению", total_pool, period_name)
    book.kpi("Распределено", total_done, "по подразделениям")
    book.kpi("Осталось на источнике", total_left, "нет базы или «не распределять»")

    # ---------------------------------------------------------------- Записка
    srcs = sorted({k[1] for k in pools})
    by_src = defaultdict(float)
    for (m, src, code), v in pools.items():
        by_src[src] += v["pool"]
    no_base = defaultdict(float)
    for x in left:
        if x["why"].startswith("нет базы"):
            no_base[_month(x["period"])] += x["pool"]

    note = [
        ("Период", period_name + ". Распределение считается отдельно за каждый месяц."),
        ("Что распределяется",
         "1) Подразделение «Общие расходы» — всё, что относится к компании в целом (офис, банк, IT, "
         "бухгалтерия, общая логистика и т.п.).\n"
         "2) Обслуживающие подразделения — те, у кого в справочнике отмечено «Распределять по магазинам»: "
         + (", ".join(f"«{k}» ({v})" for k, v in service.items()) if service else "сейчас таких нет") + ". "
         "Разносится весь их результат за месяц, поэтому в режиме «После распределения» у них ноль."),
        ("Кому", "Продающим подразделениям: всем, кроме «Общих расходов», «Не распределено» и обслуживающих. "
                 "Обслуживающие подразделения долю общих расходов не получают."),
        ("Базы",
         "Выручка — выручка подразделения без НДС за месяц (раздел 21 P&L).\n"
         "Себестоимость продаж — сумма счетов 2201 «Себестоимость товаров» подразделения за месяц "
         "(закупка, пошлина, оценка), по модулю. Отражает объём товара, который магазин продал.\n"
         "Выручка по счёту — выручка подразделения по выбранному счёту (например, 2103 «Выручка от услуг»): "
         "расход получают только подразделения, у которых такая выручка есть."),
        ("Какая база у какого счёта",
         f"По умолчанию — {BASE_TEXT.get(settings.alloc_base, settings.alloc_base)} (Настройки P&L). "
         + ("Исключения: " + "; ".join(f"{r.account.code} {r.account.name} — {_rule_text(r)}"
                                       for r in rules) + ". Правило группы действует на все её подсчета."
            if rules else "Исключений нет.")
         + " Для обслуживающих подразделений база берётся из их карточки."),
        ("Формула",
         "Доля подразделения = База подразделения за месяц ÷ База всех продающих подразделений за месяц.\n"
         "Сумма подразделению = Сумма к распределению по счёту за месяц × Доля.\n"
         "Каждая строка листа «Расчёт» считает это формулами; «Итог» и «Котлы» собирают «Расчёт» через СУММЕСЛИМН."),
        ("Итог компании", "Не меняется: сколько списано с источника (сторно), столько и разнесено по подразделениям."),
        ("Источники за период",
         "; ".join(f"«{s}»: {by_src[s]:,.0f} ₽".replace(",", " ") for s in srcs) or "нет"),
        ("Что осталось на источнике",
         (f"{total_left:,.0f} ₽. ".replace(",", " ") if total_left else "Ничего. ")
         + ("Месяцы без базы (нет продаж 1С): "
            + ", ".join(f"{m} — {v:,.0f} ₽".replace(",", " ") for m, v in sorted(no_base.items())) + ". "
            if no_base else "")
         + "Счета с правилом «не распределять» остаются на источнике — см. лист «Котлы», колонка «Причина»."),
        ("Не распределено", "Платежи в подразделении «Не распределено» в распределение не входят: их нужно отнести "
                            "к подразделению (контроль «Не распределено по подразделениям») или к «Общим расходам»."),
        ("Как проверить", "«Котлы»: сумма к распределению = распределено + осталось. «Базы»: доли за месяц дают 100%. "
                          "«Расчёт»: можно отфильтровать месяц, счёт или подразделение и пересчитать вручную."),
    ]
    book.sheet("Записка", "Как распределяются общие расходы", subtitle=period_name).table(
        [Col("Раздел", width=28), Col("Пояснение", width=120, wrap=True)],
        [Row([a, b]) for a, b in note],
        freeze_cols=1,
    )

    # ---------------------------------------------------------------- Расчёт (формулы)
    rows_calc = []
    for i, x in enumerate(sorted(calc, key=lambda x: (x["period"], x["src"], x["code"], x["dept"]))):
        r = FIRST + i
        rows_calc.append(Row([
            _month(x["period"]), x["src"], x["code"], names.get(x["code"], ""), BASE_TEXT.get(x["base"], x["base"]),
            x["pool"], x["dept"], x["weight"], x["total"],
            f"=IF(I{r}=0,0,H{r}/I{r})", f"=F{r}*J{r}",
        ]))
    n_calc = len(rows_calc)
    last = FIRST + n_calc - 1 if n_calc else FIRST
    calc_sheet = "'Расчёт'"

    def rng(col):
        return f"{calc_sheet}!${col}${FIRST}:${col}${last}"

    # ---------------------------------------------------------------- Итог
    depts = sorted({x["dept"] for x in calc},
                   key=lambda d: dict(Department.objects.values_list("name", "sort")).get(d, 999))
    rows_sum = []
    for i, d in enumerate(depts):
        r = FIRST + i
        rows_sum.append(Row([
            d,
            f'=SUMIFS({rng("K")},{rng("G")},A{r},{rng("B")},"{COMPANY}")',
            f'=SUMIFS({rng("K")},{rng("G")},A{r})-B{r}',
            f"=B{r}+C{r}",
        ]))
    lr = FIRST + len(rows_sum) - 1
    book.sheet("Итог", "Сколько получило каждое подразделение", subtitle=period_name,
               description="Суммы — формулы по листу «Расчёт»; расходы со знаком минус").table(
        [Col("Подразделение", width=30), Col("Из «Общих расходов», ₽", kind="money", width=22),
         Col("Из обслуживающих подразделений, ₽", kind="money", width=26),
         Col("Всего получено, ₽", kind="money", width=20, total=True)],
        rows_sum,
        total=Row(["ИТОГО", f"=SUM(B{FIRST}:B{lr})", f"=SUM(C{FIRST}:C{lr})", f"=SUM(D{FIRST}:D{lr})"],
                  level="total") if rows_sum else None,
    )

    # ---------------------------------------------------------------- Котлы
    rows_pool = []
    for i, ((m, src, code), v) in enumerate(sorted(pools.items())):
        r = FIRST + i
        rows_pool.append(Row([
            m, src, code, names.get(code, ""), BASE_TEXT.get(v["base"], v["base"]), v["pool"],
            f'=SUMIFS({rng("K")},{rng("A")},A{r},{rng("B")},B{r},{rng("C")},C{r})',
            f"=F{r}-G{r}", v["why"],
        ], level="warn" if v["why"] else None))
    lp = FIRST + len(rows_pool) - 1
    book.sheet("Котлы", "Что распределялось: месяц × источник × счёт", subtitle=period_name,
               description="Распределено — сумма долей с листа «Расчёт»; осталось = к распределению − распределено").table(
        [Col("Месяц", width=9), Col("Источник", width=22), Col("Счёт", kind="code", width=10),
         Col("Статья P&L", width=36), Col("База", width=22), Col("К распределению, ₽", kind="money", width=18),
         Col("Распределено, ₽", kind="money", width=17), Col("Осталось, ₽", kind="money", width=14),
         Col("Причина", width=30)],
        rows_pool,
        total=Row(["ИТОГО", "", "", "", "", f"=SUM(F{FIRST}:F{lp})", f"=SUM(G{FIRST}:G{lp})",
                   f"=SUM(H{FIRST}:H{lp})", ""], level="total") if rows_pool else None,
        autofilter=True, freeze_cols=2,
    )

    # ---------------------------------------------------------------- Базы
    bases = _bases(months, set(service))
    rows_base = []
    i = 0
    for m in sorted(bases):
        for d, (rev, cogs) in sorted(bases[m].items(), key=lambda x: -x[1][0]):
            if not round(rev) and not round(cogs):
                continue
            r = FIRST + i
            rows_base.append(Row([
                m, d, rev, cogs,
                f'=IF(C{r}<=0,0,C{r}/SUMIFS($C:$C,$A:$A,A{r},$C:$C,">0"))*100',
                f'=IF(D{r}<=0,0,D{r}/SUMIFS($D:$D,$A:$A,A{r},$D:$D,">0"))*100',
            ]))
            i += 1
    book.sheet("Базы", "Базы распределения по месяцам", subtitle=period_name,
               description="Доля = база подразделения ÷ база всех продающих за месяц (только положительные)").table(
        [Col("Месяц", width=9), Col("Подразделение", width=28), Col("Выручка без НДС, ₽", kind="money", width=18),
         Col("Себестоимость продаж, ₽", kind="money", width=20), Col("Доля по выручке", kind="pct", width=15),
         Col("Доля по себестоимости", kind="pct", width=18)],
        rows_base, autofilter=True, freeze_cols=2,
    )

    book.sheet("Расчёт", "Расчёт каждой доли", subtitle=period_name,
               description="Доля = база подразделения ÷ база всех; сумма = к распределению × доля").table(
        [Col("Месяц", width=9), Col("Источник", width=22), Col("Счёт", kind="code", width=10),
         Col("Статья P&L", width=34), Col("База", width=22), Col("К распределению, ₽", kind="money", width=18),
         Col("Подразделение", width=26), Col("База подразделения, ₽", kind="money", width=19),
         Col("База всех, ₽", kind="money", width=16), Col("Доля", kind="money_dec", width=10),
         Col("Сумма подразделению, ₽", kind="money", width=20, total=True)],
        rows_calc, autofilter=True, freeze_cols=2,
    )
    from openpyxl.workbook.properties import CalcProperties

    book.wb.calculation = CalcProperties(fullCalcOnLoad=True)      # формулы считаются при открытии
    return book
