"""
Сборка витрины P&L (таблица pl_plline) — целиком заново.

Откуда что берётся (суммы без НДС; + доход, − расход):

    Выручка             продажи 1С: выручка / (1 + НДС на дату)
                          товары → 2101, услуги (вид «Услуги») → 2103,
                          товары комитентов → 2102 только наша комиссия
                          (выручка без НДС − себестоимость)
    Себестоимость       продажи 1С, тремя строками: 2201.1 закупка,
                          2201.2 доп. расходы и отклонения, 2201.3 расходы на продажу
                        нет себестоимости у товара → 2201.4 «оценка»:
                          цена последнего прихода по штрихкоду (без НДС + пошлина),
                          иначе доля себестоимости в выручке по группе номенклатуры
    Посредники          продажи × % из справочника «Посредники» → 2204
    Зарплата и взносы   ведомости → 2401.1 и 2401.2, подразделение — из «Сотрудников»
    Остальное           ДДС (банк и касса) по привязке статей: «В P&L по оплате»;
                          НДС выделяется из назначения или по ставке на дату;
                          подразделение — из привязки или по ИНН арендодателя
    Курсовые            переоценка остатков из ДДС → 2501
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from datetime import date

from django.db import transaction

from dashboard.models import CashFlow
from gl.models import GLAccount

from ..models import (
    CFPLMap, Department, FileKind, IncomeLine, Intermediary, MatchField, PayrollLine,
    PLLine, PLMode, PLSource, SaleLine,
)
from . import seed, vat as vatmod

REVENUE_GOODS, REVENUE_CONSIGN, REVENUE_SERVICES = "2101", "2102", "2103"
COGS_PURCHASE, COGS_EXTRA, COGS_SELLING, COGS_EST = "2201.1", "2201.2", "2201.3", "2201.4"
FEES = "2204"
SALARY, CONTRIB = "2401.1", "2401.2"
FX = "2501"

# виды документов, по которым себестоимость оценивать не нужно (суммовые корректировки)
NO_ESTIMATE_DOCS = ("Корректировка",)

# оценка по приходу больше 150 % выручки — приходу не верим, берём долю группы
MAX_COST_SHARE = 1.5

# доля себестоимости группы считается, если в группе не меньше стольких продаж с себестоимостью
MIN_RATIO_ROWS = 5


def _is_service(s: SaleLine) -> bool:
    return "услуг" in (s.kind or "").lower()


class Departments:
    """Название / склад из 1С → подразделение. Неизвестное подразделение заводится само."""

    def __init__(self, log):
        self.log = log
        self.by_name: dict[str, Department] = {}
        for d in Department.objects.all():
            for n in d.names():
                self.by_name[n.lower()] = d
        self.common = self.by_name.get(seed.COMMON.lower()) or Department.objects.get_or_create(name=seed.COMMON)[0]

    def find(self, name: str, create: bool = True) -> Department | None:
        key = (name or "").strip().lower()
        if not key:
            return None
        d = self.by_name.get(key)
        if d is None and create:
            d = Department.objects.create(name=name.strip()[:100])
            self.by_name[key] = d
            self.log(f"  новое подразделение из 1С: {d.name}")
        return d


class DeptRules:
    """Правила подразделений для платежей ДДС: самое точное правило выигрывает."""

    def __init__(self):
        from treasury.models.cf_item_model import CFItem

        from ..models import DeptRule

        self.parent = dict(CFItem.objects.filter(parent__isnull=False).values_list("code", "parent__code"))
        rules = list(DeptRule.objects.filter(is_active=True).select_related("department", "cp", "cf_item"))

        def weight(r):
            span = ((r.date_to or date(2100, 1, 1)) - (r.date_from or date(2000, 1, 1))).days
            return (-(bool(r.cp_id) + bool(r.cf_item_id) + bool(r.text.strip())), span)

        self.rules = sorted(rules, key=weight)

    def find(self, d: date, cf_code: str, inn: str, text: str):
        if not self.rules:
            return None
        codes = {cf_code, self.parent.get(cf_code)}
        low = (text or "").lower()
        for r in self.rules:
            if r.cp_id and r.cp.inn != (inn or ""):
                continue
            if r.cf_item_id and r.cf_item.code not in codes:
                continue
            if r.text.strip() and r.text.strip().lower() not in low:
                continue
            if (r.date_from and d < r.date_from) or (r.date_to and d > r.date_to):
                continue
            return r.department
        return None


class LastReceipt:
    """Цена последнего прихода (без НДС + пошлина за единицу) на дату."""

    def __init__(self):
        by_code: dict[str, list] = defaultdict(list)
        by_name: dict[str, list] = defaultdict(list)
        # штрихкод / название → комитент (поставщик последнего «Приёма на комиссию»)
        self.consignment: dict[str, str] = {}
        self.consignment_names: dict[str, str] = {}
        for r in IncomeLine.objects.filter(qty__gt=0).order_by("date").values_list(
            "date", "barcode", "item", "characteristic", "qty", "amount_net", "duty", "operation", "number", "supplier"
        ):
            d, code, item, char, qty, amount, duty, op, number, supplier = r
            unit = (amount + duty) / qty
            note = f"приход {number} от {d:%d.%m.%Y}, {supplier}"[:300]
            name_key = f"{item}|{char}".lower()
            if code:
                by_code[code].append((d, unit, note))
            by_name[name_key].append((d, unit, note))
            if "комисси" in (op or "").lower():
                if code:
                    self.consignment[code] = supplier
                self.consignment_names[name_key] = supplier
        self.by_code = {k: ([x[0] for x in v], v) for k, v in by_code.items()}
        self.by_name = {k: ([x[0] for x in v], v) for k, v in by_name.items()}

    def committent(self, s: SaleLine) -> str | None:
        """Чей это товар, если он принят на комиссию; иначе None."""
        if s.barcode:
            return self.consignment.get(s.barcode)
        return self.consignment_names.get(f"{s.item}|{s.characteristic}".lower())

    def price(self, s: SaleLine) -> tuple[float, str, str] | None:
        for table, key, how in (
            (self.by_code, s.barcode, "приход"),
            (self.by_name, f"{s.item}|{s.characteristic}".lower(), "приход (по названию)"),
        ):
            if not key or key not in table:
                continue
            dates, rows = table[key]
            i = bisect_right(dates, s.date) - 1
            if i >= 0:
                return rows[i][1], how, rows[i][2]
            return rows[0][1], how + ", после продажи", rows[0][2]
        return None


def _active(obj, d: date) -> bool:
    return (not obj.date_from or d >= obj.date_from) and (not obj.date_to or d <= obj.date_to)


def _committents(names: set[str], log) -> dict:
    """Комитенты по поставщикам «Приёма на комиссию»; новые заводятся сами, без %."""
    from ..models import Committent

    have = {c.name: c for c in Committent.objects.select_related("cp")}
    for name in sorted(n for n in names if n and n not in have):
        have[name] = Committent.objects.create(name=name[:300])
        log(f"  новый комитент из приходов: {name} — проставьте % в «Комитентах»")
    link_cp([c for c in have.values() if not c.cp_id], log)
    return have


def _norm_name(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"общество с ограниченной ответственностью|индивидуальный предприниматель"
               r"|\b(ооо|ип|ао|пао|зао)\b|[\"«»'“”]", " ", s)
    return " ".join(s.split())


def link_cp(items, log=print) -> int:
    """Комитент → контрагент из справочника по названию (ООО/ИП и кавычки не важны)."""
    if not items:
        return 0
    from cp.models.cp_model import CP

    index: dict[str, set] = defaultdict(set)
    for pk, name, title in CP.objects.values_list("pk", "name", "title"):
        for x in (name, title):
            if x:
                index[_norm_name(x)].add(pk)
    n = 0
    for c in items:
        found = index.get(_norm_name(c.name), set())
        if len(found) == 1:
            c.cp_id = found.pop()
            c.save(update_fields=["cp"])
            n += 1
        else:
            log(f"  комитент «{c.name}» не нашёлся в контрагентах — выберите вручную")
    return n


def _match(inter: Intermediary, s: SaleLine) -> bool:
    if inter.date_from and s.date < inter.date_from:
        return False
    if inter.date_to and s.date > inter.date_to:
        return False
    value = {
        MatchField.WAREHOUSE: s.warehouse,
        MatchField.AGENT: s.agent,
        MatchField.DEPARTMENT: s.department_1c,
        MatchField.DOC: s.doc,
    }[inter.match_field] or ""
    if inter.pattern.strip() == "*":
        return bool(value.strip())
    return inter.pattern.strip().lower() in value.lower()


# ----------------------------------------------------------------------


class Mart:
    def __init__(self):
        self.accounts = {a.code: a for a in GLAccount.objects.filter(section__gte=20).select_related("parent")}
        self.agg: dict[tuple, list] = {}
        self.lines: list[PLLine] = []

    def acc(self, code: str) -> GLAccount:
        if "." in code:
            top, sub = code.split(".")
            code = f"{top}{int(sub):03}"
        elif len(code) == 4:
            code += "000"
        return self.accounts[code]

    def _fields(self, period: date, dept: str, account: GLAccount) -> dict:
        top = account.parent or account
        return {
            "period": period, "year": period.year, "month": period.month, "department": dept,
            "section": account.section, "account_code": account.code, "account_name": account.name,
            "group_code": top.code, "group_name": top.name,
        }

    def add(self, period, dept, code, source, amount, *, vat=0.0, est=False, ref=""):
        """Агрегированная строка (продажи, зарплата): месяц × подразделение × счёт × источник × основание."""
        if not amount and not vat:
            return
        key = (period, dept, code, source, est, ref)
        cell = self.agg.setdefault(key, [0.0, 0.0, 0])
        cell[0] += amount
        cell[1] += vat
        cell[2] += 1

    def add_line(self, period, dept, account: GLAccount, source, amount, *, vat=0.0, ref="", cp="", cf="", inn=""):
        self.lines.append(PLLine(
            **self._fields(period, dept, account), source=source, amount=round(amount, 2), vat=round(vat, 2),
            ref=(ref or "")[:300], cp_name=(cp or "")[:500], cp_inn=(inn or "")[:12], cf_code=cf or "",
        ))

    def rows(self) -> list[PLLine]:
        out = list(self.lines)
        for (period, dept, code, source, est, ref), (amount, vat, n) in self.agg.items():
            out.append(PLLine(
                **self._fields(period, dept, self.acc(code)), source=source, amount=round(amount, 2),
                vat=round(vat, 2), is_estimate=est, ref=ref[:300], rows=n,
            ))
        return out


def _month(d: date) -> date:
    return d.replace(day=1)


# ----------------------------------------------------------------------


def build_sales(mart: Mart, depts: Departments, log) -> dict:
    receipts = LastReceipt()
    committents = _committents(set(receipts.consignment.values()) | set(receipts.consignment_names.values()), log)
    inters = list(Intermediary.objects.filter(is_active=True).order_by("id"))

    sales = list(SaleLine.objects.all())
    stats = defaultdict(float)

    # 1. НДС, подразделение, услуга / комитент, посредник
    for s in sales:
        r = vatmod.rate_on(s.date)
        s.vat_rate = r
        s.revenue_net = round(s.revenue / (1 + r / 100), 2)
        d = depts.find(s.department_1c) or depts.find(s.warehouse, create=False) or depts.common
        s.department = d
        s.is_service = _is_service(s)
        owner = None if s.is_service else receipts.committent(s)
        s.is_consignment = owner is not None
        s.committent = committents.get(owner) if owner is not None else None
        s.commission = 0.0
        s.cost_est, s.est_method, s.est_note = 0.0, "", ""
        s.intermediary, s.fee = None, 0.0
        for inter in inters:
            if _match(inter, s):
                s.intermediary = inter
                s.fee = round(s.revenue_net * float(inter.percent) / 100, 2)
                break

    # 2. доля себестоимости в выручке по группе / виду / в целом (по товарам с себестоимостью)
    num, den, cnt = defaultdict(float), defaultdict(float), defaultdict(int)
    for s in sales:
        # товары комитентов не берём: у них себестоимость 1С = цене продажи
        if s.is_service or s.is_consignment or s.cost_total <= 0 or s.revenue_net <= 0:
            continue
        for k in (("g", s.group), ("k", s.kind), ("all", "")):
            num[k] += s.cost_total
            den[k] += s.revenue_net
            cnt[k] += 1
    # доля по группе — если в ней хотя бы MIN_RATIO_ROWS продаж и доля меньше 100 %,
    # иначе уровнем выше (вид номенклатуры, все товары)
    ratio = {k: num[k] / den[k] for k in num
             if den[k] > 0 and num[k] / den[k] < 1 and (cnt[k] >= MIN_RATIO_ROWS or k[0] == "all")}

    # 3. оценка себестоимости там, где 1С её не дала
    for s in sales:
        if s.is_service or s.cost_total or not s.qty or s.doc_type.startswith(NO_ESTIMATE_DOCS):
            continue
        found = receipts.price(s)
        why = ""
        if found:
            unit, how, note = found
            cost = round(unit * s.qty, 2)
            if s.revenue_net and abs(cost) > abs(s.revenue_net) * MAX_COST_SHARE:
                # цена прихода выше цены продажи в разы — в приходе не рубли или ошибка
                price = f"{unit:,.0f}".replace(",", " ")
                why = f"приход не похож на правду ({price} ₽/шт., {note}); "
                found = None
            else:
                s.cost_est = cost
                s.est_method, s.est_note = "RECEIPT", f"{how}: {note}, {unit:.0f} ₽/шт."
        if not found:
            for key, label in ((("g", s.group), "группа"), (("k", s.kind), "вид"), (("all", ""), "все товары")):
                if key in ratio:
                    s.cost_est = round(s.revenue_net * ratio[key], 2)
                    s.est_method = "RATIO"
                    s.est_note = (why + f"доля себестоимости {ratio[key]:.1%} от выручки без НДС "
                                  f"({label}{': ' + key[1] if key[1] else ''})")[:300]
                    break
        if s.cost_est:
            stats["est_" + s.est_method] += s.cost_est
            stats["est_rows"] += 1
        else:
            stats["no_cost_rows"] += 1

    # 4. в витрину
    for s in sales:
        p, dept = _month(s.date), s.department.name
        vat = s.revenue - s.revenue_net
        if s.is_consignment:
            c = s.committent
            pct = c.percent if c and _active(c, s.date) else None
            if pct is not None:
                # % по договору от цены продажи; НДС — только с нашего вознаграждения
                commission = s.revenue_net * float(pct) / 100
                est = False
            else:
                # % не задан: выручка − себестоимость 1С (у комиссионных товаров часто = цене продажи)
                cost = s.cost_total or s.cost_est
                commission = (s.revenue - cost) / (1 + s.vat_rate / 100)
                est = True
                stats["consignment_no_pct"] += s.revenue_net
            s.commission = round(commission, 2)
            vat = commission * s.vat_rate / 100
            mart.add(p, dept, REVENUE_CONSIGN, PLSource.SALES, commission, vat=vat, est=est,
                     ref=c.title if c else "комитент не определён")
            stats["consignment_revenue"] += s.revenue_net
        else:
            code = REVENUE_SERVICES if s.is_service else REVENUE_GOODS
            mart.add(p, dept, code, PLSource.SALES, s.revenue_net, vat=vat, ref=s.group)
            parts = s.cost_purchase + s.cost_extra + s.cost_selling
            purchase = s.cost_purchase + (s.cost_total - parts if abs(s.cost_total - parts) > 0.01 else 0)
            mart.add(p, dept, COGS_PURCHASE, PLSource.COGS, -purchase, ref=s.group)
            mart.add(p, dept, COGS_EXTRA, PLSource.COGS, -s.cost_extra, ref=s.group)
            mart.add(p, dept, COGS_SELLING, PLSource.COGS, -s.cost_selling, ref=s.group)
            mart.add(p, dept, COGS_EST, PLSource.EST, -s.cost_est, est=True, ref=s.group)
        if s.fee:
            mart.add(p, dept, FEES, PLSource.FEE, -s.fee, ref=s.intermediary.name)
        stats["revenue_net"] += s.revenue_net

    _save_sales(sales)
    stats["rows"] = len(sales)
    return stats


def _save_sales(sales: list[SaleLine]) -> None:
    """bulk_update по 100 тыс. строк в SQLite медленный — обычный executemany."""
    from django.db import connection

    table = SaleLine._meta.db_table
    with connection.cursor() as cur:
        cur.executemany(
            f"UPDATE {table} SET vat_rate=%s, revenue_net=%s, department_id=%s, is_service=%s, "
            f"is_consignment=%s, cost_est=%s, est_method=%s, est_note=%s, intermediary_id=%s, fee=%s, "
            f"committent_id=%s, commission=%s WHERE id=%s",
            [(s.vat_rate, s.revenue_net, s.department_id, s.is_service, s.is_consignment, s.cost_est,
              s.est_method, s.est_note[:300], s.intermediary_id, s.fee, s.committent_id, s.commission, s.pk)
             for s in sales],
        )


def build_payroll(mart: Mart, depts: Departments) -> dict:
    stats = defaultdict(float)
    for line in PayrollLine.objects.select_related("employee__department"):
        dept = line.employee.department or depts.common
        if not line.employee.department_id:
            stats["no_dept"] += line.amount
        code = SALARY if line.kind == FileKind.PAYROLL else CONTRIB
        mart.add(line.period, dept.name, code, PLSource.PAYROLL, -line.amount, ref=line.employee.name)
        stats[line.kind] += line.amount
    return stats


def build_bank(mart: Mart, depts: Departments) -> dict:
    stats = defaultdict(float)
    maps = {m.cf_item.code: m for m in CFPLMap.objects.select_related(
        "cf_item", "account", "department", "fallback_account")}
    # месяцы, за которые загружены ведомость / взносы — в них зарплата из начислений
    loaded = defaultdict(set)
    for period, kind in PayrollLine.objects.order_by().values_list("period", "kind").distinct():
        loaded[kind].add(period)
    contrib_code = mart.acc(CONTRIB).code
    rules = DeptRules()
    fx = mart.acc(FX)
    qs = CashFlow.objects.exclude(source="OPENING").values_list(
        "date", "source", "cf_code", "amount_rub", "description", "cp_name", "inn",
    )
    for d, source, cf_code, amount, text, cp, inn in qs.iterator(chunk_size=5000):
        amount = amount or 0.0
        if not amount:
            continue
        if not cf_code:
            if source == "FX":
                mart.add_line(_month(d), depts.common.name, fx, PLSource.FX, amount, ref="переоценка остатков")
            else:
                stats["unallocated"] += amount
            continue
        m = maps.get(cf_code)
        if not m:
            stats["no_map"] += amount
            continue
        prefix = ""
        if m.mode == PLMode.ACCRUAL and m.fallback_account_id:
            kind = FileKind.CONTRIB if m.fallback_account.code == contrib_code else FileKind.PAYROLL
            if _month(d) in loaded[kind]:
                continue                                    # за месяц есть начисления
            account, with_vat, prefix = m.fallback_account, False, "[нет ведомости — по оплате] "
            stats["payroll_cash"] += amount
        elif m.mode != PLMode.PL or not m.account_id:
            continue
        else:
            account, with_vat = m.account, m.with_vat
        vat, how = vatmod.vat_from_text(text, amount, d, with_vat) if not prefix else (0.0, "")
        net = amount + vat if amount < 0 else amount - vat
        dept = rules.find(d, cf_code, inn, text) or m.department or depts.common
        mart.add_line(_month(d), dept.name, account, PLSource.BANK, net, vat=vat,
                      ref=prefix + (f"[{how}] " if vat else "") + (text or ""), cp=cp, cf=cf_code, inn=inn)
        stats["bank"] += net
        stats["vat"] += vat
    return stats


@transaction.atomic
def build(log=print) -> dict:
    seed.seed_all()
    vatmod.reset_cache()
    mart = Mart()
    depts = Departments(log)

    s = build_sales(mart, depts, log)
    p = build_payroll(mart, depts)
    b = build_bank(mart, depts)

    PLLine.objects.all().delete()
    rows = mart.rows()
    PLLine.objects.bulk_create(rows, batch_size=5000)
    return {"sales": dict(s), "payroll": dict(p), "bank": dict(b), "rows": len(rows)}
