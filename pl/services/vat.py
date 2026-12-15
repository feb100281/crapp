"""
НДС: ставка на дату и выделение НДС из платежа по назначению.

    rate_on(d)                    ставка, % (по справочнику VatRate)
    vat_from_text(text, amount, d, default)
        → (ндс, откуда): ндс в рублях (≥ 0) внутри суммы платежа

Назначение читается так:
    «без НДС», «НДС не облагается», «НДС нет», «ставка НДС 0%»  → 0
    «в т.ч. НДС 22% (88000 RUB)», «НДС (22%) 154.32», «НДС 20% - 2 308,22»
                                                               → сумма из текста
    «в т.ч. НДС 22%» без суммы                                 → по этой ставке
    НДС не упомянут                                            → по ставке на дату,
                                                                 если у статьи стоит
                                                                 «Выделять НДС»
Сумма из текста больше 22/122 платежа — значит, это не НДС (или НДС за весь
счёт при частичной оплате): тогда по ставке.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from datetime import date
from functools import lru_cache

NO_VAT = re.compile(
    r"без\s*(?:налога\s*)?\(?\s*ндс|ндс\s*не\s*обл|не\s*облага\w*\s*ндс|ндс\s*нет|ставка\s*ндс\s*0\s*%|ндс\s*0\s*%|ндс\s*\(0\s*%\)",
    re.I,
)
WITH_VAT = re.compile(
    r"ндс\s*(?:\(?\s*(?P<rate>\d{1,2}(?:[.,]\d+)?)\s*%\s*\)?)?\s*[-–:=]?\s*\(?\s*"
    r"(?P<amt>\d{1,3}(?:[  ]\d{3})+(?:[.,-]\d{1,2})?|\d+(?:[.,-]\d{1,2})?)?",
    re.I,
)
MAX_SHARE = 22 / 122 + 0.002


@lru_cache(maxsize=1)
def _table() -> tuple[list[date], list[float]]:
    from ..models import VatRate

    rows = list(VatRate.objects.order_by("date_from").values_list("date_from", "rate"))
    return [r[0] for r in rows], [float(r[1]) for r in rows]


def reset_cache():
    _table.cache_clear()


def rate_on(d: date) -> float:
    dates, rates = _table()
    if not dates:
        return 20.0 if d < date(2026, 1, 1) else 22.0
    i = bisect_right(dates, d) - 1
    return rates[max(i, 0)]


def _num(text: str) -> float | None:
    t = text.replace(" ", "").replace(" ", "")
    t = re.sub(r"-(\d{1,2})$", r".\1", t).replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def vat_from_text(text: str | None, amount: float, d: date, default: bool) -> tuple[float, str]:
    total = abs(amount or 0)
    if not total:
        return 0.0, ""
    text = text or ""
    if NO_VAT.search(text):
        return 0.0, "без НДС"
    for m in WITH_VAT.finditer(text):
        rate = _num(m["rate"]) if m["rate"] else None
        amt = _num(m["amt"]) if m["amt"] else None
        if amt and m["amt"] and not m["rate"] and re.fullmatch(r"\d{1,2}", m["amt"].strip()):
            # «НДС 20» без % и без копеек — это ставка, а не сумма
            if text[m.end("amt"):m.end("amt") + 2].lstrip().startswith("%") or int(amt) in (5, 7, 10, 18, 20, 22):
                rate, amt = amt, None
        if amt and 0 < amt <= total * MAX_SHARE:
            return round(amt, 2), "из назначения"
        if rate is not None and 0 < rate <= 22:
            return round(total * rate / (100 + rate), 2), f"{rate:g}% из назначения"
    if default:
        r = rate_on(d)
        return round(total * r / (100 + r), 2), f"{r:g}% по дате"
    return 0.0, ""
