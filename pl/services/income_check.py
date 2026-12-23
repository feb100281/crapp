"""Проверка приходов: цена за штуку против себестоимости по 1С и обычной цены продажи."""

from __future__ import annotations

from collections import defaultdict
from statistics import median

from ..models import IncomeLine, SaleLine

LIMIT_1C = 3.0      # приход дороже себестоимости 1С в N раз
LIMIT_SALE = 1.5    # себестоимости 1С нет — приход дороже цены продажи без НДС в N раз


def _keys(guid: str, cguid: str, item: str, char: str) -> list[str]:
    """Сначала GUID, затем название с характеристикой."""
    out = [f"g:{guid}|{cguid or ''}"] if guid else []
    return out + [f"n:{item}|{char}".lower()]


def _refs() -> tuple[dict, dict]:
    """Ключ товара → медиана себестоимости 1С за шт. (закупка + доп. расходы) и медиана цены продажи без НДС за шт."""
    buy, sell = defaultdict(list), defaultdict(list)
    for guid, cguid, item, char, qty, purchase, rev in SaleLine.objects.filter(qty__gt=0, is_service=False).values_list(
            "item_guid", "char_guid", "item", "characteristic", "qty", "cost_total", "revenue_net"):
        for k in _keys(guid, cguid, item, char):
            if purchase and purchase > 0:
                buy[k].append(purchase / qty)
            if rev and rev > 0:
                sell[k].append(rev / qty)
    return {k: median(v) for k, v in buy.items()}, {k: median(v) for k, v in sell.items()}


def check(old: bool = False) -> dict:
    """old=False — только новая база 1С: в старой нет валютных пересчётов, расхождения там — разница цен за годы."""
    buy, sell = _refs()
    by_doc: dict[tuple, list] = defaultdict(list)
    checked = 0
    qs = IncomeLine.objects.filter(qty__gt=0, amount_net__gt=0)
    if not old:
        qs = qs.exclude(operation__startswith="Старая база")
    for r in qs.order_by("-date", "number", "id"):
        keys = _keys(r.item_guid, r.char_guid, r.item, r.characteristic)
        unit = (r.amount_net + (r.duty or 0)) / r.qty
        kb = next((k for k in keys if k in buy), None)
        ks = next((k for k in keys if k in sell), None)
        x = {"date": r.date, "number": r.number, "supplier": r.supplier, "item": r.item,
             "characteristic": r.characteristic,
             "base": "Старая" if r.operation.startswith("Старая база") else "Новая",
             "qty": r.qty, "amount": r.amount_net, "unit": unit,
             "ref": None, "ref_base": "", "ratio": None, "expected": None, "status": "не с чем сравнить"}
        if kb or ks:
            ref, base, limit = (buy[kb], "себестоимость по 1С", LIMIT_1C) if kb else (sell[ks], "цена продажи без НДС", LIMIT_SALE)
            checked += 1
            if ref:
                ratio = unit / ref
                x.update(ref=ref, ref_base=base, ratio=ratio, expected=ref * r.qty,
                         status="завышено" if ratio > limit else "в норме")
        by_doc[(r.number, r.date, r.supplier)].append(x)

    docs, lines = [], []
    for (number, d, supplier), items in by_doc.items():
        bad = [x for x in items if x["status"] == "завышено"]
        if not bad:
            continue
        ratios = [x["ratio"] for x in bad]
        lo, hi = min(ratios), max(ratios)
        amount_bad = sum(x["amount"] for x in bad)
        expected = sum(x["expected"] for x in bad)
        docs.append({
            "number": number, "date": d, "supplier": supplier, "base": items[0]["base"],
            "rows": len(items), "rows_bad": len(bad),
            "rows_unknown": sum(1 for x in items if x["status"] == "не с чем сравнить"),
            "amount": sum(x["amount"] for x in items), "amount_bad": amount_bad, "expected": expected,
            "excess": amount_bad - expected,
            "ratio_text": f"×{lo:,.0f}".replace(",", " ") if round(lo) == round(hi)
            else f"×{lo:,.0f}–{hi:,.0f}".replace(",", " "),
            "items": items,
        })
    docs.sort(key=lambda d: -d["excess"])
    for d in docs:
        lines.extend(d["items"])
    return {"docs": docs, "lines": lines, "checked": checked, "excess": sum(d["excess"] for d in docs),
            "amount": sum(d["amount"] for d in docs)}


