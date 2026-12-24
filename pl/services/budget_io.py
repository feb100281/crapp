"""Бюджет P&L в Excel: шаблон по подразделениям и загрузка обратно как ручные суммы."""

from __future__ import annotations

import re
from collections import defaultdict
from io import BytesIO

from django.db.models import Sum

from ..models import Department
from ..models_budget import BudgetCell, BudgetLine, BudgetValue, BudgetVersion

MONTHS = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"]
FIRST = 7                      # первая строка данных (шапка листа + заголовок таблицы)
MAP_SHEET = "_подразделения"


def _sheet_name(name: str, used: set) -> str:
    base = re.sub(r"[\[\]:*?/\\]", " ", name)[:28].strip() or "Лист"
    out, i = base, 2
    while out.lower() in used:
        out, i = f"{base[:25]} {i}", i + 1
    used.add(out.lower())
    return out


def _accounts(v: BudgetVersion):
    """Статьи бюджета (без распределения общих расходов), в порядке плана счетов."""
    accs = {ln.account for ln in BudgetLine.objects.filter(version=v).select_related("account")}
    return sorted(accs, key=lambda a: a.code)


def template(v: BudgetVersion) -> bytes:
    from openpyxl.styles import Font, PatternFill

    from core.reports.xlsx import Book, Col, Row

    accs = _accounts(v)
    depts = (Department.objects.filter(pk__in=BudgetLine.objects.filter(version=v).values("department"))
             .order_by("sort", "name"))
    cur = defaultdict(float)                     # (отдел, код, месяц) → сумма, расходы — плюсом
    for d, code, m, s in (BudgetValue.objects.filter(version=v, source="PLAN")
                          .values_list("department", "account_code", "month").annotate(s=Sum("amount"))):
        cur[(d, code, m)] += s or 0
    book = Book(f"Бюджет {v.year} · {v.name}", subtitle="Шаблон для заполнения",
                params="₽ без НДС · расходы — положительными числами", toc=False)
    used, mapping = set(), []
    for d in depts:
        title = _sheet_name(d.name, used)
        mapping.append((title, d.name))
        rows = []
        for a in accs:
            sign = 1 if a.section == 21 else -1           # расходы в шаблоне — плюсом
            vals = [sign * cur[(d.name, a.code, m)] for m in range(1, 13)]
            rows.append(Row([a.code, a.name, *[round(x) if round(x) else None for x in vals], None],
                            level=1 if a.section == 21 else None))
        sheet = book.sheet(title, f"{d.name} — бюджет {v.year}",
                           description="Впишите суммы по месяцам без НДС; расходы — положительными числами. "
                                       "Пустая ячейка — без изменений, 0 — обнулить.")
        sheet.table([Col("Код", kind="code", width=10), Col("Статья", width=44),
                     *[Col(m, kind="money", width=12) for m in MONTHS],
                     Col("Итого", kind="money", width=14, total=True)], rows, freeze_cols=2)
        ws = sheet.ws
        for i in range(len(rows)):
            r = FIRST + i
            ws.cell(r, 15, f"=SUM(C{r}:N{r})")
    ms = book.wb.create_sheet(MAP_SHEET)
    ms.cell(1, 1, "version")
    ms.cell(1, 2, v.pk)
    for i, (t, n) in enumerate(mapping, 2):
        ms.cell(i, 1, t)
        ms.cell(i, 2, n)
    ms.sheet_state = "hidden"
    return book.save()


def load(v: BudgetVersion, data: bytes, user: str) -> dict:
    """Ручные суммы из шаблона. Пусто — не трогаем; отличается от бюджета — ставим ручную сумму."""
    from openpyxl import load_workbook

    from gl.models import GLAccount

    from ..models import BudgetEdit

    wb = load_workbook(BytesIO(data), data_only=True)
    if MAP_SHEET not in wb.sheetnames:
        raise ValueError("Это не шаблон бюджета: скачайте шаблон кнопкой «Шаблон Excel»")
    ms = wb[MAP_SHEET]
    if ms.cell(1, 2).value not in (v.pk, str(v.pk)):
        raise ValueError("Шаблон от другого бюджета или сценария — скачайте шаблон этого сценария")
    titles = {ms.cell(r, 1).value: ms.cell(r, 2).value for r in range(2, ms.max_row + 1) if ms.cell(r, 1).value}
    depts = {d.name: d for d in Department.objects.filter(name__in=list(titles.values()))}
    accs = {a.code: a for a in GLAccount.objects.filter(code__in=[a.code for a in _accounts(v)])}
    cur = defaultdict(float)
    for d, code, m, s in (BudgetValue.objects.filter(version=v, source="PLAN")
                          .values_list("department", "account_code", "month").annotate(s=Sum("amount"))):
        cur[(d, code, m)] += s or 0
    changed, sheets, edits = 0, 0, []
    for title, dname in titles.items():
        if title not in wb.sheetnames or dname not in depts:
            continue
        ws, dept = wb[title], depts[dname]
        sheets += 1
        for r in range(FIRST, ws.max_row + 1):
            code = str(ws.cell(r, 1).value or "").strip()
            acc = accs.get(code)
            if not acc:
                continue
            for m in range(1, 13):
                raw = ws.cell(r, 2 + m).value
                if raw is None or raw == "":
                    continue
                try:
                    val = float(str(raw).replace(" ", "").replace(",", "."))
                except ValueError:
                    continue
                signed = val if acc.section == 21 else -val
                if abs(signed - cur[(dname, code, m)]) <= 1:     # шаблон округлён до рубля
                    continue
                old = BudgetCell.objects.filter(version=v, department=dept, account=acc, month=m).first()
                BudgetCell.objects.update_or_create(version=v, department=dept, account=acc, month=m,
                                                    defaults={"amount": round(signed, 2)})
                edits.append(BudgetEdit(version=v, kind="CELL", user=user[:150], department=dname, code=code,
                                        label=acc.name, month=m,
                                        old={"amount": float(old.amount) if old else None},
                                        new={"amount": round(signed, 2)}))
                changed += 1
    BudgetEdit.objects.bulk_create(edits, batch_size=500)
    return {"changed": changed, "sheets": sheets}
