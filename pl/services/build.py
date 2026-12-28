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

from gl.models import Section

from ..models import (
    Accrual, AllocBase, AllocRule, CFPLMap, Department, PLSettings, FileKind, IncomeLine, Intermediary, MatchField, PayrollLine,
    PLLine, PLMode, PLSource, SaleLine,
)
from . import seed, vat as vatmod

REVENUE_GOODS, REVENUE_CONSIGN, REVENUE_SERVICES = "2101", "2102", "2103"
COGS_PURCHASE, COGS_EXTRA, COGS_SELLING, COGS_EST, COGS_DUTY = "2201.1", "2201.2", "2201.3", "2201.4", "2201.5"
FEES = "2204"
SALARY, CONTRIB = "2401.1", "2401.2"
GPH_ACC, GPH_FEE_ACC = "2410.2", "2410.3"          # договоры ГПХ (дизайнеры) — отдельно от ФОТ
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
        self.common = (Department.objects.filter(name=seed.COMMON).first()
                       or Department.objects.create(name=seed.COMMON, sort=990))
        self.company = (Department.objects.filter(name=seed.COMPANY).first()
                        or Department.objects.create(name=seed.COMPANY, sort=900))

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

        for r in rules:
            # «09/07 | 15/03» — любой из вариантов; регистр не важен
            r.variants = [v.strip().lower() for v in r.text.split("|") if v.strip()]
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
            if r.variants and not any(v in low for v in r.variants):
                continue
            if (r.date_from and d < r.date_from) or (r.date_to and d > r.date_to):
                continue
            return r.department
        return None


HOW_LABEL = {"split": "часть платежа", "manual": "вручную", "rule": "правило", "text": "из назначения", "map": "статья ДДС",
             "company": "уровень компании", "common": "не распределено"}

# прочие, финансовые доходы/расходы и налог — уровень компании, по магазинам не делятся
COMPANY_SECTIONS = 25


def _squash(text: str) -> str:
    """Для поиска названий в назначении: без регистра, ё, кавычек, пробелов и дефисов."""
    return re.sub(r"[^0-9a-zа-я]", "", (text or "").lower().replace("ё", "е"))


class DeptNames:
    """Подразделение по названию в назначении платежа («…для ТЦ "Гарден Сити"…»)."""

    MIN_LEN = 5

    def __init__(self, common: Department, company: Department | None = None):
        pairs = []
        skip = [common.pk] + ([company.pk] if company else [])
        for d in Department.objects.filter(match_in_text=True).exclude(pk__in=skip):
            for n in d.names():
                key = _squash(n)
                if len(key) >= self.MIN_LEN:
                    pairs.append((key, d))
        self.pairs = sorted(pairs, key=lambda p: -len(p[0]))      # длинные названия — первыми

    @staticmethod
    def _flat_starts(text: str) -> tuple[str, set[int]]:
        """Текст без пробелов и знаков + позиции начал слов (чтобы «склад» не находился в «раскладную»)."""
        flat, starts, prev = [], set(), False
        for ch in (text or "").lower().replace("ё", "е"):
            ok = ("0" <= ch <= "9") or ("a" <= ch <= "z") or ("а" <= ch <= "я")
            if ok:
                if not prev:
                    starts.add(len(flat))
                flat.append(ch)
            prev = ok
        return "".join(flat), starts

    def find(self, text: str):
        if not self.pairs or not text:
            return None
        flat, starts = self._flat_starts(text)
        found = {}
        for key, d in self.pairs:
            i = flat.find(key)
            while i != -1:
                if i in starts:
                    found[d.pk] = d
                    break
                i = flat.find(key, i + 1)
        return next(iter(found.values())) if len(found) == 1 else None   # два магазина в тексте — не угадываем