def workbook(res: dict) -> bytes:
    from core.reports.xlsx import Book, Col, Row

    book = Book("Проверка приходов", subtitle="Выгрузка приходов 1С для P&L",
                params="₽ без НДС · сравнение с себестоимостью по 1С и ценой продажи")
    book.kpi("Подозрительных приходов", len(res["docs"]), "", fmt="0")
    book.kpi("Сумма этих приходов", res["amount"], "все строки")
    book.kpi("Лишнее в суммах", res["excess"], "по завышенным строкам сверх ожидаемого")

    note = [
        ("Что проверяется",
         "Цена за штуку в каждой строке выгрузки приходов (сумма без НДС + пошлина, делённые на количество)."),
        ("С чем сравнивается",
         f"1) С себестоимостью этого товара по 1С — из отчёта продаж (колонка «Себестоимость товаров · Всего»: "
         f"закупка + доп. расходы), "
         f"медиана за штуку. Строка «завышена», если цена прихода выше в {LIMIT_1C:g}+ раза.\n"
         f"2) Если по товару себестоимости в отчёте продаж нет — с обычной ценой продажи без НДС (медиана за штуку). "
         f"Строка «завышена», если цена прихода выше в {LIMIT_SALE:g}+ раза."),
        ("Товар ищется",
         "По GUID номенклатуры и характеристики, если их нет — по названию с характеристикой."),
        ("Статусы строк",
         "«завышено» — цена прихода в разы выше, чем должна быть; «в норме» — сравнили, расхождение небольшое; "
         "«не с чем сравнить» — товар ещё не продавался, проверить нечем. В список попадает весь приход, "
         "если в нём есть хотя бы одна завышенная строка."),
        ("Ожидалось / Лишнее",
         "Ожидалось — количество × цена для сравнения (только по завышенным строкам). "
         "Лишнее — сумма завышенных строк минус ожидаемое."),
        ("Частая причина",
         "Валютный приход: сумма уже в рублях, но умножена на курс ещё раз (завышение ≈ курсу валюты). "
         "Реже — опечатка в количестве или лишние нули."),
    ]
    book.sheet("Записка", "Как читать проверку").table(
        [Col("Раздел", width=24), Col("Пояснение", width=110, wrap=True)],
        [Row([a, b]) for a, b in note], freeze_cols=1)

    book.sheet("Приходы", "Подозрительные приходы", description="Отсортировано по сумме лишнего").table(
        [Col("Приход", width=15), Col("Дата", kind="date", width=11), Col("Поставщик", width=26),
         Col("База 1С", width=9), Col("Строк", kind="int", width=8), Col("Из них завышено", kind="int", width=10),
         Col("Не с чем сравнить", kind="int", width=10), Col("Сумма прихода", kind="money", width=16),
         Col("Сумма завышенных строк", kind="money", width=16), Col("Ожидалось", kind="money", width=14),
         Col("Завышение", width=12), Col("Лишнее", kind="money", width=16, total=True)],
        [Row([d["number"], d["date"], d["supplier"], d["base"], d["rows"], d["rows_bad"], d["rows_unknown"],
              d["amount"], d["amount_bad"], d["expected"], d["ratio_text"], d["excess"]]) for d in res["docs"]],
        total=Row(["", None, "ИТОГО", "", sum(d["rows"] for d in res["docs"]),
                   sum(d["rows_bad"] for d in res["docs"]), sum(d["rows_unknown"] for d in res["docs"]),
                   res["amount"], sum(d["amount_bad"] for d in res["docs"]),
                   sum(d["expected"] for d in res["docs"]), "", res["excess"]]),
        freeze_cols=1, autofilter=True)

    rows = []
    for d in res["docs"]:
        rows.append(Row([f"{d['number']} от {d['date']:%d.%m.%Y}", d["supplier"], "", None, d["amount"], None,
                         "", None, d["ratio_text"], f"{d['rows_bad']} из {d['rows']}"], level=1))
        for x in d["items"]:
            rows.append(Row(["", x["item"], x["characteristic"], x["qty"], x["amount"], x["unit"],
                             x["ref_base"], x["ref"], f"×{x['ratio']:,.1f}".replace(",", " ") if x["ratio"] else "",
                             x["status"]], level="warn" if x["status"] == "завышено" else None, outline=1))
    book.sheet("Строки", "Строки подозрительных приходов",
               description="Все строки прихода; завышенные выделены").table(
        [Col("Приход", width=26), Col("Номенклатура", width=40, wrap=True), Col("Характеристика", width=36, wrap=True),
         Col("Кол-во", kind="int", width=8), Col("Сумма без НДС", kind="money", width=15),
         Col("Цена за шт. по приходу", kind="money", width=14), Col("Сравнили с", width=18),
         Col("Цена за шт. для сравнения", kind="money", width=14), Col("Во сколько раз", width=11),
         Col("Статус", width=16)],
        rows, freeze_cols=1)
    return book.save()
