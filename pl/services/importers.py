"""
Загрузка файлов 1С для P&L.

Вид файла определяется по содержимому, имя не важно:
    Продажи       шапка «Регистратор … Выручка … Себестоимость товаров»
    Приходы       шапка «GUID_Номенклатуры … Сумма без НДС … Сумма пошлины»
    Ведомость     «РАСЧЕТНАЯ ВЕДОМОСТЬ» (Т-51): начислено всего по сотруднику
    Взносы        «Проверка расчета взносов»: взносы по сотруднику (ОПС/ОМС/ВНиМ + НС и ПЗ)

Файл с тем же содержимым (md5) второй раз не грузится.
Продажи и приходы: новый файл заменяет строки за свой период (с первой по
последнюю дату в файле). Ведомость и взносы — за свой месяц.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from pathlib import Path

import openpyxl
from django.db import transaction
from django.db.models import Q

from ..models import (
    Employee, FileKind, ImportedFile, IncomeLine, PayrollLine, SaleLine,
)

MONTHS_RU = {
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6, "июль": 7,
    "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}


def md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _f(v) -> float:
    if v in (None, ""):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _d(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", _s(v))
    return date(int(m[3]), int(m[2]), int(m[1])) if m else None


def short_name(full: str) -> str:
    """«Айвазян Валерий Викторович» → «Айвазян В. В.»; уже короткое — как есть."""
    parts = full.split()
    if len(parts) < 2 or re.match(r"^[А-ЯЁA-Z]\.", parts[1]):
        return " ".join(parts)
    return parts[0] + " " + " ".join(p[0] + "." for p in parts[1:3])


# ----------------------------------------------------------------------


def read_rows(path: Path) -> list[tuple]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return [tuple(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()


def detect(rows: list[tuple]) -> str | None:
    head = " ".join(_s(v) for r in rows[:25] for v in r if v is not None)
    if "Регистратор" in head and "Себестоимость" in head and "Выручка" in head:
        return FileKind.SALES
    if "GUID_Номенклатуры" in head and ("Сумма без НДС" in head or "СуммаБезНДС" in head):
        return FileKind.INCOMES
    if "анализ взносов" in head.lower():
        return FileKind.ANALYSIS
    if "РАСЧЕТНАЯ ВЕДОМОСТЬ" in head.upper():
        return FileKind.PAYROLL
    if "расчета взносов" in head.lower():
        return FileKind.CONTRIB
    return None


def _header_index(row: tuple) -> dict[str, int]:
    return {_s(v): i for i, v in enumerate(row) if v not in (None, "")}


def _shifted(h: dict[str, int], sample: list[tuple]) -> dict[str, int]:
    """В выгрузке 1С с объединёнными ячейками значение бывает на колонку правее заголовка."""
    taken = set(h.values())
    out = {}
    for name, i in h.items():
        here = sum(1 for r in sample if i < len(r) and r[i] not in (None, ""))
        right = sum(1 for r in sample if i + 1 < len(r) and r[i + 1] not in (None, "")) if i + 1 not in taken else -1
        out[name] = i + 1 if right > here else i
    return out


# ----------------------------------------------------------------------
# Продажи


DOC_KINDS = sorted(["Реализация товаров и услуг", "Возврат товаров от клиента", "Отчет о розничных продажах",
                    "Отчет о розничных возвратах", "Отчет комиссионера (агента) о продажах",
                    "Корректировка реализации", "Сторно"], key=len, reverse=True)


def parse_sales(rows: list[tuple]) -> list[dict]:
    hi = next(i for i, r in enumerate(rows) if "Регистратор" in [_s(v) for v in r])
    h = _header_index(rows[hi])
    sub = _header_index(rows[hi + 1]) if hi + 1 < len(rows) else {}
    two_rows = "Всего" in sub or "Стоимость закупки" in sub   # 1С: вторая строка шапки у себестоимости
    if not two_rows:
        sub = {}

    def col(name):
        return h.get(name)

    def guid_col(part):
        return next((i for n, i in h.items() if "guid" in n.lower() and part in n.lower()), None)

    c_total = sub.get("Всего", h.get("Себестоимость товаров"))
    c_purch = sub.get("Стоимость закупки")
    c_extra = sub.get("Доп. расходы и отклонения")
    c_sell = sub.get("Расходы на продажу")

    def g(r, i):
        return r[i] if i is not None and i < len(r) else None

    out = []
    for r in rows[hi + (2 if two_rows else 1):]:
        doc = _s(g(r, col("Регистратор")))
        if not doc or doc.startswith("Итого"):
            continue
        d = _d(g(r, col("Дата документа"))) or _d(doc)
        if not d:
            continue
        m = re.match(r"(.+?)\s+[A-ZА-ЯЁ]{2,6}-\d", doc) or re.match(r"(.+?)\s+\S*\d\S*\s+от\s", doc)
        kind = next((k for k in DOC_KINDS if doc.startswith(k)), None)   # выгрузки без номера 1С
        out.append({
            "date": d,
            "doc": doc[:300],
            "doc_type": (kind or (m[1] if m else doc.split(" от ")[0]))[:60],
            "order": _s(g(r, col("Номер Заказа клиента")))[:50],
            "manager": _s(g(r, col("Менеджер")))[:200],
            "department_1c": _s(g(r, col("Подразделение")))[:200],
            "agent": _s(g(r, col("Агент")))[:300],
            "warehouse": _s(g(r, col("Склад")))[:200],
            "group": _s(g(r, col("Группа номенклатуры")))[:200],
            "kind": _s(g(r, col("Вид номенклатуры")))[:200],
            "article": _s(g(r, col("Артикул")))[:200],
            "barcode": _s(g(r, col("Штрихкод")))[:50],
            # если 1С добавит GUID в отчёт продаж — сопоставление с приходами станет точным
            "item_guid": _s(g(r, guid_col("номенклатур")))[:40],
            "char_guid": _s(g(r, guid_col("характеристик")))[:40],
            "brand": _s(g(r, col("Марка (бренд)")))[:200],
            "item": _s(g(r, col("Номенклатура")))[:500],
            "characteristic": _s(g(r, col("Характеристика")))[:500],
            "qty": _f(g(r, col("Количество"))),
            "revenue": _f(g(r, col("Выручка"))),
            "cost_total": _f(g(r, c_total)),
            "cost_purchase": _f(g(r, c_purch)),
            "cost_extra": _f(g(r, c_extra)),
            "cost_selling": _f(g(r, c_sell)),
        })
    return out


# ----------------------------------------------------------------------
# Приходы


OLD_BASE = "Старая база"
# выгрузка из старой базы 1С: те же поля, другие заголовки
INCOME_ALIASES = {
    "ДатаПрихода": "Дата прихода", "НомерПрихода": "Номер прихода", "ХарактеристикаНоменклатуры": "Характеристика",
    "СуммаБезНДС": "Сумма без НДС", "СуммаПошлины": "Сумма пошлины", "ПриобретениеТоваровВидПоступления": "Операция",
}


def parse_incomes(rows: list[tuple]) -> list[dict]:
    hi = next(i for i, r in enumerate(rows) if "GUID_Номенклатуры" in [_s(v) for v in r])
    h = _shifted(_header_index(rows[hi]), rows[hi + 1:hi + 300])
    old_base = "СуммаБезНДС" in h
    h = {INCOME_ALIASES.get(k, k): v for k, v in h.items()}

    def g(r, name):
        i = h.get(name)
        return r[i] if i is not None and i < len(r) else None

    out = []
    for r in rows[hi + 1:]:
        d = _d(g(r, "Дата прихода"))
        if not d:
            continue
        if old_base and not _f(g(r, "Сумма без НДС")):
            continue                            # в старой базе — строки без суммы (пересортица, ввод остатков)
        out.append({
            "date": d,
            "number": _s(g(r, "Номер прихода"))[:50],
            "supplier": _s(g(r, "Поставщик"))[:300],
            "barcode": _s(g(r, "Штрихкод"))[:50],
            "item_guid": _s(g(r, "GUID_Номенклатуры"))[:40],
            "char_guid": _s(g(r, "GUID_Характеристики"))[:40],
            "item": _s(g(r, "Номенклатура"))[:500],
            "characteristic": _s(g(r, "Характеристика"))[:500],
            "warehouse": _s(g(r, "Склад"))[:200],
            "qty": _f(g(r, "Приход")),
            "amount_net": _f(g(r, "Сумма без НДС")),
            "vat_customs": 0.0 if old_base else _f(g(r, "НДС из ГТД")),
            "duty": _f(g(r, "Сумма пошлины")),
            "operation": ((OLD_BASE + ": " if old_base else "") + _s(g(r, "Операция")))[:100],
        })
    return out


# ----------------------------------------------------------------------
# Расчётная ведомость Т-51


def parse_payroll(rows: list[tuple]) -> tuple[date, list[dict]]:
    """Месяц и [{name, position, amount}] — «Начислено … всего» по каждому сотруднику."""
    period = None
    for r in rows[:20]:
        dates = [d for d in (_d(v) for v in r) if d]
        if len(dates) >= 2:
            period = dates[-2].replace(day=1)          # «с 01.11.2026 по 30.11.2026»
    if not period:
        raise ValueError("не нашла отчётный период (с … по …)")

    # колонка «всего» в блоке «Начислено» — первая «всего» после шапки
    total_col = None
    for r in rows[:25]:
        for i, v in enumerate(r):
            if _s(v).lower() == "всего":
                total_col = i
                break
        if total_col is not None:
            break
    if total_col is None:
        raise ValueError("не нашла колонку «всего» (начислено)")

    out = []
    for r in rows:
        cells = [_s(v) for v in r]
        nonempty = [(i, c) for i, c in enumerate(cells) if c]
        if len(nonempty) < 4 or not nonempty[0][1].isdigit():
            continue
        name = next((c for _, c in nonempty[1:] if re.match(r"^[А-ЯЁ][а-яё\-]+\s+[А-ЯЁ]\.", c)), None)
        if not name:
            continue
        position = ""
        idx = cells.index(name)
        for c in cells[idx + 1:]:
            if c and not re.match(r"^[\d\s.,()]+$", c):
                position = c
                break
        amount = _f(r[total_col]) if total_col < len(r) else 0.0
        out.append({"name": re.sub(r"\s+", " ", name), "position": position[:300], "amount": amount})
    return period, out


# ----------------------------------------------------------------------
# Анализ взносов по подразделениям и сотрудникам (основной файл по зарплате)

FIO = re.compile(r"^[А-ЯЁ][а-яё\-]+(?:\s+[А-ЯЁ][а-яё\-]+){1,3}$")


def parse_analysis(rows: list[tuple]) -> tuple[date, list[dict]]:
    """
    → месяц и [{dept, name, kind, amount}]:
        PAYROLL  «Начислено всего» по сотруднику в подразделении (раздел «Единый тариф»)
        CONTRIB  взносы: единый тариф (до + с превышения) + на несчастные случаи
    Подразделение — строка-группа над сотрудниками; сотрудник — строка с ФИО.
    """
    period = None
    for r in rows[:10]:
        for v in r:
            m = re.match(r"^\s*([А-Яа-яё]+)\s+(\d{4})\s*$", _s(v))
            if m and m[1].lower() in MONTHS_RU:
                period = date(int(m[2]), MONTHS_RU[m[1].lower()], 1)
    if not period:
        raise ValueError("не нашла период («Ноябрь 2026»)")

    acc: dict[tuple, float] = {}

    def add(dept, name, kind, value):
        if value:
            key = (dept, name, kind)
            acc[key] = acc.get(key, 0.0) + value

    # раздел 1: «Единый тариф» — от первой шапки «Подразделение» до первого «Итого»
    i = next(i for i, r in enumerate(rows) if _s(r[0]) == "Подразделение")
    h = _header_index(rows[i])
    c_total = h.get("Начислено всего")
    c_fee = [h[k] for k in ("Взносы до превыш.", "Взносы с превыш.") if k in h]
    depts: set[str] = set()
    dept = ""
    for r in rows[i + 1:]:
        name = _s(r[0])
        if not name or name in ("Сотрудник",):
            continue
        if name.startswith("Итого"):
            break
        if FIO.match(name):
            emp = short_name(re.sub(r"\s+", " ", name))
            add(dept, emp, FileKind.PAYROLL, _f(r[c_total]))
            add(dept, emp, FileKind.CONTRIB, sum(_f(r[c]) for c in c_fee))
        else:
            dept = name
            depts.add(dept)

    # раздел «на несчастные случаи»: Начисление → Подразделение → Сотрудник
    start = next((k for k, r in enumerate(rows) if _s(r[0]).lower().startswith("взносы на несч")), None)
    if start is not None:
        hk = next(k for k in range(start, min(start + 10, len(rows))) if "Взносы (несч. случ.)" in [_s(v) for v in rows[k]])
        c_ns = _header_index(rows[hk])["Взносы (несч. случ.)"]
        dept = ""
        for r in rows[hk + 1:]:
            name = _s(r[0])
            if name.startswith("Итого"):
                break
            if name in depts:
                dept = name
            elif FIO.match(name):
                add(dept, short_name(re.sub(r"\s+", " ", name)), FileKind.CONTRIB, _f(r[c_ns]))
    # раздел «по видам начислений»: договоры ГПХ — отдельно от зарплаты (в P&L своей строкой)
    gph = _gph_part(rows, depts)
    for (d, n), (amount, fee) in gph.items():
        for kind, gkind, v in ((FileKind.PAYROLL, GPH, amount), (FileKind.CONTRIB, GPH_FEE, fee)):
            if not v:
                continue
            base = acc.get((d, n, kind), 0.0)
            take = min(v, base) if base > 0 else 0.0
            if take:
                acc[(d, n, kind)] = base - take
                acc[(d, n, gkind)] = acc.get((d, n, gkind), 0.0) + take
    return period, [{"dept": d, "name": n, "kind": k, "amount": round(a, 2), "position": ""}
                    for (d, n, k), a in acc.items() if round(a, 2)]


GPH = "GPH"
GPH_FEE = "GPH_FEE"
GPH_TITLE = re.compile(r"^договор\s*\(работ", re.I)


def _gph_part(rows: list[tuple], depts: set[str]) -> dict[tuple, tuple[float, float]]:
    """Начисления «Договор (работы, услуги)»: (подразделение, сотрудник) → (начислено, взносы)."""
    out: dict[tuple, list] = {}
    start = next((k for k, r in enumerate(rows) if _s(r[0]) == "Начисление" and
                  "Начислено всего" in [_s(v) for v in r]), None)
    if start is None:
        return {}
    h = _header_index(rows[start])
    c_total = h.get("Начислено всего")
    c_fee = [h[k] for k in ("Взносы до превыш.", "Взносы с превыш.") if k in h]
    inside, dept = False, ""
    for r in rows[start + 1:]:
        name = _s(r[0])
        if not name or name in ("Подразделение", "Сотрудник"):
            continue
        if name.startswith("Итого"):
            break
        if FIO.match(name) and name not in depts:
            if inside:
                key = (dept, short_name(re.sub(r"\s+", " ", name)))
                cell = out.setdefault(key, [0.0, 0.0])
                cell[0] += _f(r[c_total]) if c_total is not None else 0.0
                cell[1] += sum(_f(r[c]) for c in c_fee)
        elif name in depts:
            dept = name
        else:                                   # вид начисления
            inside = bool(GPH_TITLE.match(name))
            dept = ""
    return {k: (v[0], v[1]) for k, v in out.items()}


# ----------------------------------------------------------------------
# Взносы


def parse_contrib(rows: list[tuple]) -> tuple[date, list[dict]]:
    period = None
    for r in rows[:12]:
        for v in r:
            m = re.match(r"^\s*([А-Яа-яё]+)\s+(\d{4})\s*$", _s(v))
            if m and m[1].lower() in MONTHS_RU:
                period = date(int(m[2]), MONTHS_RU[m[1].lower()], 1)
                break
        if period:
            break
    if not period:
        raise ValueError("не нашла период («Ноябрь 2026»)")

    totals: dict[str, float] = {}
    cols: list[int] = []
    for r in rows:
        cells = [_s(v) for v in r]
        if "Сотрудник" in cells:
            # новая таблица: колонки с суммой взносов (не «расчетн.»)
            cols = [
                i for i, c in enumerate(cells)
                if c.startswith("Взносы") and "расчет" not in c.lower()
            ]
            continue
        if not cols or not cells or not cells[0] or cells[0].startswith("Итого"):
            if cells and cells[0].startswith("Итого"):
                cols = []
            continue
        if not re.match(r"^[А-ЯЁ][а-яё\-]+\s+[А-ЯЁ]", cells[0]):
            continue
        name = short_name(re.sub(r"\s+", " ", cells[0]))
        totals[name] = totals.get(name, 0.0) + sum(_f(r[i]) for i in cols if i < len(r))
    return period, [{"name": n, "position": "", "amount": round(a, 2)} for n, a in totals.items()]


# ----------------------------------------------------------------------


def _employee(name: str, position: str = "", full: str = "") -> Employee:
    emp, _ = Employee.objects.get_or_create(name=name, defaults={"position": position, "full_name": full})
    if position and not emp.position:
        emp.position = position
        emp.save(update_fields=["position"])
    return emp


@transaction.atomic
def load_file(path: Path, log=print, force: bool = False) -> ImportedFile | None:
    digest = md5(path)
    old = ImportedFile.objects.filter(md5=digest).first()
    if old and not force:
        log(f"  = {path.name}: уже загружен ({old.loaded_at:%d.%m.%Y})")
        return None
    if old:
        old.delete()

    rows = read_rows(path)
    kind = detect(rows)
    if not kind:
        log(f"  ? {path.name}: не узнала формат — пропущен")
        return None

    f = ImportedFile.objects.create(kind=kind, name=path.name[:500], md5=digest)

    if kind in (FileKind.SALES, FileKind.INCOMES):
        data = parse_sales(rows) if kind == FileKind.SALES else parse_incomes(rows)
        if not data:
            f.delete()
            log(f"  ? {path.name}: нет строк")
            return None
        lo, hi = min(r["date"] for r in data), max(r["date"] for r in data)
        model = SaleLine if kind == FileKind.SALES else IncomeLine
        same = model.objects.filter(date__gte=lo, date__lte=hi).exclude(file=f)
        if kind == FileKind.INCOMES:
            # старая и новая база 1С пересекаются по датам — заменяем только приходы своей базы
            old_base = data[0]["operation"].startswith(OLD_BASE)
            mine = Q(operation__startswith=OLD_BASE)
            same = same.filter(mine) if old_base else same.exclude(mine)
        replaced = same.delete()[0]
        model.objects.bulk_create([model(file=f, **r) for r in data], batch_size=2000)
        f.date_from, f.date_to, f.rows = lo, hi, len(data)
        f.save()
        _drop_empty_files()
        log(f"  + {path.name}: {FileKind(kind).label.lower()}, {len(data)} строк "
            f"за {lo:%d.%m.%Y}–{hi:%d.%m.%Y}" + (f", заменено {replaced}" if replaced else ""))
        return f

    parser = {FileKind.PAYROLL: parse_payroll, FileKind.CONTRIB: parse_contrib, FileKind.ANALYSIS: parse_analysis}
    period, data = parser[kind](rows)
    if not data:
        f.delete()
        log(f"  ? {path.name}: не нашла сотрудников")
        return None

    analysis = PayrollLine.objects.filter(period=period, file__kind=FileKind.ANALYSIS).exclude(file=f)
    if kind in (FileKind.PAYROLL, FileKind.CONTRIB) and analysis.exists():
        # за месяц уже есть «Анализ взносов по подразделениям» — он главнее; ведомость — только для сверки
        mine = sum(r["amount"] for r in data)
        theirs = sum(analysis.filter(kind=kind).values_list("amount", flat=True))
        f.date_from = f.date_to = period
        f.save()
        verdict = "сходится" if abs(mine - theirs) < 1 else f"РАСХОЖДЕНИЕ {mine - theirs:,.2f}".replace(",", " ")
        log(f"  = {path.name}: {FileKind(kind).label.lower()} за {period:%m.%Y} — для сверки с анализом взносов: "
            f"{mine:,.0f} / {theirs:,.0f} ₽, {verdict}".replace(",", " "))
        f.delete()
        return None

    if kind == FileKind.ANALYSIS:
        # анализ взносов заменяет за месяц и ведомость, и взносы
        replaced = PayrollLine.objects.filter(period=period).exclude(file=f).delete()[0]
    else:
        replaced = PayrollLine.objects.filter(period=period, kind=kind).exclude(file=f).delete()[0]
    lines = []
    for r in data:
        emp = _employee(r["name"], r["position"])
        lines.append(PayrollLine(file=f, period=period, employee=emp, kind=r.get("kind", kind),
                                 amount=r["amount"], dept_1c=r.get("dept", "")[:200]))
    # одна фамилия дважды (совместительство) — суммы складываются в отчёте
    PayrollLine.objects.bulk_create(lines)
    f.date_from = f.date_to = period
    f.rows = len(lines)
    f.save()
    _drop_empty_files()
    def m(v):
        return f"{v:,.0f}".replace(",", " ")

    if kind == FileKind.ANALYSIS:
        pay = sum(x.amount for x in lines if x.kind == FileKind.PAYROLL)
        fee = sum(x.amount for x in lines if x.kind == FileKind.CONTRIB)
        n_dept = len({x.dept_1c for x in lines})
        log(f"  + {path.name}: анализ взносов за {period:%m.%Y}: начислено {m(pay)} ₽, взносы {m(fee)} ₽, "
            f"{len({x.employee_id for x in lines})} сотр., подразделений {n_dept}"
            + (f", заменено {replaced}" if replaced else ""))
    else:
        log(f"  + {path.name}: {FileKind(kind).label.lower()} за {period:%m.%Y}, "
            f"{len(lines)} сотр., {m(sum(x.amount for x in lines))} ₽" + (f", заменено {replaced}" if replaced else ""))
    return f


def _drop_empty_files():
    """Файлы, все строки которых заменены более новыми."""
    from django.db.models import Count

    ImportedFile.objects.annotate(
        n=Count("sales", distinct=True) + Count("incomes", distinct=True) + Count("payroll", distinct=True)
    ).filter(n=0).delete()


def load_folder(folder: Path, log=print, force: bool = False) -> int:
    files = sorted(
        (p for p in folder.rglob("*.xls*") if not p.name.startswith(("~$", "."))),
        key=lambda p: p.stat().st_mtime,
    )
    loaded = 0
    for p in files:
        try:
            if load_file(p, log, force):
                loaded += 1
        except Exception as e:  # noqa: BLE001 — один плохой файл не должен останавливать остальные
            log(f"  ! {p.name}: {e}")
    return loaded