def src_key(source, line_id, journal_line_id, d, ba_id, amount, cp, text) -> str:
    """Постоянный ключ платежа: строка выписки, строка проводки или отпечаток (касса)."""
    import hashlib

    if line_id:
        return f"B:{line_id}"
    if journal_line_id:
        return f"J:{journal_line_id}"
    raw = f"{source}|{d}|{ba_id}|{round(amount or 0, 2)}|{cp or ''}|{text or ''}"
    return "H:" + hashlib.md5(raw.encode("utf-8")).hexdigest()


class DeptResolver:
    """Подразделение платежа ДДС: вручную → правило → название в назначении → статья ДДС → «Не распределено»."""

    def __init__(self, common: Department, company: Department | None = None):
        from ..models import DeptOverride

        self.common = common
        self.company = company or common
        self.rules = DeptRules()
        self.names = DeptNames(common, self.company)
        self.overrides = {o.key: o.department for o in DeptOverride.objects.select_related("department")}

    def find(self, key, d, cf_code, inn, text, map_dept, section: int = 0) -> tuple[Department, str]:
        if key in self.overrides:
            return self.overrides[key], "manual"
        r = self.rules.find(d, cf_code, inn, text)
        if r:
            return r, "rule"
        r = self.names.find(text)
        if r:
            return r, "text"
        if section >= COMPANY_SECTIONS and not map_dept:
            return self.company, "company"
        if map_dept:
            return map_dept, "map"
        return self.common, "common"


