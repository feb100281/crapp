"""
Бюджет P&L в Excel для подразделений — с НДС или без (выбирается при скачивании).

Книга: «Как заполнять» → «Сводка» → лист на каждое подразделение.
Лист: разделы P&L → статьи × месяцы, колонка «НДС» (ставка или «без НДС»), факт прошлого года,
итог, отклонение к факту, комментарий. Внизу разделов — строки «+ статья» со списком.
В режиме «с НДС» суммы показаны с НДС по статьям, где он есть; при загрузке делятся на ставку месяца.
В базу всё ложится без НДС, как в P&L.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from io import BytesIO

from django.db.models import Q, Sum

from ..models import BudgetVersion, Department
from ..models_budget import BudgetCell, BudgetLine, BudgetValue

MONTHS = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"]
MAP_SHEET = "_подразделения"
LIST_SHEET = "_статьи"
TAG = "pl-dept"
FIRST = 7
LAYOUT = "v3"
C_CODE, C_NAME, C_VAT, C_PCT, C_FROM, C_FACT = 1, 2, 3, 4, 5, 6
C_M1, C_TOTAL, C_DELTA, C_NOTE = 7, 19, 20, 21
# скрыто: признак строки (1 — ввод, 2 — формула от другой статьи), исходные суммы, делитель НДС,
# знак в результате, суммы с учётом роста %, исходный процент формулы
C_FLAG, C_ORIG, C_DIV, C_SIGN, C_EFF, C_OPCT = 22, 23, 35, 36, 37, 49
SPARE = 2
NOTE_LIMIT = 20            # %, отклонение от факта, после которого нужен комментарий
NOTE_MIN = 50_000
DELTA_MIN = 10_000
NO_VAT = "без НДС"
CALC = ("2501", "2503")
# техническая статья показывается внутри основной; при загрузке сумма делится в прежней пропорции
MERGE = {"2201004": "2201001"}         # оценка себестоимости без прихода → стоимость закупки     # курсовые и амортизация капвложений — считаются сами, в шаблон не входят
REVENUE = 21
CODE_RE = re.compile(r"^\s*(\d{4,})")
SECTION_NAMES = {21: "ВЫРУЧКА", 22: "ПРЯМЫЕ РАСХОДЫ", 23: "OVERHEADS", 24: "SG&A",
                 25: "ПРОЧИЕ ДОХОДЫ И РАСХОДЫ", 26: "ФИНАНСОВЫЕ ДОХОДЫ И РАСХОДЫ"}


def _detach(ws) -> None:
    """У ячеек из Book общий объект стиля — свой экземпляр, чтобы правка одной не меняла другие."""
    from copy import copy

    for row in ws.iter_rows():
        for cell in row:
            cell._style = copy(cell._style)


def _col(i: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(i)


def _rate_label(rate: float) -> str:
    return f"{rate:g}%"


def _rates(v: BudgetVersion) -> list[float]:
    from .vat import rate_on

    return [rate_on(date(v.year, m, 1)) for m in range(1, 13)]


def depts(v: BudgetVersion) -> list[str]:
    return list(Department.objects.filter(pk__in=BudgetLine.objects.filter(version=v).values("department"))
                .filter(Q(closed_on=None) | Q(closed_on__gte=date(v.year, 1, 1)))
                .order_by("sort", "name").values_list("name", flat=True))


def _fact(year: int, flags: dict | None) -> dict[tuple, float]:
    """Факт P&L по (подразделение, счёт) за год, расходы — плюсом.
    С НДС — по тем же признакам статей и ставке месяца, что и план (в факте НДС учтён не везде)."""
    from ..models import PLLine
    from .vat import rate_on

    k = [1 + rate_on(date(year, m, 1)) / 100 for m in range(1, 13)]
    out = defaultdict(float)
    for d, code, sec, m, amount in (PLLine.objects.filter(year=year).exclude(source="ALLOC")
                                    .values_list("department", "account_code", "section", "month")
                                    .annotate(a=Sum("amount"))):
        amount = (amount or 0.0) * (k[m - 1] if flags and flags.get(code) else 1)
        out[(d, code)] += amount if sec == REVENUE else -amount
    return out


def template(v: BudgetVersion, vat: bool = True, only: str | None = None) -> bytes:
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Border, Font, PatternFill, Protection, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    from core.reports.xlsx import FONT, Book, Col, Row
    from gl.models import GLAccount

    from .budget_cash import vat_flags
    from .budget_io import _sheet_name

    y, py = v.year, v.year - 1
    names = [d for d in depts(v) if not only or d == only]
    accs = sorted({ln.account for ln in BudgetLine.objects.filter(version=v).select_related("account__parent")
                   if not ln.account.code.startswith(CALC) and ln.account.code not in MERGE}, key=lambda a: a.code)
    leaf = [a for a in GLAccount.objects.filter(section__in=SECTION_NAMES, children__isnull=True).order_by("code")
            if not a.code.startswith(CALC) and a.code not in MERGE]
    for src, dst in MERGE.items():                 # основная статья должна быть на листе
        acc = GLAccount.objects.filter(code=dst).select_related("parent").first()
        if acc and acc not in accs and BudgetLine.objects.filter(version=v, account__code=src).exists():
            accs = sorted([*accs, acc], key=lambda a: a.code)
    by_code = {a.code: a for a in [*leaf, *accs]}
    flags = vat_flags(v, [*by_code, *MERGE])
    rates = _rates(v)
    rate = rates[0]
    k = [1 + r / 100 for r in rates]

    cur = defaultdict(float)                     # (отдел, код, месяц) → без НДС, расходы — плюсом
    secs = {a.code: a.section for a in by_code.values()}
    for d, code, m, s in (BudgetValue.objects.filter(version=v, source="PLAN")
                          .values_list("department", "account_code", "month").annotate(s=Sum("amount"))):
        cur[(d, code, m)] += (s or 0) * (1 if secs.get(code) == REVENUE else -1)
    fact = _fact(py, flags if vat else None)
    for src, dst in MERGE.items():
        for key in [x for x in cur if x[1] == src]:
            cur[(key[0], dst, key[2])] += cur.pop(key)
        for key in [x for x in fact if x[1] == src]:
            fact[(key[0], dst)] += fact.pop(key)
    notes = {(ln.department.name, ln.account.code): ln.note
             for ln in BudgetLine.objects.filter(version=v).exclude(note="").select_related("department", "account")}

    mode = "с НДС" if vat else "без НДС"
    book = Book(f"Бюджет P&L {y} · {v.name}", subtitle=f"Шаблон для подразделений · суммы {mode}",
                params=f"₽ {mode} · расходы — положительными числами", toc=False)

    howto = book.sheet("Как заполнять", f"Бюджет P&L {y} — как заполнять",
                       description=f"Суммы в этом файле — {mode.upper()}.")
    vat_note = (f"Суммы — с НДС, как в счетах и договорах. Колонка «НДС» показывает, есть ли он в статье "
                f"({_rate_label(rate)} или «{NO_VAT}»). Если у вас иначе (например, арендодатель без НДС) — "
                "поменяйте в своей строке, программа пересчитает."
                if vat else "Суммы — без НДС, как в P&L.")
    steps = [
        ("1", "Откройте лист своего подразделения", "Ссылки — на листе «Сводка». Цифры уже стоят — это текущий бюджет."),
        ("2", "Поправьте суммы по месяцам", "Белые ячейки — для ввода. Расходы — положительными числами, без минусов "
                                          "и скобок. 0 — статьи не будет."),
        ("3", "НДС", vat_note),
        ("4", "Сверьтесь с фактом прошлого года", f"Серая колонка «Факт {py}» — сколько было по статье ({mode}). "
                                                 "«Δ к факту» — отклонение в процентах."),
        ("5", "Поясните крупные отклонения", f"Если вы изменили статью и она отличается от факта больше чем на "
                                            f"{NOTE_LIMIT}% и {NOTE_MIN:,} ₽ — ячейка комментария станет оранжевой: "
                                            "напишите коротко почему.".replace(",", " ")),
        ("6", "Рост в процентах", "Колонка «%» — рост статьи, например 10 = +10% (аренда, индексация). "
                                 "«с мес.» — с какого месяца, пусто — с января. Суммы месяцев пересчитаются сами. "
                                 "Если в месяц вписать своё число, рост к нему уже не применяется."),
        ("7", "Себестоимость, взносы и т.п. считаются сами", "Серые курсивные суммы — формулы: себестоимость — "
                                                           "процент от выручки, взносы — от зарплаты. Процент "
                                                           "в колонке «%» можно поменять (например, распродажа) — "
                                                           "суммы и результат пересчитаются."),
        ("8", "Нужной статьи нет?", "Внизу каждого раздела — строки «+ выберите статью»: выберите из списка и "
                                   "впишите суммы."),
        ("9", "Отправьте файл обратно", "Не переименовывайте и не удаляйте листы. Изменённое подсвечено жёлтым."),
    ]
    howto.table([Col("Шаг", width=6), Col("Что сделать", width=38, wrap=True), Col("Подробно", width=96, wrap=True)],
                [Row(list(s)) for s in steps], freeze_cols=0)
    _detach(howto.ws)
    r = FIRST + len(steps) + 1
    howto.ws.cell(r, 2, "Цвета").font = Font(name=FONT, bold=True, size=10)
    for i, (name, what, color) in enumerate([("Белая", "сюда вводить", "FFFFFF"),
                                             ("Жёлтая", "вы изменили сумму", "FFF1B8"),
                                             ("Оранжевая", "нужен комментарий", "FBD9B5"),
                                             ("Серая", "факт прошлого года", "F1F1F1")], start=1):
        c = howto.ws.cell(r + i, 2, name)
        c.fill = PatternFill("solid", start_color=color, end_color=color)
        c.border = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
        c.font = Font(name=FONT, size=9)
        howto.ws.cell(r + i, 3, what).font = Font(name=FONT, size=9, color="4A4A4A")

    summary = book.sheet("Сводка", f"Бюджет P&L {y} — сводка по подразделениям ({mode})",
                         description="Считается формулами из листов подразделений.")

    list_ref, list_cols = {}, []
    for i, sec in enumerate(SECTION_NAMES, start=1):
        items = [f"{a.code} {a.name}" for a in leaf if a.section == sec]
        list_cols.append(items)
        list_ref[sec] = f"'{LIST_SHEET}'!${_col(i)}$1:${_col(i)}${max(len(items), 1)}"
    vat_ref = f"'{LIST_SHEET}'!${_col(len(SECTION_NAMES) + 1)}$1:${_col(len(SECTION_NAMES) + 1)}$2"
    month_ref = f"'{LIST_SHEET}'!${_col(len(SECTION_NAMES) + 2)}$1:${_col(len(SECTION_NAMES) + 2)}$12"

    cols = [Col("Код", kind="code", width=9), Col("Статья P&L", width=42),
            Col("НДС", width=9), Col("%", kind="pct", width=8), Col("с мес.", width=12),
            Col(f"Факт {py}", kind="money", width=13),
            *[Col(m, kind="money", width=11) for m in MONTHS],
            Col(f"Итого {y}", kind="money", width=14, total=True), Col("Δ к факту", kind="pct", width=10),
            Col("Комментарий", width=40, wrap=True)]
    yellow = PatternFill("solid", start_color="FFF1B8", end_color="FFF1B8")
    orange = PatternFill("solid", start_color="FBD9B5", end_color="FBD9B5")
    grey = PatternFill("solid", start_color="F1F1F1", end_color="F1F1F1")
    white = PatternFill("solid", start_color="FFFFFF", end_color="FFFFFF")
    box = Border(*(Side(style="thin", color="C9D6D0"),) * 4)
    unlocked = Protection(locked=False)
    used, mapping, sums = {"как заполнять", "сводка"}, [], []
    from .seed import COMPANY

    lines = {(ln.department.name, ln.account.code): ln
             for ln in BudgetLine.objects.filter(version=v).select_related("department", "account", "ref_account")}
    manual = set(BudgetCell.objects.filter(version=v).values_list("department__name", "account__code"))
    calc_font = Font(name=FONT, size=9, italic=True, color="5F6368")

    def calc_ref(dept, code):
        """Строка считается от другой: себестоимость от выручки, взносы от зарплаты и т.п."""
        ln = lines.get((dept, code))
        if not ln or dept == COMPANY or (dept, code) in manual:
            return None
        if ln.method == "PCT_REV":
            return "rev"
        if ln.method == "PCT_COGS":
            return "cogs"
        if ln.method == "PCT_ACC":
            return ln.ref_account.code if ln.ref_account else ("2401001" if code == "2401002" else None)
        return None

    for dept in names:
        disp = {}
        def shown(code):
            return (abs(fact.get((dept, code), 0)) >= 1
                    or any(abs(cur[(dept, code, m)]) >= 1 for m in range(1, 13)))

        rows, kinds = [], []
        for sec, title in SECTION_NAMES.items():
            sec_accs = [a for a in accs if a.section == sec and shown(a.code)]
            if not sec_accs and sec not in (21, 22, 23, 24):
                continue
            rows.append(Row(["", title], level="band"))
            kinds.append(("sec", sec))
            last_parent = None
            own = {a.code for a in sec_accs}
            for a in sec_accs:
                parent = a.parent if a.parent_id and a.parent.section == sec else None
                if parent and parent.code in own:          # у самого счёта-родителя есть строка — без шапки
                    parent = None
                if parent and parent != last_parent:
                    rows.append(Row([parent.code, parent.name], level=2))
                    kinds.append(("head", parent.code))
                last_parent = parent
                g = vat and flags.get(a.code, False)
                vals = [cur[(dept, a.code, m)] * (k[m - 1] if g else 1) for m in range(1, 13)]
                rows.append(Row([a.code, a.name, _rate_label(rate) if flags.get(a.code) else NO_VAT, None, None,
                                 round(fact.get((dept, a.code), 0)) or None,
                                 *[round(x) or None for x in vals], None, None,
                                 notes.get((dept, a.code), "")], indent=2 if parent else 0))
                disp[a.code] = vals
                kinds.append(("item", sec, parent.code if parent else "", calc_ref(dept, a.code), a.code))
            for _ in range(SPARE):
                rows.append(Row(["", "+ выберите статью…", _rate_label(rate) if vat else NO_VAT]))
                kinds.append(("spare", sec))
        rows.append(Row(["", "РЕЗУЛЬТАТ ПОДРАЗДЕЛЕНИЯ без НДС (до распределения общих)"], level="total"))
        kinds.append(("net",))

        title = _sheet_name(dept, used)
        mapping.append((title, dept))
        sh = book.sheet(title, f"{dept} — бюджет P&L {y}, {mode}",
                        description="Белые ячейки — для ввода, расходы положительными числами. "
                                    "Жёлтым подсвечено то, что вы изменили.")
        last = sh.table(cols, rows, freeze_cols=6)
        ws = sh.ws
        _detach(ws)

        sec_rows, members, cur_sec = {}, defaultdict(list), None
        heads, cur_head = {}, None
        for i, kd in enumerate(kinds):
            r = FIRST + i
            if kd[0] == "sec":
                cur_sec = r
                sec_rows[r] = kd[1]
            elif kd[0] == "head":
                cur_head = r
                heads[r] = []
            elif kd[0] in ("item", "spare"):
                members[cur_sec].append(r)
                if kd[0] == "item" and kd[2]:
                    heads[cur_head].append(r)
        net_row = FIRST + len(rows) - 1

        def agg(c, src):
            """Итоговая строка: месяцы — из сумм с учётом роста, факт и итог — как есть."""
            if not src:
                return None
            L = _col(C_EFF + c - C_M1) if C_M1 <= c < C_M1 + 12 else _col(c)
            return "=" + "+".join(f"{L}{x}" for x in src)

        sum_cols = (C_FACT, *range(C_M1, C_M1 + 12), C_TOTAL)
        for r in sec_rows:
            for c in sum_cols:
                ws.cell(r, c).value = agg(c, members[r])
        for r, src in heads.items():
            for c in sum_cols:
                ws.cell(r, c).value = agg(c, src)
        # результат — всегда без НДС: строка делится на свою ставку (колонка «НДС» может быть исправлена)
        G, H, C3 = _col(C_DIV), _col(C_SIGN), _col(C_VAT)
        for i, kd in enumerate(kinds):
            r = FIRST + i
            if kd[0] in ("item", "spare"):
                ws.cell(r, C_DIV).value = (f'=IF(OR({C3}{r}="{NO_VAT}",{C3}{r}=""),1,1+{rate / 100})'
                                           if vat else 1)
                ws.cell(r, C_SIGN).value = 1 if kd[1] == REVENUE else -1
            elif r < net_row:                              # шапки — не в результат
                ws.cell(r, C_DIV).value, ws.cell(r, C_SIGN).value = 1, 0
        a, b = FIRST, net_row - 1
        for c in sum_cols:
            L = _col(C_EFF + c - C_M1) if C_M1 <= c < C_M1 + 12 else _col(c)
            ws.cell(net_row, c).value = f"=SUMPRODUCT({L}{a}:{L}{b}/{G}{a}:{G}{b}*{H}{a}:{H}{b})"

        m1, m12 = _col(C_M1), _col(C_M1 + 11)
        # строки-формулы: ссылки и доля по месяцам из текущего плана
        row_of = {kd[4]: FIRST + i for i, kd in enumerate(kinds) if kd[0] == "item"}
        rev_codes = [kd[4] for kd in kinds if kd[0] == "item" and kd[1] == REVENUE]
        cogs_codes = [c for c in row_of if c.startswith("2201")]
        calc = {}                                   # строка → (ссылки, доли по месяцам, подпись)
        for i, kd in enumerate(kinds):
            if kd[0] != "item" or not kd[3]:
                continue
            r, code, ref = FIRST + i, kd[4], kd[3]
            src = rev_codes if ref == "rev" else cogs_codes if ref == "cogs" else [ref] if ref in row_of else []
            src = [c for c in src if c != code]
            if not src:
                continue
            base = [sum(disp[c][m] for c in src) for m in range(12)]
            tot_t, tot_b = sum(disp[code]), sum(base)
            if abs(tot_b) < 1:
                continue
            annual = tot_t / tot_b
            shares = [disp[code][m] / base[m] if abs(base[m]) >= 1 else annual for m in range(12)]
            what = ("выручки" if ref == "rev" else "с/с товаров" if ref == "cogs"
                    else ("зарплаты" if ref == "2401001" else by_code[ref].name[:14] if ref in by_code else ref))
            calc[r] = ([row_of[c] for c in src], shares, f"% от {what}", annual)

        F, T, D, N, S = _col(C_FACT), _col(C_TOTAL), _col(C_DELTA), _col(C_NOTE), _col(C_FLAG)
        P_, E_, OP = _col(C_PCT), _col(C_FROM), _col(C_OPCT)
        o1, o12 = _col(C_ORIG), _col(C_ORIG + 11)
        e1, e12 = _col(C_EFF), _col(C_EFF + 11)
        inputs, calcs = [], []
        for i, kd in enumerate(kinds):
            r = FIRST + i
            delta = f'=IF(ABS({F}{r})<{DELTA_MIN},"",({T}{r}/{F}{r}-1)*100)'
            if r in calc:
                refs, shares, label, annual = calc[r]
                ws.cell(r, C_FLAG).value = 2
                pct = ws.cell(r, C_PCT)
                pct.value = round(annual * 100, 2)
                pct.fill, pct.border, pct.protection = white, box, unlocked
                ws.cell(r, C_OPCT).value = round(annual * 100, 2)
                for m in range(12):
                    L = _col(C_EFF + m)
                    cell = ws.cell(r, C_M1 + m)
                    cell.value = (f"=({'+'.join(f'{L}{x}' for x in refs)})*{shares[m]:.10f}"
                                  f"*N({P_}{r})/{OP}{r}")
                    cell.font = calc_font
                    ws.cell(r, C_EFF + m).value = f"={_col(C_M1 + m)}{r}"
                ws.cell(r, C_TOTAL).value = f"=SUM({m1}{r}:{m12}{r})"
                ws.cell(r, C_DELTA).value = delta
                ws.cell(r, C_FROM).value = label
                ws.cell(r, C_FROM).font = calc_font
                note = ws.cell(r, C_NOTE)
                note.fill, note.border, note.protection = white, box, unlocked
                ws.cell(r, C_NAME).font = Font(name=FONT, size=9, color="3C4043")
                ws.cell(r, C_FACT).fill = grey
                calcs.append(r)
                continue
            if kd[0] in ("item", "spare"):
                inputs.append(r)
                ws.cell(r, C_FLAG).value = 1
                # месяц = исходная сумма × рост «%» с месяца «с мес.»; вписанное число заменяет формулу
                for m in range(12):
                    c = C_M1 + m
                    cell = ws.cell(r, c)
                    ws.cell(r, C_ORIG + m).value = cell.value
                    O = _col(C_ORIG + m)
                    cell.value = (f"=ROUND(N({O}{r})*(1+N({P_}{r})/100*"
                                  f"({m + 1}>=IFERROR(MATCH({E_}{r},{month_ref},0),1))),0)")
                    cell.fill, cell.border, cell.protection = white, box, unlocked
                    ws.cell(r, C_EFF + m).value = f"={_col(c)}{r}"
                ws.cell(r, C_TOTAL).value = f"=SUM({m1}{r}:{m12}{r})"
                ws.cell(r, C_DELTA).value = delta
                for c in (C_NOTE, C_VAT, C_PCT, C_FROM):
                    cell = ws.cell(r, c)
                    cell.fill, cell.border, cell.protection = white, box, unlocked
                ws.cell(r, C_FACT).fill = grey
            if kd[0] == "spare":
                cell = ws.cell(r, C_NAME)
                cell.fill, cell.border, cell.protection = white, box, unlocked
                cell.font = Font(name=FONT, size=9, italic=True, color="1F5E4E")
                dv = DataValidation(type="list", formula1=list_ref[kd[1]], allow_blank=True,
                                    showErrorMessage=True, errorTitle="Статья P&L", error="Выберите статью из списка")
                ws.add_data_validation(dv)
                dv.add(cell)
            if kd[0] == "item":
                ws.cell(r, C_NAME).font = Font(name=FONT, size=9, color="3C4043")
            if kd[0] in ("sec", "net", "head"):
                ws.cell(r, C_DELTA).value = delta
        if inputs:
            a, b = inputs[0], inputs[-1]
            vdv = DataValidation(type="list", formula1=vat_ref, allow_blank=False, showErrorMessage=True,
                                 errorTitle="НДС", error=f"Выберите {_rate_label(rate)} или «{NO_VAT}»")
            ws.add_data_validation(vdv)
            vdv.add(f"{_col(C_VAT)}{a}:{_col(C_VAT)}{b}")
            fdv = DataValidation(type="list", formula1=month_ref, allow_blank=True, showErrorMessage=True,
                                 errorTitle="С месяца", error="Выберите месяц из списка")
            ws.add_data_validation(fdv)
            fdv.add(f"{E_}{a}:{E_}{b}")
            num = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="-1E+12", allow_blank=True,
                                 showErrorMessage=True, errorTitle="Сумма",
                                 error="Введите сумму числом. Расходы — положительными, без скобок.")
            ws.add_data_validation(num)
            num.add(f"{m1}{a}:{m12}{b}")
            ws.conditional_formatting.add(
                f"{m1}{a}:{m12}{b}",
                FormulaRule(formula=[f"AND(${S}{a}=1,ROUND(N({m1}{a}),0)<>ROUND(N({o1}{a}),0))"], fill=yellow))
        rows_in = sorted(inputs + calcs)
        if rows_in:
            a, b = rows_in[0], rows_in[-1]
            pdv = DataValidation(type="decimal", operator="between", formula1="-100", formula2="1000",
                                 allow_blank=True, showErrorMessage=True, errorTitle="Процент",
                                 error="Введите процент числом, например 10 или -5")
            ws.add_data_validation(pdv)
            pdv.add(f"{P_}{a}:{P_}{b}")
            pct_changed = (f"OR(AND(${S}{a}=1,N(${P_}{a})<>0),"
                           f"AND(${S}{a}=2,ROUND(N(${P_}{a}),2)<>ROUND(N(${OP}{a}),2)))")
            ws.conditional_formatting.add(f"{P_}{a}:{P_}{b}", FormulaRule(formula=[pct_changed], fill=yellow))
            row_changed = (f"OR({pct_changed},AND(${S}{a}=1,"
                           f"SUMPRODUCT(--(ROUND(${m1}{a}:${m12}{a},0)<>ROUND(${o1}{a}:${o12}{a},0)))>0))")
            ws.conditional_formatting.add(
                f"{N}{a}:{N}{b}",
                FormulaRule(formula=[f"AND(OR(${S}{a}=1,${S}{a}=2),LEN({N}{a})=0,"
                                     f"ABS({T}{a}-{F}{a})>={NOTE_MIN},{row_changed},"
                                     f"OR(ABS({F}{a})<{DELTA_MIN},ABS({T}{a}/{F}{a}-1)*100>{NOTE_LIMIT}))"],
                            fill=orange))
        ws.conditional_formatting.add(
            f"{D}{FIRST}:{D}{last}",
            FormulaRule(formula=[f"AND(ISNUMBER({D}{FIRST}),ABS({D}{FIRST})>{NOTE_LIMIT})"],
                        font=Font(name=FONT, size=9, bold=True, color="9A6100")))
        for c in range(C_FLAG, C_OPCT + 1):
            ws.column_dimensions[_col(c)].hidden = True
        ws.protection.sheet = True
        ws.protection.formatColumns = False
        ws.protection.formatRows = False
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = "6:6"
        q = f"'{title}'!"
        rng = lambda c: f"{q}{c}{FIRST}:{c}{last}"  # noqa: E731
        changed = (f"SUMPRODUCT((ROUND({q}{m1}{FIRST}:{m12}{last},0)<>ROUND({q}{o1}{FIRST}:{o12}{last},0))"
                   f"*({rng(S)}=1))"
                   f"+SUMPRODUCT(({rng(S)}=2)*(ROUND({rng(P_)},2)<>ROUND({rng(OP)},2)))")
        rev = [r for r, s in sec_rows.items() if s == REVENUE]
        sums.append((title, dept, rev, net_row, changed))

    srows = []
    for title, dept, rev, net_row, changed in sums:
        q = f"'{title}'!"
        srows.append(Row([dept, "=" + ("+".join(f"{q}{_col(C_TOTAL)}{x}" for x in rev) or "0"),
                          f"={q}{_col(C_TOTAL)}{net_row}", f"={q}{_col(C_FACT)}{net_row}", None,
                          f"={changed}", None]))
    n = len(srows)
    total = Row(["Итого", *[f"=SUM({_col(c)}{FIRST}:{_col(c)}{FIRST + n - 1})" for c in (2, 3, 4)], None,
                 f"=SUM(F{FIRST}:F{FIRST + n - 1})", None], level="total")
    summary.table([Col("Подразделение", width=30), Col(f"Выручка {y}", kind="money", width=16),
                   Col(f"Результат {y}", kind="money", width=16, total=True),
                   Col(f"Результат {py}", kind="money", width=16), Col("Δ к факту", kind="pct", width=11),
                   Col("Изменено ячеек", kind="int", width=12), Col("Статус", width=18)], srows, total, freeze_cols=1)
    sws = summary.ws
    _detach(sws)
    for i, (title, *_rest) in enumerate(sums):
        r = FIRST + i
        c = sws.cell(r, 1)
        c.hyperlink = f"#'{title}'!B{FIRST}"
        c.font = Font(name=FONT, size=9, bold=True, color="1F5E4E", underline="single")
        sws.cell(r, 5).value = f'=IF(ABS(D{r})<{DELTA_MIN},"",(C{r}/D{r}-1)*100)'
        sws.cell(r, 7).value = f'=IF(F{r}>0,"✓ внесены правки","без изменений")'
    rt = FIRST + n
    sws.cell(rt, 5).value = f'=IF(ABS(D{rt})<{DELTA_MIN},"",(C{rt}/D{rt}-1)*100)'
    sws.cell(rt + 2, 1, "Результат — до распределения общих расходов, амортизации капвложений и налога на прибыль.") \
        .font = Font(name=FONT, size=8, color="8A8A8A")

    lists = book.wb.create_sheet(LIST_SHEET)
    for i, items in enumerate(list_cols, start=1):
        for j, name in enumerate(items, start=1):
            lists.cell(j, i, name)
    lists.cell(1, len(SECTION_NAMES) + 1, _rate_label(rate))
    lists.cell(2, len(SECTION_NAMES) + 1, NO_VAT)
    for i, m in enumerate(MONTHS, start=1):
        lists.cell(i, len(SECTION_NAMES) + 2, m)
    lists.sheet_state = "hidden"
    ms = book.wb.create_sheet(MAP_SHEET)
    ms.cell(1, 1, "version")
    ms.cell(1, 2, v.pk)
    ms.cell(2, 1, TAG)
    ms.cell(2, 2, "vat" if vat else "net")
    ms.cell(2, 3, LAYOUT)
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
    try:
        return float(s) if s else None
    except ValueError:
        return None


def is_template(wb) -> bool:
    return MAP_SHEET in wb.sheetnames and wb[MAP_SHEET].cell(2, 1).value == TAG


def load(v: BudgetVersion, wb, user: str) -> dict:
    from gl.models import GLAccount

    from ..models import BudgetEdit

    ms = wb[MAP_SHEET]
    if ms.cell(1, 2).value not in (v.pk, str(v.pk)):
        raise ValueError("Шаблон от другого бюджета или сценария — скачайте шаблон этого сценария")
    if ms.cell(2, 3).value != LAYOUT:
        raise ValueError("Шаблон старого вида — скачайте шаблон заново кнопкой «Шаблон Excel»")
    vat = ms.cell(2, 2).value == "vat"
    lines = {(ln.department.name, ln.account.code): ln
             for ln in BudgetLine.objects.filter(version=v).select_related("department", "account", "ref_account")}
    pct_edits = []                                    # (отдел, счёт, новый % в шаблоне, исходный %)
    mapping = {ms.cell(r, 1).value: ms.cell(r, 2).value for r in range(3, ms.max_row + 1)
               if ms.cell(r, 1).value in wb.sheetnames and ms.cell(r, 2).value}
    dmap = {d.name: d for d in Department.objects.filter(name__in=mapping.values())}
    accs = {a.code: a for a in GLAccount.objects.filter(section__in=SECTION_NAMES, children__isnull=True)}
    k = [1 + r / 100 for r in _rates(v)]
    cur = defaultdict(float)
    for d, code, m, s in (BudgetValue.objects.filter(version=v, source="PLAN")
                          .values_list("department", "account_code", "month").annotate(s=Sum("amount"))):
        cur[(d, code, m)] += s or 0
    changed, by_dept, edits = 0, {}, []
    for title, dname in mapping.items():
        dept = dmap.get(dname)
        if dept is None:
            continue
        ws = wb[title]
        got = defaultdict(lambda: [None] * 12)
        notes = {}
        for r in range(FIRST, ws.max_row + 1):
            flag = ws.cell(r, C_FLAG).value
            if flag == 2:                                  # формула от другой статьи — меняется только %
                code = str(int(ws.cell(r, C_CODE).value or 0))
                new, old = _num(ws.cell(r, C_PCT).value), _num(ws.cell(r, C_OPCT).value)
                if new is not None and old and abs(new - old) >= 0.005:
                    pct_edits.append((dname, code, new, old))
                note = str(ws.cell(r, C_NOTE).value or "").strip()
                if note:
                    notes[code] = note[:300]
                continue
            if flag != 1:                                  # шапки разделов и статей — формулы
                continue
            code = ws.cell(r, C_CODE).value
            code = str(int(code)) if isinstance(code, (int, float)) else str(code or "").strip()
            if not code:
                m = CODE_RE.match(str(ws.cell(r, C_NAME).value or ""))
                code = m.group(1) if m else ""
            if code not in accs:
                continue
            with_vat = vat and str(ws.cell(r, C_VAT).value or "").strip() not in ("", NO_VAT)
            for i in range(12):                        # в месяцах уже с ростом «%» (формула шаблона)
                x = _num(ws.cell(r, C_M1 + i).value)
                if x is not None:
                    got[code][i] = (got[code][i] or 0.0) + (x / k[i] if with_vat else x)
            note = str(ws.cell(r, C_NOTE).value or "").strip()
            if note:
                notes[code] = note[:300]
        want = defaultdict(lambda: [None] * 12)        # счёт → месяц → сумма со знаком базы
        parts = defaultdict(list)
        for src, dst in MERGE.items():
            parts[dst].append(src)
        for code, months in got.items():
            sign = 1 if accs[code].section == REVENUE else -1
            for i, val in enumerate(months):
                if val is None:
                    continue
                group = [code, *[c for c in parts.get(code, []) if c in accs]]
                now = [cur[(dname, c, i + 1)] for c in group]
                total = sum(now)
                if abs(sign * val - total) <= 1:
                    continue
                for c, x in zip(group, now):
                    share = x / total if total else (1.0 if c == code else 0.0)
                    want[c][i] = sign * val * share
        n = 0
        for code, months in want.items():
            acc = accs[code]
            for i, signed in enumerate(months):
                if signed is None or abs(signed - cur[(dname, code, i + 1)]) <= 1:
                    continue
                old = BudgetCell.objects.filter(version=v, department=dept, account=acc, month=i + 1).first()
                BudgetCell.objects.update_or_create(version=v, department=dept, account=acc, month=i + 1,
                                                    defaults={"amount": round(signed, 2)})
                edits.append(BudgetEdit(version=v, kind="CELL", user=user[:150], department=dname, code=code,
                                        label=acc.name, month=i + 1,
                                        old={"amount": float(old.amount) if old else None},
                                        new={"amount": round(signed, 2)}))
                n += 1
        for code, note in notes.items():
            BudgetLine.objects.filter(version=v, department=dept, account__code=code).exclude(note=note) \
                .update(note=note)
        by_dept[dname] = n
        changed += n
    # новые проценты формул → правило строки (доля в той же пропорции, что в шаблоне)
    for dname, code, new, old in pct_edits:
        group = [code, *[s for s, d in MERGE.items() if d == code]]
        touched = []
        for c in group:
            ln = lines.get((dname, c))
            if not ln or ln.method not in ("PCT_REV", "PCT_COGS", "PCT_ACC"):
                continue
            before = _line_snapshot(ln)
            cur_pct = _line_share(ln, cur, dname)
            if cur_pct is None:
                continue
            ln.pct = round(cur_pct * new / old, 3)
            ln.save(update_fields=["pct"])
            touched.append((ln, before))
        for ln, before in touched:
            edits.append(BudgetEdit(version=v, kind="RULE", user=user[:150], department=dname, code=ln.account.code,
                                    label=f"{ln.account.name}: {old:.1f}% → {new:.1f}% (из шаблона)",
                                    old={"lines": {dname: before}}, new={"lines": {dname: _line_snapshot(ln)}}))
            changed += 1
            by_dept[dname] = by_dept.get(dname, 0) + 1
    BudgetEdit.objects.bulk_create(edits, batch_size=500)
    return {"changed": changed, "sheets": len(by_dept), "by_dept": by_dept, "vat": vat}


def _line_snapshot(ln) -> dict:
    fields = ["method", "pct", "amount", "from_month", "area", "ramp", "note"]
    d = {f: (str(getattr(ln, f)) if getattr(ln, f) is not None else None) for f in fields}
    d["ref_account"] = ln.ref_account.code if ln.ref_account_id else None
    d["chip"] = ln.chip
    return d


def _line_share(ln, cur, dname) -> float | None:
    """Текущая доля строки в % от своей основы — по плану (без НДС)."""
    if ln.pct is not None:
        return float(ln.pct)
    code = ln.account.code
    own = abs(sum(cur[(dname, code, m)] for m in range(1, 13)))
    if ln.method == "PCT_REV":
        base = sum(x for (d, c, m), x in cur.items() if d == dname and c[:2] == "21")
    elif ln.method == "PCT_COGS":
        base = abs(sum(x for (d, c, m), x in cur.items() if d == dname and c.startswith("2201")))
    else:
        ref = ln.ref_account.code if ln.ref_account else ("2401001" if code == "2401002" else None)
        base = abs(sum(cur[(dname, ref, m)] for m in range(1, 13))) if ref else 0
    return own / base * 100 if base else None
