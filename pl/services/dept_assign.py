"""
Разноска расходов по подразделениям через Excel.

Лист «Разнести»: группы «счёт P&L × контрагент × номер полиса / договора» — коллега выбирает подразделение.
Лист «Платежи» — все платежи групп для справки. Загрузка: выбранное подразделение ставится вручную
каждому платежу группы (как выбор в окне строк P&L), затем подразделения в P&L и ДДС пересчитываются.
"""

from __future__ import annotations

import re
from collections import defaultdict
from io import BytesIO

from ..models import Department, DeptOverride, PLLine

TAG = "dept-assign"
MAP_SHEET = "_ключи"
LIST_SHEET = "_списки"
FIRST = 7
C_ID, C_ACC, C_CP, C_INN, C_DOC, C_N, C_FROM, C_TO, C_SUM, C_NOW, C_DEPT, C_NOTE, C_TEXT = range(1, 14)

# номер полиса важнее номера договора; «№» и пробелы перед номером — по-разному в разных банках
_POLICY = re.compile(r"полис\w*\s*(?:№|N|No)?\s*([A-Za-zА-Яа-я0-9][\w\-/.#()]*\d[\w\-/.#()]*)", re.I)
_CONTRACT = re.compile(r"договор\w*(?:\s+страховани\w*)?\s*(?:№|N|No)?\s*([A-Za-zА-Яа-я0-9][\w\-/.#()]*\d[\w\-/.#()]*)",
                       re.I)


def doc_no(text: str) -> str:
    for rx in (_POLICY, _CONTRACT):
        m = rx.search(text or "")
        if m:
            return m.group(1).rstrip(".,;)(")
    return ""


def _groups(lines):
    groups = defaultdict(list)
    for ln in lines:
        groups[(ln.account_code, ln.account_name, ln.cp_inn, ln.cp_name, doc_no(ln.text or ln.ref))].append(ln)
    return sorted(groups.items(), key=lambda kv: (kv[0][0], sum(x.amount for x in kv[1])))


def workbook(lines, title: str, subtitle: str) -> bytes:
    from openpyxl.styles import Border, PatternFill, Protection, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    from core.reports.xlsx import Book, Col, Row

    from .budget_pl_io import _detach

    lines = list(lines)
    groups = _groups(lines)
    depts = list(Department.objects.filter(is_active=True).order_by("sort", "name").values_list("name", flat=True))
    book = Book(title, subtitle=subtitle, params="₽ без НДС", toc=False)
    sh = book.sheet("Разнести", f"{title}: выберите подразделение", subtitle=subtitle,
                    description="В колонке «Подразделение» выберите из списка, к какому подразделению относится "
                                "строка (полис, договор, контрагент). Общий для всех расход — «Общие расходы». "
                                "Пустая — без изменений.")
    rows = []
    for i, ((code, name, inn, cp, doc), items) in enumerate(groups, start=1):
        dates = [x.date or x.period for x in items]
        now = sorted({x.department for x in items})
        rows.append(Row([i, f"{code} {name}", cp or "(без контрагента)", inn, doc, len(items), min(dates), max(dates),
                         sum(x.amount for x in items), ", ".join(now), "", "",
                         (items[-1].text or items[-1].ref)[:300]]))
    total = Row(["", "ИТОГО", "", "", "", len(lines), None, None, sum(x.amount for x in lines), "", "", "", ""],
                level="total")
    last = sh.table([Col("№", kind="int", width=5), Col("Статья P&L", width=26, wrap=True),
                     Col("Контрагент", width=30, wrap=True), Col("ИНН", kind="code", width=13),
                     Col("Полис / договор №", width=22, wrap=True), Col("Платежей", kind="int", width=9),
                     Col("С", kind="date", width=11), Col("По", kind="date", width=11),
                     Col("Сумма без НДС, ₽", kind="money", width=15, total=True),
                     Col("Сейчас", width=16, wrap=True), Col("Подразделение", width=24),
                     Col("Комментарий", width=30, wrap=True), Col("Назначение (последний платёж)", width=60, wrap=True)],
                    rows, total, freeze_cols=3, autofilter=True)
    ws = sh.ws
    _detach(ws)
    fill = PatternFill("solid", start_color="FFFFFF", end_color="FFFFFF")
    box = Border(*(Side(style="thin", color="1F5E4E"),) * 4)
    for r in range(FIRST, FIRST + len(rows)):
        for c in (C_DEPT, C_NOTE):
            cell = ws.cell(r, c)
            cell.fill, cell.border, cell.protection = fill, box, Protection(locked=False)
    if rows:
        dv = DataValidation(type="list", formula1=f"'{LIST_SHEET}'!$A$1:$A${len(depts)}", allow_blank=True,
                            showErrorMessage=True, errorTitle="Подразделение", error="Выберите подразделение из списка")
        ws.add_data_validation(dv)
        dv.add(f"K{FIRST}:K{FIRST + len(rows) - 1}")
    ws.protection.sheet = True
    ws.protection.formatColumns = ws.protection.formatRows = ws.protection.autoFilter = ws.protection.sort = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "6:6"
    ws.print_area = f"A1:L{last}"

    pays = book.sheet("Платежи", f"{title}: платежи", subtitle=subtitle)
    num = {id(x): i for i, (_, items) in enumerate(groups, start=1) for x in items}
    pays.table([Col("№ строки", kind="int", width=8), Col("Дата", kind="date", width=11),
                Col("Статья P&L", width=28), Col("Контрагент", width=34), Col("Полис / договор №", width=20),
                Col("Назначение", width=80, wrap=True), Col("Сумма без НДС, ₽", kind="money", width=15, total=True),
                Col("Сейчас", width=18)],
               [Row([num[id(x)], x.date or x.period, x.account_name, x.cp_name, doc_no(x.text or x.ref),
                     x.text or x.ref, x.amount, x.department])
                for _, items in groups for x in sorted(items, key=lambda y: y.date or y.period)],
               freeze_cols=2, autofilter=True)
    pays.ws.page_setup.orientation = "landscape"
    pays.ws.page_setup.fitToWidth, pays.ws.page_setup.fitToHeight = 1, 0
    pays.ws.sheet_properties.pageSetUpPr.fitToPage = True

    lst = book.wb.create_sheet(LIST_SHEET)
    for i, d in enumerate(depts, start=1):
        lst.cell(i, 1, d)
    lst.sheet_state = "hidden"
    ms = book.wb.create_sheet(MAP_SHEET)
    ms.cell(1, 1, TAG)
    r = 2
    for i, (_, items) in enumerate(groups, start=1):
        for x in items:
            if x.src_key:
                ms.cell(r, 1, i)
                ms.cell(r, 2, x.src_key)
                r += 1
    ms.sheet_state = "hidden"
    return book.save()


