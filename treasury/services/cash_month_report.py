"""
Отчёт по кассе за период (Excel) — для руководства: движение и подтверждение, что всё сходится.

    Сводка        остатки и обороты по карточке 50 из 1С; поступления и выплаты по статьям ДДС;
                  проверки: остаток 1С = остаток Космо, сдача в банк по 1С = зачислениям по выпискам,
                  исправления 1С задним числом
    Сдача в банк  по датам: 1С против выписок
    Исправления   что 1С поменяла задним числом в строках периода
    Операции      строки карточки 50 за период
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from datetime import date

from django.db.models import Sum

from core.reports.xlsx import Book, Col, Row

from ..models.cash_line_model import CashLine

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь",
          "октябрь", "ноябрь", "декабрь"]
DEPOSIT_RX = re.compile(r"внесенн.*выручк", re.I)
TOLERANCE = 0.01


def month_title(d: date) -> str:
    return f"{MONTHS[d.month - 1]} {d.year}"


def period_title(d1: date, d2: date) -> str:
    """«ноябрь 2026» для целого месяца, иначе «01.11.2026 – 15.11.2026»."""
    if d1.day == 1 and d1.year == d2.year and d1.month == d2.month \
            and d2.day == calendar.monthrange(d2.year, d2.month)[1]:
        return month_title(d1)
    return f"{d1:%d.%m.%Y} – {d2:%d.%m.%Y}"


def default_period() -> tuple[date, date] | None:
    """Последний месяц, за который загружена карточка."""
    last = CashLine.objects.filter(in_1c=True).order_by("-date").values_list("date", flat=True).first()
    if last is None:
        return None
    d1 = last.replace(day=1)
    return d1, d1.replace(day=calendar.monthrange(d1.year, d1.month)[1])


def default_period_for(month: date) -> tuple[date, date]:
    d1 = month.replace(day=1)
    return d1, d1.replace(day=calendar.monthrange(d1.year, d1.month)[1])


def loaded_to() -> date | None:
    return CashLine.objects.filter(in_1c=True).order_by("-date").values_list("date", flat=True).first()


def months() -> list[date]:
    """Месяцы, за которые загружена карточка 50, — новые сверху."""
    out = {d.replace(day=1) for d in CashLine.objects.filter(in_1c=True).dates("date", "month")}
    return sorted(out, reverse=True)


def _signed(line: CashLine) -> float:
    return float(line.amount) * (1 if line.direction == 1 else -1)


def _chain_ends(lines: list[CashLine]) -> tuple[float | None, float | None]:
    """
    Остаток 1С на начало и конец месяца по колонке «Сальдо» карточки.
    Порядок строк внутри дня в 1С свой, поэтому начало — то «сальдо до строки», которого нет среди
    «сальдо после строк», а конец — наоборот.
    """
    with_bal = [l for l in lines if l.balance_1c is not None]
    if not with_bal:
        return None, None
    after = [round(float(l.balance_1c), 2) for l in with_bal]
    before = [round(float(l.balance_1c) - _signed(l), 2) for l in with_bal]
    starts = [b for b in before if b not in set(after)]
    ends = [a for a in after if a not in set(before)]
    opening = starts[0] if len(starts) == 1 else before[0]
    if len(ends) == 1:
        closing = ends[0]
    else:
        closing = round(opening + sum(_signed(l) for l in lines), 2)
    return opening, closing


def _balances(d1: date, lines: list[CashLine]) -> tuple[float | None, float | None]:
    """
    Остатки на начало и конец месяца: остаток на начало самой первой карточки + все строки до месяца.
    Так не зависит от порядка строк внутри дня (колонка «Сальдо» 1С идёт в своём порядке).
    """
    first_day = CashLine.objects.filter(in_1c=True).order_by("date").values_list("date", flat=True).first()
    if first_day is None:
        return None, None
    base, _ = _chain_ends(list(CashLine.objects.filter(in_1c=True, date=first_day)))
    if base is None:
        return None, None
    before = sum(_signed(l) for l in CashLine.objects.filter(in_1c=True, date__lt=d1).only("amount", "direction"))
    opening = round(base + before, 2)
    return opening, round(opening + sum(_signed(l) for l in lines), 2)


def _bank_deposits(d1: date, d2: date) -> list[dict]:
    """Взносы наличных на наши счета по выпискам — то же правило, что в расчёте ДДС (sql/bs/cash_reval.sql)."""
    from ..models.bs_line_model import BSLine

    out = []
    for b in (BSLine.objects.filter(direction=1, op_date__range=(d1, d2))
              .select_related("ba_account__bank").order_by("op_date", "id")):
        desc = b.description or ""
        if (b.cp_ba or "").startswith("20208") or "Внес.ср" in desc or \
                ((b.cp_ba or "").startswith("30232") and DEPOSIT_RX.search(desc)):
            ba = b.ba_account
            bank = (ba.bank.name if ba and ba.bank else "") or ""
            out.append({"date": b.op_date, "amount": float(b.amount),
                        "account": f"{bank} …{ba.number[-4:]}" if ba else "", "text": desc})
    return out


def _kosmo_closing(d2: date) -> float | None:
    """Остаток кассы по Космо на конец месяца: ввод остатков + всё движение ДДС по кассе."""
    from dashboard.models import CashFlow

    qs = CashFlow.objects.filter(bank_name="Касса", date__lte=d2)
    if not qs.exists():
        return None
    return qs.aggregate(s=Sum("amount_rub"))["s"] or 0.0


def _articles(d1: date, d2: date) -> tuple[list, list]:
    """Поступления и выплаты кассы по статьям ДДС (витрина ДДС). Возвраты уже свёрнуты со статьёй."""
    from dashboard.models import CashFlow

    inflow, outflow = [], []
    for x in (CashFlow.objects.filter(bank_name="Касса", date__range=(d1, d2)).exclude(source="OPENING")
              .values("cf_code", "cf_name").annotate(s=Sum("amount_rub")).order_by("cf_code")):
        if not x["s"]:
            continue
        row = (x["cf_code"] or "", x["cf_name"] or "Не разнесено", x["s"])
        (inflow if x["s"] > 0 else outflow).append(row)
    inflow.sort(key=lambda r: -r[2])
    outflow.sort(key=lambda r: r[2])
    return inflow, outflow


KIND = {"контрагент": "исправлен контрагент", "статья 1С": "изменена статья 1С", "сумма": "изменена сумма",
        "корр. счёт": "изменён корр. счёт", "договор": "изменён договор"}


def _corrections(d1: date, d2: date) -> list[dict]:
    """Строки периода, которые 1С изменила или удалила после загрузки: было → стало."""
    from .cash_lines import changes_in_1c

    out = []
    for ch in changes_in_1c():
        old = ch["old"]
        if not d1 <= old.date <= d2:
            continue
        if ch["new"] is None:
            what = "удалена в 1С"
        elif ch["diffs"]:
            what = "; ".join(f"{label}: {was or '—'} → {now or '—'}" for label, was, now in ch["diffs"])
        else:
            what = "перезагружена без изменений в полях карточки"
        if ch["new"] is None:
            kinds = ["удалено в 1С"]
        else:
            kinds = [KIND.get(label, f"изменено поле «{label}»") for label, _, _ in ch["diffs"]] or ["без изменений"]
        out.append({"old": old, "what": what, "kinds": kinds})
    return out


def _rows_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "строка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "строки"
    return "строк"


def build(d1: date, d2: date) -> Book:
    upto = loaded_to()
    cut = bool(upto and d1 <= upto < d2)       # дальше карточки 1С нет — проверки только по загруженному
    if cut:
        d2 = upto
    title = period_title(d1, d2)
    is_month = title == month_title(d1)

    lines = list(CashLine.objects.filter(in_1c=True, date__range=(d1, d2))
                 .order_by("date", "doc_datetime", "id"))
    receipts = sum(float(l.amount) for l in lines if l.direction == 1)
    payments = sum(float(l.amount) for l in lines if l.direction == 2)
    opening, closing = _balances(d1, lines)

    to_bank_1c = [l for l in lines if l.direction == 2 and l.corr_account.startswith("57")]
    deposits = _bank_deposits(d1, d2)
    sum_1c = sum(float(l.amount) for l in to_bank_1c)
    sum_bank = sum(x["amount"] for x in deposits)
    kosmo = _kosmo_closing(d2)
    corrections = _corrections(d1, d2)

    def verdict(a, b):
        if a is None or b is None:
            return "нет данных"
        diff = a - b
        return "сходится" if abs(diff) < TOLERANCE else f"расхождение {diff:,.2f} ₽".replace(",", " ")

    arithmetic = None if opening is None or closing is None else opening + receipts - payments
    checks = [
        ("Карточка 1С: начало + приход − расход = конец", arithmetic, closing, verdict(arithmetic, closing)),
        ("Остаток на конец: Космо (ДДС) и карточка 1С", kosmo, closing, verdict(kosmo, closing)),
        ("Сдано в банк: по 1С и зачислено по выпискам", sum_1c, sum_bank, verdict(sum_1c, sum_bank)),
    ]
    ok = all(c[3] == "сходится" for c in checks)

    book = Book(f"Касса · {title}", subtitle="ООО «Космо» · касса 50.01",
                params=f"{d1:%d.%m.%Y} – {d2:%d.%m.%Y} · ₽")
    book.kpi("Остаток на начало", opening or 0, f"{d1:%d.%m.%Y}")
    book.kpi("Поступило", receipts, title)
    book.kpi("Выдано", payments, title)
    book.kpi("Остаток на конец", closing or 0, f"{d2:%d.%m.%Y}")

    # --- сводка
    rows = [
        Row([f"Остаток на начало ({d1:%d.%m.%Y})", opening], level="band"),
        Row(["Поступления", receipts], level=1),
    ]
    inflow, outflow = _articles(d1, d2)
    rows += [Row([f"{code} · {name}" if code else name, s], level=3) for code, name, s in inflow]
    rows.append(Row(["Выплаты", -payments], level=1))
    rows += [Row([f"{code} · {name}" if code else name, s], level=3) for code, name, s in outflow]
    rows.append(Row([f"Остаток на конец ({d2:%d.%m.%Y})", closing], level="band"))
    rows.append(Row(["", None]))
    rows.append(Row(["ПРОВЕРКИ", None], level=1))
    for label, a, b, v in checks:
        rows.append(Row([f"{label}: {v}", None], level=None if v == "сходится" else "warn"))
    period_word = "месяц" if is_month else "период"
    if corrections:
        rows.append(Row([f"Исправлено в 1С задним числом за {period_word}: {len(corrections)} — "
                         f"на остаток уже не влияет, подробно на листе «Исправления»", None]))
        if len(corrections) <= 5:
            for c in corrections:
                o = c["old"]
                rows.append(Row([f"{o.date:%d.%m} · {o.doc_number} · {c['what']}", float(o.amount)], level=3))
        else:
            kinds: dict[str, list] = defaultdict(list)
            for c in corrections:
                for k in c["kinds"]:
                    kinds[k].append(float(c["old"].amount))
            for k, amounts in sorted(kinds.items(), key=lambda x: -len(x[1])):
                rows.append(Row([f"{k}: {len(amounts)} {_rows_word(len(amounts))}", sum(amounts)], level=3))
    else:
        rows.append(Row([f"Исправлений в 1С задним числом за {period_word} нет", None]))
    if cut:
        rows.append(Row([f"Карточка кассы загружена по {upto:%d.%m.%Y} — отчёт построен по эту дату", None],
                        level="warn"))
    rows.append(Row([("ИТОГ: по кассе всё сходится" if ok else "ИТОГ: есть расхождения — см. проверки выше"), None],
                    level="total"))
    note = ("Поступления и выплаты по статьям — из ДДС Космо: возвраты покупателям свёрнуты с выручкой, "
            "поэтому суммы по статьям могут отличаться от оборотов карточки на сумму возвратов.")
    book.sheet("Сводка", f"Касса · {title}", subtitle="Движение денежных средств по кассе и проверка",
               description=note).table(
        [Col("Показатель", width=72, wrap=True), Col("Сумма, ₽", kind="money", width=18)], rows,
    )

    # --- сдача в банк по датам
    by_day: dict[date, list] = defaultdict(lambda: [0.0, 0.0, [], []])
    for l in to_bank_1c:
        cell = by_day[l.date]
        cell[0] += float(l.amount)
        cell[2].append(f"{l.doc_type} {l.doc_number}".strip())
    for x in deposits:
        cell = by_day[x["date"]]
        cell[1] += x["amount"]
        cell[3].append(x["account"])
    dep_rows = []
    for d in sorted(by_day):
        a, b, docs, accs = by_day[d]
        dep_rows.append(Row([d, ", ".join(docs), a, ", ".join(sorted(set(accs))), b, b - a],
                            level="warn" if abs(b - a) >= TOLERANCE else None))
    book.sheet("Сдача в банк", f"Сдача наличных в банк · {title}", subtitle="1С против банковских выписок",
               description="Разница в отдельный день возможна (сдали вечером — зачислили утром); "
                           "за месяц должна быть ноль").table(
        [Col("Дата", kind="date", width=12), Col("Документ 1С", width=34, wrap=True),
         Col("Сдано по 1С, ₽", kind="money", width=16), Col("Счёт зачисления", width=26),
         Col("Зачислено по выпискам, ₽", kind="money", width=18), Col("Разница, ₽", kind="money", width=14)],
        dep_rows,
        total=Row(["", "ИТОГО", sum_1c, "", sum_bank, sum_bank - sum_1c], level="total"),
    )

    # --- исправления 1С
    book.sheet("Исправления", f"Исправления 1С задним числом · {title}",
               subtitle="Строки, которые бухгалтерия изменила или удалила в 1С после прошлой загрузки",
               description="Остатки и обороты отчёта уже посчитаны по новой версии строки").table(
        [Col("Дата", kind="date", width=11), Col("Документ", width=30), Col("Приход/расход", width=12),
         Col("Сумма, ₽", kind="money", width=14), Col("Контрагент", width=30, wrap=True),
         Col("Что изменилось", width=70, wrap=True)],
        [Row([c["old"].date, f"{c['old'].doc_type} {c['old'].doc_number}".strip(),
              "приход" if c["old"].direction == 1 else "расход", float(c["old"].amount),
              c["old"].counterparty or "", c["what"]]) for c in corrections],
    )

    # --- операции
    book.sheet("Операции", f"Операции по кассе · {title}", subtitle="Карточка счёта 50.01 из 1С").table(
        [Col("Дата", kind="date", width=11), Col("Документ", width=30), Col("Статья 1С", width=28),
         Col("Контрагент / основание", width=44, wrap=True), Col("Корр. счёт", kind="code", width=10),
         Col("Приход, ₽", kind="money", width=14), Col("Расход, ₽", kind="money", width=14),
         Col("Остаток, ₽", kind="money", width=15)],
        [Row([l.date, f"{l.doc_type} {l.doc_number}".strip(), l.cf_item_1c,
              " · ".join(x for x in (l.counterparty, l.doc_comment) if x and x != "<...>"),
              l.corr_account, float(l.amount) if l.direction == 1 else None,
              float(l.amount) if l.direction == 2 else None,
              float(l.balance_1c) if l.balance_1c is not None else None]) for l in lines],
        total=Row(["", "ИТОГО", "", "", "", receipts, payments, closing], level="total"),
        freeze_cols=2, autofilter=True,
    )
    return book
