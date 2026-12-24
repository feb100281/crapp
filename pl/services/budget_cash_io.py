"""
Бюджет денег в Excel для подразделений.

Книга: «Как заполнять» → «Сводка» (по подразделениям, формулами) → лист на каждое подразделение.
Лист подразделения: статьи ДДС × месяцы, факт прошлого года, итог, отклонение к факту, комментарий.
Вводимые ячейки не защищены, остальное закрыто от случайных правок (без пароля).
Изменённые ячейки подсвечиваются — сравнение со скрытой копией исходных сумм справа.
Пустые строки «+ статья» со списком — для статей, которых на листе нет.
Загрузка: суммы, отличные от текущих больше чем на 1 ₽, становятся ручными суммами подразделения.
"""

from __future__ import annotations

import re
from collections import defaultdict
from io import BytesIO

from django.db.models import Sum

from ..models import BudgetVersion

MONTHS = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"]
MAP_SHEET = "_подразделения"
LIST_SHEET = "_статьи"
TAG = "cash-dept"
FIRST = 7                  # первая строка данных
C_CODE, C_NAME, C_FACT, C_M1, C_TOTAL, C_DELTA, C_NOTE = 1, 2, 3, 4, 16, 17, 18
C_FLAG, C_ORIG = 19, 20    # скрыто: признак строки ввода (S) и копия исходных сумм (T..AE)
SPARE = 3                  # пустых строк «+ статья» в каждом направлении
NOTE_LIMIT = 0.2           # отклонение от факта, после которого нужен комментарий
NOTE_MIN = 50_000          # …и не меньше этой суммы за год
ACT_NAMES = {1: "ОПЕРАЦИОННАЯ ДЕЯТЕЛЬНОСТЬ", 2: "ИНВЕСТИЦИОННАЯ ДЕЯТЕЛЬНОСТЬ", 3: "ФИНАНСОВАЯ ДЕЯТЕЛЬНОСТЬ"}
DIR_NAMES = {1: "Поступления", 2: "Выплаты"}
CODE_RE = re.compile(r"^\s*(\d{4,})")
SALES_CF = "1101"           # поступления от продаж
REVENUE = 21                # раздел P&L «Выручка»
DELTA_MIN = 10_000          # факт меньше — отклонение в % не считаем


def _detach(ws) -> None:
    """У ячеек из Book общий объект стиля — свой экземпляр, чтобы правка одной не меняла другие."""
    from copy import copy

    for row in ws.iter_rows():
        for cell in row:
            cell._style = copy(cell._style)


