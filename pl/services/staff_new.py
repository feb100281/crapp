"""Новые сотрудники и загрузка таблицы «Сотрудники» с подразделениями P&L."""

from __future__ import annotations

from io import BytesIO

from django.db.models import Max, Min


def new_ids(months: int = 1) -> list[int]:
    """Сотрудники, впервые появившиеся в последних `months` загруженных месяцах ведомостей, без подразделения P&L."""
    from ..models import Employee, PayrollLine

    periods = sorted(set(PayrollLine.objects.values_list("period", flat=True)), reverse=True)[:months]
    if not periods:
        return []
    from .build import Depts1C

    first = dict(PayrollLine.objects.values_list("employee_id").annotate(p=Min("period")))
    ids = [e for e, p in first.items() if p >= periods[-1]]
    ids = list(Employee.objects.filter(pk__in=ids, department__isnull=True).values_list("pk", flat=True))
    # магазины и склад определяются по 1С сами; проверять нужно офис и несопоставленные
    finder, out = Depts1C(), []
    last = {}
    for eid, d1c in (PayrollLine.objects.filter(employee_id__in=ids).exclude(dept_1c="")
                     .order_by("employee_id", "period").values_list("employee_id", "dept_1c")):
        last[eid] = d1c
    for eid in ids:
        d = finder.find(last.get(eid, "")) if last.get(eid) else None
        if d is None or d.name in OFFICE:
            out.append(eid)
    return out


OFFICE = ("Офис", "Общие расходы", "Не распределено")


def load(data: bytes) -> dict:
    """Колонки «Сотрудник» и «Подразделение в P&L» → закрепление сотрудника за подразделением."""
    from openpyxl import load_workbook

    from ..models import Department, Employee

    wb = load_workbook(BytesIO(data), data_only=True)
    ws = wb["Сотрудники"] if "Сотрудники" in wb.sheetnames else wb.worksheets[0]
    head, c_name, c_dept = None, None, None
    for r in range(1, 15):
        vals = [str(ws.cell(r, c).value or "").strip() for c in range(1, ws.max_column + 1)]
        if "Сотрудник" in vals and "Подразделение в P&L" in vals:
            head, c_name, c_dept = r, vals.index("Сотрудник") + 1, vals.index("Подразделение в P&L") + 1
            break
    if head is None:
        raise ValueError("Не нашла колонки «Сотрудник» и «Подразделение в P&L» — скачайте таблицу кнопкой "
                         "«Excel: сотрудники по фильтру»")
    depts = {d.name: d for d in Department.objects.all()}
    emps = {}
    for e in Employee.objects.all():
        emps.setdefault(e.name, []).append(e)
    changed, same, unknown_dept, unknown_emp, twins = [], 0, set(), [], []
    for r in range(head + 1, ws.max_row + 1):
        name, dname = str(ws.cell(r, c_name).value or "").strip(), str(ws.cell(r, c_dept).value or "").strip()
        if not name or not dname or name.upper() == "ИТОГО":
            continue
        d = depts.get(dname)
        if d is None:
            unknown_dept.add(dname)
            continue
        found = emps.get(name, [])
        if not found:
            unknown_emp.append(name)
            continue
        if len(found) > 1:
            twins.append(name)
        for e in found:
            if e.department_id == d.pk:
                same += 1
                continue
            e.department = d
            e.save(update_fields=["department"])
            changed.append(f"{name} → {dname}")
    return {"changed": changed, "same": same, "unknown_dept": sorted(unknown_dept),
            "unknown_emp": unknown_emp, "twins": twins}