def load(data: bytes) -> dict:
    """Подразделения из файла → ручной выбор для каждого платежа группы."""
    from openpyxl import load_workbook

    from .build import refresh_departments

    wb = load_workbook(BytesIO(data), data_only=True)
    if MAP_SHEET not in wb.sheetnames or wb[MAP_SHEET].cell(1, 1).value != TAG:
        raise ValueError("Это не файл разноски: скачайте его кнопкой «Excel для разноски»")
    keys = defaultdict(list)
    ms = wb[MAP_SHEET]
    for r in range(2, ms.max_row + 1):
        gid, key = ms.cell(r, 1).value, ms.cell(r, 2).value
        if gid and key:
            keys[int(gid)].append(str(key))
    depts = {d.name: d for d in Department.objects.all()}
    ws = wb["Разнести"]
    chosen, unknown = {}, set()
    for r in range(FIRST, ws.max_row + 1):
        gid, name = ws.cell(r, C_ID).value, str(ws.cell(r, C_DEPT).value or "").strip()
        if not gid or not name or not isinstance(gid, (int, float)):
            continue
        if name not in depts:
            unknown.add(name)
            continue
        chosen[int(gid)] = depts[name]
    all_keys = [k for g in chosen for k in keys.get(g, [])]
    found = list(PLLine.objects.filter(source="BANK", src_key__in=all_keys))
    lines = {ln.src_key: ln for ln in found}
    n_pay = 0
    for gid, dept in chosen.items():
        for key in keys.get(gid, []):
            ln = lines.get(key)
            if ln is None:
                continue
            DeptOverride.objects.update_or_create(key=key, defaults={
                "department": dept, "inn": ln.cp_inn, "date": ln.date, "amount": ln.amount,
                "cp_name": ln.cp_name, "text": ln.text})
            n_pay += 1
    changed = refresh_departments(found) if found else 0
    try:
        from .cf_dept import refresh

        refresh()
    except Exception:  # noqa: BLE001 — витрины ДДС может не быть
        pass
    return {"groups": len(chosen), "payments": n_pay, "changed": changed, "unknown": sorted(unknown)}