class LastReceipt:
    """
    Цена прихода за единицу на дату продажи: (без НДС, пошлина).
        AVG   средняя по всем приходам до даты продажи (сумма / количество)
        LAST  последний приход до даты продажи
    Продажа ищется по GUID номенклатуры + характеристики (если есть в обоих отчётах)
    → штрихкоду → названию + характеристике. Приходов до продажи нет — берётся первый после неё.
    """

    def __init__(self, method: str = "AVG"):
        self.method = method
        tables = {k: defaultdict(list) for k in ("guid", "code", "name")}
        # ключ → комитент (поставщик последнего «Приёма на комиссию»)
        self.consign = {k: {} for k in tables}
        for r in IncomeLine.objects.filter(qty__gt=0).order_by("date", "id").values_list(
            "date", "barcode", "item", "characteristic", "qty", "amount_net", "duty", "operation", "number",
            "supplier", "item_guid", "char_guid",
        ):
            d, code, item, char, qty, amount, duty, op, number, supplier, guid, cguid = r
            note = f"приход {number} от {d:%d.%m.%Y}, {supplier}"[:300]
            for kind, key in self._keys(guid, cguid, code, item, char):
                tables[kind][key].append((d, qty, amount, duty, note))
                if "комисси" in (op or "").lower():
                    self.consign[kind][key] = supplier
        # нарастающие итоги — для средней
        self.tables = {}
        for kind, t in tables.items():
            out = {}
            for key, rows in t.items():
                cq = cn = cd = 0.0
                cum = []
                for d, qty, amount, duty, note in rows:
                    cq, cn, cd = cq + qty, cn + amount, cd + duty
                    cum.append((d, cq, cn, cd, qty, amount, duty, note))
                out[key] = ([c[0] for c in cum], cum)
            self.tables[kind] = out

    @staticmethod
    def _keys(guid, cguid, code, item, char):
        if guid:
            yield "guid", f"{guid}|{cguid or ''}"
        if code:
            yield "code", code
        yield "name", f"{item}|{char}".lower()

    def _sale_keys(self, s: SaleLine):
        return list(self._keys(s.item_guid, s.char_guid, s.barcode, s.item, s.characteristic))

    def committent(self, s: SaleLine) -> str | None:
        """Чей это товар, если он принят на комиссию; иначе None. Решает самый точный ключ."""
        for kind, key in self._sale_keys(s):
            if key in self.tables[kind]:
                return self.consign[kind].get(key)
        return None

    def price(self, s: SaleLine) -> tuple[float, float, str, str] | None:
        """→ (без НДС за ед., пошлина за ед., как найдено, основание) или None."""
        labels = {"guid": "по GUID", "code": "по штрихкоду", "name": "по названию"}
        for kind, key in self._sale_keys(s):
            if key not in self.tables[kind]:
                continue
            dates, cum = self.tables[kind][key]
            i = bisect_right(dates, s.date) - 1
            after = i < 0
            if after:
                i = 0
            d, cq, cn, cd, qty, amount, duty, note = cum[i]
            if self.method == "AVG" and not after and cq:
                unit_net, unit_duty = cn / cq, cd / cq
                how = f"средняя {i + 1} прих. {labels[kind]}" if i else f"приход {labels[kind]}"
                note = (f"последний: {note}" if i else note)
            else:
                unit_net, unit_duty = amount / qty, duty / qty
                how = f"приход {labels[kind]}"
            if after:
                how += ", после продажи"
            return unit_net, unit_duty, how, note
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

    def acc_or_none(self, code: str) -> GLAccount | None:
        try:
            return self.acc(code)
        except KeyError:
            return None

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

    def add_line(self, period, dept, account: GLAccount, source, amount, *, vat=0.0, ref="", cp="", cf="", inn="",
                 d=None, text="", key="", how=""):
        self.lines.append(PLLine(
            **self._fields(period, dept, account), source=source, amount=round(amount, 2), vat=round(vat, 2),
            ref=(ref or "")[:300], cp_name=(cp or "")[:500], cp_inn=(inn or "")[:12], cf_code=cf or "",
            date=d, text=text or "", src_key=key, dept_how=how,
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


def _item_key(s) -> str:
    return f"{s.item_guid}|{s.char_guid}" if s.item_guid else f"{s.item}|{s.characteristic}".lower()


def build_sales(mart: Mart, depts: Departments, log) -> dict:
    from ..models import CostSource, PLSettings

    cfg = PLSettings.get()
    by_receipts = cfg.cost_source == CostSource.RECEIPTS
    receipts = LastReceipt(cfg.cost_method)
    committents = _committents({v for t in receipts.consign.values() for v in t.values()}, log)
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
        s.rc_net = s.rc_duty = 0.0
        s.cost_est, s.est_method, s.est_note = 0.0, "", ""
        s.intermediary, s.fee = None, 0.0
        for inter in inters:
            if _match(inter, s):
                s.intermediary = inter
                s.fee = round(s.revenue_net * float(inter.percent) / 100, 2)
                break

    def needs_cost(s) -> bool:
        if s.is_service or not s.qty or s.doc_type.startswith(NO_ESTIMATE_DOCS):
            return False
        return by_receipts or not s.cost_total

    # обычная цена товара — медиана цены за штуку по всем его продажам (скидки и уценки её не сдвигают)
    unit_prices = defaultdict(list)
    for s in sales:
        if s.qty and s.qty > 0 and s.revenue_net > 0:
            unit_prices[_item_key(s)].append(s.revenue_net / s.qty)
    typical = {k: sorted(v)[len(v) // 2] for k, v in unit_prices.items()}

    # 2. себестоимость по приходам
    for s in sales:
        if not needs_cost(s):
            continue
        found = receipts.price(s)
        if not found:
            continue
        unit_net, unit_duty, how, note = found
        net, duty = round(unit_net * s.qty, 2), round(unit_duty * s.qty, 2)
        ref = max(abs(s.revenue_net / s.qty) if s.qty else 0.0, typical.get(_item_key(s), 0.0))
        if ref and unit_net + unit_duty > ref * MAX_COST_SHARE:
            # цена прихода в разы выше обычной цены продажи — в приходе не рубли или ошибка
            price = f"{unit_net + unit_duty:,.0f}".replace(",", " ")
            s.est_note = f"приход не похож на правду ({price} ₽/шт., {note}); "
            continue
        s.rc_net, s.rc_duty = net, duty
        s.est_method = "RECEIPT"
        s.est_note = f"{how}: {note}; {unit_net + unit_duty:,.0f} ₽/шт.".replace(",", " ")[:300]

    # 3. доля себестоимости в выручке по группе / виду / в целом — для товаров без прихода
    num, den, cnt = defaultdict(float), defaultdict(float), defaultdict(int)
    for s in sales:
        if s.is_service or s.is_consignment or s.revenue_net <= 0:
            continue
        cost = (s.rc_net + s.rc_duty) if by_receipts else (s.cost_total or s.rc_net + s.rc_duty)
        if cost <= 0:
            continue
        for k in (("g", s.group), ("k", s.kind), ("all", "")):
            num[k] += cost
            den[k] += s.revenue_net
            cnt[k] += 1
    ratio = {k: num[k] / den[k] for k in num
             if den[k] > 0 and num[k] / den[k] < 1 and (cnt[k] >= MIN_RATIO_ROWS or k[0] == "all")}

    for s in sales:
        if not needs_cost(s) or s.est_method:
            if s.est_method == "RECEIPT":
                stats["rc"] += s.rc_net + s.rc_duty
                stats["rc_rows"] += 1
            continue
        for key, label in ((("g", s.group), "группа"), (("k", s.kind), "вид"), (("all", ""), "все товары")):
            if key in ratio:
                s.cost_est = round(s.revenue_net * ratio[key], 2)
                s.est_method = "RATIO"
                s.est_note = (s.est_note + f"доля себестоимости {ratio[key]:.1%} от выручки без НДС "
                              f"({label}{': ' + key[1] if key[1] else ''})")[:300]
                break
        if s.cost_est:
            stats["est_RATIO"] += s.cost_est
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
                # % не задан: выручка − цена комитента (приход на комиссию или себестоимость 1С)
                cost = (s.rc_net + s.rc_duty) or s.cost_total or s.cost_est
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
            if by_receipts or not s.cost_total:
                mart.add(p, dept, COGS_PURCHASE, PLSource.COGS, -s.rc_net, ref=s.group)
                mart.add(p, dept, COGS_DUTY, PLSource.COGS, -s.rc_duty, ref=s.group)
            else:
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
    stats["cost_source"] = cfg.get_cost_source_display()
    stats["cost_method"] = cfg.get_cost_method_display()
    return stats


def _save_sales(sales: list[SaleLine]) -> None:
    """bulk_update по 100 тыс. строк в SQLite медленный — обычный executemany."""
    from django.db import connection

    table = SaleLine._meta.db_table
    with connection.cursor() as cur:
        cur.executemany(
            f"UPDATE {table} SET vat_rate=%s, revenue_net=%s, department_id=%s, is_service=%s, "
            f"is_consignment=%s, cost_est=%s, est_method=%s, est_note=%s, intermediary_id=%s, fee=%s, "
            f"committent_id=%s, commission=%s, rc_net=%s, rc_duty=%s WHERE id=%s",
            [(s.vat_rate, s.revenue_net, s.department_id, s.is_service, s.is_consignment, s.cost_est,
              s.est_method, s.est_note[:300], s.intermediary_id, s.fee, s.committent_id, s.commission,
              s.rc_net, s.rc_duty, s.pk)
             for s in sales],
        )


def clean_dept_1c(name: str) -> str:
    """«Обособленное подразделение "РИГАМОЛЛ"» → «РИГАМОЛЛ»."""
    name = re.sub(r"(?i)^\s*обособленное\s+подразделение\s*", "", name or "")
    return name.strip().strip('"«»“” ').strip()


class Depts1C:
    """Подразделение из 1С (ведомости) → наше: по названию и «другим написаниям», точное совпадение."""

    def __init__(self):
        self.index = {}
        for d in Department.objects.all():
            for n in d.names():
                self.index.setdefault(_squash(clean_dept_1c(n)), d)

    def find(self, name: str):
        return self.index.get(_squash(clean_dept_1c(name))) if name else None


def unknown_payroll_depts() -> list[tuple[str, float]]:
    """Подразделения из ведомостей, которые не удалось сопоставить: [(как в 1С, начислено)]."""
    from django.db.models import Sum

    known = Depts1C()
    out = []
    for name, s in (PayrollLine.objects.exclude(dept_1c="").filter(kind=FileKind.PAYROLL)
                    .values_list("dept_1c").annotate(s=Sum("amount")).order_by("-s")):
        if not known.find(name):
            out.append((name, s or 0))
    return out


def build_payroll(mart: Mart, depts: Departments) -> dict:
    stats = defaultdict(float)
    by_1c = Depts1C()
    for line in PayrollLine.objects.select_related("employee__department"):
        dept = None
        if line.employee.department_id:             # «Подразделение в P&L» у сотрудника важнее 1С
            dept = line.employee.department
        elif line.dept_1c:
            dept = by_1c.find(line.dept_1c)
            if dept is None:
                stats["unknown_dept"] += line.amount if line.kind == FileKind.PAYROLL else 0
        else:
            stats["no_dept"] += line.amount
        dept = dept or depts.common
        code = {FileKind.PAYROLL: SALARY, FileKind.CONTRIB: CONTRIB, "GPH": GPH_ACC, "GPH_FEE": GPH_FEE_ACC}[line.kind]
        if code in (GPH_ACC, GPH_FEE_ACC) and mart.acc_or_none(code) is None:
            code = SALARY if code == GPH_ACC else CONTRIB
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
    resolver = DeptResolver(depts.common, depts.company)
    splits = split_shares()
    fx = mart.acc(FX)
    qs = CashFlow.objects.exclude(source="OPENING").values_list(
        "date", "source", "cf_code", "amount_rub", "description", "cp_name", "inn",
        "line_id", "journal_line_id", "ba_id",
    )
    for d, source, cf_code, amount, text, cp, inn, line_id, jl_id, ba_id in qs.iterator(chunk_size=5000):
        amount = amount or 0.0
        if not amount:
            continue
        if not cf_code:
            if source == "FX":
                mart.add_line(_month(d), depts.company.name, fx, PLSource.FX, amount, ref="переоценка остатков")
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
        key = src_key(source, line_id, jl_id, d, ba_id, amount, cp, text)
        ref = prefix + (f"[{how}] " if vat else "") + (text or "")
        parts = splits.get(key)
        if parts:                                            # платёж разделён вручную на подразделения
            for dept, share in parts:
                mart.add_line(_month(d), dept.name, account, PLSource.BANK, net * share, vat=vat * share,
                              ref=ref, cp=cp, cf=cf_code, inn=inn, d=d, text=text, key=key, how="split")
        else:
            dept, dept_how = resolver.find(key, d, cf_code, inn, text, m.department, account.section)
            mart.add_line(_month(d), dept.name, account, PLSource.BANK, net, vat=vat,
                          ref=ref, cp=cp, cf=cf_code, inn=inn, d=d, text=text, key=key, how=dept_how)
        stats["bank"] += net
        stats["vat"] += vat
    return stats


def build_accruals(mart: Mart, depts: Departments) -> dict:
    """Равномерные начисления: сумма за период — равными долями по месяцам."""
    stats = defaultdict(float)
    for a in Accrual.objects.filter(is_active=True).select_related("account", "department"):
        dept = a.department or depts.company
        part = a.monthly() * (1 if a.is_income else -1)
        for period in a.months():
            mart.add(period, dept.name, a.account.code, PLSource.ACCR, part, ref=a.name)
            stats["accrual"] += part
    return stats


ALLOC_LABEL = {AllocBase.REVENUE: "по выручке", AllocBase.COGS: "по себестоимости"}


def allocate(rows, mart: Mart, depts: Departments, detail: list | None = None) -> tuple[list[PLLine], dict]:
    """
    Распределение по продающим подразделениям, по месяцам:
      «Общие расходы»            — база по счёту (правила «Распределения общих расходов» / настройки P&L);
      обслуживающие подразделения (склад, «Распределять по магазинам») — база из карточки подразделения.
    На источник встаёт сторно, на подразделения — доли; итог компании не меняется.
    Обслуживающие подразделения долю не получают. Месяц без базы остаётся на источнике.
    detail — сюда пишется каждая доля (для записки о расчёте).
    """
    default = PLSettings.get().alloc_base
    rules = {r.account.code: r.base for r in AllocRule.objects.select_related("account")}
    rule_acc = {r.account.code: r.base_account.code for r in AllocRule.objects.select_related("account", "base_account")
                if r.base == AllocBase.ACCOUNT and r.base_account_id}
    parent = {a.code: (a.parent.code if a.parent else None) for a in mart.accounts.values()}
    service = {d.name: d.alloc_base for d in Department.objects.filter(alloc_out=True, is_active=True)}

    def base_for(code: str) -> tuple[str, str]:
        while code:
            if code in rules:
                return rules[code], rule_acc.get(code, "")
            code = parent.get(code)
        return default, ""

    def in_group(code: str, group: str) -> bool:
        while code:
            if code == group:
                return True
            code = parent.get(code)
        return False

    base_groups = set(rule_acc.values())
    acc_w: dict[str, dict] = {g: defaultdict(lambda: defaultdict(float)) for g in base_groups}
    company = depts.company.name
    sources = {company, depts.common.name} if PLSettings.get().unalloc_to_common else {company}
    skip = {company, depts.common.name, *service}
    weights = {AllocBase.REVENUE: defaultdict(lambda: defaultdict(float)),
               AllocBase.COGS: defaultdict(lambda: defaultdict(float))}
    pool: dict[tuple, float] = defaultdict(float)          # (месяц, источник, счёт) → сумма
    for r in rows:
        if r.source == PLSource.ALLOC:
            continue
        if r.department in sources or r.department in service:
            pool[(r.period, r.department, r.account_code)] += r.amount
        elif r.department not in skip:
            if r.section == Section.REVENUE:
                weights[AllocBase.REVENUE][r.period][r.department] += r.amount
                for g in base_groups:
                    if in_group(r.account_code, g):
                        acc_w[g][r.period][r.department] += r.amount
            elif r.account_code.startswith("2201"):
                weights[AllocBase.COGS][r.period][r.department] -= r.amount

    out = Mart()
    out.accounts = mart.accounts
    stats = defaultdict(float)
    for (period, src, code), amount in sorted(pool.items(), key=lambda x: (x[0][0], x[0][1], x[0][2])):
        base, base_acc = (service[src], "") if src in service else base_for(code)
        if base == AllocBase.ACCOUNT and not base_acc:
            base = AllocBase.REVENUE
        base_label = f"по выручке счёта {base_acc}" if base == AllocBase.ACCOUNT else base
        if base == AllocBase.NONE or not round(amount, 2):
            if detail is not None and round(amount, 2):
                detail.append({"period": period, "src": src, "code": code, "base": base_label, "pool": amount,
                               "dept": None, "weight": 0.0, "total": 0.0, "why": "счёт не распределяется"})
            continue
        src_w = acc_w[base_acc][period] if base == AllocBase.ACCOUNT else weights[base][period]
        w = {d: v for d, v in src_w.items() if v > 0}
        total = sum(w.values())
        if total <= 0:
            stats["no_base"] += amount
            if detail is not None:
                detail.append({"period": period, "src": src, "code": code, "base": base_label, "pool": amount,
                               "dept": None, "weight": 0.0, "total": 0.0, "why": "нет базы за месяц (нет продаж)"})
            continue
        label = (f"по выручке счёта {base_acc[:4]}" if base == AllocBase.ACCOUNT else ALLOC_LABEL[base])
        what = "общих расходов" if src == company else f"«{src}»"
        out.add(period, src, code, PLSource.ALLOC, -amount, ref=f"распределено {label}")
        for d, v in sorted(w.items()):
            out.add(period, d, code, PLSource.ALLOC, amount * v / total,
                    ref=f"доля {what} {label}: {v / total:.1%}")
            if detail is not None:
                detail.append({"period": period, "src": src, "code": code, "base": base_label, "pool": amount,
                               "dept": d, "weight": v, "total": total, "why": ""})
        stats["allocated"] += amount
    return out.rows(), stats


def alloc_detail(months: list[tuple[int, int]] | None = None) -> tuple[list[dict], dict]:
    """Подробный расчёт распределения по готовой витрине (без записи) — для записки в Excel."""
    from datetime import date

    qs = PLLine.objects.exclude(source=PLSource.ALLOC)
    if months is not None:
        qs = qs.filter(period__in=[date(y, m, 1) for y, m in months])
    detail: list[dict] = []
    allocate(list(qs), Mart(), Departments(print), detail)
    return detail, {}


def refresh_alloc() -> dict:
    """Пересчитать распределение по готовой витрине (после смены подразделения у платежей)."""
    PLLine.objects.filter(source=PLSource.ALLOC).delete()
    rows, stats = allocate(list(PLLine.objects.all()), Mart(), Departments(print))
    PLLine.objects.bulk_create(rows, batch_size=5000)
    return stats


def split_shares() -> dict[str, list]:
    """Разделённые платежи: ключ → [(подразделение, доля)]."""
    from ..models import DeptSplit

    parts = defaultdict(list)
    for x in DeptSplit.objects.select_related("department"):
        parts[x.key].append((x.department, abs(x.amount)))
    out = {}
    for key, items in parts.items():
        total = sum(a for _, a in items)
        if total > 0:
            out[key] = [(d, a / total) for d, a in items]
    return out


def apply_split(key: str) -> list:
    """Пересобрать строки витрины одного платежа по его разделению (или собрать обратно в одну)."""
    lines = list(PLLine.objects.filter(source=PLSource.BANK, src_key=key).order_by("pk"))
    if not lines:
        return []
    tpl = lines[0]
    amount, vat = sum(x.amount for x in lines), sum(x.vat for x in lines)
    PLLine.objects.filter(pk__in=[x.pk for x in lines]).delete()
    parts = split_shares().get(key) or []
    out, left_a, left_v = [], amount, vat
    for i, (dept, share) in enumerate(parts):
        last = i == len(parts) - 1
        a = round(left_a if last else amount * share, 2)
        t = round(left_v if last else vat * share, 2)
        left_a, left_v = left_a - a, left_v - t
        tpl.pk, tpl.department, tpl.amount, tpl.vat, tpl.dept_how, tpl.rows = None, dept.name, a, t, "split", 1
        tpl.save()
        out.append(PLLine.objects.get(pk=tpl.pk))
    if not parts:                                          # разделение убрано — одна строка по правилам
        tpl.pk, tpl.amount, tpl.vat, tpl.dept_how, tpl.rows = None, round(amount, 2), round(vat, 2), "", 1
        tpl.save()
        refresh_departments([tpl])
        out.append(PLLine.objects.get(pk=tpl.pk))
    refresh_alloc()
    return out


def refresh_departments(lines) -> int:
    """Пересчитать подразделение у готовых строк витрины (после ручной правки / нового правила)."""
    from ..models import CFPLMap, DeptSplit

    split_keys = set(DeptSplit.objects.values_list("key", flat=True))
    lines = [ln for ln in lines if ln.src_key not in split_keys]   # разделённые не трогаем
    depts = Departments(print)
    resolver = DeptResolver(depts.common, depts.company)
    map_dept = {m.cf_item.code: m.department for m in CFPLMap.objects.select_related("cf_item", "department")}
    changed = []
    for line in lines:
        dept, how = resolver.find(line.src_key, line.date, line.cf_code, line.cp_inn, line.text,
                                  map_dept.get(line.cf_code), line.section)
        if dept.name != line.department or how != line.dept_how:
            line.department, line.dept_how = dept.name, how
            changed.append(line)
    PLLine.objects.bulk_update(changed, ["department", "dept_how"], batch_size=500)
    if changed:
        refresh_alloc()
    return len(changed)


@transaction.atomic
def build(log=print) -> dict:
    seed.seed_all()
    vatmod.reset_cache()
    mart = Mart()
    depts = Departments(log)

    s = build_sales(mart, depts, log)
    p = build_payroll(mart, depts)
    b = build_bank(mart, depts)
    a = build_accruals(mart, depts)
    from .capex import build_depreciation

    dp = build_depreciation(mart, depts)

    PLLine.objects.all().delete()
    rows = mart.rows()
    alloc_rows, al = allocate(rows, mart, depts)
    rows += alloc_rows
    PLLine.objects.bulk_create(rows, batch_size=5000)
    try:                                         # те же подразделения — в отчёт ДДС
        from .cf_dept import refresh as refresh_dept

        refresh_dept()
    except Exception:  # noqa: BLE001 — витрина ДДС ещё не собрана
        pass
    return {"sales": dict(s), "payroll": dict(p), "bank": dict(b), "accruals": dict(a), "depr": dict(dp),
            "alloc": dict(al),
            "rows": len(rows)}


# ----------------------------------------------------------------------
# Контроль: что из ДДС не попало в P&L и почему

EXCLUDED_REASONS = {
    "unalloc": "Не разнесено по статьям ДДС",
    "nomap": "У статьи нет привязки к P&L",
    "none": "Статья «Не в P&L»",
    "accrual": "Из начислений — вместо оплаты взяты 1С / ведомости / равномерные начисления",
    "noacc": "«По оплате», но не выбран счёт P&L",
    "capex": "Капвложения — в P&L амортизацией из реестра капвложений",
}


def excluded(year: int | None = None) -> list[dict]:
    """Платежи ДДС (кроме ввода остатков и курсовой переоценки), которых нет в P&L, с причиной."""
    maps = {m.cf_item.code: m for m in CFPLMap.objects.select_related("cf_item", "fallback_account")}
    loaded = defaultdict(set)
    for period, kind in PayrollLine.objects.order_by().values_list("period", "kind").distinct():
        loaded[kind].add(period)
    contrib = GLAccount.objects.filter(code="2401002").values_list("code", flat=True).first()
    qs = CashFlow.objects.exclude(source__in=("OPENING", "FX"))
    if year:
        qs = qs.filter(year=year)
    out = []
    for o in qs.only("date", "source", "cf_code", "cf_name", "amount_rub", "description", "cp_name", "inn",
                     "account_name", "activity").iterator(chunk_size=5000):
        if not o.amount_rub:
            continue
        m = maps.get(o.cf_code) if o.cf_code else None
        if not o.cf_code:
            reason = "unalloc"
        elif getattr(o, "activity", None) == 2 and o.amount_rub < 0:
            reason = "capex"
        elif not m:
            reason = "nomap"
        elif m.mode == PLMode.NONE:
            reason = "none"
        elif m.mode == PLMode.ACCRUAL:
            if m.fallback_account_id:
                kind = FileKind.CONTRIB if m.fallback_account.code == contrib else FileKind.PAYROLL
                if _month(o.date) not in loaded[kind]:
                    continue                    # месяц без ведомости — взято по оплате, в P&L есть
            reason = "accrual"
        elif not m.account_id:
            reason = "noacc"
        else:
            continue
        out.append({
            "reason": reason, "date": o.date, "cf_code": o.cf_code or "", "cf_name": o.cf_name or "",
            "amount": o.amount_rub, "cp_name": o.cp_name or "", "inn": o.inn or "",
            "text": o.description or "", "account": o.account_name or "",
            "note": m.note if m else "",
        })
    return out


def rebuild_safe() -> str:
    """Пересчёт из интерфейса: текст для сообщения, без исключений."""
    try:
        st = build(lambda *a: None)
        return f"P&L пересчитан: строк {st['rows']}."
    except Exception as e:  # noqa: BLE001
        return f"P&L не пересчитан: {e}"