def _col(i: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(i)


def _fact(v: BudgetVersion, dept: str, plan: dict) -> dict[str, float]:
    """
    Факт прошлого года по статьям ДДС подразделения.
    Поступления от продаж (1101*) в банке подразделению не разнесены — берётся выручка подразделения
    с НДС из P&L и делится между статьями 1101* в пропорции бюджета.
    """
    from dashboard.models.cash_flow_model import CashFlow

    from ..models import PLLine
    from .budget_cash import dept_filter

    out = {c: s or 0.0 for c, s in CashFlow.objects.filter(year=v.year - 1, is_conversion=False,
                                                           cf_code__isnull=False, **dept_filter(dept))
           .exclude(source="OPENING").exclude(cf_code__startswith=SALES_CF)
           .values_list("cf_code").annotate(s=Sum("amount_rub"))}
    agg = (PLLine.objects.filter(year=v.year - 1, section=REVENUE, department=dept).exclude(source="ALLOC")
           .aggregate(a=Sum("amount"), t=Sum("vat")))
    revenue = (agg["a"] or 0.0) + (agg["t"] or 0.0)
    if abs(revenue) >= 1:
        w = {c: sum(x) for c, x in plan.items() if c.startswith(SALES_CF) and sum(x) > 0} or {"110101": 1.0}
        tot = sum(w.values())
        for c, x in w.items():
            out[c] = revenue * x / tot
    return out


def _tree():
    """Статьи ДДС без внутригрупповых: (деятельность, направление) → [(статья, [подстатьи])]."""
    from treasury.models.cf_item_model import CFItem

    items = list(CFItem.objects.filter(is_active=True, activity__in=[1, 2, 3]).order_by("code"))
    kids = defaultdict(list)
    for it in items:
        if it.parent_id:
            kids[it.parent_id].append(it)
    tree = defaultdict(list)
    for it in items:
        if not it.parent_id:
            tree[(it.activity, it.direction)].append((it, kids.get(it.pk, [])))
    return tree


def template(v: BudgetVersion, only: str | None = None) -> bytes:
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    from core.reports.xlsx import FONT, Book, Col, Row

    from .budget_cash import cash_depts, dept_plans
    from .budget_io import _sheet_name

    depts = [d for d in cash_depts(v) if not only or d == only]
    dp = dept_plans(v)
    tree = _tree()
    y, py = v.year, v.year - 1

    book = Book(f"Бюджет денег {y} · {v.name}", subtitle="Шаблон для подразделений",
                params="₽ с НДС · выплаты — положительными числами", toc=False)

    # --- как заполнять ---
    howto = book.sheet("Как заполнять", f"Бюджет движения денег {y} — как заполнять",
                       description="Пять минут на чтение — и бюджет соберётся без ошибок.")
    steps = [
        ("1", "Откройте лист своего подразделения", "Ссылки — на листе «Сводка». Цифры уже стоят: это расчёт из бюджета P&L."),
        ("2", "Проверьте и поправьте суммы по месяцам", "Белые ячейки — для ввода. Выплаты пишите положительными числами, "
                                                     "без минусов и скобок. 0 — платежа не будет."),
        ("3", "Сверьтесь с фактом прошлого года", f"Серая колонка «Факт {py}» — сколько реально прошло по статье "
                                                 "(поступления от продаж — выручка подразделения с НДС). "
                                                 "Колонка «Δ к факту» покажет отклонение в процентах."),
        ("4", "Поясните крупные отклонения", f"Если год отличается от факта больше чем на {NOTE_LIMIT:.0%} и на "
                                            f"{NOTE_MIN:,} ₽ — ячейка комментария станет оранжевой: "
                                            "напишите коротко почему.".replace(",", " ")),
        ("5", "Нужной статьи нет?", "Внизу каждого блока есть строки «+ выберите статью»: выберите статью из списка "
                                   "и впишите суммы."),
        ("6", "Отправьте файл обратно", "Ничего не переименовывайте и не удаляйте листы. Изменённые ячейки подсвечены "
                                       "жёлтым — так видно, что вы поменяли."),
    ]
    howto.table([Col("Шаг", width=6), Col("Что сделать", width=42, wrap=True), Col("Подробно", width=90, wrap=True)],
                [Row(list(s)) for s in steps], freeze_cols=0)
    _detach(howto.ws)
    r = 7 + len(steps) + 1
    legend = [("Белая ячейка", "сюда вводить", "FFFFFF"), ("Жёлтая", "вы изменили сумму", "FFF1B8"),
              ("Оранжевая", "нужен комментарий", "FBD9B5"), ("Серая", "факт прошлого года, не меняется", "F1F1F1")]
    howto.ws.cell(r, 2, "Цвета").font = Font(name=FONT, bold=True, size=10)
    for i, (name, what, color) in enumerate(legend, start=1):
        c = howto.ws.cell(r + i, 2, name)
        c.fill = PatternFill("solid", start_color=color, end_color=color)
        c.border = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
        c.font = Font(name=FONT, size=9)
        howto.ws.cell(r + i, 3, what).font = Font(name=FONT, size=9, color="4A4A4A")

    summary = book.sheet("Сводка", f"Бюджет денег {y} — сводка по подразделениям",
                         description="Считается формулами из листов подразделений.")

    # --- списки статей для строк «+ статья» ---
    list_ref, list_cols = {}, []
    for i, key in enumerate(sorted(tree), start=1):
        leaves = [x for top, kids in tree[key] for x in (kids or [top])]
        list_cols.append([f"{it.code} {it.name}" for it in leaves])
        list_ref[key] = f"'{LIST_SHEET}'!${_col(i)}$1:${_col(i)}${len(leaves)}"

    cols = [Col("Код", kind="code", width=9), Col("Статья ДДС", width=44, indent=True),
            Col(f"Факт {py}", kind="money", width=13),
            *[Col(m, kind="money", width=11) for m in MONTHS],
            Col(f"Итого {y}", kind="money", width=14, total=True), Col("Δ к факту", kind="pct", width=10),
            Col("Комментарий", width=40, wrap=True)]
    yellow = PatternFill("solid", start_color="FFF1B8", end_color="FFF1B8")
    orange = PatternFill("solid", start_color="FBD9B5", end_color="FBD9B5")
    grey = PatternFill("solid", start_color="F1F1F1", end_color="F1F1F1")
    white = PatternFill("solid", start_color="FFFFFF", end_color="FFFFFF")
    box = Border(*(Side(style="thin", color="C9D6D0"),) * 4)
    open_cell = Protection(locked=False)
    mapping, sums = [], []
    used = {"как заполнять", "сводка"}

    for dept in depts:
        plan = dp["plans"].get(dept, {})
        notes = dp["notes"].get(dept, {})
        fact = _fact(v, dept, plan)

        def vals(code, sign):
            return [round(sign * x) for x in plan.get(code, [0.0] * 12)]

        def relevant(code):
            return abs(fact.get(code, 0)) >= 1 or any(abs(x) >= 1 for x in plan.get(code, ()))

        rows, kinds = [], []           # kinds: ("item", code, sign) | ("dir", act, d, [rows]) | ("head", [rows]) | ...
        for act in (1, 2, 3):
            blocks = [(d, tree.get((act, d), [])) for d in (1, 2)]
            any_rel = any(relevant(x.code) for _, tops in blocks for top, kids in tops for x in (kids or [top]))
            if act == 3 and not any_rel and dept != "Общие расходы":
                continue
            rows.append(Row(["", ACT_NAMES[act]], level="band"))
            kinds.append(("act", act))
            for d, tops in blocks:
                if not tops:
                    continue
                sign = 1 if d == 1 else -1
                rows.append(Row(["", DIR_NAMES[d]], level=1))
                kinds.append(("dir", act, d))
                for top, kids in tops:
                    leaves = [x for x in (kids or [top]) if relevant(x.code)]
                    if not leaves:
                        continue
                    if kids:
                        rows.append(Row(["", top.name], level=2))
                        kinds.append(("head", top.code))
                    for it in leaves:
                        rows.append(Row([it.code, it.name, round(sign * fact.get(it.code, 0)) or None,
                                         *[x or None for x in vals(it.code, sign)], None, None, notes.get(it.code, "")],
                                        indent=2 if kids else 0))
                        kinds.append(("item", it.code, top.code if kids else ""))
                for _ in range(SPARE):
                    rows.append(Row(["", "+ выберите статью…"]))
                    kinds.append(("spare", act, d))
        rows.append(Row(["", "ЧИСТЫЙ ДЕНЕЖНЫЙ ПОТОК"], level="total"))
        kinds.append(("net",))

        title = _sheet_name(dept, used)
        mapping.append((title, dept))
        sh = book.sheet(title, f"{dept} — бюджет денег {y}",
                        description="Белые ячейки — для ввода, выплаты положительными числами. "
                                    "Жёлтым подсвечено то, что вы изменили.")
        last = sh.table(cols, rows, freeze_cols=3)
        ws = sh.ws
        _detach(ws)

        # формулы итогов
        n = len(rows)
        heads, dirs, inflow, outflow = {}, {}, [], []
        cur_dir = None
        for i, k in enumerate(kinds):
            r = FIRST + i
            if k[0] == "dir":
                cur_dir = r
                dirs[r] = []
                (inflow if k[2] == 1 else outflow).append(r)
            elif k[0] == "head":
                heads[k[1]] = (r, [])
            elif k[0] in ("item", "spare"):
                dirs[cur_dir].append(r)
                if k[0] == "item" and k[2]:
                    heads[k[2]][1].append(r)
        net_row = FIRST + n - 1

        def fill_sum(r, src):
            for c in (C_FACT, *range(C_M1, C_M1 + 12), C_TOTAL):
                L = _col(c)
                ws.cell(r, c).value = ("=" + "+".join(f"{L}{x}" for x in src)) if src else None

        for r, src in dirs.items():
            fill_sum(r, src)
        for r, src in heads.values():
            fill_sum(r, src)
        for c in (C_FACT, *range(C_M1, C_M1 + 12), C_TOTAL):
            L = _col(c)
            plus = "+".join(f"{L}{x}" for x in inflow) or "0"
            minus = "-".join(f"{L}{x}" for x in outflow)
            ws.cell(net_row, c).value = f"={plus}" + (f"-{minus}" if minus else "")

        m1, m12 = _col(C_M1), _col(C_M1 + 11)
        F, T, D, N = _col(C_FACT), _col(C_TOTAL), _col(C_DELTA), _col(C_NOTE)
        o1, o12 = _col(C_ORIG), _col(C_ORIG + 11)
        inputs = []
        for i, k in enumerate(kinds):
            r = FIRST + i
            if k[0] in ("item", "spare"):
                ws.cell(r, C_TOTAL).value = f"=SUM({m1}{r}:{m12}{r})"
                ws.cell(r, C_DELTA).value = f'=IF(ABS({F}{r})<{DELTA_MIN},"",({T}{r}/{F}{r}-1)*100)'
                inputs.append(r)
                ws.cell(r, C_FLAG).value = 1
                for c in range(C_M1, C_M1 + 12):
                    cell = ws.cell(r, c)
                    cell.fill, cell.border, cell.protection = white, box, open_cell
                    ws.cell(r, C_ORIG + c - C_M1).value = cell.value          # исходная сумма
                if k[0] == "item":
                    ws.cell(r, C_NAME).font = Font(name=FONT, size=9, color="3C4043")
                note = ws.cell(r, C_NOTE)
                note.fill, note.border, note.protection = white, box, open_cell
                ws.cell(r, C_FACT).fill = grey
            if k[0] == "spare":
                cell = ws.cell(r, C_NAME)
                cell.protection, cell.border, cell.fill = open_cell, box, white
                cell.font = Font(name=FONT, size=9, italic=True, color="1F5E4E")
                dv = DataValidation(type="list", formula1=list_ref[(k[1], k[2])], allow_blank=True,
                                    showErrorMessage=True, errorTitle="Статья ДДС",
                                    error="Выберите статью из списка")
                ws.add_data_validation(dv)
                dv.add(cell)
            if k[0] in ("dir", "head", "net"):
                ws.cell(r, C_DELTA).value = f'=IF(ABS({F}{r})<{DELTA_MIN},"",({T}{r}/{F}{r}-1)*100)'

        if inputs:
            num = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="-1E+12", allow_blank=True,
                                 showErrorMessage=True, errorTitle="Сумма",
                                 error="Введите сумму числом. Выплаты — положительными, без скобок.")
            ws.add_data_validation(num)
            rng = f"{m1}{inputs[0]}:{m12}{inputs[-1]}"
            num.add(rng)
            flag = f"${_col(C_FLAG)}{inputs[0]}=1"
            ws.conditional_formatting.add(
                rng, FormulaRule(formula=[f"AND({flag},ROUND(N({m1}{inputs[0]}),0)<>ROUND(N({o1}{inputs[0]}),0))"],
                                 fill=yellow))
            ws.conditional_formatting.add(
                f"{N}{inputs[0]}:{N}{inputs[-1]}",
                FormulaRule(formula=[f'AND({flag},LEN({N}{inputs[0]})=0,'
                                     f'SUMPRODUCT(--(ROUND(${m1}{inputs[0]}:${m12}{inputs[0]},0)<>'
                                     f'ROUND(${o1}{inputs[0]}:${_col(C_ORIG + 11)}{inputs[0]},0)))>0,'
                                     f'ABS({T}{inputs[0]}-{F}{inputs[0]})>={NOTE_MIN},'
                                     f'OR(ABS({F}{inputs[0]})<{DELTA_MIN},ABS({T}{inputs[0]}/{F}{inputs[0]}-1)>{NOTE_LIMIT}))'],
                            fill=orange))
        ws.conditional_formatting.add(
            f"{D}{FIRST}:{D}{last}",
            FormulaRule(formula=[f'AND(ISNUMBER({D}{FIRST}),ABS({D}{FIRST})>{NOTE_LIMIT * 100})'],
                        font=Font(name=FONT, size=9, bold=True, color="9A6100")))
        for c in range(C_FLAG, C_ORIG + 12):
            ws.column_dimensions[_col(c)].hidden = True
        ws.cell(5, C_ORIG, "исходные суммы — не менять")
        ws.protection.sheet = True
        ws.protection.formatColumns = False
        ws.protection.formatRows = False
        ws.protection.autoFilter = False
        ws.protection.sort = False
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = "6:6"
        q = f"'{title}'!"
        S = _col(C_FLAG)
        changed = (f"SUMPRODUCT((ROUND({q}{m1}{FIRST}:{m12}{last},0)<>ROUND({q}{o1}{FIRST}:{o12}{last},0))"
                   f"*({q}{S}{FIRST}:{S}{last}=1))")
        sums.append((title, dept, inflow, outflow, net_row, changed))

    # --- сводка ---
    srows = []
    for title, dept, inflow, outflow, net_row, changed in sums:
        q = f"'{title}'!"
        srows.append(Row([dept,
                          "=" + ("+".join(f"{q}{_col(C_TOTAL)}{x}" for x in inflow) or "0"),
                          "=" + ("+".join(f"{q}{_col(C_TOTAL)}{x}" for x in outflow) or "0"),
                          f"={q}{_col(C_TOTAL)}{net_row}", f"={q}{_col(C_FACT)}{net_row}", None,
                          f"={changed}",
                          None]))
    n = len(srows)
    total = Row(["Итого", *[f"=SUM({_col(c)}{FIRST}:{_col(c)}{FIRST + n - 1})" for c in range(2, 6)], None,
                 f"=SUM(G{FIRST}:G{FIRST + n - 1})", None], level="total")
    summary.table([Col("Подразделение", width=30), Col(f"Поступления {y}", kind="money", width=16),
                   Col(f"Выплаты {y}", kind="money", width=16), Col(f"Чистый поток {y}", kind="money", width=16, total=True),
                   Col(f"Факт {py}", kind="money", width=16), Col("Δ к факту", kind="pct", width=11),
                   Col("Изменено ячеек", kind="int", width=12), Col("Статус", width=18)], srows, total, freeze_cols=1)
    sws = summary.ws
    _detach(sws)
    for i, (title, *_rest) in enumerate(sums):
        r = FIRST + i
        c = sws.cell(r, 1)
        c.hyperlink = f"#'{title}'!B{FIRST}"
        c.font = Font(name=FONT, size=9, bold=True, color="1F5E4E", underline="single")
        sws.cell(r, 6).value = f'=IF(ABS(E{r})<{DELTA_MIN},"",(D{r}/E{r}-1)*100)'
        sws.cell(r, 8).value = f'=IF(G{r}>0,"✓ внесены правки","без изменений")'
    rt = FIRST + n
    sws.cell(rt, 6).value = f'=IF(ABS(E{rt})<{DELTA_MIN},"",(D{rt}/E{rt}-1)*100)'
    sws.cell(rt + 2, 1, "НДС к уплате, кредиты и прочие строки вне P&L — на уровне компании, в шаблон не входят.") \
        .font = Font(name=FONT, size=8, color="8A8A8A")
    sws.cell(rt + 2, 1).alignment = Alignment(wrap_text=False)

    lists = book.wb.create_sheet(LIST_SHEET)
    for i, names in enumerate(list_cols, start=1):
        for j, name in enumerate(names, start=1):
            lists.cell(j, i, name)
    lists.sheet_state = "hidden"
    ms = book.wb.create_sheet(MAP_SHEET)
    ms.cell(1, 1, "version")
    ms.cell(1, 2, v.pk)
    ms.cell(2, 1, TAG)
    for i, (title, dept) in enumerate(mapping, start=3):
        ms.cell(i, 1, title)
        ms.cell(i, 2, dept)
    ms.sheet_state = "hidden"
    return book.save()


