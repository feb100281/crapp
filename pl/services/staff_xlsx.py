"""Сотрудники — таблица, чтобы закрепить их за подразделениями P&L."""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from django.db.models import Sum

from ..models import Department, PayrollLine


def staff_book(employees, title_note: str = "") -> bytes:
    from openpyxl.worksheet.datavalidation import DataValidation

    from core.reports.xlsx import Book, Col, Row

    from .build import Depts1C

    today = date.today()
    since = date(today.year - 1, today.month, 1)
    emps = list(employees.select_related("department"))
    ids = [e.pk for e in emps]
    accrued = dict(PayrollLine.objects.filter(employee_id__in=ids, kind="PAYROLL", period__gte=since)
                   .values_list("employee_id").annotate(s=Sum("amount")))
    last_1c = {}
    for eid, d1c in (PayrollLine.objects.filter(employee_id__in=ids).exclude(dept_1c="")
                     .order_by("employee_id", "period").values_list("employee_id", "dept_1c")):
        last_1c[eid] = d1c
    finder = Depts1C()

    def now_in(e):
        if e.department_id:
            return e.department.name
        d = finder.find(last_1c.get(e.pk, "")) if last_1c.get(e.pk) else None
        return d.name if d else "Не распределено"

    rows = [Row([e.name, e.position or "", last_1c.get(e.pk, ""), now_in(e), round(accrued.get(e.pk) or 0, 2),
                 None, None]) for e in sorted(emps, key=lambda x: x.name.lower())]
    depts = list(Department.objects.filter(is_active=True).exclude(name="Не распределено")
                 .order_by("sort", "name").values_list("name", flat=True))

    book = Book("Сотрудники", subtitle=title_note or "все сотрудники", params=f"начислено с {since:%m.%Y}", toc=False)
    sheet = book.sheet("Сотрудники", "Сотрудники — к какому подразделению относятся",
                       description="Заполните «Подразделение в P&L», если зарплата сотрудника должна идти не туда, "
                                   "где он числится в 1С. Пусто — без изменений.")
    last = sheet.table(
        [Col("Сотрудник", width=30), Col("Должность", width=30), Col("Подразделение в 1С", width=36),
         Col("Сейчас в P&L", width=22), Col("Начислено за 12 мес., ₽", kind="money", width=18),
         Col("Подразделение в P&L", width=26, total=True), Col("Комментарий", width=34, total=True)],
        rows, total=Row(["ИТОГО", "", "", "", round(sum(accrued.get(e.pk) or 0 for e in emps), 2), None, None]),
        freeze_cols=1, autofilter=True)
    first = 7
    lists = book.wb.create_sheet("Списки")
    for i, n in enumerate(depts, 1):
        lists.cell(i, 1, n)
    lists.sheet_state = "hidden"
    dv = DataValidation(type="list", formula1=f"=Списки!$A$1:$A${len(depts)}", allow_blank=True)
    dv.add(f"F{first}:F{max(first, last - 1)}")
    sheet.ws.add_data_validation(dv)
    return book.save()
