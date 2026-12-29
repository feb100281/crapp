"""
Бюджет по правилам.

База — факт витрины P&L (без распределения) за окно версии, «Не распределено» считается «Общими расходами».
Каждая строка (подразделение × счёт) — правило; ручная ячейка главнее. Порядок расчёта:
  1) независимые правила (выручка и прочее), рост выручки от кампаний маркетинга, ручные ячейки;
  2) % от выручки;  3) % от себестоимости;  4) % от другой статьи.
Итог — BudgetValue (та же форма, что витрина P&L) + распределение общих и обслуживающих — как в факте.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date

from django.db import transaction
from django.utils import timezone

from gl.models import GLAccount, Section

from ..models import (
    BudgetCell, BudgetLine, BudgetMethod, BudgetValue, BudgetVersion, CampaignStatus, Department, MarketingCampaign,
    PLLine, PLSource,
)
from .seed import COMMON, COMPANY

M = BudgetMethod
MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
VALUE_FIELDS = ["period", "year", "month", "department", "section", "account_code", "account_name", "group_code",
                "group_name", "source", "amount", "is_estimate"]


# ----------------------------------------------------------------------
# окно базы


def default_window() -> tuple[date, date]:
    """Последние 12 полных месяцев с продажами 1С."""
    last = (PLLine.objects.filter(source=PLSource.SALES).order_by("-period").values_list("period", flat=True).first()
            or date.today().replace(day=1))
    end_day = PLLine.objects.filter(source=PLSource.SALES, period=last).order_by("-date").values_list("date", flat=True)
    today = date.today()
    if last.year == today.year and last.month == today.month:
        last = _shift(last, -1)                      # текущий месяц неполный
    return _shift(last, -11), last


def _shift(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, 1)


def window_months(v: BudgetVersion) -> list[date]:
    out, d = [], v.base_from.replace(day=1)
    while d <= v.base_to and len(out) < 24:
        out.append(d)
        d = _shift(d, 1)
    return out


def money_short(x: float) -> str:
    a = abs(x)
    if a >= 1e6:
        return f"{x / 1e6:.1f} млн".replace(".", ",")
    if a >= 1e3:
        return f"{x / 1e3:.0f} тыс"
    return f"{x:.0f}"


def pct_txt(x: float) -> str:
    return f"{x:.1f}%".replace(".", ",").replace(",0%", "%")


# ----------------------------------------------------------------------
# база


class Base:
    """Факт за окно: (подразделение, счёт) → 12 месяцев (по номеру месяца)."""

    def __init__(self, v: BudgetVersion):
        self.months = window_months(v)
        self.window = f"{MONTHS[self.months[0].month - 1]} {self.months[0].year} – " \
                      f"{MONTHS[self.months[-1].month - 1]} {self.months[-1].year}" if self.months else "—"
        self.last3 = [d.month for d in self.months[-3:]]
        self.data: dict[tuple, list] = defaultdict(lambda: [0.0] * 12)
        self.present: dict[tuple, set] = defaultdict(set)
        rows = (PLLine.objects.exclude(source=PLSource.ALLOC).filter(period__in=self.months)
                .values_list("department", "account_code", "month").order_by())
        from django.db.models import Sum

        for dept, code, m, s in rows.annotate(s=Sum("amount")):
            dept = COMPANY if dept == COMMON else dept
            self.data[(dept, code)][m - 1] += s or 0
            if round(s or 0):
                self.present[(dept, code)].add(m)
        self.accounts = {a.code: a for a in GLAccount.objects.filter(section__gte=20).select_related("parent")}
        self.rev: dict[str, list] = defaultdict(lambda: [0.0] * 12)
        self.cogs: dict[str, list] = defaultdict(lambda: [0.0] * 12)
        for (dept, code), vals in self.data.items():
            acc = self.accounts.get(code)
            if acc is None:
                continue
            if acc.section == Section.REVENUE:
                self.rev[dept] = [a + b for a, b in zip(self.rev[dept], vals)]
            elif code.startswith("2201"):
                self.cogs[dept] = [a + b for a, b in zip(self.cogs[dept], vals)]
        comp = [sum(self.rev[d][i] for d in self.rev) for i in range(12)]
        mean = sum(comp) / 12 if sum(comp) else 0
        self.season = [c / mean if mean else 1.0 for c in comp]     # сезонность выручки компании, среднее = 1

    def opened(self, present: set) -> bool:
        """Счёт появился внутри окна и с тех пор каждый месяц (новый магазин) — недостающее по сезонности."""
        order = [d.month for d in self.months]
        if not 3 <= len(present) < len(order):
            return False
        idx = sorted(order.index(m) for m in present if m in order)
        return idx == list(range(len(order) - len(idx), len(order)))

    def vals(self, dept, code) -> list[float]:
        return self.data.get((dept, code), [0.0] * 12)

    def total(self, dept, code) -> float:
        return sum(self.vals(dept, code))

    def per_m2(self) -> float | None:
        """Средняя выручка на м² в месяц по магазинам с площадью."""
        areas = {d.name: float(d.area) for d in Department.objects.filter(area__gt=0)}
        s = n = 0.0
        for d, a in areas.items():
            months = sum(1 for x in self.rev.get(d, []) if x > 0)
            if months:
                s += sum(self.rev[d]) / months
                n += a
        return s / n if n else None


# ----------------------------------------------------------------------
# правила по умолчанию


def _is_marketing(acc: GLAccount) -> bool:
    return "аркетинг" in acc.name or "аркетинг" in (acc.parent.name if acc.parent else "")


def default_rule(acc: GLAccount, present: int) -> dict:
    code = acc.code
    if acc.section == Section.REVENUE:
        return {"method": M.LY}
    if code.startswith("2201"):
        return {"method": M.PCT_REV}
    if "кваиринг" in acc.name.lower() or "эквайринг" in acc.name.lower():
        return {"method": M.PCT_REV}
    if acc.section == 22:
        return {"method": M.PCT_COGS}
    if code.startswith("2301"):
        return {"method": M.FIXED}
    if code == "2401001":
        return {"method": M.FIXED}
    if code == "2401002":
        return {"method": M.PCT_ACC}
    if _is_marketing(acc):
        return {"method": M.MKT}
    if code.startswith("2410"):                     # агентские и ГПХ — от выручки
        return {"method": M.PCT_REV}
    if code == "2503000":                           # амортизация — из реестра капвложений
        return {"method": M.DEPR}
    if code.startswith("2501"):                     # курсовые
        return {"method": M.ZERO}
    # почти каждый месяц или разовые (1–2 месяца за базу) — по месяцам как в базе, иначе среднее
    return {"method": M.LY if present >= 9 or present <= ONE_OFF else M.AVG}


ONE_OFF = 2                 # платежей в месяцах базы — разовая статья


def fix_oneoffs(v: BudgetVersion) -> int:
    """Разовые статьи на «среднем» без своих параметров → «как в базе по месяцам» (сумма в том же месяце)."""
    base = Base(v)
    ids = [l.pk for l in v.lines.filter(method=M.AVG, pct__isnull=True, amount__isnull=True)
           .select_related("department", "account")
           if 0 < len(base.present[(l.department.name, l.account.code)]) <= ONE_OFF]
    BudgetLine.objects.filter(pk__in=ids).update(method=M.LY)
    return len(ids)


def create_version(year: int, name: str = "Базовый") -> BudgetVersion:
    lo, hi = default_window()
    v = BudgetVersion.objects.create(year=year, name=name, base_from=lo, base_to=hi,
                                     is_main=not BudgetVersion.objects.filter(year=year, is_main=True).exists())
    generate_lines(v)
    compute(v)
    return v


def generate_lines(v: BudgetVersion, replace: bool = False) -> int:
    base = Base(v)
    depts = {d.name: d for d in Department.objects.all()}
    have = {(l.department_id, l.account_id) for l in v.lines.all()}
    new = []
    year_start = date(v.year, 1, 1)
    for (dept, code), vals in base.data.items():
        if abs(sum(vals)) < 1000 or dept not in depts or code not in base.accounts:
            continue
        if depts[dept].closed_on and depts[dept].closed_on < year_start:
            continue                            # магазин закрыт до начала года бюджета
        acc, d = base.accounts[code], depts[dept]
        if (d.pk, acc.pk) in have:
            continue
        new.append(BudgetLine(version=v, department=d, account=acc,
                              **default_rule(acc, len(base.present[(dept, code)]))))
    # амортизация: строка для каждого подразделения с объектами реестра
    from ..models import Asset

    depr = GLAccount.objects.filter(code="2503000").first()
    if depr:
        planned = {(l.department_id, l.account_id) for l in new} | have
        for dept_id in {a.department_id or depts[COMPANY].pk for a in Asset.objects.all()}:
            if (dept_id, depr.pk) not in planned:
                new.append(BudgetLine(version=v, department_id=dept_id, account=depr, method=M.DEPR))
    if replace:
        v.lines.all().delete()
    BudgetLine.objects.bulk_create(new)
    return len(new)


def copy_version(v: BudgetVersion, name: str) -> BudgetVersion:
    fields = [f.name for f in BudgetVersion._meta.fields if f.name not in ("id", "created_at", "computed_at",
                                                                             "approved_at", "status", "is_main")]
    nv = BudgetVersion.objects.create(**{f: getattr(v, f) for f in fields if f != "name"}, name=name)
    BudgetLine.objects.bulk_create([BudgetLine(**{f.name: getattr(l, f.name) for f in BudgetLine._meta.fields
                                                  if f.name not in ("id", "version")}, version=nv)
                                    for l in v.lines.all()])
    BudgetCell.objects.bulk_create([BudgetCell(version=nv, department_id=c.department_id, account_id=c.account_id,
                                               month=c.month, amount=c.amount) for c in v.cells.all()])
    from ..models import CashBudgetCell, CashBudgetLine

    CashBudgetCell.objects.bulk_create([CashBudgetCell(version=nv, cf_item_id=c.cf_item_id, month=c.month,
                                                       amount=c.amount) for c in v.cash_cells.all()])
    CashBudgetLine.objects.bulk_create([CashBudgetLine(**{f.name: getattr(l, f.name) for f in CashBudgetLine._meta.fields
                                                          if f.name not in ("id", "version")}, version=nv)
                                        for l in v.cash_lines.all()])
    compute(nv)
    return nv


# ----------------------------------------------------------------------
# расчёт


def _campaign_share(c, year: int) -> list[float]:
    """Доля дней кампании, приходящаяся на каждый месяц года (сумма ≤ 1)."""
    out = [0.0] * 12
    days = c.days()
    if days <= 0:
        return out
    for m in range(1, 13):
        lo, hi = date(year, m, 1), date(year, m, calendar.monthrange(year, m)[1])
        a, b = max(lo, c.date_from), min(hi, c.date_to)
        if a <= b:
            out[m - 1] = ((b - a).days + 1) / days
    return out


def _month_cover(c, year: int) -> list[float]:
    """Какая часть каждого месяца занята кампанией (для роста выручки)."""
    out = [0.0] * 12
    for m in range(1, 13):
        n = calendar.monthrange(year, m)[1]
        lo, hi = date(year, m, 1), date(year, m, n)
        a, b = max(lo, c.date_from), min(hi, c.date_to)
        if a <= b:
            out[m - 1] = ((b - a).days + 1) / n
    return out


def owner_cash(v: BudgetVersion) -> dict[tuple, dict]:
    """Строки держателей для бюджета денег: (подразделение, счёт) → суммы с НДС как введены и без НДС.
    «без НДС» — НДС к оплате добавится по настройке статьи (none), «не облагается» и «с НДС» — как введено."""
    from ..models_owner import OwnerBudgetLine

    out: dict[tuple, dict] = {}
    for ln in OwnerBudgetLine.objects.filter(version=v).select_related("account", "department"):
        sign = 1 if ln.account.section == Section.REVENUE else -1
        cell = out.setdefault((ln.department.name, ln.account.code),
                              {"fixed": [0.0] * 12, "net_open": [0.0] * 12})
        for i, x in enumerate(ln.values()):
            if ln.with_vat or ln.vat_free:
                cell["fixed"][i] += sign * x                  # сумма платежа известна
            else:
                cell["net_open"][i] += sign * x               # НДС сверху — по статье
    return out


def owner_cells(v: BudgetVersion) -> dict[tuple, list]:
    """Строки бюджетодержателей → (подразделение, счёт) → 12 сумм без НДС со знаком P&L."""
    from ..models_owner import OwnerBudgetLine
    from .vat import rate_on

    k = [1 + rate_on(date(v.year, m, 1)) / 100 for m in range(1, 13)]
    out: dict[tuple, list] = {}
    for ln in OwnerBudgetLine.objects.filter(version=v).select_related("account", "department"):
        sign = 1 if ln.account.section == Section.REVENUE else -1
        key = (ln.department.name, ln.account.code)
        vals = out.setdefault(key, [0.0] * 12)
        for i, x in enumerate(ln.values()):
            vals[i] += sign * (x / k[i] if ln.with_vat and not ln.vat_free else x)
    return out


class Engine:
    def __init__(self, v: BudgetVersion):
        self.v = v
        self.base = Base(v)
        self.plan: dict[tuple, list] = {}
        self.manual: set[tuple] = set()
        self.calc: dict[tuple, float] = {}            # (подразделение, счёт, месяц) → сумма по правилу до ручной
        self.cells = defaultdict(dict)
        for c in v.cells.select_related("department", "account"):
            self.cells[(c.department.name, c.account.code)][c.month] = float(c.amount)
        self.owner_keys = set()
        for key, vals in owner_cells(v).items():           # бюджет держателя важнее правил и ручных сумм
            self.cells[key] = {m: x for m, x in enumerate(vals, start=1)}
            self.owner_keys.add(key)
        self.lines = list(v.lines.select_related("department", "account", "account__parent", "ref_account"))
        self.campaigns = list(MarketingCampaign.objects.exclude(status=CampaignStatus.CANCEL)
                              .filter(date_to__gte=date(v.year, 1, 1), date_from__lte=date(v.year, 12, 31))
                              .select_related("department", "account"))
        self.info: dict[int, tuple[str, str]] = {}

    # --- параметры по умолчанию

    def _sign(self, l) -> float:
        t = self.base.total(l.department.name, l.account.code)
        if t:
            return 1.0 if t > 0 else -1.0
        return 1.0 if l.account.section == Section.REVENUE else -1.0

    def _growth(self, l) -> float:
        if l.pct is not None:
            return float(l.pct)
        return float(self.v.revenue_growth if l.account.section == Section.REVENUE else self.v.cost_inflation)

    def _index(self, l) -> tuple[float, int, str]:
        code = l.account.code
        if code.startswith("2301"):
            pct, frm, what = self.v.rent_index, self.v.rent_index_month, "аренды"
        elif code.startswith("2401"):
            pct, frm, what = self.v.payroll_index, self.v.payroll_index_month, "ФОТ"
        else:
            pct, frm, what = 0, 1, ""
        if l.pct is not None:
            pct = l.pct
        if l.from_month:
            frm = l.from_month
        return float(pct), int(frm), what

    # --- правила

    def rule(self, l) -> list[float]:
        dept, code = l.department.name, l.account.code
        b = self.base.vals(dept, code)
        s = self._sign(l)
        meth = l.method
        if meth == M.LY:
            g = self._growth(l)
            vals = list(b)
            present = self.base.present[(dept, code)]
            if l.account.section == Section.REVENUE and self.base.opened(present):
                # магазин работал не весь год базы — недостающие месяцы по сезонности компании
                rate = sum(b[m - 1] / (self.base.season[m - 1] or 1) for m in present) / len(present)
                vals = [b[i] if (i + 1) in present else rate * self.base.season[i] for i in range(12)]
            self.info[l.pk] = (f"{'+' if g >= 0 else '−'}{pct_txt(abs(g))} к базе",
                               f"как в базе ({self.base.window}) по месяцам, {'+' if g >= 0 else '−'}{pct_txt(abs(g))}")
            return [x * (1 + g / 100) for x in vals]
        if meth == M.AVG:
            g = self._growth(l)
            avg = sum(b) / 12
            self.info[l.pk] = (f"ср. {money_short(abs(avg))} {'+' if g >= 0 else '−'}{pct_txt(abs(g))}",
                               f"среднее за базу {money_short(abs(avg))}/мес, {'+' if g >= 0 else '−'}{pct_txt(abs(g))}")
            return [avg * (1 + g / 100)] * 12
        if meth == M.FIXED:
            monthly = s * float(l.amount) if l.amount is not None else \
                sum(b[m - 1] for m in self.base.last3) / max(len(self.base.last3), 1)
            pct, frm, what = self._index(l)
            src = "задано" if l.amount is not None else "среднее последних 3 мес."
            idx = f", +{pct_txt(pct)} с {MONTHS[frm - 1]}" if pct else ""
            self.info[l.pk] = (f"фикс {money_short(abs(monthly))}{idx}",
                               f"{money_short(abs(monthly))} в месяц ({src}){idx}")
            return [monthly * (1 + pct / 100 if m >= frm else 1) for m in range(1, 13)]
        if meth == M.ANNUAL:
            total = s * float(l.amount or 0)
            self.info[l.pk] = (f"год {money_short(abs(total))}",
                               f"{money_short(abs(total))} на год по сезонности выручки компании")
            return [total / 12 * k for k in self.base.season]
        if meth == M.NEW:
            per = float(l.amount) if l.amount is not None else (self.base.per_m2() or 0)
            area = float(l.area or l.department.area or 0)
            frm, ramp = int(l.from_month or 1), max(int(l.ramp or 3), 1)
            out = []
            for m in range(1, 13):
                k = m - frm
                out.append(0.0 if k < 0 else area * per * self.base.season[m - 1] * min(1.0, (k + 1) / ramp))
            self.info[l.pk] = (f"новый {area:.0f} м²",
                               f"открытие с {MONTHS[frm - 1]}: {area:.0f} м² × {money_short(per)}/м² в месяц, "
                               f"выход на полную за {ramp} мес., с сезонностью")
            return out
        if meth == M.MKT:
            baseline = s * float(l.amount) if l.amount is not None else sum(b) / 12
            out = [baseline] * 12
            n = 0
            for c in self.campaigns:
                cd = c.department.name if c.department else COMPANY
                if cd != dept or (c.account_id and c.account_id != l.account_id):
                    continue
                if not c.account_id and self._main_mkt.get(dept) != l.account_id:
                    continue
                for i, sh in enumerate(_campaign_share(c, self.v.year)):
                    out[i] -= float(c.budget) * sh
                n += 1
            self.info[l.pk] = (f"кампаний {n} + {money_short(abs(baseline))}/мес",
                               f"постоянная часть {money_short(abs(baseline))}/мес + кампании календаря ({n})")
            return out
        if meth == M.DEPR:
            from ..models import Asset

            out = [0.0] * 12
            n = 0
            for a in Asset.objects.select_related("department"):
                ad = a.department.name if a.department_id else COMPANY
                if ad != dept:
                    continue
                for period, amt in a.schedule().items():
                    if period.year == self.v.year:
                        out[period.month - 1] -= amt
                n += 1
            self.info[l.pk] = (f"реестр: {n} объектов", f"амортизация {n} объектов реестра капвложений")
            return out
        if meth == M.MANUAL:
            self.info[l.pk] = ("вручную", "вручную по месяцам")
            return [0.0] * 12
        if meth == M.ZERO:
            self.info[l.pk] = ("—", "не планируется")
            return [0.0] * 12
        return [0.0] * 12

    def dependent(self, l) -> list[float]:
        dept, code = l.department.name, l.account.code
        s = self._sign(l)
        if l.method == M.PCT_REV:
            base_rev, base_val = sum(self._base_rev(dept)), self.base.total(dept, code)
            share = float(l.pct) / 100 if l.pct is not None else (abs(base_val) / base_rev if base_rev > 0 else None)
            plan_rev = self.rev_plan(None if dept == COMPANY else dept)
            if share is None:
                self.info[l.pk] = ("нет выручки в базе", "у подразделения нет выручки в базе — 0")
                return [0.0] * 12
            src = "задано" if l.pct is not None else "как в базе"
            whose = "выручки компании" if dept == COMPANY else "выручки"
            self.info[l.pk] = (f"{pct_txt(share * 100)} {whose}", f"{pct_txt(share * 100)} от {whose} ({src})")
            return [s * r * share for r in plan_rev]
        if l.method == M.PCT_COGS:
            base_c, base_val = -sum(self._base_cogs(dept)), self.base.total(dept, code)
            share = float(l.pct) / 100 if l.pct is not None else (abs(base_val) / base_c if base_c > 0 else None)
            plan_c = [-x for x in self.cogs_plan(None if dept == COMPANY else dept)]
            if share is None:
                self.info[l.pk] = ("нет с/с в базе", "у подразделения нет себестоимости в базе — 0")
                return [0.0] * 12
            src = "задано" if l.pct is not None else "как в базе"
            whose = "с/с компании" if dept == COMPANY else "с/с"
            self.info[l.pk] = (f"{pct_txt(share * 100)} {whose}",
                               f"{pct_txt(share * 100)} от себестоимости товаров{' компании' if dept == COMPANY else ''} ({src})")
            return [s * c * share for c in plan_c]
        if l.method == M.PCT_ACC:
            ref = l.ref_account.code if l.ref_account else ("2401001" if code == "2401002" else None)
            if not ref:
                self.info[l.pk] = ("не выбрана статья", "не выбрана статья-основа — 0")
                return [0.0] * 12
            if l.pct is not None:
                share, src = float(l.pct) / 100, "задано"
            elif code == "2401002" and self.v.contrib_rate is not None:
                share, src = float(self.v.contrib_rate) / 100, "ставка сценария"
            else:
                bref = self.base.total(dept, ref)
                share, src = (abs(self.base.total(dept, code)) / abs(bref) if bref else 0), "как в базе"
            refv = self.plan.get((dept, ref), [0.0] * 12)
            rname = self.base.accounts[ref].name if ref in self.base.accounts else ref
            self.info[l.pk] = (f"{pct_txt(share * 100)} от {ref[:4]}.{int(ref[4:])}",
                               f"{pct_txt(share * 100)} от «{rname}» ({src})")
            return [s * abs(x) * share for x in refv]
        return [0.0] * 12

    def _base_rev(self, dept) -> list[float]:
        """Для «Общих расходов» — выручка всей компании."""
        if dept != COMPANY:
            return self.base.rev.get(dept, [])
        return [sum(v[i] for v in self.base.rev.values()) for i in range(12)]

    def _base_cogs(self, dept) -> list[float]:
        if dept != COMPANY:
            return self.base.cogs.get(dept, [])
        return [sum(v[i] for v in self.base.cogs.values()) for i in range(12)]

    def rev_plan(self, dept) -> list[float]:
        """dept=None — вся компания."""
        out = [0.0] * 12
        for (d, code), vals in self.plan.items():
            if (dept is None or d == dept) and self.base.accounts.get(code) and self.base.accounts[code].section == Section.REVENUE:
                out = [a + b for a, b in zip(out, vals)]
        return out

    def cogs_plan(self, dept) -> list[float]:
        out = [0.0] * 12
        for (d, code), vals in self.plan.items():
            if (dept is None or d == dept) and code.startswith("2201"):
                out = [a + b for a, b in zip(out, vals)]
        return out

    def _apply_cells(self, keys) -> None:
        for k in keys:
            for m, amt in self.cells.get(k, {}).items():
                vals = self.plan.setdefault(k, [0.0] * 12)
                self.calc[(k[0], k[1], m)] = vals[m - 1]
                vals[m - 1] = amt
                self.manual.add((k[0], k[1], m))

    def run(self) -> None:
        # основной счёт маркетинга подразделения — для кампаний без счёта
        self._main_mkt = {}
        for l in self.lines:
            if l.method == M.MKT and l.department.name not in self._main_mkt:
                self._main_mkt[l.department.name] = l.account_id

        stage1 = [l for l in self.lines if l.method not in (M.PCT_REV, M.PCT_COGS, M.PCT_ACC)]
        for l in stage1:
            self.plan[(l.department.name, l.account.code)] = self.rule(l)
        # кампании с ожидаемым ростом выручки
        for c in self.campaigns:
            if not c.uplift:
                continue
            cover = _month_cover(c, self.v.year)
            targets = [c.department.name] if c.department else list(self.base.rev)
            for (d, code), vals in self.plan.items():
                acc = self.base.accounts.get(code)
                if d in targets and acc and acc.section == Section.REVENUE:
                    self.plan[(d, code)] = [x * (1 + float(c.uplift) / 100 * cover[i]) for i, x in enumerate(vals)]
        # кампании подразделений без строки маркетинга — на основной счёт маркетинга
        self._orphan_campaigns()
        self._apply_cells([(l.department.name, l.account.code) for l in stage1])
        for meth in (M.PCT_REV, M.PCT_COGS, M.PCT_ACC):
            batch = [l for l in self.lines if l.method == meth]
            for l in batch:
                self.plan[(l.department.name, l.account.code)] = self.dependent(l)
            self._apply_cells([(l.department.name, l.account.code) for l in batch])
        # ячейки без строки правила
        have = {(l.department.name, l.account.code) for l in self.lines}
        self._apply_cells([k for k in self.cells if k not in have])

    def _orphan_campaigns(self) -> None:
        mkt = next((a for a in self.base.accounts.values() if _is_marketing(a) and not a.children.exists()), None)
        for c in self.campaigns:
            dept = c.department.name if c.department else COMPANY
            if dept in self._main_mkt and not c.account_id:
                continue
            acc = c.account or mkt
            if acc is None:
                continue
            if c.account_id and any(l.department.name == dept and l.account_id == c.account_id
                                    and l.method == M.MKT for l in self.lines):
                continue
            vals = self.plan.setdefault((dept, acc.code), [0.0] * 12)
            for i, sh in enumerate(_campaign_share(c, self.v.year)):
                vals[i] -= float(c.budget) * sh


@transaction.atomic
def compute(v: BudgetVersion) -> dict:
    from .build import Departments, Mart, allocate

    e = Engine(v)
    e.run()
    mart = Mart()
    rows = []
    # закрытые магазины: после месяца закрытия — без плана
    last = {}
    for name, closed in Department.objects.exclude(closed_on=None).values_list("name", "closed_on"):
        last[name] = 0 if closed.year < v.year else (12 if closed.year > v.year else closed.month)
    for (dept, code), vals in e.plan.items():
        acc = mart.accounts.get(code)
        if acc is None:
            continue
        for m, amt in enumerate(vals, start=1):
            man = (dept, code, m) in e.manual
            if dept in last and m > last[dept]:
                continue
            if not round(amt, 2) and not man:
                continue
            f = mart._fields(date(v.year, m, 1), dept, acc)
            rows.append(BudgetValue(version=v, **f, source="PLAN", amount=round(amt, 2), is_manual=man,
                                    calc_amount=round(e.calc.get((dept, code, m), 0.0), 2) if man else None))
    alloc, _ = allocate(rows, mart, Departments(lambda *a: None))
    rows += [BudgetValue(version=v, **{k: getattr(r, k) for k in VALUE_FIELDS}) for r in alloc]
    v.values.all().delete()
    BudgetValue.objects.bulk_create(rows, batch_size=5000)
    for l in e.lines:
        chip, summary = e.info.get(l.pk, ("", ""))
        l.chip, l.summary = chip[:60], summary[:300]
    BudgetLine.objects.bulk_update(e.lines, ["chip", "summary"], batch_size=500)
    v.computed_at = timezone.now()
    v.save(update_fields=["computed_at"])
    return {"rows": len(rows)}


def base_window_text(v: BudgetVersion) -> str:
    return Base(v).window