def _num(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).replace(" ", "").replace("\u00a0", "").replace(",", ".").strip("() ")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def load(v: BudgetVersion, data: bytes, user: str) -> dict:
    from openpyxl import load_workbook

    from treasury.models.cf_item_model import CFItem

    from ..models import BudgetEdit, CashBudgetCell, Department
    from .budget_cash import dept_plans

    wb = load_workbook(BytesIO(data), data_only=True)
    if MAP_SHEET not in wb.sheetnames or wb[MAP_SHEET].cell(2, 1).value != TAG:
        raise ValueError("Это не шаблон бюджета денег: скачайте его кнопкой «Шаблон Excel» на странице «Деньги»")
    ms = wb[MAP_SHEET]
    if ms.cell(1, 2).value not in (v.pk, str(v.pk)):
        raise ValueError("Шаблон от другого бюджета или сценария — скачайте шаблон этого сценария")
    mapping = {}
    for r in range(3, ms.max_row + 1):
        title, dept = ms.cell(r, 1).value, ms.cell(r, 2).value
        if title and dept and title in wb.sheetnames:
            mapping[title] = dept
    depts = {d.name: d for d in Department.objects.filter(name__in=mapping.values())}
    items = {i.code: i for i in CFItem.objects.filter(is_active=True)}
    plans = dept_plans(v)["plans"]
    changed, edits, skipped, by_dept = 0, [], [], {}
    for title, dname in mapping.items():
        d = depts.get(dname)
        if d is None:
            skipped.append(dname)
            continue
        ws = wb[title]
        got = defaultdict(lambda: [None] * 12)        # статья → суммы по месяцам (знак как ввели)
        notes = {}
        for r in range(FIRST, ws.max_row + 1):
            code = ws.cell(r, C_CODE).value
            code = str(int(code)) if isinstance(code, (int, float)) else str(code or "").strip()
            if not code:
                m = CODE_RE.match(str(ws.cell(r, C_NAME).value or ""))
                code = m.group(1) if m else ""
            if code not in items:
                continue
            for i in range(12):
                x = _num(ws.cell(r, C_M1 + i).value)
                if x is not None:
                    got[code][i] = (got[code][i] or 0.0) + x
            note = str(ws.cell(r, C_NOTE).value or "").strip()
            if note:
                notes[code] = note[:300]
        now_plan = plans.get(dname, {})
        n_dept = 0
        for code, months in got.items():
            it = items[code]
            now = now_plan.get(code, [0.0] * 12)
            for i, val in enumerate(months):
                if val is None:
                    continue
                signed = -val if it.direction == 2 else val
                if abs(signed - now[i]) <= 1:
                    continue
                old = CashBudgetCell.objects.filter(version=v, department=d, cf_item=it, month=i + 1).first()
                CashBudgetCell.objects.update_or_create(
                    version=v, department=d, cf_item=it, month=i + 1,
                    defaults={"amount": round(signed, 2), "note": notes.get(code, "")})
                edits.append(BudgetEdit(version=v, kind="CASH", user=user[:150], department=dname, code=code,
                                        label=it.name, month=i + 1,
                                        old={"amount": float(old.amount) if old else None},
                                        new={"amount": round(signed, 2)}))
                n_dept += 1
        for code, note in notes.items():           # комментарий без изменения суммы — к уже ручным ячейкам
            CashBudgetCell.objects.filter(version=v, department=d, cf_item__code=code).exclude(note=note) \
                .update(note=note)
        by_dept[dname] = n_dept
        changed += n_dept
    BudgetEdit.objects.bulk_create(edits, batch_size=500)
    return {"changed": changed, "by_dept": by_dept, "skipped": skipped}
