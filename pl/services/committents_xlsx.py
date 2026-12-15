"""
Комитенты в Excel: выгрузить, отдать на заполнение %, загрузить обратно.

Строки узнаются по колонке «ID» — её не трогать. Пустая ячейка при загрузке
значение не меняет. Процент можно писать как 30, 30% или 0,3.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.db.models import Count, Sum
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

from ..models import Committent

HEADERS = [
    ("ID", 7), ("Комитент", 44), ("ИНН", 15), ("Как в приходах 1С", 34), ("Продаж", 9),
    ("Продажи с НДС, ₽", 16), ("Вознаграждение, %", 16), ("С", 12), ("По", 12), ("Договор / комментарий", 40),
]
EDITABLE = {7, 8, 9, 10}           # колонки, которые заполняют (1-based)

FILL_HEAD = PatternFill("solid", fgColor="2F6656")
FILL_EDIT = PatternFill("solid", fgColor="FDF3DE")
LINE = Side(style="thin", color="D9D9D9")


def export() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Комитенты"
    ws.sheet_view.showGridLines = False
    font = "Aptos Narrow"

    ws["A1"] = "Комитенты: наше вознаграждение по договорам комиссии"
    ws["A1"].font = Font(name=font, size=13, bold=True, color="2F6656")
    ws["A2"] = ("Заполните жёлтые колонки: % от цены продажи, период действия, номер договора. "
                "Колонку ID не меняйте — по ней файл загружается обратно.")
    ws["A2"].font = Font(name=font, size=10, color="4A4A4A")

    for i, (title, width) in enumerate(HEADERS, 1):
        cell = ws.cell(row=4, column=i, value=title)
        cell.font = Font(name=font, bold=True, color="FFFFFF")
        cell.fill = FILL_HEAD
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[cell.column_letter].width = width
    ws.row_dimensions[4].height = 30

    rows = (Committent.objects.select_related("cp")
            .annotate(_n=Count("sales"), _rev=Sum("sales__revenue")).order_by("name"))
    r = 4
    for c in rows:
        r += 1
        values = [
            c.pk, c.title, c.cp.inn if c.cp_id else "", c.name, c._n or None, c._rev or None,
            float(c.percent) if c.percent is not None else None, c.date_from, c.date_to, c.note or None,
        ]
        for i, v in enumerate(values, 1):
            cell = ws.cell(row=r, column=i, value=v)
            cell.font = Font(name=font, size=11, color="8A8A8A" if i == 1 else "1F1F1F")
            cell.border = Border(bottom=LINE)
            if i in EDITABLE:
                cell.fill = FILL_EDIT
        ws.cell(row=r, column=3).number_format = "@"
        ws.cell(row=r, column=6).number_format = '#,##0;(#,##0);"–"'
        ws.cell(row=r, column=7).number_format = '0.00'
        ws.cell(row=r, column=8).number_format = "dd.mm.yyyy"
        ws.cell(row=r, column=9).number_format = "dd.mm.yyyy"

    if r > 4:
        dv = DataValidation(type="decimal", operator="between", formula1="0", formula2="100",
                            allow_blank=True, showErrorMessage=True,
                            error="Процент от 0 до 100", errorTitle="Вознаграждение, %")
        ws.add_data_validation(dv)
        dv.add(f"G5:G{r}")
    ws.freeze_panes = "C5"
    ws.auto_filter.ref = f"A4:J{max(r, 5)}"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pct(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        x = Decimal(str(v))
    else:
        t = str(v).replace("%", "").replace(",", ".").replace(" ", "").strip()
        try:
            x = Decimal(t)
        except InvalidOperation:
            raise ValueError(f"не число: «{v}»") from None
    if 0 < x < 1 and not (isinstance(v, str) and "%" in v):
        x *= 100                                   # 0,3 из ячейки с форматом % → 30
    if not 0 <= x <= 100:
        raise ValueError(f"процент вне 0–100: {v}")
    return x.quantize(Decimal("0.01"))


def _date(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    t = str(v).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"не дата: «{v}»")


def load(fileobj) -> dict:
    """Обновить комитентов из заполненного файла. → {updated, skipped, errors: [...]}."""
    wb = load_workbook(fileobj, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    head = next((i for i, row in enumerate(rows) if row and row[0] == "ID"), None)
    if head is None:
        raise ValueError("не нашла строку заголовков с колонкой «ID» — это файл из «Скачать для заполнения»?")
    names = [str(x or "").strip() for x in rows[head]]

    def col(title):
        return names.index(title) if title in names else None

    c_pct, c_from, c_to, c_note = (col("Вознаграждение, %"), col("С"), col("По"),
                                   col("Договор / комментарий"))
    stats = {"updated": 0, "skipped": 0, "errors": []}
    for n, row in enumerate(rows[head + 1:], start=head + 2):
        if not row or row[0] in (None, ""):
            continue
        try:
            obj = Committent.objects.get(pk=int(row[0]))
        except (Committent.DoesNotExist, ValueError, TypeError):
            stats["errors"].append(f"строка {n}: нет комитента с ID {row[0]}")
            continue
        changed = []
        try:
            for idx, field, parse in ((c_pct, "percent", _pct), (c_from, "date_from", _date),
                                      (c_to, "date_to", _date)):
                if idx is None or idx >= len(row):
                    continue
                v = parse(row[idx])
                if v is not None and v != getattr(obj, field):
                    setattr(obj, field, v)
                    changed.append(field)
            if c_note is not None and c_note < len(row) and row[c_note] not in (None, ""):
                note = str(row[c_note]).strip()[:300]
                if note != obj.note:
                    obj.note = note
                    changed.append("note")
        except ValueError as e:
            stats["errors"].append(f"строка {n} ({obj.title}): {e}")
            continue
        if changed:
            obj.save(update_fields=changed)
            stats["updated"] += 1
        else:
            stats["skipped"] += 1
    return stats
